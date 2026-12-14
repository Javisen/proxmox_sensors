"""Run with: python3 -m unittest scripts/test_smart_devices.py"""

import importlib.util
import pathlib
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

_SCRIPT = pathlib.Path(__file__).resolve().parent / "pve-sensors-api.py"
_spec = importlib.util.spec_from_file_location("pve_sensors_api", _SCRIPT)
api = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(api)

SCAN_OUTPUT = (
    "/dev/sda -d scsi # /dev/sda, SCSI device\n"
    "/dev/sdb -d scsi # /dev/sdb, SCSI device\n"
)


class SmartDevicesTests(unittest.TestCase):
    def _run(self, vendors, protect=True):
        def fake_run(cmd, **kwargs):
            return SimpleNamespace(returncode=0, stdout=SCAN_OUTPUT, stderr="")

        def fake_vendor(path, sys_block="/sys/block"):
            return vendors.get(path)

        with mock.patch.object(api, "SMART_STANDBY_PROTECT", protect), \
                mock.patch.object(api.subprocess, "run", side_effect=fake_run), \
                mock.patch.object(api, "_sysfs_vendor", side_effect=fake_vendor):
            return api._smart_devices()

    def test_sata_disk_listed_as_scsi_is_read_as_sat(self):
        devices = self._run({"/dev/sda": "ATA", "/dev/sdb": "ATA"})
        self.assertEqual(devices, [("/dev/sda", "sat"), ("/dev/sdb", "sat")])

    def test_real_scsi_disk_keeps_scsi_type(self):
        devices = self._run({"/dev/sda": "ATA", "/dev/sdb": "SEAGATE"})
        self.assertEqual(devices, [("/dev/sda", "sat"), ("/dev/sdb", "scsi")])

    def test_unknown_vendor_keeps_scan_type(self):
        devices = self._run({})
        self.assertEqual(devices, [("/dev/sda", "scsi"), ("/dev/sdb", "scsi")])

    def test_scan_open_types_are_not_changed(self):
        devices = self._run({"/dev/sda": "ATA", "/dev/sdb": "ATA"}, protect=False)
        self.assertEqual(devices, [("/dev/sda", "scsi"), ("/dev/sdb", "scsi")])


class SysfsVendorTests(unittest.TestCase):
    def test_reads_and_strips_vendor(self):
        with tempfile.TemporaryDirectory() as root:
            dev = pathlib.Path(root) / "sdg" / "device"
            dev.mkdir(parents=True)
            (dev / "vendor").write_text("ATA     \n", encoding="ascii")
            self.assertEqual(api._sysfs_vendor("/dev/sdg", sys_block=root), "ATA")

    def test_missing_vendor_is_none(self):
        with tempfile.TemporaryDirectory() as root:
            self.assertIsNone(api._sysfs_vendor("/dev/sdz", sys_block=root))


if __name__ == "__main__":
    unittest.main()
