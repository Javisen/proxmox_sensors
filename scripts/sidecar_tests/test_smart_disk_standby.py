"""Behaviour of the /smart-disk endpoint when the USB bridge has no CHECK POWER MODE.

The reporter of issue #116 has USB enclosures that answer /smart but not
/smart-disk?protect=1: smartctl exits 5 ("CHECK POWER MODE not implemented") and
the sidecar answered {"status": "unsupported"} instead of the disk data.
"""

import importlib.util
import json
import os
import stat
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "pve-sensors-api.py"

FAKE_SMARTCTL = """#!/bin/sh
printf '%s\\n' "$*" >> "$SMARTCTL_LOG"
case "$SMARTCTL_MODE" in
  standby) case "$*" in *"-n standby"*) exit 3 ;; esac ;;
  broken) exit 5 ;;
  *) case "$*" in *"standby,3,5"*) exit 5 ;; esac ;;
esac
printf '%s' '{"smart_status": {"passed": true}, "model_name": "WDC WD10JPVX", "serial_number": "WD-1", "user_capacity": {"bytes": 1000204886016}, "device": {"type": "sat"}}'
"""


def load_sidecar():
    spec = importlib.util.spec_from_file_location("pve_sensors_api", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class SmartDiskStandbyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sidecar = load_sidecar()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        bindir = Path(self.tmp.name)
        smartctl = bindir / "smartctl"
        smartctl.write_text(FAKE_SMARTCTL, encoding="utf-8")
        smartctl.chmod(0o755)
        self.log = bindir / "smartctl.log"
        self.env = mock.patch.dict(
            os.environ,
            {
                "PATH": f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}",
                "SMARTCTL_LOG": str(self.log),
                "SMARTCTL_MODE": "normal",
            },
        )
        self.env.start()
        self.addCleanup(self.env.stop)

    def request(self, protect="1"):
        handler = self.sidecar.Handler.__new__(self.sidecar.Handler)
        handler.path = f"/smart-disk?path=/dev/sdb&protect={protect}"
        handler.sent = []
        handler._send_json_response = handler.sent.append
        fake_stat = types.SimpleNamespace(
            st_mode=stat.S_IFBLK | 0o660, st_rdev=os.makedev(8, 16)
        )
        fake_os = types.SimpleNamespace(
            stat=lambda _path: fake_stat, major=os.major, minor=os.minor
        )
        with mock.patch.object(self.sidecar, "os", fake_os):
            handler._handle_smart_disk()
        self.assertEqual(len(handler.sent), 1)
        return json.loads(handler.sent[0])

    def commands(self):
        return self.log.read_text(encoding="utf-8").splitlines()

    def test_bridge_without_check_power_mode_still_returns_disk(self):
        response = self.request()
        self.assertEqual(response.get("status"), "ok", response)
        self.assertEqual(response["data"]["model"], "WDC WD10JPVX")
        self.assertEqual(len(self.commands()), 1, self.commands())
        self.assertNotIn("standby,3,5", self.commands()[0])

    def test_standby_disk_is_left_alone(self):
        os.environ["SMARTCTL_MODE"] = "standby"
        self.assertEqual(self.request().get("status"), "standby")
        self.assertEqual(len(self.commands()), 1, self.commands())

    def test_disk_that_still_fails_reports_unsupported(self):
        os.environ["SMARTCTL_MODE"] = "broken"
        self.assertEqual(self.request().get("status"), "unsupported")
        self.assertEqual(len(self.commands()), 2, self.commands())


if __name__ == "__main__":
    unittest.main()
