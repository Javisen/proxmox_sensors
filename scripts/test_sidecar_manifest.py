"""Tests for scripts/sidecar-manifest.py against a temporary git repository.

Run: python3 -m unittest discover -s scripts -p "test_sidecar_*.py"
"""

import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

TOOL = Path(__file__).resolve().parent / "sidecar-manifest.py"
GIT_ENV = {
    "GIT_AUTHOR_NAME": "test", "GIT_AUTHOR_EMAIL": "test@example.invalid",
    "GIT_COMMITTER_NAME": "test", "GIT_COMMITTER_EMAIL": "test@example.invalid",
    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
}


def sidecar(version, loopback=True):
    text = f'SIDECAR_VERSION = "{version}"\n'
    if loopback:
        text += 'LOOPBACK_HEALTH_PATH = "/health?compat=1"\n'
    return text


class ManifestToolTest(unittest.TestCase):
    def setUp(self):
        self.repo = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.repo)
        (self.repo / "scripts").mkdir()
        self.git("init", "-q", "-b", "main")
        self.write_manifest({"schema_version": 1, "latest_stable": "1.1.1"})

        spec = importlib.util.spec_from_file_location("sidecar_manifest", TOOL)
        self.tool = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.tool)
        self.tool.ROOT = self.repo
        self.tool.MANIFEST_PATH = self.repo / "scripts" / "sidecar-versions.json"

    # --- helpers ------------------------------------------------------------

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.repo), *args], check=True, capture_output=True,
            text=True, env={**os.environ, **GIT_ENV},
        ).stdout.strip()

    def commit_sidecar(self, text, message="sidecar"):
        (self.repo / "scripts" / "pve-sensors-api.py").write_text(text)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    def set_main(self, commit):
        self.git("update-ref", "refs/remotes/origin/main", commit)

    def write_manifest(self, data):
        (self.repo / "scripts" / "sidecar-versions.json").write_text(json.dumps(data))

    def manifest(self):
        return json.loads((self.repo / "scripts" / "sidecar-versions.json").read_text())

    def run_tool(self, *args):
        return self.tool.main(list(args))

    # --- tests --------------------------------------------------------------

    def test_bump_and_check_round_trip(self):
        commit = self.commit_sidecar(sidecar("1.2.0"))
        self.set_main(commit)
        self.assertEqual(self.run_tool("bump", "origin/main"), 0)
        manifest = self.manifest()
        self.assertEqual(manifest["latest_stable"], "1.2.0")
        self.assertTrue(manifest["sidecar"]["url"].endswith(f"/{commit}/scripts/pve-sensors-api.py"))
        self.assertEqual(self.run_tool("check"), 0)

    def test_check_without_sidecar_object(self):
        self.commit_sidecar(sidecar("1.2.0"))
        self.assertEqual(self.run_tool("check"), 0)

    def test_tampered_sha_rejected(self):
        self.set_main(self.commit_sidecar(sidecar("1.2.0")))
        self.run_tool("bump", "origin/main")
        manifest = self.manifest()
        manifest["sidecar"]["sha256"] = "0" * 64
        self.write_manifest(manifest)
        self.assertEqual(self.run_tool("check"), 1)

    def test_commit_not_on_main_rejected(self):
        self.set_main(self.commit_sidecar(sidecar("1.1.1")))
        branch_commit = self.commit_sidecar(sidecar("1.2.0"), "unmerged")
        self.assertEqual(self.run_tool("bump", branch_commit), 1)
        # also when the manifest was written by hand with a correct hash
        import hashlib
        data = self.git("show", f"{branch_commit}:scripts/pve-sensors-api.py") + "\n"
        self.assertEqual(data, sidecar("1.2.0"))
        self.tool.MANIFEST_PATH.write_text(json.dumps({
            "schema_version": 1, "latest_stable": "1.2.0",
            "sidecar": {"url": f"{self.tool.REPO_URL_PREFIX}{branch_commit}/scripts/pve-sensors-api.py",
                        "sha256": hashlib.sha256(data.encode()).hexdigest()}}))
        self.assertEqual(self.run_tool("check"), 1)
        self.set_main(branch_commit)  # once merged, the same manifest is valid
        self.assertEqual(self.run_tool("check"), 0)

    def test_pin_without_loopback_rejected(self):
        self.set_main(self.commit_sidecar(sidecar("1.2.0", loopback=False)))
        self.assertEqual(self.run_tool("bump", "origin/main"), 1)

    def test_latest_stable_newer_than_head_rejected(self):
        self.commit_sidecar(sidecar("1.2.0"))
        self.write_manifest({"schema_version": 1, "latest_stable": "1.3.0"})
        self.assertEqual(self.run_tool("check"), 1)

    def test_hand_edited_latest_stable_rejected(self):
        self.set_main(self.commit_sidecar(sidecar("1.2.0")))
        self.run_tool("bump", "origin/main")
        self.commit_sidecar(sidecar("1.3.0"))
        manifest = self.manifest()
        manifest["latest_stable"] = "1.3.0"  # pin still points to 1.2.0
        self.write_manifest(manifest)
        self.assertEqual(self.run_tool("check"), 1)

    def test_dev_version_on_head_tolerated(self):
        self.commit_sidecar('SIDECAR_VERSION = "1.3.0-dev"\n')
        self.assertEqual(self.run_tool("check"), 0)

    def test_malformed_manifests_rejected_cleanly(self):
        self.set_main(self.commit_sidecar(sidecar("1.2.0")))  # bump fails on the manifest only
        for content in ("[]", "null", '"text"', '{"schema_version": true, "latest_stable": "1.1.1"}',
                        '{"schema_version": "1", "latest_stable": "1.1.1"}'):
            self.tool.MANIFEST_PATH.write_text(content)
            self.assertEqual(self.run_tool("check"), 1, content)
            self.assertEqual(self.run_tool("bump", "HEAD"), 1, content)

    def test_disallowed_url_rejected(self):
        commit = self.commit_sidecar(sidecar("1.2.0"))
        self.set_main(commit)
        self.write_manifest({
            "schema_version": 1, "latest_stable": "1.2.0",
            "sidecar": {"url": f"https://example.com/{commit}/scripts/pve-sensors-api.py",
                        "sha256": "0" * 64}})
        self.assertEqual(self.run_tool("check"), 1)


if __name__ == "__main__":
    unittest.main()
