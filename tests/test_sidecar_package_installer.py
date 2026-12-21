"""Fresh-install transaction behavior without changing a host's systemd state."""

import importlib.util
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


ROOT = Path(__file__).parents[1]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))
try:
    spec = importlib.util.spec_from_file_location(
        "pve_sensors_package_installer_test", SCRIPTS / "pve-sensors-package-install.py",
    )
    installer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(installer)
finally:
    sys.path.pop(0)


class FreshPackageInstallTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=ROOT / "tests")
        self.addCleanup(self.temp.cleanup)
        self.work = Path(self.temp.name)
        self.stage = self.work / "stage"
        self.stage.mkdir()
        for name in installer.RELEASE_FILES:
            data = b"signed release file\n"
            if name == "pve-sensors-update.py":
                data = b"def _service_ok(_version): return True\ndef _control_ok(): return True\n"
            (self.stage / name).write_bytes(data)
        (self.stage / "update-public.pem").write_bytes(b"public key\n")
        self.package_root = self.work / "installed"
        self.config = self.work / "etc" / "sidecar.conf"
        self.unit = self.work / "etc" / "pve-sensors.service"
        self.trust = self.work / "etc" / "update-public.pem"
        self.control = self.work / "control"
        self.ca = self.work / "ca"
        self.backup = self.work / "backup"

    def _run(self, fail_control=False):
        real_stat = Path.stat

        def fake_stat(path, *args, **kwargs):
            if path == self.backup:
                return SimpleNamespace(st_uid=0, st_mode=0o40700)
            return real_stat(path, *args, **kwargs)

        def fake_process(args, **_kwargs):
            if args[0] == "bash" and fail_control:
                return SimpleNamespace(returncode=1, stdout="")
            return SimpleNamespace(returncode=0, stdout="one-time enrollment\n")

        descriptor = {"schema_version": 2, "version": "1.2.0"}
        with patch.object(installer, "STAGE", self.stage), \
             patch.object(installer, "CONFIG", self.config), \
             patch.object(installer, "MONITOR_UNIT", self.unit), \
             patch.object(installer, "PUBLIC_KEY", self.trust), \
             patch.object(installer, "CONTROL_DIR", self.control), \
             patch.object(installer, "CA_DIR", self.ca), \
             patch.object(installer, "BACKUP_ROOT", self.backup), \
             patch.object(installer, "destination", side_effect=lambda name: self.package_root / name), \
             patch.object(installer, "control_port", return_value=9444), \
             patch.object(installer, "node_address", return_value="192.0.2.3"), \
             patch.object(installer, "verify_manifest_file", return_value=descriptor), \
             patch.object(installer, "verify_bundle_file"), \
             patch.object(installer, "ensure_hardware_sensors"), \
             patch.object(installer.subprocess, "run", side_effect=fake_process), \
             patch.object(installer.os, "geteuid", return_value=0, create=True), \
             patch.object(installer.os, "chown", return_value=None, create=True), \
             patch.object(Path, "stat", new=fake_stat), \
             patch.object(sys, "argv", ["pve-sensors-package-install.py"]), \
             patch("builtins.input", return_value="192.0.2.10"):
            try:
                installer.install()
            finally:
                if str(self.stage) in sys.path:
                    sys.path.remove(str(self.stage))

    def test_fresh_install_creates_monitor_and_complete_package(self):
        self._run()
        self.assertEqual(self.config.read_bytes(), b"ALLOWED_IPS=192.0.2.10\n")
        self.assertIn(b"ExecStart=/usr/bin/python3", self.unit.read_bytes())
        self.assertEqual(self.trust.read_bytes(), b"public key\n")
        self.assertEqual(len(list(self.package_root.iterdir())), len(installer.RELEASE_FILES))

    def test_failed_control_install_restores_empty_host(self):
        with self.assertRaises(RuntimeError, msg="Sidecar control installation failed"):
            self._run(fail_control=True)
        self.assertFalse(self.config.exists())
        self.assertFalse(self.unit.exists())
        self.assertFalse(self.trust.exists())
        self.assertEqual(list(self.package_root.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
