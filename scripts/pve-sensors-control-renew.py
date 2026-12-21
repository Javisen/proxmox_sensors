#!/usr/bin/env python3
"""Renew only the broker leaf certificate under its original local CA."""

import importlib.util
import json
import os
from pathlib import Path
import pwd
import subprocess


DIRECTORY = Path("/etc/proxmox-sensors-control")
CA_DIRECTORY = Path("/etc/proxmox-sensors-control-ca")
SETUP_PATH = Path("/usr/local/sbin/pve-sensors-control-setup.py")
SERVICE = "pve-sensors-control.service"


def run():
    if os.geteuid() != 0:
        raise PermissionError("Sidecar certificate renewal requires root")
    config = json.loads((DIRECTORY / "control.json").read_text(encoding="utf-8"))
    node_ip = config["node_ip"]
    cert = DIRECTORY / "cert.pem"
    key = DIRECTORY / "key.pem"
    ca_cert = CA_DIRECTORY / "ca.pem"
    ca_key = CA_DIRECTORY / "ca.key"
    if not all(path.is_file() and not path.is_symlink() for path in (cert, key, ca_cert, ca_key)):
        raise ValueError("Incomplete Sidecar control certificate chain")
    if subprocess.run(
        ["openssl", "x509", "-checkend", "604800", "-noout", "-in", str(cert)],
        check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    ).returncode == 0:
        return "current"
    spec = importlib.util.spec_from_file_location("sidecar_control_setup", SETUP_PATH)
    setup = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(setup)
    account = pwd.getpwnam("pve-sensors-control")
    next_cert = cert.with_name("cert.pem.next")
    next_key = key.with_name("key.pem.next")
    old_cert = cert.with_name("cert.pem.previous")
    old_key = key.with_name("key.pem.previous")
    if any(path.exists() for path in (next_cert, next_key, old_cert, old_key)):
        raise ValueError("Previous Sidecar certificate transition is incomplete")
    try:
        setup.issue_leaf(node_ip, next_key, next_cert, ca_key, ca_cert,
                         account.pw_uid, account.pw_gid)
        subprocess.run(
            ["openssl", "verify", "-CAfile", str(ca_cert), str(next_cert)],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        os.replace(cert, old_cert)
        os.replace(key, old_key)
        os.replace(next_cert, cert)
        os.replace(next_key, key)
        restarted = subprocess.run(["systemctl", "restart", SERVICE], check=False)
        active = subprocess.run(["systemctl", "is-active", "--quiet", SERVICE], check=False)
        if restarted.returncode or active.returncode:
            os.replace(old_cert, cert)
            os.replace(old_key, key)
            subprocess.run(["systemctl", "restart", SERVICE], check=False)
            raise RuntimeError("Sidecar certificate renewal failed and was rolled back")
        old_cert.unlink()
        old_key.unlink()
        return "renewed"
    finally:
        next_cert.unlink(missing_ok=True)
        next_key.unlink(missing_ok=True)


if __name__ == "__main__":
    print(run())
