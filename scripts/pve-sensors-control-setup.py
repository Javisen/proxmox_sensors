#!/usr/bin/env python3
"""Local, opt-in Sidecar control enrollment. Never called by HTTP requests."""

import hashlib
import ipaddress
import json
import os
from pathlib import Path
import pwd
import secrets
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import time
import uuid

ACCOUNT = "pve-sensors-control"
DIRECTORY = Path("/etc/proxmox-sensors-control")
CA_DIRECTORY = Path("/etc/proxmox-sensors-control-ca")
MONITOR_CONFIG = Path("/etc/proxmox-sensors/sidecar.conf")


def allowed_monitor_ips():
    values = []
    for line in MONITOR_CONFIG.read_text(encoding="utf-8").splitlines():
        if "=" not in line or line.lstrip().startswith("#"):
            continue
        key, value = line.split("=", 1)
        if key.strip() == "ALLOWED_IPS":
            values.append(value.strip().strip('"\''))
    if len(values) != 1:
        raise ValueError("Exactly one ALLOWED_IPS setting is required")
    addresses = [str(ipaddress.ip_address(part.strip())) for part in values[0].split(",")]
    if not addresses:
        raise ValueError("Empty monitor allowlist")
    return sorted(set(addresses))


def write_private(path, data, uid, gid):
    descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except Exception:
        path.unlink(missing_ok=True)
        raise
    os.chown(path, uid, gid)


def ensure_ca(uid, gid):
    CA_DIRECTORY.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = CA_DIRECTORY.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0:
        raise ValueError("Unsafe Sidecar control CA directory")
    os.chmod(CA_DIRECTORY, 0o700)
    ca_key = CA_DIRECTORY / "ca.key"
    ca_cert = CA_DIRECTORY / "ca.pem"
    if ca_key.exists() != ca_cert.exists():
        raise ValueError("Incomplete Sidecar control trust anchor")
    for path in (ca_key, ca_cert):
        if path.exists() and (path.is_symlink() or path.stat().st_uid != 0):
            raise ValueError("Unsafe Sidecar control trust anchor")
    if not ca_key.exists():
        subprocess.run([
            "openssl", "req", "-x509", "-newkey", "rsa:3072", "-nodes",
            "-sha256", "-days", "3650", "-subj", "/CN=PES Sidecar Local CA",
            "-addext", "basicConstraints=critical,CA:TRUE",
            "-addext", "keyUsage=critical,keyCertSign,cRLSign",
            "-keyout", str(ca_key), "-out", str(ca_cert),
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
        os.chmod(ca_key, 0o600)
        os.chmod(ca_cert, 0o644)
    if ca_key.stat().st_mode & 0o077:
        raise ValueError("Unsafe Sidecar control CA key permissions")
    public = DIRECTORY / "ca.pem"
    if public.exists() and public.read_bytes() != ca_cert.read_bytes():
        raise ValueError("Sidecar control trust anchor changed")
    if not public.exists():
        write_private(public, ca_cert.read_bytes(), uid, gid)
        os.chmod(public, 0o644)
    return ca_key, ca_cert


def issue_leaf(node_ip, key_path, cert_path, ca_key, ca_cert, uid, gid):
    with tempfile.TemporaryDirectory(dir=CA_DIRECTORY) as directory:
        work = Path(directory)
        csr = work / "leaf.csr"
        extensions = work / "leaf.ext"
        extensions.write_text(
            "[server]\nbasicConstraints=critical,CA:FALSE\n"
            "keyUsage=critical,digitalSignature,keyEncipherment\n"
            f"extendedKeyUsage=serverAuth\nsubjectAltName=IP:{node_ip}\n",
            encoding="ascii",
        )
        subprocess.run([
            "openssl", "req", "-new", "-newkey", "rsa:3072", "-nodes",
            "-sha256", "-subj", "/CN=PES Sidecar Control",
            "-keyout", str(key_path), "-out", str(csr),
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
        subprocess.run([
            "openssl", "x509", "-req", "-in", str(csr),
            "-CA", str(ca_cert), "-CAkey", str(ca_key), "-CAcreateserial",
            "-sha256", "-days", "30", "-extfile", str(extensions),
            "-extensions", "server", "-out", str(cert_path),
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
    os.chmod(key_path, 0o600)
    os.chmod(cert_path, 0o644)
    os.chown(key_path, uid, gid)
    os.chown(cert_path, uid, gid)


def enrollment_arguments(arguments):
    if not arguments:
        config_path = DIRECTORY / "control.json"
        if not config_path.is_file() or config_path.is_symlink():
            raise ValueError("Install Sidecar control before requesting a new pairing code")
        config = json.loads(config_path.read_text(encoding="utf-8"))
        return config["node_ip"], config.get("port", 9443), False, True
    if len(arguments) not in (2, 3) or (len(arguments) == 3 and arguments[2] != "--rotate-credentials"):
        raise ValueError("Use NODE_IP PORT [--rotate-credentials], or no arguments to re-enroll")
    return arguments[0], arguments[1], len(arguments) == 3, False


def main():
    if os.geteuid() != 0:
        raise SystemExit("Run Sidecar control enrollment locally as root")
    address, raw_port, rotate, existing_enrollment = enrollment_arguments(sys.argv[1:])
    if existing_enrollment:
        subprocess.run(
            ["/usr/bin/python3", "/usr/local/sbin/pve-sensors-control-renew.py"],
            check=True, stdout=subprocess.DEVNULL, timeout=60,
        )
    node_ip = str(ipaddress.ip_address(address))
    try:
        port = int(raw_port)
    except (ValueError, TypeError) as err:
        raise ValueError("Invalid Sidecar control port") from err
    if not 1024 <= port <= 65535 or port == 9000:
        raise ValueError("Invalid Sidecar control port")
    if ":" in node_ip:
        raise ValueError("Control enrollment currently requires an IPv4 node address")
    monitor_ips = allowed_monitor_ips()
    account = pwd.getpwnam(ACCOUNT)
    uid, gid = account.pw_uid, account.pw_gid
    DIRECTORY.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(DIRECTORY, 0o700)
    os.chown(DIRECTORY, uid, gid)
    ca_key, ca_cert = ensure_ca(uid, gid)
    config_path = DIRECTORY / "control.json"
    secret_path = DIRECTORY / "auth.key"
    cert_path = DIRECTORY / "cert.pem"
    key_path = DIRECTORY / "key.pem"
    pair_path = DIRECTORY / "pair.json"
    if config_path.exists():
        config = json.loads(config_path.read_text(encoding="utf-8"))
        if (config.get("node_ip") != node_ip or config.get("port", 9443) != port
                or not set(config.get("allowed_ips", [])).issubset(monitor_ips)):
            raise ValueError("Existing control identity/address/allowlist changed; review locally before renewal")
        if not (secret_path.is_file() and cert_path.is_file() and key_path.is_file()):
            raise ValueError("Incomplete existing control enrollment")
        if not rotate and subprocess.run(
            ["openssl", "x509", "-checkend", "604800", "-noout", "-in", str(cert_path)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
        ).returncode != 0:
            raise ValueError("Control certificate needs automatic renewal before enrollment")
        if rotate:
            next_cert = DIRECTORY / "cert.pem.next"
            next_key = DIRECTORY / "key.pem.next"
            next_secret = DIRECTORY / "auth.key.next"
            if any(path.exists() for path in (next_cert, next_key, next_secret)):
                raise ValueError("Incomplete prior credential rotation")
            issue_leaf(node_ip, next_key, next_cert, ca_key, ca_cert, uid, gid)
            write_private(next_secret, secrets.token_bytes(32), uid, gid)
            for path in (cert_path, key_path, secret_path):
                os.replace(path, path.with_name(path.name + ".previous"))
            for source, target in ((next_cert, cert_path), (next_key, key_path), (next_secret, secret_path)):
                os.replace(source, target)
    else:
        if any(path.exists() for path in (secret_path, cert_path, key_path)):
            raise ValueError("Partial control credentials exist")
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            try:
                probe.bind(("0.0.0.0", port))
            except OSError as err:
                raise ValueError("Sidecar control port is already in use") from err
        config = {"id": str(uuid.uuid4()), "node_ip": node_ip, "port": port, "allowed_ips": monitor_ips}
        write_private(config_path, (json.dumps(config) + "\n").encode(), uid, gid)
        write_private(secret_path, secrets.token_bytes(32), uid, gid)
        issue_leaf(node_ip, key_path, cert_path, ca_key, ca_cert, uid, gid)
    code = secrets.token_urlsafe(24)
    pair = {"sha256": hashlib.sha256(code.encode()).hexdigest(), "expires": int(time.time()) + 600}
    pair_path.unlink(missing_ok=True)
    write_private(pair_path, (json.dumps(pair) + "\n").encode(), uid, gid)
    der = ssl.PEM_cert_to_DER_cert(cert_path.read_text(encoding="ascii"))
    fingerprint = hashlib.sha256(der).hexdigest()
    print(f"pes-sidecar://{node_ip}:{port}/{config['id']}?fp={fingerprint}&code={code}")


if __name__ == "__main__":
    main()
