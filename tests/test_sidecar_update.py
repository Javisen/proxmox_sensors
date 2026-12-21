"""Sidecar releases and update-entity behavior without Home Assistant I/O."""

import ast
import asyncio
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
import unittest


ROOT = Path(__file__).parents[1]
LOGIC = ROOT / "custom_components/proxmox_sensors/logic/sidecar_releases.py"
spec = importlib.util.spec_from_file_location("sidecar_releases_logic", LOGIC)
logic = importlib.util.module_from_spec(spec)
spec.loader.exec_module(logic)


def extract_class(path, name, namespace):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    node = next(item for item in tree.body if isinstance(item, ast.ClassDef)
                and item.name == name)
    exec(compile(ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[])),
                 str(path), "exec"), namespace)
    return namespace[name]


class SidecarReleaseTests(unittest.TestCase):
    def test_only_stable_manifest_versions_are_accepted(self):
        path = ROOT / "scripts/sidecar-versions.json"
        self.assertEqual(logic.KNOWN_STABLE_VERSION, "1.0.0")
        self.assertEqual(logic.latest_stable_version(json.loads(path.read_text())), "1.1.1")
        self.assertEqual(logic.latest_stable_version({
            "schema_version": 1, "latest_stable": "1.0.0",
        }), "1.0.0")
        for value in ("1.0.0-rc1", "main", "1.0", "v1.0.0", 1):
            with self.assertRaises(ValueError):
                logic.latest_stable_version({"schema_version": 1,
                                             "latest_stable": value})
        with self.assertRaises(ValueError):
            logic.latest_stable_version({"schema_version": 2,
                                         "latest_stable": "1.0.0"})

    def test_update_comparison_is_independent_of_health_and_compatibility(self):
        for installed, latest, expected in (
            ("1.0.0", "1.0.0", False),
            ("0.9.9", "1.0.0", True),
            ("Legacy", "1.0.0", True),
            ("2.0.0", "1.0.0", False),
            (None, "1.0.0", False),
            ("1.0.0", None, False),
        ):
            self.assertEqual(logic.sidecar_update_available(installed, latest),
                             expected)

    def test_installed_version_and_identity(self):
        class CoordinatorEntity:
            def __init__(self, coordinator, _sensor_id, _name, _unit, raw_id, _node):
                self.coordinator = coordinator
                self._attr_unique_id = f"pve_scope_{raw_id}"

        namespace = {
            "CoordinatorEntity": CoordinatorEntity,
            "ProxmoxBaseSensor": CoordinatorEntity,
            "SensorDeviceClass": SimpleNamespace(ENUM="enum"),
            "DOMAIN": "proxmox_sensors",
            "coordinator_pve_local_identity_context": lambda coordinator: "scope",
            "local_entity_unique_id": lambda context, server_id, raw: f"pve_{context}_{raw}",
            "node_device_identifier": lambda context, node: f"proxmox_node_{context}_{node}",
            "sidecar_update_available": logic.sidecar_update_available,
        }
        cls = extract_class(ROOT / "custom_components/proxmox_sensors/sensor/node.py",
                            "ProxmoxSidecarUpdateSensor", namespace)
        coordinator = SimpleNamespace(config_entry=SimpleNamespace(data={"server_id": "default"}),
                                      data={"sidecar_compatibility": {"status": "compatible",
                                                                       "version": "1.0.0"}})
        feed = SimpleNamespace(latest_version="1.0.0")
        device = SimpleNamespace(id="node-device")
        entity = cls(coordinator, "pve1", device, feed)
        self.assertTrue(entity._attr_entity_registry_enabled_default)
        self.assertTrue(entity._attr_entity_registry_visible_default)
        self.assertEqual(entity.unique_id if hasattr(entity, "unique_id") else entity._attr_unique_id,
                         "pve_scope_proxmox_node_pve1_sidecar_update")
        self.assertIsNone(entity.device_info)
        self.assertIs(entity.device_entry, device)
        self.assertEqual(entity._attr_translation_key, "sidecar_update")
        for status, version, expected in (
            ("compatible", "1.0.0", "1.0.0"),
            ("outdated", "0.9.9", "0.9.9"),
            ("legacy_compatible", None, "Legacy"),
            ("legacy_incompatible", None, "Legacy"),
            ("unreachable", None, None),
            ("invalid", None, None),
        ):
            coordinator.data["sidecar_compatibility"] = {"status": status,
                                                           "version": version}
            self.assertEqual(entity.installed_version, expected)
        coordinator.data["sidecar_compatibility"] = {"status": "compatible", "version": "1.0.0"}
        self.assertEqual(entity._get_value(), "no")
        coordinator.data["sidecar_compatibility"] = {"status": "legacy_compatible"}
        self.assertEqual(entity._get_value(), "yes")
        coordinator.data["sidecar_compatibility"] = {"status": "outdated", "version": "2.0.0"}
        self.assertEqual(entity._get_value(), "no")
        self.assertEqual(entity.extra_state_attributes, {"installed_version": "2.0.0",
                                                         "latest_version": "1.0.0"})


class SidecarFeedTests(unittest.IsolatedAsyncioTestCase):
    async def test_one_shared_request_and_last_good_on_failure(self):
        calls, timers, scheduled, notifications = [], [], [], []
        payload = {"schema_version": 1, "latest_stable": "invalid"}

        class Response:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return False

            def raise_for_status(self):
                return None

            content = SimpleNamespace(read=lambda _size: asyncio.sleep(
                0, result=json.dumps(payload).encode()))

        class Session:
            def get(self, url, **_kwargs):
                calls.append(url)
                return Response()

        hass = SimpleNamespace(async_create_task=lambda coro: scheduled.append(
            asyncio.create_task(coro)))
        namespace = {
            "asyncio": asyncio,
            "REFRESH_INTERVAL": 6,
            "MANIFEST_URL": "https://example.test/versions.json",
            "ClientTimeout": lambda **_kwargs: None,
            "ClientError": OSError,
            "async_get_clientsession": lambda _hass: Session(),
            "async_track_time_interval": lambda _hass, _callback, _interval: (
                timers.append("start") or (lambda: timers.append("stop"))
            ),
            "latest_stable_version": logic.latest_stable_version,
            "KNOWN_STABLE_VERSION": logic.KNOWN_STABLE_VERSION,
            "_LOGGER": SimpleNamespace(debug=lambda *_args: None),
            "json": json,
        }
        cls = extract_class(ROOT / "custom_components/proxmox_sensors/sidecar_releases.py",
                            "SidecarReleaseFeed", namespace)
        feed = cls(hass)
        self.assertEqual(feed.latest_version, "1.0.0")
        unsub_a = feed.subscribe(lambda: notifications.append("a"))
        unsub_b = feed.subscribe(lambda: notifications.append("b"))
        await asyncio.gather(*scheduled)
        self.assertEqual(len(calls), 1)
        self.assertEqual(timers, ["start"])
        self.assertEqual(feed.latest_version, "1.0.0")
        self.assertIsNone(feed.last_remote_version)
        self.assertEqual(notifications, [])
        payload["latest_stable"] = "0.9.9"
        await feed.async_refresh()
        self.assertEqual(feed.latest_version, "1.0.0")
        self.assertEqual(feed.last_remote_version, "0.9.9")
        self.assertEqual(notifications, [])
        payload["latest_stable"] = "1.1.0"
        await feed.async_refresh()
        self.assertEqual(feed.latest_version, "1.1.0")
        self.assertEqual(feed.last_remote_version, "1.1.0")
        self.assertEqual(set(notifications), {"a", "b"})
        payload["latest_stable"] = "1.0.0-rc1"
        await feed.async_refresh()
        self.assertEqual(feed.latest_version, "1.1.0")
        self.assertEqual(len(notifications), 2)
        payload["latest_stable"] = None
        await feed.async_refresh()
        self.assertEqual(feed.latest_version, "1.1.0")
        self.assertEqual(feed.last_remote_version, "1.1.0")
        unsub_a()
        unsub_b()
        self.assertEqual(timers, ["start", "stop"])


if __name__ == "__main__":
    unittest.main()
