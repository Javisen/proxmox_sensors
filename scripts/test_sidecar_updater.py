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

    def put(self, data):
        Path(self.upd.SIDECAR_PATH).write_bytes(data)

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
        self.active = mode != "dead"
        self.reported = None if mode == "dead" or not loopback else (
            "9.9.9" if mode == "wrong_version" else version)
        self.crash_pending = mode == "crash_later"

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
        self.upd.os.geteuid = lambda: 0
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
        self.assertEqual(os.stat(self.upd.BACKUP_PATH).st_mode & 0o777, 0o644)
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

        def fail_on_sidecar(path, data, mode):
            if path == self.upd.SIDECAR_PATH:
                raise KeyboardInterrupt
            return original(path, data, mode)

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

        def rollback_write_fails(path, data, mode):
            if path == self.upd.SIDECAR_PATH and data == sidecar("1.2.0"):
                raise OSError("disk full")
            return original(path, data, mode)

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
        self.assertFalse(os.path.exists(self.upd.REJECTED_PATH))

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
        self.upd.os.geteuid = lambda: 1000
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

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                test.path = self.path
                self.send_response(200)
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

    def test_other_clients_refused(self):
        for address in ("10.0.0.2", "192.0.2.1", "0.0.0.0", "not-an-ip"):
            self.assertFalse(self.allowed(address, "GET", "/health?compat=1"), address)


if __name__ == "__main__":
    unittest.main()
