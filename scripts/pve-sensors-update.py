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


def atomic_write(path, data, mode):
    """Write DATA to PATH via a synced temp file and rename, never in place."""
    directory = os.path.dirname(path)
    fd, tmp_path = tempfile.mkstemp(prefix=TEMP_PREFIX, dir=directory)
    try:
        with os.fdopen(fd, "wb") as tmp_file:
            tmp_file.write(data)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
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


def remove_stale_temp_files():
    """Remove temp files left by a killed run (called under the lock)."""
    for directory in (os.path.dirname(SIDECAR_PATH), STATE_DIR):
        for path in glob.glob(os.path.join(directory, TEMP_PREFIX + "*")):
            try:
                os.unlink(path)
                log(f"Removed stale temp file {path}")
            except OSError:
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
    atomic_write(PENDING_PATH, json.dumps(pending).encode(), 0o644)


def clear_pending():
    _remove(PENDING_PATH)


def _remove(path):
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def _read_json(path):
    try:
        with open(path, "r", encoding="utf-8") as state_file:
            return json.load(state_file)
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return None


def mark_rejected(sha256, version):
    os.makedirs(STATE_DIR, mode=0o755, exist_ok=True)
    atomic_write(REJECTED_PATH, json.dumps({"sha256": sha256, "version": version}).encode(), 0o644)


def is_rejected(sha256):
    rejected = _read_json(REJECTED_PATH)
    return isinstance(rejected, dict) and rejected.get("sha256") == sha256


def count_retry():
    """Record one more consecutive temporary failure and return the count."""
    data = _read_json(RETRIES_PATH)
    count = (data.get("count", 0) if isinstance(data, dict) else 0) + 1
    os.makedirs(STATE_DIR, mode=0o755, exist_ok=True)
    atomic_write(RETRIES_PATH, json.dumps({"count": count}).encode(), 0o644)
    return count


def reset_retries():
    _remove(RETRIES_PATH)


# --- network ----------------------------------------------------------------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects so a download can never leave the pinned URL."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(
            req.full_url, code, f"redirect refused: {newurl}", headers, fp
        )


_OPENER = urllib.request.build_opener(_NoRedirect)
# Loopback request, never routed through a proxy from the environment.
_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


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
    if not isinstance(payload, dict) or payload.get("schema_version") != 1:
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


def systemctl(*args):
    return subprocess.run(
        ["systemctl", *args], check=False, capture_output=True, text=True, timeout=60
    )


def service_active():
    return systemctl("is-active", "--quiet", SERVICE).returncode == 0


def service_restarts():
    value = systemctl("show", "-p", "NRestarts", "--value", SERVICE).stdout.strip()
    return int(value) if value.isdigit() else None


def restart_service():
    systemctl("reset-failed", SERVICE)
    systemctl("restart", SERVICE)


def running_version():
    try:
        with _LOCAL_OPENER.open(HEALTH_URL, timeout=3) as response:
            payload = json.loads(response.read(MANIFEST_MAX_BYTES))
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError):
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
    check, at start and again after the stability window.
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
    if not _healthy(expected, check_health) or service_restarts() != restarts:
        log(f"Service not stable within {STABILITY_SECONDS}s: active={service_active()}, "
            f"restarts {restarts} -> {service_restarts()}")
        return False
    return True


# --- update and rollback -----------------------------------------------------


def rollback(pending):
    previous = pending.get("previous")
    log(f"Rolling back to {previous or 'Legacy'}")
    # A release that failed once is never installed or accepted again (until the
    # manifest pins a different file or --force is used). Stored outside the
    # pending marker so it survives the rollback.
    pending["rejected"] = True
    try:
        write_pending(pending)
        mark_rejected(pending.get("sha256"), pending["target"])
    except OSError as err:
        log(f"Could not mark {pending['target']} as rejected: {err}")
    try:
        atomic_write(SIDECAR_PATH, read_file(BACKUP_PATH), 0o755)
    except OSError as err:
        log(f"Rollback failed: {err}. Backup at {BACKUP_PATH}")
        return EXIT_ROLLBACK_FAILED
    restart_service()
    if verify_service(previous, check_health=bool(pending.get("previous_loopback"))):
        clear_pending()
        log(f"Rolled back to {previous or 'Legacy'}")
        return EXIT_FAILED
    log(f"Rollback failed: check {SERVICE} manually, backup at {BACKUP_PATH}")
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
        if not (service_active() and (not check_health or running_version() == previous)):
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
    # Interrupted before or during the restart: the old process may still run.
    if not (service_active() and running_version() == target):
        restart_service()
    if verify_service(target, check_health=True):
        clear_pending()
        log(f"Interrupted update to {target} verified")
        return EXIT_OK
    return rollback(pending)


def install(data, release, previous, previous_loopback):
    os.makedirs(STATE_DIR, mode=0o755, exist_ok=True)
    # Backup is not executable and outside PATH.
    atomic_write(BACKUP_PATH, read_file(SIDECAR_PATH), 0o644)
    pending = {
        "target": release["version"],
        "sha256": release["sha256"],
        "previous": previous,
        "previous_loopback": previous_loopback,
    }
    write_pending(pending)
    atomic_write(SIDECAR_PATH, data, 0o755)

    log(f"Installed Sidecar {release['version']}, restarting {SERVICE}")
    restart_service()
    if verify_service(release["version"], check_health=True):
        clear_pending()
        _remove(REJECTED_PATH)
        log(f"Sidecar updated from {previous or 'Legacy'} to {release['version']}")
        return EXIT_OK
    log("Update failed verification")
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

    with open(LOCK_PATH, "w", encoding="utf-8") as lock_file:
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("Another pve-sensors-update or installer run is in progress, retrying next run")
            return EXIT_RETRY
        try:
            if not args.check:
                remove_stale_temp_files()
            result = run(force=args.force, check_only=args.check)
            if not args.check:
                reset_retries()
            return result
        except SourceUnavailable as err:
            if args.check:
                log(f"Release source unavailable: {err}")
                return EXIT_RETRY
            try:
                count = count_retry()
            except OSError:
                count = 1
            if count >= RETRY_LIMIT:
                log(f"Release source unavailable for {count} consecutive runs: {err}. "
                    "Check network, DNS and proxy settings of pve-sensors-update.service")
                return EXIT_FAILED
            log(f"Release source unavailable, will retry next run ({count}/{RETRY_LIMIT}): {err}")
            return EXIT_RETRY
        except (UpdateError, OSError, subprocess.SubprocessError) as err:
            log(f"Update aborted: {err}")
            return EXIT_FAILED


if __name__ == "__main__":
    sys.exit(main())
