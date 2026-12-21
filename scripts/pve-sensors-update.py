#!/usr/bin/env python3
"""Install only the authenticated official Sidecar release, with rollback."""

import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.request import build_opener, HTTPRedirectHandler, HTTPSHandler, Request

from sidecar_release import (
    MAX_ARTIFACT_BYTES, MAX_MANIFEST_BYTES, RELEASE_FILES, bundle_file_url,
    verify_artifact, verify_bundle_file, verify_manifest,
)

MANIFEST_URL = (
    "https://raw.githubusercontent.com/Javisen/proxmox_sensors/"
    "main/scripts/sidecar-update-manifest.json"
)
SIGNATURE_URL = MANIFEST_URL + ".sig"
SIDECAR_PATH = Path("/usr/local/bin/pve-sensors-api.py")
PUBLIC_KEY_PATH = Path("/etc/proxmox-sensors/update-public.pem")
LOCK_PATH = Path("/run/pve-sensors-updater/lock")
STATUS_PATH = Path("/run/pve-sensors-update-status.json")
REQUEST_PATH = Path("/run/pve-sensors-update/request")
SERVICE = "pve-sensors.service"
CONTROL_SERVICE = "pve-sensors-control.service"
ROOT_BIN = Path("/usr/local/bin")
ROOT_SBIN = Path("/usr/local/sbin")
UNIT_DIR = Path("/etc/systemd/system")


def _bundle_target(name):
    if name not in RELEASE_FILES:
        raise ValueError("Invalid release file")
    if name == "pve-sensors-api.py":
        return ROOT_BIN / name
    if name.endswith((".service", ".timer", ".path")):
        return UNIT_DIR / name
    return ROOT_SBIN / name


def _bundle_mode(name):
    return 0o644 if name == "sidecar_release.py" or name.endswith((".service", ".timer", ".path")) else 0o755


def _active_service(name):
    return subprocess.run(["/usr/bin/systemctl", "is-active", "--quiet", name], check=False).returncode == 0


def _control_ok():
    deadline = time.monotonic() + 10
    while True:
        try:
            control = json.loads(Path("/etc/proxmox-sensors-control/control.json").read_text())
            context = ssl.create_default_context(cafile="/etc/proxmox-sensors-control-ca/ca.pem")
            with socket.create_connection(("127.0.0.1", control["port"]), timeout=3) as raw:
                with context.wrap_socket(raw, server_hostname=control["node_ip"]) as connection:
                    connection.settimeout(3)
                    connection.sendall(b"GET /info HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
                    status = connection.recv(128).split(b"\r\n", 1)[0]
            if status in (b"HTTP/1.0 200 OK", b"HTTP/1.0 403 Forbidden"):
                return True
        except (OSError, ValueError, KeyError, TypeError, ssl.SSLError):
            pass
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.5)


def _apply_bundle(descriptor, installed):
    files = {}
    for name in RELEASE_FILES:
        content = _download(bundle_file_url(descriptor, name), MAX_ARTIFACT_BYTES)
        verify_bundle_file(name, content, descriptor)
        files[name] = content
    targets = {}
    staged = {}
    try:
        for name in RELEASE_FILES:
            target = _bundle_target(name)
            target.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
            if target.exists() or target.is_symlink():
                info = target.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_uid != 0:
                    raise ValueError("Unsafe installed Sidecar package file")
            else:
                info = None
            targets[name] = (target, info)
            descriptor_fd, temporary = tempfile.mkstemp(prefix=".pve-sensors-stage-", dir=target.parent)
            try:
                with os.fdopen(descriptor_fd, "wb") as handle:
                    handle.write(files[name])
                    handle.flush()
                    os.fsync(handle.fileno())
                os.chmod(temporary, stat.S_IMODE(info.st_mode) if info else _bundle_mode(name))
                os.chown(temporary, info.st_uid if info else 0, info.st_gid if info else 0)
                staged[name] = temporary
            except Exception:
                os.unlink(temporary)
                raise
    except Exception:
        for temporary in staged.values():
            os.unlink(temporary)
        raise
    control_active = _active_service(CONTROL_SERVICE)
    replaced = []
    try:
        for name in RELEASE_FILES:
            target, info = targets[name]
            if info:
                backup = target.with_name(target.name + ".previous")
                backup_tmp = target.with_name(target.name + ".previous.tmp")
                if backup_tmp.exists() or backup_tmp.is_symlink():
                    raise ValueError("Stale package backup temporary file")
                shutil.copy2(target, backup_tmp)
                os.chown(backup_tmp, info.st_uid, info.st_gid)
                os.replace(backup_tmp, backup)
            _status("installing", previous=installed, target=descriptor["version"])
            os.replace(staged.pop(name), target)
            replaced.append(name)
        subprocess.run(["/usr/bin/systemctl", "daemon-reload"], check=True, timeout=15)
        if not _restart_and_check(descriptor["version"]):
            raise RuntimeError("Updated Sidecar did not report the expected version")
        if control_active:
            subprocess.run(["/usr/bin/systemctl", "restart", CONTROL_SERVICE], check=True, timeout=20)
            if not _active_service(CONTROL_SERVICE) or not _control_ok():
                raise RuntimeError("Updated Sidecar control service failed")
        _status("installed", version=descriptor["version"], previous=installed)
    except Exception as error:
        if not replaced:
            raise
        recovered = bool(replaced)
        for name in reversed(replaced):
            target, info = targets[name]
            try:
                if info:
                    backup = target.with_name(target.name + ".previous")
                    if not backup.is_file() or backup.is_symlink():
                        raise ValueError("Missing package rollback file")
                    os.replace(backup, target)
                else:
                    target.unlink()
            except Exception:
                recovered = False
        try:
            subprocess.run(["/usr/bin/systemctl", "daemon-reload"], check=True, timeout=15)
            if not _restart_and_check(installed, legacy_rollback=_tuple_version(installed) < (1, 2, 0)):
                recovered = False
            if control_active:
                subprocess.run(["/usr/bin/systemctl", "restart", CONTROL_SERVICE], check=True, timeout=20)
                recovered = recovered and _active_service(CONTROL_SERVICE) and _control_ok()
        except Exception:
            recovered = False
        state = "rolled_back" if recovered else "rollback_failed"
        _status(state, version=installed, reason=type(error).__name__)
        raise _RollbackOutcome(state) from error
    finally:
        for temporary in staged.values():
            if os.path.exists(temporary):
                os.unlink(temporary)


class _RollbackOutcome(Exception):
    pass


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        raise ValueError("Release download redirected")


def _download(url, limit):
    opener = build_opener(_NoRedirect, HTTPSHandler(context=ssl.create_default_context()))
    with opener.open(Request(url, headers={"User-Agent": "PES-Sidecar-Updater"}), timeout=12) as response:
        if response.geturl() != url or response.status != 200:
            raise ValueError("Unexpected release response")
        data = response.read(limit + 1)
    if not data or len(data) > limit:
        raise ValueError("Release download size invalid")
    return data


def _version(path):
    completed = subprocess.run(
        ["/usr/bin/python3", str(path), "--version"],
        capture_output=True, text=True, timeout=5, check=True,
    )
    version = completed.stdout.strip()
    if not version or len(version) > 32:
        raise ValueError("Installed Sidecar version missing")
    return version


def _tuple_version(version):
    import re

    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise ValueError("Invalid installed Sidecar version")
    return tuple(map(int, version.split(".")))


def _status(state, **details):
    STATUS_PATH.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".pve-sensors-status-", dir=STATUS_PATH.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump({"state": state, "updated_at": time.time(), **details}, handle)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o644)
        os.replace(temporary, STATUS_PATH)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _service_ok(expected_version, *, legacy_rollback=False):
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        active = subprocess.run(
            ["/usr/bin/systemctl", "is-active", "--quiet", SERVICE],
            check=False,
        ).returncode == 0
        if active:
            try:
                from urllib.request import ProxyHandler

                loopback = build_opener(ProxyHandler({}))
                with loopback.open("http://127.0.0.1:9000/health?compat=1", timeout=2) as response:
                    payload = json.loads(response.read(4097))
                if response.status == 200 and payload.get("version") == expected_version:
                    return True
            except HTTPError as error:
                if (
                    legacy_rollback
                    and error.code == 403
                    and _version(SIDECAR_PATH) == expected_version
                ):
                    return True
            except (OSError, ValueError, URLError):
                pass
        time.sleep(1)
    return False


def _restart_and_check(expected_version, *, legacy_rollback=False):
    subprocess.run(["/usr/bin/systemctl", "restart", SERVICE], check=True, timeout=20)
    return _service_ok(expected_version, legacy_rollback=legacy_rollback)


def _open_lock():
    LOCK_PATH.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_directory = LOCK_PATH.parent.stat()
    if lock_directory.st_uid != 0 or lock_directory.st_mode & 0o077:
        raise ValueError("Unsafe Sidecar updater lock directory")
    descriptor = os.open(LOCK_PATH, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    return os.fdopen(descriptor, "a+b")


def run_update():
    if os.geteuid() != 0:
        raise PermissionError("Sidecar updater requires root")
    with _open_lock() as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        REQUEST_PATH.unlink(missing_ok=True)
        if not PUBLIC_KEY_PATH.is_file() or PUBLIC_KEY_PATH.is_symlink():
            raise ValueError("Trusted release public key is missing")
        key_stat = PUBLIC_KEY_PATH.stat()
        if key_stat.st_uid != 0 or key_stat.st_mode & 0o022:
            raise ValueError("Trusted release public key has unsafe permissions")
        _status("checking")
        manifest_bytes = _download(MANIFEST_URL, MAX_MANIFEST_BYTES)
        signature_bytes = _download(SIGNATURE_URL, 64)
        descriptor = verify_manifest(manifest_bytes, signature_bytes, PUBLIC_KEY_PATH)
        target = SIDECAR_PATH
        current_stat = target.lstat()
        if not stat.S_ISREG(current_stat.st_mode) or current_stat.st_uid != 0:
            raise ValueError("Installed Sidecar is not a regular root-owned file")
        installed = _version(target)
        previous_digest = hashlib.sha256(target.read_bytes()).hexdigest()
        wanted = descriptor["version"]
        if _tuple_version(wanted) < _tuple_version(installed):
            raise ValueError("Release manifest attempts a downgrade")
        if wanted == installed:
            _status("current", version=installed)
            return
        if descriptor.get("schema_version") == 2:
            _apply_bundle(descriptor, installed)
            return
        artifact = _download(descriptor["artifact_url"], MAX_ARTIFACT_BYTES)
        verify_artifact(artifact, descriptor)
        fd, staged = tempfile.mkstemp(prefix=".pve-sensors-stage-", dir=target.parent)
        backup = target.with_name(target.name + ".previous")
        backup_tmp = target.with_name(target.name + ".previous.tmp")
        backup_ready = False
        replaced = False
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(artifact)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(staged, stat.S_IMODE(current_stat.st_mode))
            os.chown(staged, current_stat.st_uid, current_stat.st_gid)
            shutil.copy2(target, backup_tmp)
            os.chown(backup_tmp, current_stat.st_uid, current_stat.st_gid)
            os.replace(backup_tmp, backup)
            backup_ready = True
            _status("installing", previous=installed, target=wanted)
            os.replace(staged, target)
            replaced = True
            if not _restart_and_check(wanted):
                raise RuntimeError("Updated Sidecar did not report the expected version")
            _status("installed", version=wanted, previous=installed)
        except Exception as error:
            if backup_ready and replaced:
                rollback_fd, rollback_tmp = tempfile.mkstemp(
                    prefix=".pve-sensors-rollback-", dir=target.parent,
                )
                try:
                    os.close(rollback_fd)
                    shutil.copy2(backup, rollback_tmp)
                    os.replace(rollback_tmp, target)
                    recovered = (
                        hashlib.sha256(target.read_bytes()).hexdigest() == previous_digest
                        and _restart_and_check(
                            installed,
                            legacy_rollback=_tuple_version(installed) < (1, 2, 0),
                        )
                    )
                except Exception:
                    recovered = False
                finally:
                    if os.path.exists(rollback_tmp):
                        os.unlink(rollback_tmp)
                state = "rolled_back" if recovered else "rollback_failed"
                _status(state, version=installed, reason=type(error).__name__)
                raise _RollbackOutcome(state) from error
            raise
        finally:
            if os.path.exists(staged):
                os.unlink(staged)
            if backup_tmp.exists():
                backup_tmp.unlink()


if __name__ == "__main__":
    if sys.argv[1:]:
        raise SystemExit("The Sidecar updater accepts no arguments")
    try:
        run_update()
    except BlockingIOError:
        raise SystemExit(0)
    except _RollbackOutcome as error:
        raise SystemExit(f"Sidecar update failed: {error}") from error
    except Exception as error:
        _status("failed", reason=type(error).__name__)
        raise SystemExit(f"Sidecar update failed: {type(error).__name__}") from error
