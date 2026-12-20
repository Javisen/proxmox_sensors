#!/usr/bin/env python3
"""Opt-in automatic updater for the Proxmox Extended Sensors Hardware Sidecar.

Installed as /usr/local/sbin/pve-sensors-update and run by
pve-sensors-update.service (triggered by pve-sensors-update.timer).

Only installs the stable version published in the official release manifest,
from a commit-pinned URL of the official repository, verified by SHA-256.
Never downgrades. Rolls back if the restarted service does not stay up and
report the expected version on GET /health?compat=1 (loopback only).

An interrupted update (reboot, kill) is detected through a pending marker and
completed or rolled back on the next run.
"""

import argparse
import ast
import fcntl
import glob
import hashlib
import http.client
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

CONFIG_PATH = "/etc/proxmox-sensors/sidecar.conf"
SIDECAR_PATH = "/usr/local/bin/pve-sensors-api.py"
STATE_DIR = "/var/lib/pve-sensors-update"
BACKUP_PATH = os.path.join(STATE_DIR, "pve-sensors-api.py.bak")
PENDING_PATH = os.path.join(STATE_DIR, "pending")
# Release (by SHA-256) that failed verification; kept across runs and rollbacks.
REJECTED_PATH = os.path.join(STATE_DIR, "rejected")
# Consecutive runs that ended with a temporary error.
RETRIES_PATH = os.path.join(STATE_DIR, "retries")
SERVICE = "pve-sensors.service"
# Shared with install-sidecar.sh so installer and updater never overlap.
LOCK_PATH = "/run/pve-sensors-update.lock"
TEMP_PREFIX = ".pve-sensors-api."

MANIFEST_URL = (
    "https://raw.githubusercontent.com/Javisen/proxmox_sensors/"
    "main/scripts/sidecar-versions.json"
)
# Downloads are restricted to the official repository, pinned to a full commit SHA.
SIDECAR_URL_RE = re.compile(
    r"https://raw\.githubusercontent\.com/Javisen/proxmox_sensors/"
    r"[0-9a-f]{40}/scripts/pve-sensors-api\.py"
)
VERSION_RE = re.compile(r"\d+\.\d+\.\d+")
SHA256_RE = re.compile(r"[0-9a-f]{64}")
LOOPBACK_HEALTH_PATH = "/health?compat=1"

HEALTH_URL = "http://127.0.0.1:9000" + LOOPBACK_HEALTH_PATH
START_TIMEOUT_SECONDS = 30
STABILITY_SECONDS = 15
MANIFEST_MAX_BYTES = 4096
SIDECAR_MAX_BYTES = 2 * 1024 * 1024
HTTP_TIMEOUT_SECONDS = 15
# After this many consecutive temporary failures (one per day with the timer),
# a persistent problem such as a missing proxy is reported as a failure.
RETRY_LIMIT = 7
SYSTEMCTL_TIMEOUT_SECONDS = 60
# Stopping a service can take up to its TimeoutStopSec (90 s by default).
RESTART_TIMEOUT_SECONDS = 150
# Rejected releases kept per node (oldest dropped first).
REJECTED_KEEP = 50

EXIT_OK = 0
EXIT_FAILED = 1  # nothing changed, or the update was rolled back
EXIT_ROLLBACK_FAILED = 2  # manual intervention required
EXIT_RETRY = 3  # temporary (source unreachable, lock busy), retried next run

# HTTP status codes that are worth retrying on the next run.
RETRY_HTTP_CODES = {408, 425, 429}


class UpdateError(Exception):
    pass


class SourceUnavailable(UpdateError):
    pass


class UnknownVersion(UpdateError):
    pass


def log(message):
    print(message, flush=True)


# --- configuration ----------------------------------------------------------


def read_config_value(key):
    """Return the last value of KEY in sidecar.conf, parsed like the Sidecar does."""
    value = None
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as config_file:
            for raw_line in config_file:
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                name, raw_value = line.split("=", 1)
                if name.strip() == key:
                    value = raw_value.strip().strip("\"'")
    except FileNotFoundError:
        return None
    return value


def auto_update_enabled():
    value = (read_config_value("AUTO_UPDATE") or "").lower()
    return value in ("1", "true", "yes", "on")


# --- Sidecar source inspection (never executed) -------------------------------


def _module_constant(tree, name):
    """Return (found, value) for a top-level NAME = <constant> or NAME: T = <constant>."""
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets, value = [node.target], node.value
        else:
            continue
        if any(isinstance(t, ast.Name) and t.id == name for t in targets):
            return True, value.value if isinstance(value, ast.Constant) else None
    return False, None


def inspect_source(source):
    """Return (version, has_loopback_health) of a Sidecar source.

    version is None for a Legacy Sidecar without SIDECAR_VERSION. A present
    but unrecognised version raises UpdateError, so an unknown (e.g. dev)
    build is never treated as outdated and replaced.
    """
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError) as err:
        raise UpdateError(f"Sidecar source is not valid Python: {err}") from err
    found, version = _module_constant(tree, "SIDECAR_VERSION")
    if found and not (isinstance(version, str) and VERSION_RE.fullmatch(version)):
        raise UnknownVersion(f"Unrecognised SIDECAR_VERSION {version!r}")
    _, path = _module_constant(tree, "LOOPBACK_HEALTH_PATH")
    return (version if found else None), path == LOOPBACK_HEALTH_PATH


def read_file(path):
    with open(path, "rb") as source_file:
        return source_file.read()


def inspect_file(path):
    try:
        return inspect_source(read_file(path).decode("utf-8"))
    except UnicodeError as err:
        raise UpdateError(f"{path} is not valid UTF-8: {err}") from err


def parse_version(value):
    return tuple(int(part) for part in value.split("."))


def update_available(installed, latest):
    """Legacy (None) is outdated; otherwise only a newer latest. Never downgrade.

    Unrecognised versions never get here (UnknownVersion), matching the
    integration, which reports no update for them.
    """
    if installed is None:
        return True
    return parse_version(latest) > parse_version(installed)


# --- files ------------------------------------------------------------------


def atomic_write(path, data, mode, owner=None):
    """Write DATA to PATH via a synced temp file and rename, never in place.

    OWNER is an optional (uid, gid) applied before the rename.
    """
    directory = os.path.dirname(path)
    fd, tmp_path = tempfile.mkstemp(prefix=TEMP_PREFIX, dir=directory)
    try:
        with os.fdopen(fd, "wb") as tmp_file:
            tmp_file.write(data)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        if owner is not None:
            os.chown(tmp_path, *owner)
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    except BaseException:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise
    dir_fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def ensure_state_dir():
    os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
    os.chmod(STATE_DIR, 0o700)


def write_state(path, payload):
    ensure_state_dir()
    atomic_write(path, json.dumps(payload).encode(), 0o600)


def sidecar_file_attributes():
    """(mode, (uid, gid)) of the installed Sidecar, kept on update and rollback."""
    info = os.stat(SIDECAR_PATH)
    return stat.S_IMODE(info.st_mode), (info.st_uid, info.st_gid)


def remove_stale_temp_files():
    """Remove temp files left by a killed run (called under the lock)."""
    for directory in (os.path.dirname(SIDECAR_PATH), STATE_DIR):
        for path in glob.glob(os.path.join(directory, TEMP_PREFIX + "*")):
            try:
                os.unlink(path)
                log(f"Removed stale temp file {path}")
            except OSError:
                pass


def _remove(path):
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def read_pending():
    try:
        with open(PENDING_PATH, "r", encoding="utf-8") as pending_file:
            pending = json.load(pending_file)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as err:
        raise UpdateError(_broken_marker(err)) from err
    if not isinstance(pending, dict) or not isinstance(pending.get("target"), str):
        raise UpdateError(_broken_marker("unexpected content"))
    return pending


def _broken_marker(reason):
    return (f"Unreadable pending marker {PENDING_PATH} ({reason}). Check that "
            f"{SERVICE} runs the intended version, then delete {PENDING_PATH}")


def write_pending(pending):
    write_state(PENDING_PATH, pending)


def clear_pending():
    _remove(PENDING_PATH)


# Rejected releases: every SHA-256 that failed verification on this node.


def _read_rejected():
    try:
        with open(REJECTED_PATH, "r", encoding="utf-8") as state_file:
            data = json.load(state_file)
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as err:
        raise UpdateError(f"Unreadable {REJECTED_PATH}: {err}") from err
    entries = data.get("rejected") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        raise UpdateError(f"Invalid content in {REJECTED_PATH}")
    return [e for e in entries if isinstance(e, dict) and isinstance(e.get("sha256"), str)]


def mark_rejected(sha256, version):
    entries = [e for e in _read_rejected() if e["sha256"] != sha256]
    entries.append({"sha256": sha256, "version": version})
    write_state(REJECTED_PATH, {"rejected": entries[-REJECTED_KEEP:]})


def unmark_rejected(sha256):
    entries = _read_rejected()
    remaining = [e for e in entries if e["sha256"] != sha256]
    if len(remaining) == len(entries):
        return
    if remaining:
        write_state(REJECTED_PATH, {"rejected": remaining})
    else:
        _remove(REJECTED_PATH)


def is_rejected(sha256):
    return any(e["sha256"] == sha256 for e in _read_rejected())


# Consecutive runs that ended with a temporary error.


class RetryStateError(Exception):
    pass


def count_retry():
    """Record one more consecutive temporary failure and return the count."""
    try:
        with open(RETRIES_PATH, "r", encoding="utf-8") as state_file:
            data = json.load(state_file)
        count = data.get("count") if isinstance(data, dict) else None
        if type(count) is not int or count < 0:
            raise RetryStateError(f"invalid content in {RETRIES_PATH}")
    except FileNotFoundError:
        count = 0
    except (OSError, ValueError) as err:
        raise RetryStateError(f"cannot read {RETRIES_PATH}: {err}") from err
    try:
        write_state(RETRIES_PATH, {"count": count + 1})
    except OSError as err:
        raise RetryStateError(f"cannot write {RETRIES_PATH}: {err}") from err
    return count + 1


def reset_retries():
    try:
        _remove(RETRIES_PATH)
    except OSError as err:
        raise RetryStateError(f"cannot remove {RETRIES_PATH}: {err}") from err


# --- network ----------------------------------------------------------------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects: downloads never leave the pinned URL, and the health
    check only accepts an answer from the health endpoint itself."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(
            req.full_url, code, f"redirect refused: {newurl}", headers, fp
        )


_OPENER = urllib.request.build_opener(_NoRedirect)
# Loopback request: no proxy from the environment, no redirects.
_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


def fetch(url, max_bytes):
    if not url.startswith("https://"):
        raise UpdateError(f"Refusing non-HTTPS URL: {url}")
    request = urllib.request.Request(url, headers={"User-Agent": "pve-sensors-update"})
    try:
        with _OPENER.open(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
            data = response.read(max_bytes + 1)
    except urllib.error.HTTPError as err:
        # Server errors and rate limits are temporary; anything else (redirect,
        # 404 for a vanished pin, 403) needs attention and fails the unit.
        if err.code >= 500 or err.code in RETRY_HTTP_CODES:
            raise SourceUnavailable(f"Download failed: {url}: {err}") from err
        raise UpdateError(f"Download refused: {url}: {err}") from err
    except (urllib.error.URLError, http.client.HTTPException, OSError) as err:
        raise SourceUnavailable(f"Download failed: {url}: {err}") from err
    if len(data) > max_bytes:
        raise UpdateError(f"Download too large: {url}")
    return data


def load_manifest(raw):
    """Validate the manifest. Returns None if it has no 'sidecar' object."""
    try:
        payload = json.loads(raw)
    except (ValueError, UnicodeError) as err:
        raise UpdateError(f"Invalid manifest JSON: {err}") from err
    if not isinstance(payload, dict) or type(payload.get("schema_version")) is not int \
            or payload["schema_version"] != 1:
        raise UpdateError("Unsupported manifest schema")
    latest = payload.get("latest_stable")
    if not isinstance(latest, str) or not VERSION_RE.fullmatch(latest):
        raise UpdateError("Invalid latest_stable in manifest")
    sidecar = payload.get("sidecar")
    if sidecar is None:
        return None
    if not isinstance(sidecar, dict):
        raise UpdateError("Invalid sidecar object in manifest")
    url = sidecar.get("url")
    sha256 = sidecar.get("sha256")
    if not isinstance(url, str) or not SIDECAR_URL_RE.fullmatch(url):
        raise UpdateError(f"Sidecar URL not allowed: {url!r}")
    if not isinstance(sha256, str) or not SHA256_RE.fullmatch(sha256):
        raise UpdateError("Invalid sidecar sha256 in manifest")
    return {"version": latest, "url": url, "sha256": sha256}


def verify_download(data, release):
    digest = hashlib.sha256(data).hexdigest()
    if digest != release["sha256"]:
        raise UpdateError(
            f"SHA-256 mismatch: expected {release['sha256']}, got {digest}"
        )
    try:
        version, has_loopback = inspect_source(data.decode("utf-8"))
    except UnicodeError as err:
        raise UpdateError(f"Downloaded Sidecar is not valid UTF-8: {err}") from err
    if version != release["version"]:
        raise UpdateError(
            f"Downloaded Sidecar reports {version}, manifest says {release['version']}"
        )
    if not has_loopback:
        raise UpdateError("Downloaded Sidecar cannot be verified (no loopback health check)")


# --- service ----------------------------------------------------------------


def systemctl(*args, timeout=SYSTEMCTL_TIMEOUT_SECONDS):
    """Run systemctl. Never raises: a timeout or exec error is a failed result."""
    try:
        return subprocess.run(
            ["systemctl", *args], check=False, capture_output=True, text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(args, 124, "", f"timed out after {timeout}s")
    except OSError as err:
        return subprocess.CompletedProcess(args, 127, "", str(err))


def service_active():
    return systemctl("is-active", "--quiet", SERVICE).returncode == 0


def service_restarts():
    """NRestarts of the service, or None if it cannot be read."""
    result = systemctl("show", "-p", "NRestarts", "--value", SERVICE)
    value = result.stdout.strip()
    return int(value) if result.returncode == 0 and value.isdigit() else None


def restart_service():
    """Restart the service. Returns False (and logs why) if systemctl fails.

    A timed-out systemctl may leave the restart job running in systemd; the
    caller's verification decides whether the service ends up healthy.
    """
    systemctl("reset-failed", SERVICE)
    result = systemctl("restart", SERVICE, timeout=RESTART_TIMEOUT_SECONDS)
    if result.returncode != 0:
        log(f"systemctl restart {SERVICE} failed ({result.returncode}): "
            f"{result.stderr.strip()}")
        return False
    return True


def running_version():
    try:
        with _LOCAL_OPENER.open(HEALTH_URL, timeout=3) as response:
            if response.status != 200:
                return None
            body = response.read(MANIFEST_MAX_BYTES + 1)
    except (urllib.error.URLError, http.client.HTTPException, OSError):
        return None
    if len(body) > MANIFEST_MAX_BYTES:
        return None
    try:
        payload = json.loads(body)
    except ValueError:
        return None
    version = payload.get("version") if isinstance(payload, dict) else None
    return version if isinstance(version, str) else None


def _healthy(expected, check_health):
    if not service_active():
        return False
    return not check_health or running_version() == expected


def verify_service(expected, check_health):
    """Wait for the service to come up, then require it to stay up.

    With check_health, it must also report EXPECTED on the loopback health
    check, at start and again after the stability window. An unreadable
    restart counter fails the verification.
    """
    deadline = time.monotonic() + START_TIMEOUT_SECONDS
    while not _healthy(expected, check_health):
        if time.monotonic() >= deadline:
            log(f"Service did not come up: active={service_active()}, "
                f"reported version={running_version() if check_health else 'n/a'}")
            return False
        time.sleep(1)
    restarts = service_restarts()
    time.sleep(STABILITY_SECONDS)
    after = service_restarts()
    if restarts is None or after is None:
        log(f"Cannot read NRestarts of {SERVICE}, stability not verifiable")
        return False
    if not _healthy(expected, check_health) or after != restarts:
        log(f"Service not stable within {STABILITY_SECONDS}s: active={service_active()}, "
            f"restarts {restarts} -> {after}")
        return False
    return True


# --- update and rollback -----------------------------------------------------


def finish_update(pending, message):
    clear_pending()
    unmark_rejected(pending.get("sha256"))
    log(message)
    return EXIT_OK


def rollback(pending):
    """Restore the backup. Never raises: any error is a failed rollback (exit 2)
    and the pending marker stays for the next run."""
    previous = pending.get("previous")
    try:
        log(f"Rolling back to {previous or 'Legacy'}")
        # A release that failed once is not installed or accepted again (until
        # --force). Stored outside the pending marker so it survives the rollback.
        pending["rejected"] = True
        try:
            write_pending(pending)
            mark_rejected(pending.get("sha256"), pending["target"])
        except (OSError, UpdateError) as err:
            log(f"Could not mark {pending['target']} as rejected: {err}")
        mode = pending.get("mode", 0o755)
        owner = pending.get("owner")
        atomic_write(SIDECAR_PATH, read_file(BACKUP_PATH), mode,
                     tuple(owner) if owner else None)
        restart_service()
        if verify_service(previous, check_health=bool(pending.get("previous_loopback"))):
            clear_pending()
            log(f"Rolled back to {previous or 'Legacy'}")
            return EXIT_FAILED
        log(f"Rollback failed: check {SERVICE} manually, backup at {BACKUP_PATH}")
    except Exception as err:  # noqa: BLE001 - any failure here needs a human
        log(f"Rollback failed: {err}. Check {SERVICE} manually, backup at {BACKUP_PATH}")
    return EXIT_ROLLBACK_FAILED


def resume_pending(pending):
    """Finish an update that was interrupted after the pending marker was written."""
    target = pending["target"]
    log(f"Found interrupted update to {target}, checking it")
    current = read_file(SIDECAR_PATH)
    if os.path.exists(BACKUP_PATH) and current == read_file(BACKUP_PATH):
        # Interrupted before the replace, or during a rollback: verify the old one.
        previous = pending.get("previous")
        check_health = bool(pending.get("previous_loopback"))
        if pending.get("rejected") or not check_health:
            # The rejected build may still be running, and without a health check
            # "active" cannot tell it apart from the restored one: always restart.
            restart_service()
        elif not (service_active() and running_version() == previous):
            restart_service()
        if verify_service(previous, check_health=check_health):
            clear_pending()
            if pending.get("rejected"):
                log(f"Interrupted rollback completed, running {previous or 'Legacy'}")
                return EXIT_FAILED
            log("Previous Sidecar is running, interrupted update discarded")
            return EXIT_OK
        log(f"Previous Sidecar does not run: check {SERVICE} manually")
        return EXIT_ROLLBACK_FAILED
    if hashlib.sha256(current).hexdigest() != pending.get("sha256"):
        # Neither the old nor the new file: replaced outside the updater. Leave it.
        clear_pending()
        log("Sidecar was changed outside the updater, discarding interrupted update")
        if not service_active():
            log(f"{SERVICE} is not running: check it manually")
            return EXIT_ROLLBACK_FAILED
        return EXIT_OK
    if pending.get("rejected"):
        log(f"{target} already failed verification, rolling back")
        return rollback(pending)
    try:
        # Interrupted before or during the restart: the old process may still run.
        if not (service_active() and running_version() == target):
            restart_service()
        if verify_service(target, check_health=True):
            return finish_update(pending, f"Interrupted update to {target} verified")
    except Exception as err:  # noqa: BLE001 - fall back to rollback
        log(f"Verification of {target} failed: {err}")
    return rollback(pending)


def install(data, release, previous, previous_loopback):
    mode, owner = sidecar_file_attributes()
    ensure_state_dir()
    # Backup is private and outside PATH.
    atomic_write(BACKUP_PATH, read_file(SIDECAR_PATH), 0o600)
    pending = {
        "target": release["version"],
        "sha256": release["sha256"],
        "previous": previous,
        "previous_loopback": previous_loopback,
        "mode": mode,
        "owner": list(owner),
    }
    write_pending(pending)
    atomic_write(SIDECAR_PATH, data, mode, owner)

    # From here on the new file is live: every failure ends in a rollback.
    try:
        log(f"Installed Sidecar {release['version']}, restarting {SERVICE}")
        restarted = restart_service()
        if restarted and verify_service(release["version"], check_health=True):
            return finish_update(
                pending, f"Sidecar updated from {previous or 'Legacy'} to {release['version']}")
        log("Update failed verification")
    except Exception as err:  # noqa: BLE001 - fall back to rollback
        log(f"Update failed: {err}")
    return rollback(pending)


def run(force=False, check_only=False):
    pending = read_pending()
    if pending is not None:
        if check_only:
            log(f"Interrupted update to {pending['target']} pending, run without --check")
            return EXIT_OK
        return resume_pending(pending)

    if not force and not check_only and not auto_update_enabled():
        log("AUTO_UPDATE is not enabled in sidecar.conf, nothing to do")
        return EXIT_OK

    release = load_manifest(fetch(MANIFEST_URL, MANIFEST_MAX_BYTES))
    if release is None:
        log("Manifest has no pinned Sidecar release, nothing to do")
        return EXIT_OK

    try:
        previous, previous_loopback = inspect_file(SIDECAR_PATH)
    except UnknownVersion as err:
        log(f"{err}: not a release build, leaving it alone")
        return EXIT_OK
    if not update_available(previous, release["version"]):
        log(f"Sidecar {previous} is up to date (latest stable {release['version']})")
        return EXIT_OK

    log(f"Update available: {previous or 'Legacy'} -> {release['version']}")
    if is_rejected(release["sha256"]):
        log(f"Release {release['version']} failed verification on this node before "
            "and is not installed again until the manifest pins a different file "
            "(--force overrides)")
        if check_only:
            return EXIT_OK
        if not force:
            return EXIT_FAILED
    if check_only:
        return EXIT_OK

    data = fetch(release["url"], SIDECAR_MAX_BYTES)
    verify_download(data, release)
    return install(data, release, previous, previous_loopback)


def open_lock():
    """Open the lock file privately (0600): a lock that other users can open
    could be held by them and block every update and installer run."""
    fd = os.open(LOCK_PATH, os.O_RDWR | os.O_CREAT, 0o600)
    os.fchmod(fd, 0o600)
    return os.fdopen(fd, "w")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--check", action="store_true", help="only report whether an update is available"
    )
    group.add_argument(
        "--force", action="store_true",
        help="run even if AUTO_UPDATE is not enabled, and retry a rejected release"
    )
    args = parser.parse_args(argv)

    if os.geteuid() != 0:
        log("pve-sensors-update must be run as root")
        return EXIT_FAILED

    with open_lock() as lock_file:
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("Another pve-sensors-update or installer run is in progress, retrying next run")
            return EXIT_RETRY
        try:
            if not args.check:
                remove_stale_temp_files()
            result = run(force=args.force, check_only=args.check)
        except SourceUnavailable as err:
            if args.check:
                log(f"Release source unavailable: {err}")
                return EXIT_RETRY
            try:
                count = count_retry()
            except RetryStateError as state_err:
                log(f"Release source unavailable ({err}) and {state_err}")
                return EXIT_FAILED
            if count >= RETRY_LIMIT:
                log(f"Release source unavailable for {count} consecutive runs: {err}. "
                    "Check network, DNS and proxy settings of pve-sensors-update.service")
                return EXIT_FAILED
            log(f"Release source unavailable, will retry next run ({count}/{RETRY_LIMIT}): {err}")
            return EXIT_RETRY
        except (UpdateError, OSError, subprocess.SubprocessError) as err:
            log(f"Update aborted: {err}")
            result = EXIT_FAILED
        # Any outcome other than a temporary failure ends a run of retries.
        if not args.check:
            try:
                reset_retries()
            except RetryStateError as err:
                log(str(err))
                return max(result, EXIT_FAILED)
        return result


if __name__ == "__main__":
    sys.exit(main())
