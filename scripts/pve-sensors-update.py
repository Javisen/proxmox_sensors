#!/usr/bin/env python3
"""Opt-in automatic updater for the Proxmox Extended Sensors Hardware Sidecar.

Installed as /usr/local/sbin/pve-sensors-update and run by
pve-sensors-update.service (triggered by pve-sensors-update.timer).

Only installs the stable version published in the official release manifest,
from a commit-pinned URL of the official repository, verified by SHA-256.
Never downgrades. Rolls back if the restarted service does not report the
expected version on GET /health?compat=1 (loopback only).
"""

import argparse
import ast
import fcntl
import hashlib
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

CONFIG_PATH = "/etc/proxmox-sensors/sidecar.conf"
SIDECAR_PATH = "/usr/local/bin/pve-sensors-api.py"
BACKUP_PATH = SIDECAR_PATH + ".bak"
SERVICE = "pve-sensors.service"
LOCK_PATH = "/run/pve-sensors-update.lock"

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

HEALTH_URL = "http://127.0.0.1:9000/health?compat=1"
HEALTH_TIMEOUT_SECONDS = 30
MANIFEST_MAX_BYTES = 4096
SIDECAR_MAX_BYTES = 2 * 1024 * 1024
HTTP_TIMEOUT_SECONDS = 15

EXIT_OK = 0
EXIT_FAILED = 1  # nothing changed, or update rolled back successfully
EXIT_ROLLBACK_FAILED = 2  # manual intervention required


class UpdateError(Exception):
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


# --- versions ---------------------------------------------------------------


def parse_version(value):
    return tuple(int(part) for part in value.split("."))


def sidecar_version_from_source(source):
    """Read SIDECAR_VERSION statically. The file is never executed.

    Returns None for a Sidecar without a version constant (Legacy).
    """
    tree = ast.parse(source)
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if (
                isinstance(target, ast.Name)
                and target.id == "SIDECAR_VERSION"
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)
                and VERSION_RE.fullmatch(node.value.value)
            ):
                return node.value.value
    return None


def installed_version():
    with open(SIDECAR_PATH, "r", encoding="utf-8") as sidecar_file:
        return sidecar_version_from_source(sidecar_file.read())


def update_available(installed, latest):
    """Same rules as the integration: Legacy is outdated, never downgrade."""
    if installed is None:
        return True
    return parse_version(latest) > parse_version(installed)


# --- network ----------------------------------------------------------------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects so a download can never leave the pinned URL."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(
            req.full_url, code, f"redirect refused: {newurl}", headers, fp
        )


_OPENER = urllib.request.build_opener(_NoRedirect)


def fetch(url, max_bytes):
    if not url.startswith("https://"):
        raise UpdateError(f"Refusing non-HTTPS URL: {url}")
    request = urllib.request.Request(url, headers={"User-Agent": "pve-sensors-update"})
    try:
        with _OPENER.open(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
            data = response.read(max_bytes + 1)
    except (urllib.error.URLError, http.client.HTTPException, OSError) as err:
        raise UpdateError(f"Download failed: {url}: {err}") from err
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
        source = data.decode("utf-8")
        version = sidecar_version_from_source(source)
    except (UnicodeError, SyntaxError, ValueError) as err:
        raise UpdateError(f"Downloaded Sidecar is not valid Python: {err}") from err
    if version != release["version"]:
        raise UpdateError(
            f"Downloaded Sidecar reports {version}, manifest says {release['version']}"
        )


# --- service ----------------------------------------------------------------


def systemctl(*args, check=True):
    return subprocess.run(
        ["systemctl", *args], check=check, capture_output=True, text=True, timeout=60
    )


def service_active():
    return systemctl("is-active", "--quiet", SERVICE, check=False).returncode == 0


# Loopback request, never routed through a proxy from the environment.
_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def running_version():
    try:
        with _LOCAL_OPENER.open(HEALTH_URL, timeout=3) as response:
            payload = json.loads(response.read(MANIFEST_MAX_BYTES))
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError):
        return None
    version = payload.get("version") if isinstance(payload, dict) else None
    return version if isinstance(version, str) else None


def wait_for_version(expected):
    deadline = time.monotonic() + HEALTH_TIMEOUT_SECONDS
    last = None
    while time.monotonic() < deadline:
        if service_active():
            last = running_version()
            if last == expected:
                return True
        time.sleep(1)
    log(f"Service check failed: active={service_active()}, reported version={last}")
    return False


def restart_service():
    systemctl("restart", SERVICE, check=False)


# --- install ----------------------------------------------------------------


def install(data, release, previous):
    directory = os.path.dirname(SIDECAR_PATH)
    fd, tmp_path = tempfile.mkstemp(prefix=".pve-sensors-api.", dir=directory)
    try:
        with os.fdopen(fd, "wb") as tmp_file:
            tmp_file.write(data)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.chmod(tmp_path, 0o755)
        shutil.copy2(SIDECAR_PATH, BACKUP_PATH)
        os.replace(tmp_path, SIDECAR_PATH)
    except BaseException:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise

    log(f"Installed Sidecar {release['version']}, restarting {SERVICE}")
    restart_service()
    if wait_for_version(release["version"]):
        log(f"Sidecar updated from {previous or 'Legacy'} to {release['version']}")
        return EXIT_OK

    log("Update failed verification, rolling back")
    try:
        shutil.copy2(BACKUP_PATH, SIDECAR_PATH)
    except OSError as err:
        log(f"Rollback failed: {err}. Backup at {BACKUP_PATH}")
        return EXIT_ROLLBACK_FAILED
    restart_service()
    if previous is not None and wait_for_version(previous):
        log(f"Rolled back to {previous}")
        return EXIT_FAILED
    if previous is None and service_active():
        log("Rolled back to the previous (Legacy) Sidecar")
        return EXIT_FAILED
    log(f"Rollback failed: check {SERVICE} manually, backup at {BACKUP_PATH}")
    return EXIT_ROLLBACK_FAILED


def run(force=False, check_only=False):
    if not force and not check_only and not auto_update_enabled():
        log("AUTO_UPDATE is not enabled in sidecar.conf, nothing to do")
        return EXIT_OK

    release = load_manifest(fetch(MANIFEST_URL, MANIFEST_MAX_BYTES))
    if release is None:
        log("Manifest has no pinned Sidecar release, nothing to do")
        return EXIT_OK

    previous = installed_version()
    if not update_available(previous, release["version"]):
        log(f"Sidecar {previous} is up to date (latest stable {release['version']})")
        return EXIT_OK

    log(f"Update available: {previous or 'Legacy'} -> {release['version']}")
    if check_only:
        return EXIT_OK

    data = fetch(release["url"], SIDECAR_MAX_BYTES)
    verify_download(data, release)
    return install(data, release, previous)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--check", action="store_true", help="only report whether an update is available"
    )
    group.add_argument(
        "--force", action="store_true", help="run even if AUTO_UPDATE is not enabled"
    )
    args = parser.parse_args(argv)

    if os.geteuid() != 0:
        log("pve-sensors-update must be run as root")
        return EXIT_FAILED

    with open(LOCK_PATH, "w", encoding="utf-8") as lock_file:
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("Another pve-sensors-update run is in progress")
            return EXIT_FAILED
        try:
            return run(force=args.force, check_only=args.check)
        except (UpdateError, OSError, subprocess.SubprocessError) as err:
            log(f"Update aborted, nothing changed: {err}")
            return EXIT_FAILED


if __name__ == "__main__":
    sys.exit(main())
