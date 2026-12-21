"""Validate Sidecar update enrollment and sign fixed control operations."""

import base64
import hashlib
import hmac
import ipaddress
import re
from urllib.parse import parse_qs, urlsplit
import uuid


def parse_enrollment(value):
    if not isinstance(value, str) or len(value) > 512:
        raise ValueError("Invalid Sidecar enrollment")
    parts = urlsplit(value.strip())
    if parts.scheme != "pes-sidecar" or parts.username or parts.password or parts.fragment:
        raise ValueError("Invalid Sidecar enrollment scheme")
    try:
        host = str(ipaddress.IPv4Address(parts.hostname))
        port = parts.port
        identity = str(uuid.UUID(parts.path.removeprefix("/")))
    except (ValueError, TypeError) as err:
        raise ValueError("Invalid Sidecar enrollment endpoint") from err
    if port is None or not 1024 <= port <= 65535 or port == 9000 or parts.path != f"/{identity}":
        raise ValueError("Invalid Sidecar enrollment endpoint")
    query = parse_qs(parts.query, strict_parsing=True)
    if set(query) != {"fp", "code"} or any(len(values) != 1 for values in query.values()):
        raise ValueError("Invalid Sidecar enrollment parameters")
    fingerprint, code = query["fp"][0], query["code"][0]
    if not re.fullmatch(r"[0-9a-f]{64}", fingerprint) or not re.fullmatch(r"[A-Za-z0-9_-]{20,128}", code):
        raise ValueError("Invalid Sidecar enrollment credentials")
    return {"host": host, "port": port, "id": identity, "fingerprint": fingerprint, "code": code}


def decode_secret(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", value):
        raise ValueError("Invalid Sidecar control secret")
    try:
        decoded = base64.urlsafe_b64decode(value + "=")
    except (ValueError, UnicodeError) as err:
        raise ValueError("Invalid Sidecar control secret") from err
    if len(decoded) != 32:
        raise ValueError("Invalid Sidecar control secret")
    return decoded


def signed_headers(secret, method, path, nonce, timestamp):
    if method not in ("GET", "POST") or path not in ("/status", "/update"):
        raise ValueError("Unsupported Sidecar control operation")
    if not isinstance(nonce, str) or not re.fullmatch(r"[A-Za-z0-9_-]{20,64}", nonce):
        raise ValueError("Invalid Sidecar challenge")
    timestamp = str(int(timestamp))
    message = f"{method}\n{path}\n{nonce}\n{timestamp}".encode("ascii")
    return {
        "X-PES-Nonce": nonce,
        "X-PES-Timestamp": timestamp,
        "X-PES-Auth": hmac.new(secret, message, hashlib.sha256).hexdigest(),
    }
