"""Local-only regression coverage for the signed Sidecar release contract."""

import hashlib
import ast
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest


ROOT = Path(__file__).parents[1]
SCRIPT = ROOT / "scripts/sidecar_release.py"
spec = importlib.util.spec_from_file_location("sidecar_release", SCRIPT)
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)


class SignedReleaseTests(unittest.TestCase):
    def test_complete_bundle_contract_rejects_missing_or_changed_file(self):
        version = "1.1.1"
        contents = {
            name: (ROOT / "scripts" / name).read_bytes()
            for name in release.RELEASE_FILES
        }
        descriptor = release._parse_manifest(json.dumps({
            "schema_version": 2,
            "version": version,
            "revision": "a" * 40,
            "files": {name: hashlib.sha256(data).hexdigest() for name, data in contents.items()},
        }).encode())
        for name, data in contents.items():
            release.verify_bundle_file(name, data, descriptor)
            with self.assertRaises(ValueError):
                release.verify_bundle_file(name, data + b" ", descriptor)
        incomplete = dict(descriptor)
        incomplete["files"] = {key: value for key, value in descriptor["files"].items()
                               if key != "pve-sensors-control.service"}
        with self.assertRaises(ValueError):
            release._parse_manifest(json.dumps(incomplete).encode())

    def test_loopback_probe_is_the_only_allowlist_exception(self):
        tree = ast.parse((ROOT / "scripts/pve-sensors-api.py").read_text())
        handler = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "Handler")
        method = next(node for node in handler.body if isinstance(node, ast.FunctionDef) and node.name == "do_GET")
        scope = {}
        exec(compile(ast.fix_missing_locations(ast.Module(body=[method], type_ignores=[])), "sidecar", "exec"), scope)
        for path, ip, allowed, expected in (
            ("/health?compat=1", "127.0.0.1", False, "health"),
            ("/health?compat=1", "::1", False, "health"),
            ("/health", "127.0.0.1", False, "forbidden"),
            ("/smart", "127.0.0.1", False, "forbidden"),
            ("/health?compat=1", "192.0.2.1", False, "forbidden"),
            ("/smart", "192.0.2.1", True, "smart"),
        ):
            events = []
            instance = SimpleNamespace(
                path=path, client_address=(ip, 1234),
                _client_is_allowed=lambda: allowed,
                _send_forbidden=lambda: events.append("forbidden"),
                _handle_health=lambda: events.append("health"),
                _handle_smart=lambda: events.append("smart"),
            )
            with self.subTest(path=path, ip=ip, allowed=allowed):
                scope["do_GET"](instance)
                self.assertEqual(events, [expected])

    def test_manifest_points_to_exact_official_artifact(self):
        raw = (ROOT / "scripts/sidecar-update-manifest.json").read_bytes()
        parsed = release._parse_manifest(raw)
        commit = parsed["artifact_url"].split("/")[5]
        artifact = subprocess.check_output([
            "git", "show", f"{commit}:scripts/pve-sensors-api.py",
        ], cwd=ROOT)
        self.assertEqual(hashlib.sha256(artifact).hexdigest(), parsed["sha256"])
        self.assertIn(f'SIDECAR_VERSION = "{parsed["version"]}"'.encode(), artifact)
        release.verify_artifact(artifact, parsed)
        with self.assertRaises(ValueError):
            release.verify_artifact(artifact + b" ", parsed)

    def test_rejects_untrusted_manifest_fields(self):
        valid = json.loads((ROOT / "scripts/sidecar-update-manifest.json").read_text())
        mutations = (
            {**valid, "artifact_url": "http://raw.githubusercontent.com/Javisen/proxmox_sensors/" + "a" * 40 + "/scripts/pve-sensors-api.py"},
            {**valid, "artifact_url": "https://evil.example/" + "a" * 40 + "/scripts/pve-sensors-api.py"},
            {**valid, "artifact_url": "https://raw.githubusercontent.com/Javisen/proxmox_sensors/main/scripts/pve-sensors-api.py"},
            {**valid, "artifact_url": valid["artifact_url"] + "?raw=1"},
            {**valid, "sha256": "0" * 63},
            {**valid, "version": "1.1.1-rc1"},
            {**valid, "command": "id"},
        )
        for mutation in mutations:
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                release._parse_manifest(json.dumps(mutation).encode())
        with self.assertRaises(ValueError):
            release._parse_manifest(b'{"schema_version":1,"schema_version":1}')

    @unittest.skipUnless(shutil.which("node") and shutil.which("openssl"), "Node and OpenSSL required")
    def test_real_ed25519_signature_and_tampering(self):
        with tempfile.TemporaryDirectory(dir=ROOT / "tests") as directory:
            work = Path(directory)
            private = work / "key.pem"
            public = work / "key.pub"
            manifest = work / "manifest.json"
            signature = work / "manifest.sig"
            manifest.write_bytes((ROOT / "scripts/sidecar-update-manifest.json").read_bytes())
            subprocess.run(["openssl", "genpkey", "-algorithm", "ED25519", "-out", str(private)], check=True)
            subprocess.run(["openssl", "pkey", "-in", str(private), "-pubout", "-out", str(public)], check=True)
            subprocess.run([
                "node", str(ROOT / "scripts/sign-sidecar-release.mjs"),
                str(private), str(manifest), str(signature),
            ], check=True)
            parsed = release.verify_manifest_file(manifest, signature, public)
            self.assertEqual(parsed["version"], "1.1.1")
            manifest.write_bytes(manifest.read_bytes() + b" ")
            with self.assertRaises(ValueError):
                release.verify_manifest_file(manifest, signature, public)


if __name__ == "__main__":
    unittest.main()
