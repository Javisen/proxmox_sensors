"""Sidecar version, legacy capability and communication regressions."""

import ast
import asyncio
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import unittest


ROOT = Path(__file__).parents[1]
spec = importlib.util.spec_from_file_location(
    "sidecar_compat", ROOT / "custom_components/proxmox_sensors/logic/sidecar_compat.py",
)
compat = importlib.util.module_from_spec(spec)
spec.loader.exec_module(compat)

source = ast.parse((ROOT / "custom_components/proxmox_sensors/api.py").read_text())
client = next(node for node in source.body if isinstance(node, ast.ClassDef) and node.name == "ProxmoxClient")
method = next(node for node in client.body if isinstance(node, ast.AsyncFunctionDef)
              and node.name == "get_sidecar_compatibility_http")
tree = ast.Module(body=[ast.ClassDef(
    name="Client", bases=[], keywords=[], body=[method], decorator_list=[],
)], type_ignores=[])
namespace = {"assess_version": compat.assess_version}
exec(compile(ast.fix_missing_locations(tree), "api", "exec"), namespace)


class RequestException(Exception):
    pass


class SidecarCompatibilityTests(unittest.TestCase):
    def test_version_rules(self):
        self.assertEqual(compat.assess_version(
            {"version": "1.0.0", "capabilities": ["smart-disk"]}, True,
        ), "compatible")
        self.assertEqual(compat.assess_version(
            {"version": "2.0.0", "capabilities": ["smart-disk"]}, True,
        ), "compatible")
        self.assertEqual(compat.assess_version(
            {"version": "0.9.9", "capabilities": ["smart-disk"]}, True,
        ), "outdated")
        self.assertEqual(compat.assess_version(
            {"version": "1.0.0", "capabilities": []}, True,
        ), "outdated")
        self.assertEqual(compat.assess_version(
            {"version": "1.0.0", "capabilities": []}, False,
        ), "compatible")
        for payload in ({}, [], {"version": "latest", "capabilities": []},
                        {"version": "1.0.0", "capabilities": "smart-disk"}):
            self.assertEqual(compat.assess_version(payload, True), "invalid")

    def check_probe(self, responses, expected, requires_smart_disk=True):
        calls = []

        def get(url, **kwargs):
            calls.append(url)
            response = responses[len(calls) - 1]
            if isinstance(response, Exception):
                raise response
            code, payload = response
            return SimpleNamespace(status_code=code, json=lambda: payload)

        namespace["requests"] = SimpleNamespace(
            get=get, exceptions=SimpleNamespace(RequestException=RequestException),
        )
        hass = SimpleNamespace(async_add_executor_job=lambda func: asyncio.to_thread(func))
        instance = namespace["Client"]()
        instance._host = "test-host"
        result = asyncio.run(instance.get_sidecar_compatibility_http(
            hass, requires_smart_disk,
        ))
        self.assertEqual(result["status"], expected)
        self.assertTrue(all("/smart-disk?path=invalid" in url or "/health?compat=1" in url
                            for url in calls))
        return calls

    def test_legacy_and_recovery(self):
        self.check_probe([(404, None), (500, {"error": "Invalid block device path"})],
                         "legacy_compatible")
        self.check_probe([(404, None), (404, None)], "legacy_incompatible")
        self.check_probe([(200, {"version": "1.0.0", "capabilities": ["smart-disk"]})],
                         "compatible")
        self.assertEqual(len(self.check_probe([(404, None)], "legacy_compatible", False)), 1)

    def test_unreachable_and_malformed(self):
        self.check_probe([(200, {})], "invalid")
        self.check_probe([(404, None), (500, {"error": "other"})], "invalid")
        self.check_probe([(503, None)], "invalid")
        self.check_probe([RequestException("network down")], "unreachable")

    def test_repairs_are_per_node_and_clear_only_after_confirmed_recovery(self):
        calls = []
        registry = SimpleNamespace(
            IssueSeverity=SimpleNamespace(WARNING="warning"),
            async_create_issue=lambda *args, **kwargs: calls.append(("create", args[2], kwargs)),
            async_delete_issue=lambda *args: calls.append(("delete", args[2])),
        )
        states = {"entry-a": None, "entry-b": None}
        for entry, node, status in (
            ("entry-a", "node-a", "legacy_incompatible"),
            ("entry-a", "node-a", "legacy_incompatible"),
            ("entry-b", "node-b", "outdated"),
            ("entry-a", "node-a", "unreachable"),
            ("entry-a", "node-a", "compatible"),
            ("entry-b", "node-b", "legacy_compatible"),
        ):
            states[entry] = compat.sync_sidecar_repair(
                None, registry, "proxmox_sensors", entry, node, status, states[entry],
            )
        self.assertEqual([(action, issue) for action, issue, *_ in calls], [
            ("create", "sidecar_incompatible_entry-a"),
            ("create", "sidecar_incompatible_entry-b"),
            ("delete", "sidecar_incompatible_entry-a"),
            ("delete", "sidecar_incompatible_entry-b"),
        ])
        self.assertEqual(calls[0][2]["translation_placeholders"], {"node": "node-a"})

    def test_sidecar_version_cli_needs_no_installed_config(self):
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts/pve-sensors-api.py"), "--version"],
            capture_output=True, text=True, check=True,
        )
        self.assertEqual(result.stdout.strip(), "1.1.1")

    def test_installer_keeps_unix_line_endings(self):
        installer = (ROOT / "scripts/install-sidecar.sh").read_bytes()
        self.assertNotIn(b"\r\n", installer)
        self.assertIn("scripts/install-sidecar.sh text eol=lf",
                      (ROOT / ".gitattributes").read_text())

    def test_lightweight_health_does_not_read_disks(self):
        source = ast.parse((ROOT / "scripts/pve-sensors-api.py").read_text())
        handler = next(node for node in source.body
                       if isinstance(node, ast.ClassDef) and node.name == "Handler")
        method = next(node for node in handler.body
                      if isinstance(node, ast.FunctionDef) and node.name == "_handle_health")
        tree = ast.Module(body=[ast.ClassDef(
            name="Handler", bases=[], keywords=[], body=[method], decorator_list=[],
        )], type_ignores=[])
        scope = {
            "json": json, "SIDECAR_VERSION": "1.0.0",
            "SIDECAR_CAPABILITIES": ("smart-disk", "smart-extended"),
        }
        exec(compile(ast.fix_missing_locations(tree), "sidecar", "exec"), scope)
        instance = scope["Handler"]()
        instance.path = "/health?compat=1"
        instance._check_sensors = lambda: self.fail("sensors queried")
        instance._check_smartctl = lambda: self.fail("smartctl queried")
        instance._get_disk_health_summary = lambda: self.fail("disk queried")
        replies = []
        instance._send_json_response = lambda value: replies.append(json.loads(value))
        instance._handle_health()
        self.assertEqual(replies[0]["version"], "1.0.0")
        self.assertIn("smart-disk", replies[0]["capabilities"])


if __name__ == "__main__":
    unittest.main()
