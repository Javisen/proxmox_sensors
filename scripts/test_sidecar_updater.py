"""Tests for scripts/pve-sensors-update.py (standard library only).

Run: python3 -m unittest discover -s scripts -p "test_sidecar_*.py"

Network, systemd and time are replaced by fakes. The fake service decides how
the Sidecar behaves after a restart from the version of the file on disk.
"""

import hashlib
import importlib.util
import json
import os
import shutil
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

UPDATER = Path(__file__).resolve().parent / "pve-sensors-update.py"
COMMIT = "a" * 40
URL = f"https://raw.githubusercontent.com/Javisen/proxmox_sensors/{COMMIT}/scripts/pve-sensors-api.py"


def load_updater():
    spec = importlib.util.spec_from_file_location("pve_sensors_update", UPDATER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def sidecar(version, loopback=True, annotated=False):
    lines = []
    if version is not None:
        lines.append(f'SIDECAR_VERSION{": str" if annotated else ""} = "{version}"')
    if loopback:
        lines.append('LOOPBACK_HEALTH_PATH = "/health?compat=1"')
    lines.append("print('sidecar')")
    return ("\n".join(lines) + "\n").encode()


class FakeClock:
    def __init__(self, on_sleep):
        self.now = 0.0
        self.on_sleep = on_sleep

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds
        self.on_sleep(seconds)


class UpdaterTest(unittest.TestCase):
    def setUp(self):
        self.upd = load_updater()
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        bin_dir = os.path.join(self.tmp, "bin")
        state = os.path.join(self.tmp, "state")
        os.makedirs(bin_dir)
        u = self.upd
        u.SIDECAR_PATH = os.path.join(bin_dir, "pve-sensors-api.py")
        u.STATE_DIR = state
        u.BACKUP_PATH = os.path.join(state, "pve-sensors-api.py.bak")
        u.PENDING_PATH = os.path.join(state, "pending")
        u.REJECTED_PATH = os.path.join(state, "rejected")
        u.RETRIES_PATH = os.path.join(state, "retries")
        u.CONFIG_PATH = os.path.join(self.tmp, "sidecar.conf")
        u.LOCK_PATH = os.path.join(self.tmp, "lock")
        self.write_conf("ALLOWED_IPS=10.0.0.1\nAUTO_UPDATE=true\n")
        self.put(sidecar("1.2.0"))

        self.new = sidecar("1.3.0")
        self.manifest = {
            "schema_version": 1,
            "latest_stable": "1.3.0",
            "sidecar": {"url": URL, "sha256": hashlib.sha256(self.new).hexdigest()},
        }
        self.unreachable = False
        # service model: behaviour per version on disk
        self.behaviour = {}  # version -> "ok" | "wrong_version" | "dead" | "crash_later"
        self.active = True
        self.reported = "1.2.0"
        self.restarts = 0
        self.restart_calls = 0
        self.crash_pending = False

        u.fetch = self.fake_fetch
        u.restart_service = self.fake_restart
        u.service_active = lambda: self.active
        u.service_restarts = lambda: self.restarts
        u.running_version = lambda: self.reported
        u.time = FakeClock(self.on_sleep)

    # --- helpers ------------------------------------------------------------

    def write_conf(self, text):
        Path(self.upd.CONFIG_PATH).write_text(text)

    def put(self, data, mode=0o755):
        Path(self.upd.SIDECAR_PATH).write_bytes(data)
        os.chmod(self.upd.SIDECAR_PATH, mode)

    def content(self):
        return Path(self.upd.SIDECAR_PATH).read_bytes()

    def fake_fetch(self, url, max_bytes):
        if self.unreachable:
            raise self.upd.SourceUnavailable("network down")
        if url == self.upd.MANIFEST_URL:
            return json.dumps(self.manifest).encode()
        self.assertEqual(url, self.manifest["sidecar"]["url"])
        return self.new

    def fake_restart(self):
        self.restart_calls += 1
        source = self.content().decode()
        version, loopback = self.upd.inspect_source(source)
        mode = self.behaviour.get(version, "ok")
        if mode == "restart_fails":
            return False  # systemctl failed; old process keeps running
        if mode == "restart_reports_failure":
            # systemctl timed out or failed, but the job completed in systemd
            self.active, self.reported = True, version
            return False
        self.active = mode != "dead"
        self.reported = None if mode == "dead" or not loopback else (
            "9.9.9" if mode == "wrong_version" else version)
        self.crash_pending = mode == "crash_later"
        return True

    def on_sleep(self, seconds):
        if self.crash_pending and seconds >= self.upd.STABILITY_SECONDS:
            self.restarts += 1  # Restart=always brought it back after a crash

    def assert_unchanged(self):
        self.assertEqual(self.content(), sidecar("1.2.0"))
        self.assertFalse(os.path.exists(self.upd.PENDING_PATH))

    def no_temp_files(self):
        for directory in (os.path.dirname(self.upd.SIDECAR_PATH), self.upd.STATE_DIR):
            if os.path.isdir(directory):
                leftovers = [n for n in os.listdir(directory) if n.startswith(self.upd.TEMP_PREFIX)]
                self.assertEqual(leftovers, [])

    def run_main(self, *args):
        with mock.patch.object(self.upd.os, "geteuid", return_value=0):
            return self.upd.main(list(args))

    # --- enablement and checks ---------------------------------------------

    def test_disabled_by_default(self):
        self.write_conf("ALLOWED_IPS=10.0.0.1\n")
        self.assertEqual(self.upd.run(), 0)
        self.assert_unchanged()

    def test_force_when_disabled(self):
        self.write_conf("AUTO_UPDATE=false\n")
        self.assertEqual(self.upd.run(force=True), 0)
        self.assertEqual(self.content(), self.new)

    def test_check_only_changes_nothing(self):
        self.assertEqual(self.upd.run(check_only=True), 0)
        self.assert_unchanged()
        self.assertEqual(self.restart_calls, 0)

    def test_manifest_without_sidecar(self):
        del self.manifest["sidecar"]
        self.assertEqual(self.upd.run(), 0)
        self.assert_unchanged()

    def test_up_to_date_and_no_downgrade(self):
        self.put(sidecar("1.4.0"))
        self.assertEqual(self.upd.run(), 0)
        self.assertEqual(self.content(), sidecar("1.4.0"))
        self.assertEqual(self.restart_calls, 0)

    # --- B1: version parsing -------------------------------------------------

    def test_unrecognised_version_is_left_alone_quietly(self):
        for version in ("1.4.0-dev", "1.4.0b1", "v1.4.0"):
            self.put(sidecar(version))
            self.assertEqual(self.run_main(), 0)
            self.assertEqual(self.content(), sidecar(version))
            self.assertEqual(self.restart_calls, 0)

    def test_non_string_version_is_left_alone(self):
        self.put(b"SIDECAR_VERSION = get_version()\n")
        self.assertEqual(self.upd.run(), 0)
        self.assertEqual(self.content(), b"SIDECAR_VERSION = get_version()\n")

    def test_unrecognised_version_in_download_rejected(self):
        self.new = sidecar("1.3.0-dev")
        self.manifest["sidecar"]["sha256"] = hashlib.sha256(self.new).hexdigest()
        with self.assertRaises(self.upd.UpdateError):
            self.upd.run()
        self.assert_unchanged()

    def test_annotated_version_is_recognised(self):
        self.put(sidecar("1.4.0", annotated=True))
        self.assertEqual(self.upd.run(), 0)
        self.assertEqual(self.content(), sidecar("1.4.0", annotated=True))

    def test_legacy_without_version_is_updated(self):
        self.put(sidecar(None, loopback=False))
        self.assertEqual(self.upd.run(), 0)
        self.assertEqual(self.content(), self.new)

    # --- download verification ----------------------------------------------

    def test_disallowed_urls(self):
        for url in (
            URL.replace("Javisen", "Evil"),
            URL.replace(COMMIT, "main"),
            URL.replace("https", "http"),
            URL.replace(COMMIT, COMMIT[:39]),
            URL + "?x=1",
            f"https://example.com/{COMMIT}/scripts/pve-sensors-api.py",
        ):
            self.manifest["sidecar"]["url"] = url
            with self.assertRaises(self.upd.UpdateError, msg=url):
                self.upd.run()
        self.assert_unchanged()

    def test_sha256_mismatch(self):
        self.new += b"# tampered\n"
        with self.assertRaisesRegex(self.upd.UpdateError, "SHA-256"):
            self.upd.run()
        self.assert_unchanged()

    def test_version_mismatch(self):
        self.new = sidecar("1.2.9")
        self.manifest["sidecar"]["sha256"] = hashlib.sha256(self.new).hexdigest()
        with self.assertRaisesRegex(self.upd.UpdateError, "reports 1.2.9"):
            self.upd.run()
        self.assert_unchanged()

    def test_download_without_loopback_health_rejected(self):
        self.new = sidecar("1.3.0", loopback=False)
        self.manifest["sidecar"]["sha256"] = hashlib.sha256(self.new).hexdigest()
        with self.assertRaisesRegex(self.upd.UpdateError, "loopback"):
            self.upd.run()
        self.assert_unchanged()

    def test_invalid_manifests(self):
        for manifest in (
            {"schema_version": 2, "latest_stable": "1.3.0"},
            {"schema_version": 1, "latest_stable": "v1"},
            {"schema_version": 1, "latest_stable": "1.3.0", "sidecar": "x"},
            {"schema_version": 1, "latest_stable": "1.3.0", "sidecar": {"url": URL, "sha256": "x"}},
        ):
            self.manifest = manifest
            with self.assertRaises(self.upd.UpdateError):
                self.upd.run()
        self.assert_unchanged()

    # --- successful update ---------------------------------------------------

    def test_success(self):
        self.assertEqual(self.upd.run(), 0)
        self.assertEqual(self.content(), self.new)
        self.assertEqual(os.stat(self.upd.SIDECAR_PATH).st_mode & 0o777, 0o755)
        self.assertEqual(Path(self.upd.BACKUP_PATH).read_bytes(), sidecar("1.2.0"))
        self.assertEqual(os.stat(self.upd.BACKUP_PATH).st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(self.upd.STATE_DIR).st_mode & 0o777, 0o700)
        self.assertFalse(os.path.exists(self.upd.PENDING_PATH))
        self.no_temp_files()

    # --- rollback (S2, S3, S4) -------------------------------------------------

    def test_rollback_on_wrong_version(self):
        self.behaviour["1.3.0"] = "wrong_version"
        self.assertEqual(self.upd.run(), 1)
        self.assert_unchanged()
        self.assertEqual(os.stat(self.upd.SIDECAR_PATH).st_mode & 0o777, 0o755)
        self.no_temp_files()

    def test_rollback_on_dead_service(self):
        self.behaviour["1.3.0"] = "dead"
        self.assertEqual(self.upd.run(), 1)
        self.assert_unchanged()

    def test_rollback_on_crash_during_stability_window(self):
        self.behaviour["1.3.0"] = "crash_later"
        self.assertEqual(self.upd.run(), 1)
        self.assert_unchanged()

    def test_rollback_to_version_without_loopback_succeeds(self):
        self.put(sidecar("1.1.1", loopback=False))
        self.behaviour["1.3.0"] = "dead"
        self.assertEqual(self.upd.run(), 1)
        self.assertEqual(self.content(), sidecar("1.1.1", loopback=False))

    def test_rollback_to_legacy_requires_stability(self):
        self.put(sidecar(None, loopback=False))
        self.behaviour["1.3.0"] = "dead"
        self.behaviour[None] = "crash_later"
        self.assertEqual(self.upd.run(), 2)

    def test_rollback_failure_reported(self):
        self.behaviour["1.3.0"] = "dead"
        self.behaviour["1.2.0"] = "dead"
        self.assertEqual(self.upd.run(), 2)
        self.assertTrue(os.path.exists(self.upd.PENDING_PATH))

    # --- S1: interrupted update ----------------------------------------------

    def interrupt_after_replace(self):
        """Simulate a kill right after the new file was installed."""
        original = self.upd.restart_service

        def killed():
            raise KeyboardInterrupt

        self.upd.restart_service = killed
        with self.assertRaises(KeyboardInterrupt):
            self.upd.run()
        self.upd.restart_service = original
        self.assertTrue(os.path.exists(self.upd.PENDING_PATH))
        self.assertEqual(self.content(), self.new)

    def test_interrupted_update_verified_on_next_run(self):
        self.interrupt_after_replace()
        self.reported = None  # service not restarted yet
        self.assertEqual(self.upd.run(), 0)
        self.assertEqual(self.content(), self.new)
        self.assertFalse(os.path.exists(self.upd.PENDING_PATH))

    def test_interrupted_broken_update_rolled_back_on_next_run(self):
        self.interrupt_after_replace()
        self.behaviour["1.3.0"] = "dead"
        self.active = False
        self.assertEqual(self.upd.run(), 1)
        self.assert_unchanged()

    def test_interrupted_before_replace_discarded(self):
        original = self.upd.atomic_write

        def fail_on_sidecar(path, data, mode, owner=None):
            if path == self.upd.SIDECAR_PATH:
                raise KeyboardInterrupt
            return original(path, data, mode, owner)

        self.upd.atomic_write = fail_on_sidecar
        with self.assertRaises(KeyboardInterrupt):
            self.upd.run()
        self.upd.atomic_write = original
        self.assertTrue(os.path.exists(self.upd.PENDING_PATH))
        self.assertEqual(self.upd.run(), 0)
        self.assert_unchanged()
        self.assertEqual(self.restart_calls, 0)  # old version was healthy, no restart

    def test_pending_with_externally_replaced_sidecar(self):
        self.interrupt_after_replace()
        self.put(sidecar("1.5.0"))
        self.assertEqual(self.upd.run(), 0)
        self.assertEqual(self.content(), sidecar("1.5.0"))
        self.assertFalse(os.path.exists(self.upd.PENDING_PATH))

    def test_interrupted_update_with_old_process_restarts_without_waiting(self):
        self.interrupt_after_replace()
        self.reported = "1.2.0"  # old process still running
        self.assertEqual(self.upd.run(), 0)
        self.assertEqual(self.restart_calls, 1)
        self.assertLess(self.upd.time.now, self.upd.START_TIMEOUT_SECONDS)

    def test_rejected_target_never_accepted_on_retry(self):
        self.behaviour["1.3.0"] = "dead"
        original = self.upd.atomic_write

        def rollback_write_fails(path, data, mode, owner=None):
            if path == self.upd.SIDECAR_PATH and data == sidecar("1.2.0"):
                raise OSError("disk full")
            return original(path, data, mode, owner)

        self.upd.atomic_write = rollback_write_fails
        self.assertEqual(self.upd.run(), 2)
        self.upd.atomic_write = original
        self.behaviour["1.3.0"] = "ok"  # would now pass verification
        self.assertEqual(self.upd.run(), 1)
        self.assert_unchanged()
        restarts = self.restart_calls
        self.assertEqual(self.upd.run(), 1)  # third run: still rejected
        self.assert_unchanged()
        self.assertEqual(self.restart_calls, restarts)

    # --- rejected releases (final review B1) -----------------------------------

    def test_broken_release_installed_only_once(self):
        self.behaviour["1.3.0"] = "dead"
        self.assertEqual(self.run_main(), 1)
        restarts = self.restart_calls
        self.assertEqual(restarts, 2)  # install + rollback
        for _ in range(2):
            self.assertEqual(self.run_main(), 1)
            self.assert_unchanged()
        self.assertEqual(self.restart_calls, restarts)

    def test_new_pin_lifts_rejection(self):
        self.behaviour["1.3.0"] = "dead"
        self.assertEqual(self.upd.run(), 1)
        self.new = sidecar("1.3.1")
        self.manifest["latest_stable"] = "1.3.1"
        self.manifest["sidecar"]["sha256"] = hashlib.sha256(self.new).hexdigest()
        self.assertEqual(self.upd.run(), 0)
        self.assertEqual(self.content(), self.new)
        self.assertFalse(self.upd.is_rejected(self.manifest["sidecar"]["sha256"]))

    def test_force_retries_rejected_release(self):
        self.behaviour["1.3.0"] = "dead"
        self.assertEqual(self.upd.run(), 1)
        self.behaviour["1.3.0"] = "ok"
        self.assertEqual(self.upd.run(), 1)
        self.assertEqual(self.upd.run(force=True), 0)
        self.assertEqual(self.content(), self.new)
        self.assertFalse(os.path.exists(self.upd.REJECTED_PATH))

    def test_check_reports_rejected_without_changes(self):
        self.behaviour["1.3.0"] = "dead"
        self.assertEqual(self.upd.run(), 1)
        restarts = self.restart_calls
        self.assertEqual(self.upd.run(check_only=True), 0)
        self.assertEqual(self.restart_calls, restarts)

    def test_interrupted_rollback_reports_failure(self):
        self.behaviour["1.3.0"] = "dead"
        original = self.upd.restart_service
        calls = []

        def killed_after_rollback_write():
            calls.append(1)
            if len(calls) == 2:  # the rollback's restart
                raise KeyboardInterrupt
            original()

        self.upd.restart_service = killed_after_rollback_write
        with self.assertRaises(KeyboardInterrupt):
            self.upd.run()
        self.upd.restart_service = original
        self.assertEqual(self.content(), sidecar("1.2.0"))
        self.assertTrue(os.path.exists(self.upd.PENDING_PATH))
        self.assertEqual(self.upd.run(), 1)  # rollback completed, still a failure
        self.assertFalse(os.path.exists(self.upd.PENDING_PATH))
        self.assertEqual(self.upd.run(), 1)  # and not reinstalled
        self.assert_unchanged()

    def test_externally_replaced_sidecar_not_running(self):
        self.interrupt_after_replace()
        self.put(sidecar("1.5.0"))
        self.active = False
        self.assertEqual(self.upd.run(), 2)
        self.assertFalse(os.path.exists(self.upd.PENDING_PATH))

    # --- review 4: recovery and failure paths -------------------------------

    def test_interrupted_rollback_to_unverifiable_version_restarts(self):
        # B1: previous 1.1.1 has no loopback check, rejected build stays active
        self.put(sidecar("1.1.1", loopback=False))
        self.behaviour["1.3.0"] = "wrong_version"
        original = self.upd.restart_service
        calls = []

        def killed_before_rollback_restart():
            calls.append(1)
            if len(calls) == 2:
                raise KeyboardInterrupt
            return original()

        self.upd.restart_service = killed_before_rollback_restart
        with self.assertRaises(KeyboardInterrupt):
            self.upd.run()
        self.upd.restart_service = original
        self.assertEqual(self.reported, "9.9.9")  # broken build still running
        self.assertEqual(self.content(), sidecar("1.1.1", loopback=False))
        self.assertEqual(self.upd.run(), 1)
        self.assertIsNone(self.reported)  # restarted: the 1.1.1 process runs now
        self.assertEqual(self.restart_calls, 2)
        self.assertFalse(os.path.exists(self.upd.PENDING_PATH))
        self.assertEqual(self.upd.run(), 1)  # still rejected, no reinstall
        self.assertEqual(self.restart_calls, 2)

    def test_restart_failure_after_replace_rolls_back(self):
        self.behaviour["1.3.0"] = "restart_fails"
        self.assertEqual(self.upd.run(), 1)
        self.assert_unchanged()

    def test_failed_restart_command_is_not_accepted(self):
        # B2: even if the service comes up, a failed systemctl restart fails the update
        self.behaviour["1.3.0"] = "restart_reports_failure"
        self.assertEqual(self.upd.run(), 1)
        self.assert_unchanged()

    def test_exception_during_verification_rolls_back(self):
        calls = []

        def flaky_running_version():
            calls.append(1)
            if self.upd.inspect_source(self.content().decode())[0] == "1.3.0":
                raise RuntimeError("unexpected")
            return self.reported

        self.upd.running_version = flaky_running_version
        self.assertEqual(self.upd.run(), 1)
        self.assert_unchanged()

    def test_exception_during_rollback_keeps_marker(self):
        self.behaviour["1.3.0"] = "dead"
        original_verify = self.upd.verify_service
        calls = []

        def verify(expected, check_health):
            calls.append(expected)
            if len(calls) == 2:  # the rollback's verification
                raise RuntimeError("systemd gone")
            return original_verify(expected, check_health)

        self.upd.verify_service = verify
        self.assertEqual(self.upd.run(), 2)
        self.assertTrue(os.path.exists(self.upd.PENDING_PATH))

    def test_rollback_restart_failure_reported(self):
        self.behaviour["1.3.0"] = "dead"
        self.behaviour["1.2.0"] = "restart_fails"
        self.assertEqual(self.upd.run(), 2)
        self.assertTrue(os.path.exists(self.upd.PENDING_PATH))

    def test_unreadable_restart_counter_fails_verification(self):
        self.upd.service_restarts = lambda: None
        self.assertEqual(self.upd.run(), 2)  # neither update nor rollback verifiable

    def test_restart_counter_unreadable_once_fails_verification(self):
        values = iter([3, None])
        self.upd.service_restarts = lambda: next(values, 3)
        self.assertEqual(self.upd.run(), 1)
        self.assert_unchanged()

    def test_earlier_rejected_release_stays_rejected(self):
        # S1: broken 1.4.0, then working 1.3.0, then 1.4.0 again
        broken = sidecar("1.4.0")
        good = sidecar("1.3.0")
        self.behaviour["1.4.0"] = "dead"

        def offer(data, version):
            self.new = data
            self.manifest["latest_stable"] = version
            self.manifest["sidecar"]["sha256"] = hashlib.sha256(data).hexdigest()

        offer(broken, "1.4.0")
        self.assertEqual(self.upd.run(), 1)
        offer(good, "1.3.0")
        self.assertEqual(self.upd.run(), 0)
        restarts = self.restart_calls
        offer(broken, "1.4.0")
        self.assertEqual(self.upd.run(), 1)
        self.assertEqual(self.restart_calls, restarts)
        self.assertEqual(self.content(), good)

    def test_alternating_broken_releases_both_stay_rejected(self):
        a, b = sidecar("1.4.0"), sidecar("1.4.1")
        self.behaviour["1.4.0"] = self.behaviour["1.4.1"] = "dead"

        def offer(data, version):
            self.new = data
            self.manifest["latest_stable"] = version
            self.manifest["sidecar"]["sha256"] = hashlib.sha256(data).hexdigest()

        offer(a, "1.4.0")
        self.assertEqual(self.upd.run(), 1)
        offer(b, "1.4.1")
        self.assertEqual(self.upd.run(), 1)
        restarts = self.restart_calls
        offer(a, "1.4.0")
        self.assertEqual(self.upd.run(), 1)
        self.assertEqual(self.restart_calls, restarts)

    def test_resumed_forced_retry_clears_its_rejection(self):
        # N1
        self.behaviour["1.3.0"] = "dead"
        self.assertEqual(self.upd.run(), 1)
        self.behaviour["1.3.0"] = "ok"
        original = self.upd.restart_service

        def killed():
            raise KeyboardInterrupt

        self.upd.restart_service = killed
        with self.assertRaises(KeyboardInterrupt):
            self.upd.run(force=True)
        self.upd.restart_service = original
        self.assertEqual(self.upd.run(), 0)
        self.assertFalse(self.upd.is_rejected(self.manifest["sidecar"]["sha256"]))

    def test_restrictive_permissions_preserved(self):
        # S7
        self.put(sidecar("1.2.0"), mode=0o700)
        self.assertEqual(self.upd.run(), 0)
        self.assertEqual(os.stat(self.upd.SIDECAR_PATH).st_mode & 0o777, 0o700)
        self.assertEqual(os.stat(self.upd.BACKUP_PATH).st_mode & 0o777, 0o600)

    def test_restrictive_permissions_preserved_on_rollback(self):
        self.put(sidecar("1.2.0"), mode=0o750)
        self.behaviour["1.3.0"] = "dead"
        self.assertEqual(self.upd.run(), 1)
        self.assertEqual(os.stat(self.upd.SIDECAR_PATH).st_mode & 0o777, 0o750)

    def test_state_files_private(self):
        self.behaviour["1.3.0"] = "dead"
        self.upd.run()
        for path in (self.upd.REJECTED_PATH, self.upd.BACKUP_PATH):
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600, path)
        self.assertEqual(os.stat(self.upd.STATE_DIR).st_mode & 0o777, 0o700)

    def test_lock_file_private(self):
        # S3: also corrects an existing, too open lock file
        Path(self.upd.LOCK_PATH).write_text("")
        os.chmod(self.upd.LOCK_PATH, 0o644)
        self.run_main("--check")
        self.assertEqual(os.stat(self.upd.LOCK_PATH).st_mode & 0o777, 0o600)

    def test_retry_state_write_failure_is_a_failure(self):
        # S2
        self.unreachable = True
        os.makedirs(self.upd.STATE_DIR, exist_ok=True)
        os.makedirs(self.upd.RETRIES_PATH)  # cannot be read or replaced as a file
        self.assertEqual(self.run_main(), 1)

    def test_retry_state_not_writable_is_a_failure(self):
        self.unreachable = True
        original = self.upd.write_state

        def no_space(path, payload):
            if path == self.upd.RETRIES_PATH:
                raise OSError(28, "No space left on device")
            return original(path, payload)

        self.upd.write_state = no_space
        self.assertEqual(self.run_main(), 1)

    def test_invalid_retry_state_is_a_failure(self):
        self.unreachable = True
        os.makedirs(self.upd.STATE_DIR, exist_ok=True)
        for content in ('{"count": -1}', '{"count": true}', "[1]", "nonsense"):
            Path(self.upd.RETRIES_PATH).write_text(content)
            self.assertEqual(self.run_main(), 1, content)

    def test_permanent_error_resets_retry_count(self):
        self.unreachable = True
        for _ in range(self.upd.RETRY_LIMIT - 1):
            self.assertEqual(self.run_main(), 3)
        self.unreachable = False
        self.new += b"# tampered\n"
        self.assertEqual(self.run_main(), 1)  # SHA-256 mismatch
        self.unreachable = True
        self.assertEqual(self.run_main(), 3)  # counting starts again

    def test_systemctl_timeout_is_a_failed_result(self):
        upd = load_updater()
        with mock.patch.object(upd.subprocess, "run",
                               side_effect=upd.subprocess.TimeoutExpired("systemctl", 1)):
            self.assertEqual(upd.systemctl("restart", "x").returncode, 124)
            self.assertFalse(upd.restart_service())
            self.assertFalse(upd.service_active())
            self.assertIsNone(upd.service_restarts())

    def test_systemctl_nonzero_restart_is_reported(self):
        upd = load_updater()
        failed = upd.subprocess.CompletedProcess([], 1, "", "Job failed")
        with mock.patch.object(upd.subprocess, "run", return_value=failed):
            self.assertFalse(upd.restart_service())

    def test_manifest_schema_version_must_be_integer(self):
        # N3
        self.manifest["schema_version"] = True
        with self.assertRaisesRegex(self.upd.UpdateError, "schema"):
            self.upd.run()

    def test_broken_marker_explains_what_to_do(self):
        os.makedirs(self.upd.STATE_DIR, exist_ok=True)
        Path(self.upd.PENDING_PATH).write_text("{not json")
        with self.assertRaisesRegex(self.upd.UpdateError, "then delete"):
            self.upd.run()

    def test_check_only_leaves_pending_alone(self):
        self.interrupt_after_replace()
        self.assertEqual(self.upd.run(check_only=True), 0)
        self.assertTrue(os.path.exists(self.upd.PENDING_PATH))

    # --- main(): exit codes, errors, housekeeping ---------------------------

    def test_source_unavailable_exit_code(self):
        self.unreachable = True
        self.assertEqual(self.run_main(), 3)
        self.assert_unchanged()

    def test_persistent_unavailability_becomes_failure(self):
        self.unreachable = True
        for run in range(1, self.upd.RETRY_LIMIT):
            self.assertEqual(self.run_main(), 3, msg=f"run {run}")
        self.assertEqual(self.run_main(), 1)
        self.unreachable = False
        self.assertEqual(self.run_main(), 0)
        self.assertFalse(os.path.exists(self.upd.RETRIES_PATH))

    def test_check_does_not_count_retries(self):
        self.unreachable = True
        for _ in range(self.upd.RETRY_LIMIT + 1):
            self.assertEqual(self.run_main("--check"), 3)
        self.assertFalse(os.path.exists(self.upd.RETRIES_PATH))

    def test_lock_busy_is_retried_not_failed(self):
        import fcntl
        with open(self.upd.LOCK_PATH, "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            self.assertEqual(self.run_main(), 3)
        self.assert_unchanged()

    def test_corrupt_installed_sidecar_handled(self):
        self.put(b"def broken(:\n")
        self.assertEqual(self.run_main(), 1)
        self.put(b"\xff\xfe not utf-8")
        self.assertEqual(self.run_main(), 1)

    def test_stale_temp_files_removed(self):
        stale = os.path.join(os.path.dirname(self.upd.SIDECAR_PATH), self.upd.TEMP_PREFIX + "abc")
        Path(stale).write_bytes(b"x")
        self.assertEqual(self.run_main(), 0)
        self.assertFalse(os.path.exists(stale))

    def test_requires_root(self):
        with mock.patch.object(self.upd.os, "geteuid", return_value=1000):
            self.assertEqual(self.upd.main([]), 1)


class FetchTest(unittest.TestCase):
    def setUp(self):
        self.upd = load_updater()

    def test_non_https_refused(self):
        with self.assertRaisesRegex(self.upd.UpdateError, "non-HTTPS"):
            self.upd.fetch("http://raw.githubusercontent.com/x", 10)

    def test_opener_has_no_default_redirect_handler(self):
        handlers = self.upd._OPENER.handlers
        self.assertFalse(any(type(h) is urllib.request.HTTPRedirectHandler for h in handlers))
        self.assertTrue(any(isinstance(h, self.upd._NoRedirect) for h in handlers))

    def test_redirect_refused(self):
        handler = self.upd._NoRedirect()
        request = urllib.request.Request("https://raw.githubusercontent.com/x")
        with self.assertRaises(urllib.error.HTTPError):
            handler.redirect_request(request, None, 302, "Found", {}, "https://evil.example/")

    def http_error(self, code):
        def opener(request, timeout):
            raise urllib.error.HTTPError(request.full_url, code, "x", {}, None)
        self.upd._OPENER.open = opener

    def test_temporary_http_errors_are_retried(self):
        for code in (500, 502, 503, 408, 429):
            self.http_error(code)
            with self.assertRaises(self.upd.SourceUnavailable, msg=code):
                self.upd.fetch("https://raw.githubusercontent.com/x", 10)

    def test_permanent_http_errors_fail(self):
        for code in (404, 403, 410, 301):
            self.http_error(code)
            with self.assertRaises(self.upd.UpdateError, msg=code) as ctx:
                self.upd.fetch("https://raw.githubusercontent.com/x", 10)
            self.assertNotIsInstance(ctx.exception, self.upd.SourceUnavailable)

    def test_oversized_download_refused(self):
        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self, n):
                return b"x" * n

        self.upd._OPENER.open = lambda request, timeout: Response()
        with self.assertRaisesRegex(self.upd.UpdateError, "too large"):
            self.upd.fetch("https://raw.githubusercontent.com/x", 10)


class RunningVersionTest(unittest.TestCase):
    """The real loopback health check against a local HTTP server."""

    def setUp(self):
        import http.server
        import threading

        self.body = b'{"version": "1.2.0", "capabilities": []}'
        test = self

        self.status = 200
        self.requests = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                test.requests.append(self.path)
                test.path = self.path
                if self.path != "/health?compat=1":
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{"version": "1.3.0"}')
                    return
                self.send_response(test.status)
                if 300 <= test.status < 400:
                    self.send_header("Location", "/other")
                self.end_headers()
                self.wfile.write(test.body)

            def log_message(self, *args):
                pass

        self.server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.upd = load_updater()
        self.upd.HEALTH_URL = f"http://127.0.0.1:{self.server.server_port}/health?compat=1"

    def test_reads_version(self):
        self.assertEqual(self.upd.running_version(), "1.2.0")
        self.assertEqual(self.path, "/health?compat=1")

    def test_ignores_proxy_environment(self):
        old = {k: os.environ.get(k) for k in ("http_proxy", "HTTP_PROXY", "no_proxy", "NO_PROXY")}
        os.environ.update({"http_proxy": "http://192.0.2.1:9", "HTTP_PROXY": "http://192.0.2.1:9"})
        os.environ.pop("no_proxy", None)
        os.environ.pop("NO_PROXY", None)
        try:
            self.assertEqual(self.upd.running_version(), "1.2.0")
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_redirect_not_followed(self):
        # B3: a redirect to another endpoint must not count as a health answer
        for status in (301, 302, 307, 308):
            self.status = status
            self.requests.clear()
            self.assertIsNone(self.upd.running_version(), status)
            self.assertEqual(self.requests, ["/health?compat=1"])

    def test_non_200_answer_rejected(self):
        for status in (203, 404, 500):
            self.status = status
            self.assertIsNone(self.upd.running_version(), status)

    def test_valid_json_followed_by_excess_data_rejected(self):
        self.body = b'{"version": "1.2.0"}' + b" " * 5000
        self.assertIsNone(self.upd.running_version())

    def test_invalid_or_oversized_answer(self):
        self.body = b"not json"
        self.assertIsNone(self.upd.running_version())
        self.body = b'{"version": "' + b"x" * 5000 + b'"}'
        self.assertIsNone(self.upd.running_version())


class LoopbackExceptionTest(unittest.TestCase):
    """_client_is_allowed in pve-sensors-api.py."""

    def setUp(self):
        path = Path(__file__).resolve().parent / "pve-sensors-api.py"
        spec = importlib.util.spec_from_file_location("pve_sensors_api", path)
        self.api = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.api)
        self.api.ALLOWED_IPS = frozenset({"10.0.0.1"})

    def allowed(self, address, command, path):
        handler = self.api.Handler.__new__(self.api.Handler)
        handler.client_address = (address, 12345)
        handler.command = command
        handler.path = path
        return handler._client_is_allowed()

    def test_allowlisted_client_reaches_everything(self):
        for path in ("/health", "/sensors", "/smart", "/health?compat=1"):
            self.assertTrue(self.allowed("10.0.0.1", "GET", path))

    def test_loopback_only_compat_health(self):
        for address in ("127.0.0.1", "127.0.0.2", "::1"):
            self.assertTrue(self.allowed(address, "GET", "/health?compat=1"), address)

    def test_loopback_other_requests_refused(self):
        for command, path in (
            ("GET", "/health"),
            ("GET", "/sensors"),
            ("GET", "/health?compat=1&x=1"),
            ("GET", "/health?compat=1/"),
            ("GET", "/HEALTH?compat=1"),
            ("POST", "/health?compat=1"),
            ("HEAD", "/health?compat=1"),
        ):
            self.assertFalse(self.allowed("127.0.0.1", command, path), (command, path))

    def test_compat_request_never_touches_hardware(self):
        import http.server
        import threading

        def forbidden(*args, **kwargs):
            raise AssertionError("hardware access during compat health check")

        for name in ("_check_sensors", "_check_smartctl", "_get_disk_health_summary",
                     "_handle_sensors", "_handle_smart", "_handle_smart_extended"):
            if hasattr(self.api.Handler, name):
                setattr(self.api.Handler, name, forbidden)
        self.api.subprocess.run = forbidden
        self.api.ALLOWED_IPS = frozenset()
        self.api.Handler.log_message = lambda *args: None
        server = http.server.HTTPServer(("127.0.0.1", 0), self.api.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        base = f"http://127.0.0.1:{server.server_port}"
        with opener.open(base + "/health?compat=1", timeout=5) as response:
            payload = json.loads(response.read())
        self.assertEqual(payload["version"], self.api.SIDECAR_VERSION)
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            opener.open(base + "/health", timeout=5)
        self.assertEqual(ctx.exception.code, 403)

    def test_other_clients_refused(self):
        for address in ("10.0.0.2", "192.0.2.1", "0.0.0.0", "not-an-ip"):
            self.assertFalse(self.allowed(address, "GET", "/health?compat=1"), address)


if __name__ == "__main__":
    unittest.main()
