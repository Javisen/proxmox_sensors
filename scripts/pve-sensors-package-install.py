#!/usr/bin/env python3
"""Install a fully verified Sidecar bundle from the official one-command bootstrap."""

import ipaddress
import json
import os
from pathlib import Path
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time

from sidecar_release import RELEASE_FILES, verify_bundle_file, verify_manifest_file


STAGE = Path(__file__).resolve().parent
CONFIG = Path("/etc/proxmox-sensors/sidecar.conf")
MONITOR_UNIT = Path("/etc/systemd/system/pve-sensors.service")
PUBLIC_KEY = Path("/etc/proxmox-sensors/update-public.pem")
CONTROL_DIR = Path("/etc/proxmox-sensors-control")
CA_DIR = Path("/etc/proxmox-sensors-control-ca")
BACKUP_ROOT = Path("/var/lib/proxmox-sensors-update")
MONITOR_UNIT_CONTENT = b"""[Unit]
Description=PVE Sensors API
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart=/usr/bin/python3 /usr/local/bin/pve-sensors-api.py
Restart=always
RestartSec=10s
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=full

[Install]
WantedBy=multi-user.target
"""


def command(*args, check=True):
    return subprocess.run(args, check=check, timeout=30, stdout=subprocess.DEVNULL)


def destination(name):
    if name not in RELEASE_FILES:
        raise ValueError("Invalid signed package file")
    if name == "pve-sensors-api.py":
        return Path("/usr/local/bin") / name
    if name.endswith((".service", ".timer", ".path")):
        return Path("/etc/systemd/system") / name
    return Path("/usr/local/sbin") / name


def save_file(path, backup):
    if path.exists() or path.is_symlink():
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0:
            raise ValueError("Unsafe existing Sidecar package file")
        shutil.copy2(path, backup)
        return info
    return None


def write_file(path, content, info, mode):
    path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".pve-sensors-install-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, stat.S_IMODE(info.st_mode) if info else mode)
        os.chown(temporary, info.st_uid if info else 0, info.st_gid if info else 0)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def monitor_ips():
    if CONFIG.is_file():
        values = [line.split("=", 1)[1].strip().strip('"\'')
                  for line in CONFIG.read_text(encoding="utf-8").splitlines()
                  if line.split("=", 1)[0].strip() == "ALLOWED_IPS" and "=" in line]
        if len(values) != 1:
            raise ValueError("Existing Sidecar allowlist is ambiguous")
        raw = values[0]
    else:
        raw = input("Home Assistant IP address(es), separated by commas: ").strip()
    addresses = [str(ipaddress.ip_address(part.strip())) for part in raw.split(",")]
    if not addresses or any(":" in ip for ip in addresses):
        raise ValueError("Sidecar control setup requires valid IPv4 Home Assistant addresses")
    return addresses


def control_port():
    if (CONTROL_DIR / "control.json").is_file():
        config = json.loads((CONTROL_DIR / "control.json").read_text(encoding="utf-8"))
        return config.get("port", 9443)
    for port in range(9443, 9454):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            try:
                probe.bind(("0.0.0.0", port))
            except OSError:
                continue
            return port
    raise ValueError("No free Sidecar HTTPS control port in 9443–9453")


def node_address(ha_ip):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.connect((ha_ip, 8123))
        suggested = probe.getsockname()[0]
    raw = input(f"Proxmox node IP for Home Assistant [{suggested}]: ").strip() or suggested
    return str(ipaddress.IPv4Address(raw))


def ensure_hardware_sensors():
    if shutil.which("sensors") is not None:
        return
    environment = {**os.environ, "DEBIAN_FRONTEND": "noninteractive"}
    subprocess.run(["/usr/bin/apt-get", "update"], check=True, timeout=300, env=environment)
    subprocess.run(["/usr/bin/apt-get", "install", "-y", "lm-sensors"],
                   check=True, timeout=300, env=environment)


def install():
    if os.geteuid() != 0 or sys.argv[1:]:
        raise SystemExit("Run only the official Sidecar installer as root")
    descriptor = verify_manifest_file(
        STAGE / "manifest.json", STAGE / "manifest.sig", STAGE / "update-public.pem",
    )
    if descriptor.get("schema_version") != 2:
        raise ValueError("A complete signed release bundle is required")
    package = {}
    for name in RELEASE_FILES:
        data = (STAGE / name).read_bytes()
        verify_bundle_file(name, data, descriptor)
        package[name] = data
    ensure_hardware_sensors()
    if CONFIG.exists() and CONFIG.is_symlink():
        raise ValueError("Unsafe Sidecar configuration")
    addresses = monitor_ips()
    port = control_port()
    existing_control = (CONTROL_DIR / "control.json").is_file()
    node_ip = (json.loads((CONTROL_DIR / "control.json").read_text())["node_ip"]
               if existing_control else node_address(addresses[0]))
    BACKUP_ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    if BACKUP_ROOT.lstat().st_uid != 0 or BACKUP_ROOT.stat().st_mode & 0o077:
        raise ValueError("Unsafe Sidecar backup directory")
    backup = Path(tempfile.mkdtemp(prefix="package-", dir=BACKUP_ROOT))
    os.chmod(backup, 0o700)
    paths = {name: destination(name) for name in RELEASE_FILES}
    paths.update({"monitor-unit": MONITOR_UNIT, "monitor-config": CONFIG, "trust-key": PUBLIC_KEY})
    before = {name: save_file(path, backup / name) for name, path in paths.items()}
    for directory in (CONTROL_DIR, CA_DIR):
        if directory.exists():
            if directory.is_symlink() or not directory.is_dir():
                raise ValueError("Unsafe Sidecar control directory")
            command("cp", "-a", str(directory), str(backup / directory.name))
    monitor_was_active = command("/usr/bin/systemctl", "is-active", "--quiet", "pve-sensors.service", check=False).returncode == 0
    control_was_active = command("/usr/bin/systemctl", "is-active", "--quiet", "pve-sensors-control.service", check=False).returncode == 0
    managed_units = ("pve-sensors.service", "pve-sensors-control.service",
                     "pve-sensors-update.path", "pve-sensors-control-renew.timer")
    enabled_before = {unit: command("/usr/bin/systemctl", "is-enabled", "--quiet", unit,
                                    check=False).returncode == 0 for unit in managed_units}
    changed = False
    try:
        if before["monitor-config"] is None:
            write_file(CONFIG, ("ALLOWED_IPS=" + ",".join(addresses) + "\n").encode(), None, 0o644)
            changed = True
        if before["monitor-unit"] is None:
            write_file(MONITOR_UNIT, MONITOR_UNIT_CONTENT, None, 0o644)
            changed = True
        if before["trust-key"] is not None and PUBLIC_KEY.read_bytes() != (STAGE / "update-public.pem").read_bytes():
            raise ValueError("Installed release trust root differs")
        if before["trust-key"] is None:
            write_file(PUBLIC_KEY, (STAGE / "update-public.pem").read_bytes(), None, 0o644)
            changed = True
        for name, content in package.items():
            mode = 0o644 if name == "sidecar_release.py" or name.endswith((".service", ".timer", ".path")) else 0o755
            write_file(paths[name], content, before[name], mode)
            changed = True
        command("/usr/bin/systemctl", "daemon-reload")
        command("/usr/bin/systemctl", "enable", "pve-sensors.service")
        command("/usr/bin/systemctl", "restart", "pve-sensors.service")
        sys.path.insert(0, str(STAGE))
        import importlib.util
        spec = importlib.util.spec_from_file_location("sidecar_package_updater", STAGE / "pve-sensors-update.py")
        updater = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(updater)
        if not updater._service_ok(descriptor["version"]):
            raise RuntimeError("Installed Sidecar health check failed")
        control = subprocess.run(
            ["bash", str(STAGE / "install-sidecar-control.sh"), str(port)],
            input=node_ip + "\n", text=True, capture_output=True, timeout=60, check=False,
        )
        if control.returncode:
            raise RuntimeError("Sidecar control installation failed")
        if control_was_active:
            command("/usr/bin/systemctl", "restart", "pve-sensors-control.service")
        if command("/usr/bin/systemctl", "is-active", "--quiet", "pve-sensors-control.service", check=False).returncode:
            raise RuntimeError("Sidecar control service is unavailable")
        if not updater._control_ok():
            raise RuntimeError("Sidecar control TLS verification failed")
        print(control.stdout, end="")
        print(f"Signed Sidecar {descriptor['version']} installed; automatic updates remain off unless previously enabled.")
        print(f"Backup retained locally at {backup}.")
    except Exception:
        if changed:
            command("/usr/bin/systemctl", "disable", "--now", "pve-sensors-control-renew.timer", check=False)
            command("/usr/bin/systemctl", "disable", "--now", "pve-sensors-update.path", check=False)
            if not control_was_active:
                command("/usr/bin/systemctl", "disable", "--now", "pve-sensors-control.service", check=False)
            if not monitor_was_active:
                command("/usr/bin/systemctl", "disable", "--now", "pve-sensors.service", check=False)
            for name, path in paths.items():
                old = backup / name
                if before[name] is None:
                    path.unlink(missing_ok=True)
                else:
                    shutil.copy2(old, path)
                    os.chown(path, before[name].st_uid, before[name].st_gid)
            for directory in (CONTROL_DIR, CA_DIR):
                old = backup / directory.name
                if directory.exists():
                    shutil.rmtree(directory)
                if old.exists():
                    command("cp", "-a", str(old), str(directory))
            command("/usr/bin/systemctl", "daemon-reload", check=False)
            for unit, was_enabled in enabled_before.items():
                if was_enabled:
                    command("/usr/bin/systemctl", "enable", unit, check=False)
            if monitor_was_active:
                command("/usr/bin/systemctl", "restart", "pve-sensors.service", check=False)
            if control_was_active:
                command("/usr/bin/systemctl", "restart", "pve-sensors-control.service", check=False)
        raise


if __name__ == "__main__":
    install()
