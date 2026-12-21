"""Sidecar control ownership and legacy Registry migration regressions."""

import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
import uuid

import pytest

from custom_components.proxmox_sensors.config_flow import ProxmoxConfigFlow
from custom_components.proxmox_sensors.options_flow import ProxmoxOptionsFlow
from custom_components.proxmox_sensors.sidecar_owner import (
    CONTROL_KEY, async_migrate_legacy_owner, plan_legacy_owner_migration,
)
from custom_components.proxmox_sensors.update import async_setup_entry


def _secret():
    return base64.urlsafe_b64encode(bytes(range(32))).decode().rstrip("=")


def _enrollment(identity):
    return f"pes-sidecar://192.0.2.10:9444/{identity}?fp={'a' * 64}&code={'B' * 32}"


def _migration_case(*, customized=False, conflicting_owner=False, extra_entity=False):
    identity = str(uuid.uuid4())
    pve = SimpleNamespace(
        entry_id="existing-pve", data={"platform_type": "PVE", "host": "192.0.2.20"},
    )
    legacy = SimpleNamespace(
        entry_id="existing-control", data={
            "platform_type": "SIDECAR", "sidecar_control_id": identity,
            "sidecar_control_secret": _secret(), "host": "192.0.2.10",
            "sidecar_control_port": 9444, "sidecar_control_fingerprint": "a" * 64,
            "sidecar_control_ca_pem": "trusted-ca",
        },
    )
    entries = [pve, legacy]
    node = SimpleNamespace(id="node-device", via_device_id=None)
    old_device = SimpleNamespace(
        id="old-device", identifiers={("proxmox_sensors", f"sidecar_control_{identity}")},
        name_by_user="custom" if customized else None, area_id=None,
        labels=set(), disabled_by=None, via_device_id=None,
    )
    row = SimpleNamespace(
        entity_id="update.existing_sidecar", unique_id=f"sidecar_control_{identity}_update",
        config_entry_id="another-entry" if conflicting_owner else legacy.entry_id,
        device_id=old_device.id, disabled_by=None,
    )
    rows = {row.entity_id: row}
    if extra_entity:
        rows["sensor.extra"] = SimpleNamespace(entity_id="sensor.extra", device_id=old_device.id)
    def update_row(entity_id, **kwargs):
        for key, value in kwargs.items():
            setattr(rows[entity_id], key, value)
    entities = SimpleNamespace(
        async_get_entity_id=lambda *_: row.entity_id,
        async_get=lambda entity_id: rows.get(entity_id),
        async_update_entity=Mock(side_effect=update_row), entities=rows,
    )
    devices = SimpleNamespace(devices={node.id: node, old_device.id: old_device})
    def update_entry(entry, *, data):
        entry.data = data
    async def remove_entry(entry_id):
        entries[:] = [entry for entry in entries if entry.entry_id != entry_id]
    config = SimpleNamespace(
        async_entries=lambda _domain: entries,
        async_get_entry=lambda entry_id: next((e for e in entries if e.entry_id == entry_id), None),
        async_update_entry=Mock(side_effect=update_entry),
        async_unload=AsyncMock(return_value=True), async_reload=AsyncMock(return_value=True),
        async_remove=AsyncMock(side_effect=remove_entry),
    )
    hass = SimpleNamespace(
        config_entries=config, data={"proxmox_sensors": {}},
        states=SimpleNamespace(get=lambda entity_id: object() if entity_id == row.entity_id else None),
    )
    patches = (
        patch("custom_components.proxmox_sensors.sidecar_owner.sidecar_node_device", return_value=node),
        patch("custom_components.proxmox_sensors.sidecar_owner.device_for_entry_identifier", return_value=old_device),
        patch("custom_components.proxmox_sensors.sidecar_owner.er.async_get", return_value=entities),
        patch("custom_components.proxmox_sensors.sidecar_owner.dr.async_get", return_value=devices),
    )
    return hass, pve, legacy, row, entities, patches


@pytest.mark.asyncio
async def test_legacy_migration_moves_exact_registry_row_and_removes_extra_entry():
    hass, pve, legacy, row, entities, patches = _migration_case()
    old_unique_id, old_entity_id = row.unique_id, row.entity_id
    old_pve_data = dict(pve.data)
    with patches[0], patches[1], patches[2], patches[3]:
        plan = plan_legacy_owner_migration(hass, pve, legacy)
        await async_migrate_legacy_owner(hass, plan)
    assert pve.data[CONTROL_KEY]["id"] == legacy.data["sidecar_control_id"]
    assert pve.data[CONTROL_KEY]["secret"] == legacy.data["sidecar_control_secret"]
    assert all(pve.data[key] == value for key, value in old_pve_data.items())
    assert row.entity_id == old_entity_id and row.unique_id == old_unique_id
    assert row.config_entry_id == pve.entry_id and row.device_id == "node-device"
    assert row.disabled_by is None
    assert hass.config_entries.async_entries("proxmox_sensors") == [pve]
    hass.config_entries.async_remove.assert_awaited_once_with(legacy.entry_id)
    entities.async_update_entity.assert_called_once_with(
        old_entity_id, config_entry_id=pve.entry_id, device_id="node-device",
    )


@pytest.mark.asyncio
async def test_migration_restores_old_owner_if_pve_update_entity_does_not_load():
    hass, pve, legacy, row, entities, patches = _migration_case()
    original = dict(pve.data)
    hass.states.get = lambda _entity_id: None
    with patches[0], patches[1], patches[2], patches[3]:
        plan = plan_legacy_owner_migration(hass, pve, legacy)
        with pytest.raises(ValueError, match="did not load"):
            await async_migrate_legacy_owner(hass, plan)
    assert pve.data == original
    assert row.config_entry_id == legacy.entry_id and row.device_id == "old-device"
    assert legacy in hass.config_entries.async_entries("proxmox_sensors")
    hass.config_entries.async_remove.assert_not_awaited()
    assert hass.data["proxmox_sensors"]["_sidecar_owner_handoff"] == {}


@pytest.mark.parametrize("conflict", ["customized", "owner", "extra_entity"])
def test_legacy_migration_conflicts_cause_zero_mutations(conflict):
    hass, pve, legacy, row, entities, patches = _migration_case(
        customized=conflict == "customized", conflicting_owner=conflict == "owner",
        extra_entity=conflict == "extra_entity",
    )
    with patches[0], patches[1], patches[2], patches[3]:
        with pytest.raises(ValueError):
            plan_legacy_owner_migration(hass, pve, legacy)
    hass.config_entries.async_update_entry.assert_not_called()
    hass.config_entries.async_unload.assert_not_awaited()
    hass.config_entries.async_remove.assert_not_awaited()
    entities.async_update_entity.assert_not_called()


@pytest.mark.asyncio
async def test_pairing_in_existing_pve_entry_creates_no_config_entry():
    identity = str(uuid.uuid4())
    entry = SimpleNamespace(entry_id="existing-pve", data={"platform_type": "PVE", "host": "192.0.2.20"})
    def update_entry(target, *, data):
        target.data = data
    config = SimpleNamespace(
        async_entries=lambda _domain: [entry],
        async_get_entry=lambda entry_id: entry if entry_id == entry.entry_id else None,
        async_update_entry=Mock(side_effect=update_entry),
        async_reload=AsyncMock(return_value=True),
        flow=SimpleNamespace(async_init=AsyncMock()),
    )
    flow = SimpleNamespace(
        config_entry=entry, hass=SimpleNamespace(config_entries=config),
        async_create_entry=lambda **kwargs: kwargs,
        async_show_form=lambda **kwargs: kwargs,
    )
    client = Mock()
    client.return_value.async_trust = AsyncMock(return_value="trusted-ca")
    client.return_value.async_pair = AsyncMock(return_value=_secret())
    with patch("custom_components.proxmox_sensors.options_flow.sidecar_node_device", return_value=object()), \
         patch("custom_components.proxmox_sensors.options_flow.SidecarControlClient", client):
        await ProxmoxOptionsFlow.async_step_pair_sidecar(flow, {"enrollment": _enrollment(identity)})
    assert entry.data[CONTROL_KEY]["id"] == identity
    assert entry.data[CONTROL_KEY]["secret"] == _secret()
    assert entry.data["host"] == "192.0.2.20"
    config.flow.async_init.assert_not_awaited()
    config.async_reload.assert_awaited_once_with(entry.entry_id)


@pytest.mark.asyncio
async def test_cluster_pairing_selects_existing_pve_owner_without_duplicate_entry():
    identity = str(uuid.uuid4())
    cluster = SimpleNamespace(entry_id="cluster", data={"platform_type": "CLUSTER"})
    pve = SimpleNamespace(entry_id="pve", data={"platform_type": "PVE", "host": "192.0.2.20"})
    entries = [cluster, pve]
    def update_entry(target, *, data):
        target.data = data
    config = SimpleNamespace(
        async_entries=lambda _domain: entries,
        async_get_entry=lambda entry_id: next((e for e in entries if e.entry_id == entry_id), None),
        async_update_entry=Mock(side_effect=update_entry),
        async_reload=AsyncMock(return_value=True),
        flow=SimpleNamespace(async_init=AsyncMock()),
    )
    flow = SimpleNamespace(
        config_entry=cluster, hass=SimpleNamespace(config_entries=config),
        _sidecar_node_choices=lambda: {pve.entry_id: "node_a"},
        async_create_entry=lambda **kwargs: kwargs,
        async_show_form=lambda **kwargs: kwargs,
    )
    client = Mock()
    client.return_value.async_trust = AsyncMock(return_value="trusted-ca")
    client.return_value.async_pair = AsyncMock(return_value=_secret())
    with patch("custom_components.proxmox_sensors.options_flow.sidecar_node_device", return_value=object()), \
         patch("custom_components.proxmox_sensors.options_flow.SidecarControlClient", client):
        await ProxmoxOptionsFlow.async_step_pair_sidecar(flow, {
            "enrollment": _enrollment(identity), "sidecar_node_entry_id": pve.entry_id,
        })
    assert pve.data[CONTROL_KEY]["id"] == identity
    assert cluster.data == {"platform_type": "CLUSTER"}
    assert entries == [cluster, pve]
    config.flow.async_init.assert_not_awaited()
    config.async_reload.assert_awaited_once_with(pve.entry_id)


@pytest.mark.asyncio
async def test_new_independent_control_entry_is_rejected():
    flow = SimpleNamespace(async_abort=lambda **kwargs: kwargs)
    result = await ProxmoxConfigFlow.async_step_sidecar_control(flow, {"enrollment": "unused"})
    assert result["reason"] == "sidecar_use_node_options"


@pytest.mark.asyncio
async def test_pve_update_platform_uses_existing_node_without_new_device():
    identity = str(uuid.uuid4())
    node = SimpleNamespace(id="node-device")
    entry = SimpleNamespace(
        entry_id="existing-pve", data={"platform_type": "PVE", CONTROL_KEY: {
            "id": identity, "host": "192.0.2.10", "port": 9444,
            "fingerprint": "a" * 64, "secret": _secret(), "ca_pem": "trusted-ca",
        }},
    )
    hass = SimpleNamespace(
        data={"proxmox_sensors": {}},
        config_entries=SimpleNamespace(async_entries=lambda _domain: [entry]),
    )
    added = Mock()
    with patch("custom_components.proxmox_sensors.update.sidecar_node_device", return_value=node), \
         patch("custom_components.proxmox_sensors.sidecar_control.SidecarControlClient"), \
         patch("custom_components.proxmox_sensors.sidecar_releases.SidecarReleaseFeed"):
        await async_setup_entry(hass, entry, added)
    entity = added.call_args.args[0][0]
    assert entity.unique_id == f"sidecar_control_{identity}_update"
    assert entity.device_entry is node
    assert entity.device_info is None
    assert added.call_args.kwargs["update_before_add"] is True


@pytest.mark.asyncio
async def test_exact_unloaded_legacy_handoff_loads_one_pve_update_entity():
    identity = str(uuid.uuid4())
    pve = SimpleNamespace(entry_id="existing-pve", data={
        "platform_type": "PVE", CONTROL_KEY: {
            "id": identity, "host": "192.0.2.10", "fingerprint": "a" * 64,
            "secret": _secret(), "port": 9444, "ca_pem": "trusted-ca",
        },
    })
    old = SimpleNamespace(entry_id="old-entry", data={
        "platform_type": "SIDECAR", "sidecar_control_id": identity,
    })
    entries = [pve, old]
    hass = SimpleNamespace(
        data={"proxmox_sensors": {"_sidecar_owner_handoff": {
            identity: (old.entry_id, pve.entry_id),
        }}},
        config_entries=SimpleNamespace(
            async_entries=lambda _domain: entries,
            async_get_entry=lambda entry_id: next((e for e in entries if e.entry_id == entry_id), None),
        ),
    )
    added = Mock()
    with patch("custom_components.proxmox_sensors.update.sidecar_node_device", return_value=SimpleNamespace(id="node")), \
         patch("custom_components.proxmox_sensors.sidecar_control.SidecarControlClient"), \
         patch("custom_components.proxmox_sensors.sidecar_releases.SidecarReleaseFeed"):
        await async_setup_entry(hass, pve, added)
        assert added.call_count == 1
        hass.data["proxmox_sensors"]["_sidecar_owner_handoff"].clear()
        added.reset_mock()
        await async_setup_entry(hass, pve, added)
    added.assert_not_called()


def test_duplicate_sidecar_uuid_blocks_legacy_migration_without_registry_writes():
    hass, pve, legacy, _row, entities, patches = _migration_case()
    another = SimpleNamespace(
        entry_id="other-pve", data={"platform_type": "PVE", CONTROL_KEY: {
            "id": legacy.data["sidecar_control_id"],
        }},
    )
    original_entries = hass.config_entries.async_entries
    hass.config_entries.async_entries = lambda domain: [*original_entries(domain), another]
    with patches[0], patches[1], patches[2], patches[3]:
        with pytest.raises(ValueError, match="already owned"):
            plan_legacy_owner_migration(hass, pve, legacy)
    hass.config_entries.async_update_entry.assert_not_called()
    entities.async_update_entity.assert_not_called()
