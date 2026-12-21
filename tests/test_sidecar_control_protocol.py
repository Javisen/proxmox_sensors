"""Local-only tests for the separate Sidecar HTTPS control protocol."""

import hashlib
import hmac
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid


ROOT = Path(__file__).parents[1]
spec = importlib.util.spec_from_file_location("sidecar_control", ROOT / "scripts/pve-sensors-control.py")
control = importlib.util.module_from_spec(spec)
spec.loader.exec_module(control)


class BrokerProtocolTests(unittest.TestCase):
    def setUp(self):
        self.secret = bytes(range(32))
        self.identity = str(uuid.uuid4())
        self.state = control.BrokerState(self.identity, ["192.0.2.10"], self.secret)

    def _digest(self, method, path, nonce, timestamp):
        message = f"{method}\n{path}\n{nonce}\n{timestamp}".encode()
        return hmac.new(self.secret, message, hashlib.sha256).hexdigest()

    def test_exact_allowlist_and_single_use_challenge(self):
        self.assertTrue(self.state.allowed("192.0.2.10"))
        self.assertFalse(self.state.allowed("192.0.2.11"))
        self.assertFalse(self.state.allowed("not-an-ip"))
        nonce = self.state.challenge()
        timestamp = str(int(control.time.time()))
        digest = self._digest("POST", "/update", nonce, timestamp)
        self.assertTrue(self.state.authenticate("POST", "/update", nonce, timestamp, digest))
        self.assertFalse(self.state.authenticate("POST", "/update", nonce, timestamp, digest))

    def test_path_method_mac_and_clock_are_bound(self):
        timestamp = str(int(control.time.time()))
        for method, path, signed_method, signed_path, age in (
            ("POST", "/update", "GET", "/status", 0),
            ("GET", "/status", "POST", "/update", 0),
            ("POST", "/update", "POST", "/update", 120),
        ):
            nonce = self.state.challenge()
            signed_at = str(int(timestamp) - age)
            digest = self._digest(signed_method, signed_path, nonce, signed_at)
            self.assertFalse(self.state.authenticate(method, path, nonce, signed_at, digest))
        nonce = self.state.challenge()
        self.assertFalse(self.state.authenticate("POST", "/update", nonce, timestamp, "0" * 64))
        self.assertFalse(self.state.authenticate("POST", "/update", nonce, timestamp,
                                                 self._digest("POST", "/update", nonce, timestamp)))

    def test_pairing_code_is_single_use(self):
        code = "temporary-lab-code"
        data = {"sha256": hashlib.sha256(code.encode()).hexdigest(), "expires": control.time.time() + 60}

        class PairFile:
            present = True

            def read_text(self, **_kwargs):
                if not self.present:
                    raise FileNotFoundError
                return json.dumps(data)

            def unlink(self):
                self.present = False

        pair = PairFile()
        self.assertIsNone(self.state.pair("wrong", pair))
        self.assertIsNotNone(self.state.pair(code, pair))
        self.assertIsNone(self.state.pair(code, pair))

    def test_rate_limit_is_bounded(self):
        self.assertTrue(all(self.state.rate_allowed("192.0.2.10") for _ in range(30)))
        self.assertFalse(self.state.rate_allowed("192.0.2.10"))

    def test_update_request_cannot_supply_a_command_or_url(self):
        handler = object.__new__(control.Handler)
        responses = []
        handler._preflight = lambda: True
        handler._authenticated = lambda: True
        handler._send = lambda code, payload: responses.append((code, payload))
        handler.path = "/update"
        handler.headers = {"Content-Length": "8"}
        handler.rfile = SimpleNamespace(read=lambda _length: b"id -a &&")
        with patch.object(control.os, "open", side_effect=AssertionError("marker must not be written")):
            handler.do_POST()
        self.assertEqual(responses, [(400, {"error": "invalid_body"})])


if __name__ == "__main__":
    unittest.main()
