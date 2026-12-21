"""Enrollment and broker HMAC compatibility without Home Assistant I/O."""

import base64
import importlib.util
from pathlib import Path
import time
import unittest
import uuid


ROOT = Path(__file__).parents[1]
spec = importlib.util.spec_from_file_location("sidecar_control_logic", ROOT / "custom_components/proxmox_sensors/logic/sidecar_control.py")
logic = importlib.util.module_from_spec(spec)
spec.loader.exec_module(logic)
broker_spec = importlib.util.spec_from_file_location("sidecar_broker", ROOT / "scripts/pve-sensors-control.py")
broker = importlib.util.module_from_spec(broker_spec)
broker_spec.loader.exec_module(broker)


class SidecarControlLogicTests(unittest.TestCase):
    def test_enrollment_is_exact_and_secret_is_not_in_uri(self):
        identity = str(uuid.uuid4())
        value = f"pes-sidecar://192.0.2.10:9443/{identity}?fp={'a' * 64}&code={'B' * 32}"
        self.assertEqual(logic.parse_enrollment(value), {
            "host": "192.0.2.10", "port": 9443, "id": identity, "fingerprint": "a" * 64, "code": "B" * 32,
        })
        alternate = logic.parse_enrollment(value.replace(":9443", ":9444"))
        self.assertEqual(alternate["port"], 9444)
        for invalid in (
            value.replace("pes-sidecar", "http"),
            value.replace(":9443", ":9000"),
            value.replace(":9443", ":1023"),
            value.replace("192.0.2.10", "example.com"),
            value + "&code=duplicate",
            value + "#fragment",
            value.replace("a" * 64, "z" * 64),
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                logic.parse_enrollment(invalid)

    def test_hmac_matches_broker_and_replay_fails(self):
        secret = bytes(range(32))
        encoded = base64.urlsafe_b64encode(secret).decode().rstrip("=")
        state = broker.BrokerState(str(uuid.uuid4()), ["192.0.2.10"], logic.decode_secret(encoded))
        nonce = state.challenge()
        headers = logic.signed_headers(secret, "POST", "/update", nonce, int(time.time()))
        self.assertTrue(state.authenticate("POST", "/update", headers["X-PES-Nonce"],
                                           headers["X-PES-Timestamp"], headers["X-PES-Auth"]))
        self.assertFalse(state.authenticate("POST", "/update", headers["X-PES-Nonce"],
                                            headers["X-PES-Timestamp"], headers["X-PES-Auth"]))


if __name__ == "__main__":
    unittest.main()
