"""Register the real Sidecar Update sensor on Core 2026.5.0 and 2026.11.3.

Run with each isolated Core environment:
python -m pytest -q tests/ha/test_sidecar_update_ha.py
"""

import logging
from dataclasses import dataclass
from datetime import timedelta
from types import MappingProxyType, SimpleNamespace
from unittest.mock import Mock

import pytest
import pytest_asyncio
from homeassistant import config_entries, loader
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import EntityPlatform

from custom_components.proxmox_sensors.const import DOMAIN
from custom_components.proxmox_sensors.logic.pve_local_identity import (
    local_entity_unique_id,
    node_device_identifier,
    pve_local_identity_context,
)
from custom_components.proxmox_sensors.sensor.node import ProxmoxSidecarUpdateSensor
from custom_components.proxmox_sensors.sensor import _prepare_sidecar_update_sensor


@pytest_asyncio.fixture
async def hass(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    hass.config_entries = config_entries.ConfigEntries(hass, {})
    await hass.config_entries.async_initialize()
    loader.async_setup(hass)
    hass.config.skip_pip = True
    dr.async_setup(hass)
    await dr.async_load(hass, load_empty=True)
    await er.async_load(hass, load_empty=True)
    yield hass
    await hass.async_stop(force=True)


@dataclass
class Node:
    entry: config_entries.ConfigEntry
    coordinator: SimpleNamespace


def add_node(hass, node, identity_id, compatibility):
    entry = config_entries.ConfigEntry(
        data={
            "node": node,
            "platform_type": "PVE",
            "server_id": "default",
            "pve_local_identity_version": 1,
            "pve_identity_id": identity_id,
        },
        discovery_keys=MappingProxyType({}),
        domain=DOMAIN,
        minor_version=1,
        options={},
        source=config_entries.SOURCE_USER,
        subentries_data=(),
        title=f"Test {node}",
        unique_id=None,
        version=3,
    )
    hass.config_entries._entries[entry.entry_id] = entry
    context = pve_local_identity_context(entry)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, node_device_identifier(context, node))},
        name=f"1. Node: {node.capitalize()}",
    )
    registry = er.async_get(hass)
    status_uid = local_entity_unique_id(
        context, "default", f"proxmox_node_{node}_sidecar_status"
    )
    status_row = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        status_uid,
        config_entry=entry,
        device_id=device.id,
    )
    update_uid = local_entity_unique_id(
        context, "default", f"proxmox_node_{node}_sidecar_update"
    )
    old_row = registry.async_get_or_create(
        "update",
        DOMAIN,
        update_uid,
        suggested_object_id=f"1_node_{node}",
        config_entry=entry,
    )
    assert old_row.entity_id == f"update.1_node_{node}"
    coordinator = SimpleNamespace(
        hass=hass,
        config_entry=entry,
        data={"sidecar_compatibility": compatibility},
        last_update_success=True,
        async_add_listener=Mock(return_value=lambda: None),
    )
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {"coordinator": coordinator}
    return Node(entry, coordinator), old_row, status_row


@pytest.mark.asyncio
async def test_two_pve_nodes_register_real_sidecar_update_sensors(hass):
    first, first_old, first_status = add_node(
        hass,
        "pve1",
        "5ba7faf9-603d-40e2-9922-93dbc9d043b8",
        {"status": "compatible", "version": "1.0.0"},
    )
    second, second_old, second_status = add_node(
        hass,
        "pve2",
        "95af4901-4ad0-46fc-9f31-72f10d6247d4",
        {"status": "legacy_compatible", "version": None},
    )
    hass.data[DOMAIN]["_sidecar_release_feed"] = SimpleNamespace(
        latest_version="1.0.0",
        subscribe=lambda _callback: lambda: None,
    )
    registry = er.async_get(hass)
    registered = []

    for node, old_row, status_row in (
        (first, first_old, first_status),
        (second, second_old, second_status),
    ):
        async def setup_entry(hass, entry, async_add_entities):
            device = dr.async_get(hass).async_get(status_row.device_id)
            assert _prepare_sidecar_update_sensor(
                hass, entry, node.coordinator, entry.data["node"], device
            )
            async_add_entities([ProxmoxSidecarUpdateSensor(
                node.coordinator, entry.data["node"], device,
                hass.data[DOMAIN]["_sidecar_release_feed"],
            )])

        platform = EntityPlatform(
            hass=hass,
            logger=logging.getLogger(__name__),
            domain="sensor",
            platform_name=DOMAIN,
            platform=SimpleNamespace(async_setup_entry=setup_entry),
            scan_interval=timedelta(hours=1),
            entity_namespace=None,
        )
        assert await platform.async_setup_entry(node.entry)
        assert len(platform.entities) == 1
        entity_id, entity = next(iter(platform.entities.items()))
        assert entity_id == f"sensor.1_node_{node.entry.data['node']}_sidecar_update"
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.attributes["friendly_name"] == (
            f"1. Node: {node.entry.data['node'].capitalize()} Sidecar Update"
        )
        assert state.state == ("no" if node is first else "yes")
        assert state.attributes["installed_version"] == (
            "1.0.0" if node is first else "Legacy"
        )
        assert state.attributes["latest_version"] == "1.0.0"
        assert entity.entity_category is None
        row = registry.async_get(entity_id)
        assert row is not None and row.id != old_row.id
        assert registry.async_get(old_row.entity_id) is None
        assert row.config_entry_id == node.entry.entry_id
        assert row.device_id == status_row.device_id
        assert row.disabled_by is None and row.hidden_by is None
        assert row.entity_category is None
        assert (
            len(
                dr.async_entries_for_config_entry(
                    dr.async_get(hass), node.entry.entry_id
                )
            )
            == 1
        )
        assert (
            len(
                [
                    item
                    for item in er.async_entries_for_config_entry(
                        registry, node.entry.entry_id
                    )
                    if item.domain == "update"
                ]
            )
            == 0
        )
        registered.append((platform, entity_id, row.unique_id, row.device_id))

    assert registered[0][1:] != registered[1][1:]
    assert registered[0][2].endswith("proxmox_node_pve1_sidecar_update")
    assert registered[1][2].endswith("proxmox_node_pve2_sidecar_update")
    assert registered[0][3] != registered[1][3]
    for platform, *_ in registered:
        await platform.async_reset()
