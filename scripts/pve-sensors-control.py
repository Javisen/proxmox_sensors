#!/usr/bin/env python3
"""Optional unprivileged HTTPS broker for fixed Sidecar update requests."""

import base64
from collections import defaultdict, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import hmac
import ipaddress
import json
import os
from pathlib import Path
import secrets
import ssl
import threading
import time
import uuid

CONFIG_PATH = Path("/etc/proxmox-sensors-control/control.json")
SECRET_PATH = Path("/etc/proxmox-sensors-control/auth.key")
PAIR_PATH = Path("/etc/proxmox-sensors-control/pair.json")
CERT_PATH = Path("/etc/proxmox-sensors-control/cert.pem")
KEY_PATH = Path("/etc/proxmox-sensors-control/key.pem")
TRUST_PATH = Path("/etc/proxmox-sensors-control/ca.pem")
REQUEST_PATH = Path("/run/pve-sensors-update/request")
STATUS_PATH = Path("/run/pve-sensors-update-status.json")


class BrokerState:
    def __init__(self, identity, allowed_ips, secret):
        self.identity = str(uuid.UUID(identity))
        self.allowed_ips = frozenset(str(ipaddress.ip_address(ip)) for ip in allowed_ips)
        if len(secret) != 32 or not self.allowed_ips:
            raise ValueError("Invalid broker credentials or allowlist")
        self.secret = secret
        self.lock = threading.Lock()
        self.nonces = {}
        self.attempts = defaultdict(deque)

    def allowed(self, address):
        try:
            return str(ipaddress.ip_address(address)) in self.allowed_ips
        except ValueError:
            return False

    def rate_allowed(self, address):
        now = time.monotonic()
        with self.lock:
            events = self.attempts[address]
            while events and events[0] < now - 60:
                events.popleft()
            if len(events) >= 30:
                return False
            events.append(now)
            return True

    def challenge(self):
        now = time.monotonic()
        with self.lock:
            self.nonces = {key: expiry for key, expiry in self.nonces.items() if expiry > now}
            if len(self.nonces) >= 128:
                raise ValueError("Too many pending challenges")
            nonce = secrets.token_urlsafe(24)
            self.nonces[nonce] = now + 30
        return nonce

    def authenticate(self, method, path, nonce, timestamp, digest):
        if not isinstance(nonce, str) or not isinstance(timestamp, str) or not isinstance(digest, str):
            return False
        if len(nonce) > 64 or len(timestamp) > 20 or len(digest) != 64 or not timestamp.isascii() or not timestamp.isdigit():
            return False
        if abs(int(timestamp) - int(time.time())) > 30:
            return False
        with self.lock:
            expiry = self.nonces.pop(nonce, None)
        if expiry is None or expiry <= time.monotonic():
            return False
        message = f"{method}\n{path}\n{nonce}\n{timestamp}".encode("ascii")
        expected = hmac.new(self.secret, message, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, digest)

    def pair(self, code, pair_path=PAIR_PATH):
        if not isinstance(code, str) or len(code) > 128:
            return None
        with self.lock:
            try:
                pair = json.loads(pair_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return None
            if not isinstance(pair, dict) or not isinstance(pair.get("expires"), (int, float)) or pair["expires"] <= time.time():
                return None
            actual = hashlib.sha256(code.encode("utf-8")).hexdigest()
            if not hmac.compare_digest(actual, str(pair.get("sha256", ""))):
                return None
            pair_path.unlink()
        return base64.urlsafe_b64encode(self.secret).decode("ascii").rstrip("=")


class Handler(BaseHTTPRequestHandler):
    state = None

    def _send(self, status, payload):
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _preflight(self):
        address = self.client_address[0]
        if not self.state.allowed(address):
            self._send(403, {"error": "forbidden"})
            return False
        if not self.state.rate_allowed(address):
            self._send(429, {"error": "rate_limited"})
            return False
        return True

    def _authenticated(self):
        if self.state.authenticate(
            self.command, self.path,
            self.headers.get("X-PES-Nonce"),
            self.headers.get("X-PES-Timestamp"),
            self.headers.get("X-PES-Auth"),
        ):
            return True
        self._send(401, {"error": "unauthorized"})
        return False

    def do_GET(self):
        if not self._preflight():
            return
        if self.path == "/info":
            self._send(200, {"id": self.state.identity, "protocol": 1})
        elif self.path == "/trust":
            try:
                ca_pem = TRUST_PATH.read_text(encoding="ascii")
                if len(ca_pem) > 4096:
                    raise ValueError("Trust anchor too large")
            except (OSError, ValueError):
                self._send(503, {"error": "trust_unavailable"})
                return
            self._send(200, {"ca_pem": ca_pem})
        elif self.path == "/challenge":
            try:
                nonce = self.state.challenge()
            except ValueError:
                self._send(429, {"error": "rate_limited"})
                return
            self._send(200, {"nonce": nonce, "expires_in": 30, "server_time": int(time.time())})
        elif self.path == "/status":
            if not self._authenticated():
                return
            try:
                raw = STATUS_PATH.read_bytes()
                if len(raw) > 4096:
                    raise ValueError("Status too large")
                status = json.loads(raw)
            except (OSError, ValueError):
                status = {"state": "unknown"}
            self._send(200, status)
        else:
            self._send(404, {"error": "not_found"})

    def do_POST(self):
        if not self._preflight():
            return
        length = self.headers.get("Content-Length")
        if length is None or not length.isascii() or not length.isdigit() or int(length) > 256:
            self._send(400, {"error": "invalid_body"})
            return
        body = self.rfile.read(int(length))
        if self.path == "/pair":
            try:
                payload = json.loads(body)
            except (UnicodeError, ValueError):
                self._send(400, {"error": "invalid_body"})
                return
            if not isinstance(payload, dict) or set(payload) != {"code"}:
                self._send(400, {"error": "invalid_body"})
                return
            secret = self.state.pair(payload["code"])
            if secret is None:
                self._send(401, {"error": "unauthorized"})
                return
            self._send(200, {"id": self.state.identity, "secret": secret})
        elif self.path == "/update":
            if body or not self._authenticated():
                if body:
                    self._send(400, {"error": "invalid_body"})
                return
            try:
                descriptor = os.open(REQUEST_PATH, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                os.close(descriptor)
                result = "accepted"
            except FileExistsError:
                result = "queued"
            self._send(202, {"state": result})
        else:
            self._send(404, {"error": "not_found"})

    def log_message(self, _format, *_args):
        pass


def main():
    if os.geteuid() == 0:
        raise SystemExit("The update broker must not run as root")
    config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    state = BrokerState(config["id"], config["allowed_ips"], SECRET_PATH.read_bytes())
    Handler.state = state
    port = config.get("port", 9443)
    if not isinstance(port, int) or isinstance(port, bool) or not 1024 <= port <= 65535 or port == 9000:
        raise SystemExit("Invalid Sidecar control port")
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    server.daemon_threads = True
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(str(CERT_PATH), str(KEY_PATH))
    server.socket = context.wrap_socket(server.socket, server_side=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
