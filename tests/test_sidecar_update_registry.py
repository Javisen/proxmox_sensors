"""Conservative cleanup of experimental update rows before sensor registration."""

import ast
from pathlib import Path
from types import SimpleNamespace
import unittest


PATH = Path(__file__).parents[1] / "custom_components/proxmox_sensors/sensor/__init__.py"
tree = ast.parse(PATH.read_text(encoding="utf-8"))
prepare = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
               and node.name == "_prepare_sidecar_update_sensor")


def row(entity_id, unique_id, owner="entry", device_id="node-device", **changes):
    values = dict(id=entity_id, entity_id=entity_id, unique_id=unique_id,
                  config_entry_id=owner, device_id=device_id, name=None,
                  icon=None, area_id=None, labels=set(), disabled_by=None,
                  hidden_by=None)
    values.update(changes)
    return SimpleNamespace(**values)


class Registry:
    def __init__(self, rows):
        self.rows = {item.entity_id: item for item in rows}
        self.removed = []
        self.updated = []

    def async_get_entity_id(self, domain, _platform, unique_id):
        return next((item.entity_id for item in self.rows.values()
                     if item.entity_id.startswith(domain + ".")
                     and item.unique_id == unique_id), None)

    def async_get(self, entity_id):
        return self.rows.get(entity_id)

    def async_remove(self, entity_id):
        self.removed.append(entity_id)
        del self.rows[entity_id]

    def async_update_entity(self, entity_id, **changes):
        self.updated.append((entity_id, changes))
        for key, value in changes.items():
            setattr(self.rows[entity_id], key, value)


class SidecarUpdateRegistryTests(unittest.TestCase):
    def run_prepare(self, rows):
        registry = Registry(rows)
        namespace = {
            "er": SimpleNamespace(async_get=lambda _hass: registry),
            "DOMAIN": "proxmox_sensors",
            "coordinator_pve_local_identity_context": lambda _coordinator: "scope",
            "local_entity_unique_id": lambda _context, _server_id, raw: f"pve_scope_{raw}",
            "_LOGGER": SimpleNamespace(warning=lambda *_args: None),
        }
        exec(compile(ast.fix_missing_locations(ast.Module(body=[prepare], type_ignores=[])),
                     str(PATH), "exec"), namespace)
        entry = SimpleNamespace(entry_id="entry", data={"server_id": "default"})
        coordinator = SimpleNamespace(config_entry=entry)
        ready = namespace["_prepare_sidecar_update_sensor"](
            None, entry, coordinator, "pve1", SimpleNamespace(id="node-device")
        )
        return ready, registry

    def test_exact_experimental_rows_are_removed_without_touching_status(self):
        status = row("sensor.1_node_pve1_sidecar_status",
                     "pve_scope_proxmox_node_pve1_sidecar_status")
        for old_id in ("update.1_node_pve1", "update.1_node_pve1_sidecar_update"):
            old = row(old_id, "pve_scope_proxmox_node_pve1_sidecar_update")
            ready, registry = self.run_prepare([status, old])
            self.assertTrue(ready)
            self.assertEqual(registry.removed, [old_id])
            self.assertIn(status.entity_id, registry.rows)
            self.assertEqual(registry.updated, [])

    def test_customized_or_foreign_experimental_rows_are_preserved(self):
        for changes in ({"name": "My update"}, {"owner": "other"},
                        {"device_id": "other-device"}):
            old = row("update.1_node_pve1_sidecar_update",
                      "pve_scope_proxmox_node_pve1_sidecar_update", **changes)
            ready, registry = self.run_prepare([old])
            self.assertTrue(ready)
            self.assertEqual(registry.removed, [])

    def test_sensor_collision_fails_closed_before_cleanup(self):
        old = row("update.1_node_pve1", "pve_scope_proxmox_node_pve1_sidecar_update")
        collision = row("sensor.1_node_pve1_sidecar_update", "unrelated")
        ready, registry = self.run_prepare([old, collision])
        self.assertFalse(ready)
        self.assertEqual(registry.removed, [])
        self.assertEqual(registry.updated, [])

    def test_existing_sensor_is_attached_to_node_without_changing_id(self):
        sensor = row("sensor.my_sidecar_update",
                     "pve_scope_proxmox_node_pve1_sidecar_update", device_id=None)
        ready, registry = self.run_prepare([sensor])
        self.assertTrue(ready)
        self.assertEqual(registry.updated, [(sensor.entity_id, {"device_id": "node-device"})])
        self.assertEqual(registry.removed, [])


if __name__ == "__main__":
    unittest.main()
