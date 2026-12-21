"""The re-enrollment command reads the existing broker endpoint safely."""

import importlib.util
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).parents[1] / "scripts/pve-sensors-control-setup.py"
with patch.dict(sys.modules, {"pwd": SimpleNamespace()}):
    spec = importlib.util.spec_from_file_location("sidecar_control_setup_test", SCRIPT)
    setup = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(setup)


class EnrollmentCommandTests(unittest.TestCase):
    def test_existing_endpoint_needs_no_arguments(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            (path / "control.json").write_text(json.dumps({
                "id": "example", "node_ip": "192.0.2.3", "port": 9444,
            }), encoding="utf-8")
            with patch.object(setup, "DIRECTORY", path):
                self.assertEqual(
                    setup.enrollment_arguments([]),
                    ("192.0.2.3", 9444, False, True),
                )

    def test_missing_control_and_invalid_arguments_fail_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(setup, "DIRECTORY", Path(directory)):
                with self.assertRaisesRegex(ValueError, "Install Sidecar control"):
                    setup.enrollment_arguments([])
                with self.assertRaises(ValueError):
                    setup.enrollment_arguments(["192.0.2.3"])
                self.assertEqual(
                    setup.enrollment_arguments(["192.0.2.3", "9444", "--rotate-credentials"]),
                    ("192.0.2.3", "9444", True, False),
                )


if __name__ == "__main__":
    unittest.main()
