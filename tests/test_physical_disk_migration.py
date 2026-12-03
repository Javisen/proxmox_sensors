"""Physical disk migration against real Home Assistant registries and SQLite."""

import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import timedelta
from types import MappingProxyType, SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs, urlsplit

import pytest
import pytest_asyncio
from homeassistant import config_entries, loader
from homeassistant.components import recorder
from homeassistant.components.recorder.db_schema import (
    StateAttributes,
    States,
    StatesMeta,
    Statistics,
    StatisticsMeta,
)
from homeassistant.components.recorder.history import get_last_state_changes
from homeassistant.components.recorder.tasks import PurgeTask, SynchronizeTask
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import recorder as recorder_helper
from homeassistant.helpers.entity_platform import EntityPlatform
from homeassistant.util.dt import utcnow
from requests import Response

from custom_components.proxmox_sensors.api import ProxmoxClient
from custom_components.proxmox_sensors.const import DOMAIN
from custom_components.proxmox_sensors.logic import physical_disk_history
from custom_components.proxmox_sensors.logic.physical_disks import (
    BINDINGS_KEY,
    capacity_unique_id,
    legacy_capacity_unique_id,
    plan_disks,
    smart_identity_matches,
)
from custom_components.proxmox_sensors.logic.physical_registry import (
    async_reconcile_physical_registry,
)
from custom_components.proxmox_sensors.logic.pve_local_identity import (
    disks_group_identifier,
    node_device_identifier,
    pve_local_identity_context,
)
from custom_components.proxmox_sensors.sensor import async_setup_entry
from custom_components.proxmox_sensors.sensor.disks import ProxmoxDiskSensor
from custom_components.proxmox_sensors.sensor.node import ProxmoxSidecarUpdateSensor
from custom_components.proxmox_sensors.sidecar_releases import SidecarReleaseFeed

NODE = "pve"
PATH = "/dev/sda"
SERIAL = "fixture-disk-A"
DISK = {"serial": SERIAL, "type": "ssd", "model": "Fixture SSD", "size": 128035676160}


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
    recorder_helper.get_instance.cache_clear()


async def start_recorder(hass, *, start_hass=True, **settings):
    recorder_helper.async_initialize_recorder(hass)
    assert await asyncio.wait_for(
        recorder.async_setup(hass, recorder.CONFIG_SCHEMA({"recorder": settings})),
        5,
    )
    instance = recorder.get_instance(hass)
    if start_hass:
        await hass.async_start()
        await asyncio.wait_for(instance.async_recorder_ready.wait(), 5)
    return instance


def add_entry(hass, *, identity=True):
    identity_data = (
        {
            "pve_local_identity_version": 1,
            "pve_identity_id": "5ba7faf9-603d-40e2-9922-93dbc9d043b8",
        }
        if identity
        else {}
    )
    entry = config_entries.ConfigEntry(
        data={
            **identity_data,
            "node": NODE,
            "enable_lm_sensors": False,
            "enable_storage_list": False,
            "enable_nodes_list": False,
            "enable_backup_progress": False,
        },
        discovery_keys=MappingProxyType({}),
        domain=DOMAIN,
        minor_version=1,
        options={},
        source=config_entries.SOURCE_USER,
        subentries_data=(),
        title="Test PVE",
        unique_id=None,
        version=1,
    )
    hass.config_entries._entries[entry.entry_id] = entry
    return entry


@dataclass
class Scenario:
    hass: HomeAssistant
    entry: config_entries.ConfigEntry
    coordinator: SimpleNamespace
    registry: er.EntityRegistry
    devices: dr.DeviceRegistry
    group_id: str

    def legacy(self, path=PATH, *, device_id=None, disabled_by=None):
        context = pve_local_identity_context(self.entry)
        row = self.registry.async_get_or_create(
            "sensor",
            DOMAIN,
            legacy_capacity_unique_id(context, "default", NODE, path),
            suggested_object_id=f"legacy_{path.rsplit('/', 1)[-1]}",
            config_entry=self.entry,
            device_id=device_id or self.group_id,
            disabled_by=disabled_by,
        )
        return self.registry.async_update_entity(row.entity_id, name="My capacity")

    def record(self, row, serial=SERIAL):
        self.hass.states.async_set(row.entity_id, "119.24", {"Serial": serial})

    def restore(self, row):
        row.write_unavailable_state(self.hass)

    async def reconcile(self):
        return await async_reconcile_physical_registry(
            self.hass,
            self.entry,
            self.coordinator,
            NODE,
            True,
        )

    def snapshot(self):
        return (
            tuple(self.registry.entities.values()),
            tuple(dr.async_entries_for_config_entry(self.devices, self.entry.entry_id)),
            self.entry.data,
        )

    async def assert_deferred(self, reason, caplog):
        before = self.snapshot()
        identities, _ = await self.reconcile()
        assert identities == {}
        assert self.snapshot() == before
        assert reason in caplog.text


@pytest.fixture
def scenario(hass, request):
    entry = add_entry(hass, identity=getattr(request, "param", True))
    devices = dr.async_get(hass)
    group = devices.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={
            (DOMAIN, disks_group_identifier(pve_local_identity_context(entry), NODE))
        },
        name="2. Disks",
    )
    data = {
        "_cleanup_confirmed": {"node_disks": True},
        "disks": {PATH: dict(DISK)},
        "node": {"cpu": 0.1},
    }
    coordinator = SimpleNamespace(
        hass=hass,
        config_entry=entry,
        data=data,
        last_update_success=True,
        async_add_listener=Mock(return_value=lambda: None),
    )
    hass.data[DOMAIN] = {entry.entry_id: {"coordinator": coordinator}}
    return Scenario(hass, entry, coordinator, er.async_get(hass), devices, group.id)


@pytest.mark.asyncio
async def test_runtime_migrates_and_second_setup_is_idempotent(scenario):
    row = scenario.legacy()
    scenario.record(row)
    ids, _ = await scenario.reconcile()
    updated = scenario.registry.async_get(row.entity_id)
    assert updated.unique_id == capacity_unique_id(ids[PATH])
    assert (updated.id, updated.name, updated.config_entry_id) == (
        row.id,
        row.name,
        row.config_entry_id,
    )
    after = scenario.snapshot()
    assert (await scenario.reconcile())[0] == ids
    assert scenario.snapshot() == after

    # V2 follows hardware through a path change, with the same registry row.
    scenario.coordinator.data["disks"]["/dev/sdb"] = scenario.coordinator.data[
        "disks"
    ].pop(PATH)
    assert (await scenario.reconcile())[0] == {"/dev/sdb": ids[PATH]}
    assert scenario.registry.async_get(row.entity_id).id == row.id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario", [True, False], indirect=True, ids=["uuid", "legacy-ulid"]
)
async def test_sensor_setup_recovers_from_real_recorder_and_preserves_history(scenario):
    instance = await start_recorder(scenario.hass)
    row = scenario.legacy()
    scenario.record(row)
    scenario.hass.states.async_set(row.entity_id, "unavailable")
    scenario.restore(row)

    data = scenario.coordinator.data
    scope = (
        pve_local_identity_context(scenario.entry).identity_id
        or scenario.entry.entry_id
    )
    data["physical_disk_ids"], _ = plan_disks(scope, data["disks"], {})
    entities = []
    await async_setup_entry(scenario.hass, scenario.entry, entities.extend)
    capacity_entities = [
        entity for entity in entities if type(entity) is ProxmoxDiskSensor
    ]
    assert len(capacity_entities) == 1
    capacity = capacity_entities[0]
    assert capacity.native_value == 119.24
    assert capacity.extra_state_attributes["Serial"] == SERIAL
    assert scenario.registry.async_get(row.entity_id).unique_id == capacity.unique_id
    assert scenario.registry.async_get(row.entity_id).name == row.name

    history = await instance.async_add_executor_job(
        get_last_state_changes,
        scenario.hass,
        3,
        row.entity_id,
    )
    assert any(
        state.state == "119.24" and state.attributes["Serial"] == SERIAL
        for state in history[row.entity_id]
    )

    # Compare the normal PVE sensor setup with physical disks enabled and disabled.
    other_sensors = [
        (type(entity), entity.unique_id)
        for entity in entities
        if not isinstance(entity, ProxmoxDiskSensor)
    ]
    assert any(
        sensor_type.__name__ == "ProxmoxSidecarStatusSensor"
        for sensor_type, _ in other_sensors
    )
    assert any("cpu" in unique_id.lower() for _, unique_id in other_sensors)
    scenario.hass.config_entries.async_update_entry(
        scenario.entry,
        options={"enable_physical_disks": False},
    )
    entities.clear()
    await async_setup_entry(scenario.hass, scenario.entry, entities.extend)
    assert [(type(entity), entity.unique_id) for entity in entities] == other_sensors


async def simulate_sidecar_recovery(scenario, monkeypatch):
    """Provide restored startup states independently of the simulated HTTP fault."""
    instance = await start_recorder(scenario.hass, purge_keep_days=30)
    observed_at = utcnow() - timedelta(days=14)
    inventory = scenario.coordinator.data["disks"]
    inventory.clear()
    rows = {}
    with monkeypatch.context() as clock:
        clock.setattr(er, "utcnow", lambda: observed_at - timedelta(days=1))
        for index, path in enumerate(("/dev/sda", "/dev/sdb", "/dev/sdc"), start=1):
            inventory[path] = {
                **DISK,
                "serial": f"fixture-history-{index}",
                "wwn": f"0x500000000000000{index}",
            }
            row = scenario.legacy(path)
            rows[path] = scenario.registry.async_update_entity_options(
                row.entity_id, "sensor", {"display_precision": 3}
            )

    for path, row in rows.items():
        scenario.hass.states.async_set(
            row.entity_id,
            "119.24",
            {"Serial": inventory[path]["serial"]},
            timestamp=observed_at.timestamp(),
        )
    committed = scenario.hass.loop.create_future()
    instance.queue_task(SynchronizeTask(committed))
    await asyncio.wait_for(committed, 5)
    upgraded = False

    def fake_get(url, *, timeout):
        target = urlsplit(url)
        assert target.hostname == "sidecar.invalid"
        assert target.path == "/smart-disk"
        query = parse_qs(target.query)
        assert query["protect"] == ["0"]
        disk = inventory[query["path"][0]]
        response = Response()
        response.url = url
        response.status_code = 200 if upgraded else 404
        response._content = json.dumps(
            {"status": "ok", "data": {"serial": disk["serial"], "wwn": disk["wwn"]}}
            if upgraded
            else {"error": "Not found"}
        ).encode()
        return response

    monkeypatch.setattr("custom_components.proxmox_sensors.api.requests.get", fake_get)
    client = ProxmoxClient("sidecar.invalid", "fixture")
    for path in rows:
        assert await client.get_smart_disk_http(scenario.hass, NODE, path, False) == {
            "status": "error"
        }
    for row in rows.values():
        scenario.restore(row)
        state = scenario.hass.states.get(row.entity_id)
        assert state.state == "unavailable"
        assert state.attributes.get("restored") is True
        assert "Serial" not in state.attributes

    upgraded = True
    context = pve_local_identity_context(scenario.entry)
    identities, _ = plan_disks(context.identity_id, inventory, {})
    coordinator_data = scenario.coordinator.data
    coordinator_data["physical_disk_ids"] = identities
    coordinator_data["physical_smart"] = {}
    for path, identifier in identities.items():
        response = await client.get_smart_disk_http(
            scenario.hass, NODE, path, False, raise_errors=True
        )
        assert response["status"] == "ok"
        assert smart_identity_matches(inventory[path], response["data"], inventory)
        coordinator_data["physical_smart"][identifier] = response
    return instance, rows, identities


@pytest.mark.asyncio
async def test_sidecar_recovery_migrates_three_disks_from_retained_history(
    scenario, monkeypatch
):
    instance, rows, identities = await simulate_sidecar_recovery(scenario, monkeypatch)
    scenario.coordinator.data["sidecar_compatibility"] = {
        "status": "compatible",
        "version": "5.2.4",
    }
    # Keep the upstream release feed deterministic and offline.
    monkeypatch.setattr(SidecarReleaseFeed, "async_refresh", AsyncMock())

    async def setup_selected(hass, entry, add_entities):
        def add_selected(entities):
            add_entities(
                [
                    entity
                    for entity in entities
                    if type(entity) in (ProxmoxDiskSensor, ProxmoxSidecarUpdateSensor)
                ]
            )

        await async_setup_entry(hass, entry, add_selected)

    platform = EntityPlatform(
        hass=scenario.hass,
        logger=logging.getLogger(__name__),
        domain="sensor",
        platform_name=DOMAIN,
        platform=SimpleNamespace(async_setup_entry=setup_selected),
        scan_interval=timedelta(seconds=30),
        entity_namespace=None,
    )
    context = pve_local_identity_context(scenario.entry)
    node_identifier = (DOMAIN, node_device_identifier(context, NODE))

    device_ids = {}
    for _ in range(2):
        assert await platform.async_setup_entry(scenario.entry)
        assert {
            entity.entity_id
            for entity in platform.entities.values()
            if type(entity) is ProxmoxDiskSensor
        } == {row.entity_id for row in rows.values()}
        node_devices = [
            device
            for device in dr.async_entries_for_config_entry(
                scenario.devices, scenario.entry.entry_id
            )
            if node_identifier in device.identifiers
        ]
        updates = [
            entity
            for entity in platform.entities.values()
            if type(entity) is ProxmoxSidecarUpdateSensor
        ]
        assert len(node_devices) == len(updates) == 1
        assert scenario.registry.async_get(updates[0].entity_id).device_id == (
            node_devices[0].id
        )

        for path, row in rows.items():
            state = scenario.hass.states.get(row.entity_id)
            serial = scenario.coordinator.data["disks"][path]["serial"]
            assert float(state.state) == 119.24
            assert (
                state.attributes["Serial"] == state.attributes["SMART Serial"] == serial
            )
            migrated = scenario.registry.async_get(row.entity_id)
            assert migrated.id == row.id
            assert migrated.config_entry_id == row.config_entry_id
            assert migrated.unique_id == capacity_unique_id(identities[path])
            assert migrated.name == row.name
            assert migrated.options["sensor"]["display_precision"] == 3
            disk_device = scenario.devices.async_get(migrated.device_id)
            assert disk_device.via_device_id == node_devices[0].id
            assert (DOMAIN, identities[path]) in disk_device.identifiers
            assert disk_device.id == device_ids.setdefault(path, disk_device.id)
        assert len(set(device_ids.values())) == len(rows)
        await platform.async_reset()

    for path, row in rows.items():
        history = await instance.async_add_executor_job(
            get_last_state_changes, scenario.hass, 20, row.entity_id
        )
        assert any(
            state.last_updated < utcnow() - timedelta(days=7)
            and state.attributes.get("Serial")
            == scenario.coordinator.data["disks"][path]["serial"]
            for state in history[row.entity_id]
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["missing", "disabled", "excluded", "empty", "error"])
async def test_recorder_missing_or_unusable(scenario, mode, caplog, monkeypatch):
    if mode != "missing":
        settings = {"exclude": {"domains": ["sensor"]}} if mode == "excluded" else {}
        instance = await start_recorder(scenario.hass, **settings)
        if mode == "disabled":
            instance.set_enable(False)
        if mode == "error":
            monkeypatch.setattr(
                physical_disk_history, "_read_serials", Mock(side_effect=OSError)
            )
    scenario.restore(scenario.legacy())
    reason = "cannot be proved" if mode == "empty" else "Recorder is unavailable"
    await scenario.assert_deferred(reason, caplog)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("observations", "reason"),
    [
        ([SERIAL, "fixture-disk-B"], "conflicting serials"),
        (["fixture-disk-B", SERIAL], "conflicting serials"),
        ([SERIAL, None], "Latest legacy disk observation lacks a serial"),
        (["fixture-disk-B"], "cannot be proved"),
    ],
)
async def test_history_conflicts_or_disk_replacement(
    scenario, observations, reason, caplog
):
    await start_recorder(scenario.hass)
    row = scenario.legacy()
    for serial in observations:
        scenario.record(row, serial)
    scenario.restore(row)
    await scenario.assert_deferred(reason, caplog)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    ["legacy_path", "serial", "wwn", "unconfirmed", "device", "target", "target_owner"],
)
async def test_inventory_and_registry_conflicts(scenario, case, caplog):
    data = scenario.coordinator.data
    options = {}
    if case == "legacy_path":
        data["disks"]["/dev/sdb"] = data["disks"].pop(PATH)
        reason = "no unique inventory path"
    elif case == "serial":
        data["disks"]["/dev/sdb"] = dict(DISK)
        reason = "Duplicate disk serial"
    elif case == "wwn":
        data["disks"][PATH]["wwn"] = "0x5000000000000001"
        data["disks"]["/dev/sdb"] = {"wwn": data["disks"][PATH]["wwn"]}
        reason = "Shared disk WWN lacks a unique serial"
    elif case == "unconfirmed":
        data["_cleanup_confirmed"]["node_disks"] = False
        reason = "inventory is unconfirmed"
    elif case == "device":
        other = scenario.devices.async_get_or_create(
            config_entry_id=scenario.entry.entry_id,
            identifiers={(DOMAIN, "another_device")},
        )
        options["device_id"] = other.id
        reason = "belongs to another device"
    else:
        ids, _ = plan_disks(
            pve_local_identity_context(scenario.entry).identity_id, data["disks"], {}
        )
        owner = add_entry(scenario.hass) if case == "target_owner" else scenario.entry
        scenario.registry.async_get_or_create(
            "sensor",
            DOMAIN,
            capacity_unique_id(ids[PATH]),
            config_entry=owner,
        )
        reason = (
            "belongs to another entry"
            if case == "target_owner"
            else "target already exists"
        )
    scenario.record(scenario.legacy(**options))
    await scenario.assert_deferred(reason, caplog)


@pytest.mark.asyncio
async def test_shared_wwn_with_unique_serials_keeps_v2_disks_distinct(scenario):
    scenario.coordinator.data["disks"][PATH]["wwn"] = "0x5000000000000001"
    scenario.coordinator.data["disks"]["/dev/sdb"] = {
        **scenario.coordinator.data["disks"][PATH],
        "serial": "fixture-disk-B",
    }
    scenario.record(scenario.legacy())
    identities, _ = await scenario.reconcile()
    assert len(set(identities.values())) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("reuse", ["rename", "recreate", "owner"])
async def test_history_before_current_registry_ownership_is_rejected(
    scenario, reuse, caplog
):
    await start_recorder(scenario.hass)
    row = scenario.legacy()
    scenario.record(row)
    original_entity_id = row.entity_id
    if reuse in {"rename", "recreate"}:
        scenario.hass.states.async_remove(original_entity_id)
    if reuse == "rename":
        renamed = scenario.registry.async_update_entity(
            row.entity_id, new_entity_id="sensor.renamed"
        )
        row = scenario.registry.async_update_entity(
            renamed.entity_id, new_entity_id=row.entity_id
        )
    elif reuse == "recreate":
        scenario.registry.async_remove(row.entity_id)
        row = scenario.legacy()
        assert row.entity_id == original_entity_id
    else:
        other = add_entry(scenario.hass)
        scenario.registry.async_update_entity(
            row.entity_id, config_entry_id=other.entry_id
        )
        row = scenario.registry.async_update_entity(
            row.entity_id, config_entry_id=scenario.entry.entry_id
        )
    scenario.restore(row)
    await scenario.assert_deferred("cannot be proved", caplog)


@pytest.mark.asyncio
async def test_disabled_entity_preserves_disabled_state_with_post_change_evidence(
    scenario,
):
    await start_recorder(scenario.hass)
    row = scenario.legacy(disabled_by=er.RegistryEntryDisabler.USER)
    scenario.record(row)
    # Disabled entities may have no runtime state. Use a recorded unavailable transition.
    scenario.hass.states.async_set(row.entity_id, "unavailable")
    ids, _ = await scenario.reconcile()
    migrated = scenario.registry.async_get(row.entity_id)
    assert migrated.unique_id == capacity_unique_id(ids[PATH])
    assert migrated.disabled_by is er.RegistryEntryDisabler.USER


@pytest.mark.asyncio
@pytest.mark.parametrize("old_device", [False, True])
async def test_rollback_after_second_row_update_fails(
    scenario, monkeypatch, old_device
):
    scenario.coordinator.data["disks"]["/dev/sdb"] = {
        **DISK,
        "serial": "fixture-disk-B",
    }
    first, second = scenario.legacy(), scenario.legacy("/dev/sdb")
    scenario.record(first)
    scenario.record(second, "fixture-disk-B")
    if old_device:
        scope = pve_local_identity_context(scenario.entry).identity_id
        identities, _ = plan_disks(scope, scenario.coordinator.data["disks"], {})
        scenario.devices.async_get_or_create(
            config_entry_id=scenario.entry.entry_id,
            identifiers={(DOMAIN, identities[PATH])},
            name="Existing disk device",
        )
    devices_before = dr.async_entries_for_config_entry(
        scenario.devices, scenario.entry.entry_id
    )
    update = scenario.registry.async_update_entity

    def fail_second(entity_id, **changes):
        if entity_id == second.entity_id:
            raise RuntimeError("injected update failure")
        return update(entity_id, **changes)

    monkeypatch.setattr(scenario.registry, "async_update_entity", fail_second)
    with pytest.raises(RuntimeError, match="injected update failure"):
        await scenario.reconcile()
    for old in (first, second):
        current = scenario.registry.async_get(old.entity_id)
        assert (current.id, current.unique_id, current.device_id, current.name) == (
            old.id,
            old.unique_id,
            old.device_id,
            old.name,
        )
    devices = dr.async_entries_for_config_entry(
        scenario.devices, scenario.entry.entry_id
    )
    assert devices == devices_before
    assert BINDINGS_KEY not in scenario.entry.data


@pytest.mark.asyncio
async def test_history_limit(scenario, monkeypatch, caplog):
    await start_recorder(scenario.hass)
    monkeypatch.setattr(physical_disk_history, "_PAGE_SIZE", 2)
    monkeypatch.setattr(physical_disk_history, "_MAX_PAGES", 1)
    row = scenario.legacy()
    for value in ("119.21", "119.22", "119.23", "119.24"):
        scenario.hass.states.async_set(row.entity_id, value, {"Serial": SERIAL})
    scenario.restore(row)
    await scenario.assert_deferred("exceeds the safe query limit", caplog)


@pytest.mark.asyncio
async def test_registry_change_during_recorder_read_defers(
    scenario, monkeypatch, caplog
):
    instance = await start_recorder(scenario.hass)
    row = scenario.legacy()
    scenario.record(row)
    scenario.restore(row)
    before = dict(scenario.entry.data)

    async def change_registry(*_):
        scenario.registry.async_update_entity(
            row.entity_id, name="Changed during query"
        )
        return {row.entity_id: SERIAL}

    monkeypatch.setattr(
        instance, "async_add_executor_job", AsyncMock(side_effect=change_registry)
    )
    assert (await scenario.reconcile())[0] == {}
    assert "ownership or state changed" in caplog.text
    assert scenario.registry.async_get(row.entity_id).name == "Changed during query"
    assert scenario.registry.async_get(row.entity_id).unique_id == row.unique_id
    assert scenario.entry.data == before


@pytest.mark.asyncio
@pytest.mark.parametrize("queued_conflict", [False, True])
async def test_recorder_before_home_assistant_started(
    scenario, queued_conflict, caplog
):
    instance = await start_recorder(scenario.hass, start_hass=False)
    row = scenario.legacy()

    def seed_previous_run():
        with recorder_helper.session_scope(hass=scenario.hass) as session:
            metadata = StatesMeta(entity_id=row.entity_id)
            attributes = StateAttributes(shared_attrs='{"Serial":"fixture-disk-A"}')
            session.add(
                States(
                    states_meta_rel=metadata,
                    state_attributes=attributes,
                    state="119.24",
                    last_updated_ts=utcnow().timestamp(),
                )
            )

    await instance.async_add_executor_job(seed_previous_run)
    inspect_queue = getattr(instance, "async_get_queued_states", None)
    if inspect_queue is not None:
        assert inspect_queue([row.entity_id]) == {}
    if queued_conflict:
        scenario.record(row, "fixture-disk-B")
    scenario.restore(row)

    if inspect_queue is None:
        await scenario.assert_deferred("retry after startup", caplog)
        await scenario.hass.async_start()
        await asyncio.wait_for(instance.async_recorder_ready.wait(), 5)
        if queued_conflict:
            await scenario.assert_deferred(
                "history contains conflicting serials", caplog
            )
            return
    elif queued_conflict:
        await scenario.assert_deferred("uncommitted startup observations", caplog)
        return

    if not queued_conflict:
        ids, _ = await scenario.reconcile()
        assert scenario.registry.async_get(
            row.entity_id
        ).unique_id == capacity_unique_id(ids[PATH])


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", [False], indirect=True)
async def test_existing_noncanonical_capacity_target_blocks_legacy_migration(
    scenario, caplog
):
    row = scenario.legacy()
    scenario.record(row)
    identities, _ = plan_disks(
        scenario.entry.entry_id, scenario.coordinator.data["disks"], {}
    )
    previous_uid = f"{identities[PATH]}_capacity"
    assert previous_uid != capacity_unique_id(identities[PATH])
    scenario.registry.async_get_or_create(
        "sensor", DOMAIN, previous_uid, config_entry=scenario.entry
    )
    await scenario.assert_deferred("target already exists", caplog)


@pytest.mark.asyncio
async def test_disabling_entity_after_last_observation_defers_history(scenario, caplog):
    await start_recorder(scenario.hass)
    row = scenario.legacy()
    scenario.record(row)
    scenario.registry.async_update_entity(
        row.entity_id, disabled_by=er.RegistryEntryDisabler.USER
    )
    scenario.hass.states.async_remove(row.entity_id)
    await scenario.assert_deferred(
        "Latest legacy disk observation lacks a serial", caplog
    )


def seed_history(hass, samples):
    """Seed synthetic measurements using Recorder's executor."""
    with recorder_helper.session_scope(hass=hass) as session:
        for entity_id, timestamp, count, oldest_conflict in samples:
            metadata = StatesMeta(entity_id=entity_id)
            attributes = StateAttributes(shared_attrs='{"Serial":"fixture-disk-A"}')
            session.add_all(
                States(
                    states_meta_rel=metadata,
                    state_attributes=attributes,
                    state="119.24",
                    last_updated_ts=timestamp - (index // 3),
                )
                for index in range(count)
            )
            if oldest_conflict:
                session.add(
                    States(
                        states_meta_rel=metadata,
                        state_attributes=StateAttributes(
                            shared_attrs='{"Serial":"fixture-disk-B"}'
                        ),
                        state="119.24",
                        last_updated_ts=timestamp - count,
                    )
                )


@pytest.mark.asyncio
@pytest.mark.parametrize("conflict", [False, True])
async def test_retained_history_older_than_a_week_spans_multiple_pages(
    scenario, monkeypatch, caplog, conflict
):
    instance = await start_recorder(scenario.hass, purge_keep_days=30)
    observation = utcnow() - timedelta(days=14)
    with monkeypatch.context() as clock:
        clock.setattr(er, "utcnow", lambda: observation - timedelta(days=1))
        row = scenario.legacy(disabled_by=er.RegistryEntryDisabler.USER)

    # Equal timestamps straddle page boundaries. A conflict beyond the first
    # 1,024 observations must still prevent the entire migration.
    await instance.async_add_executor_job(
        seed_history,
        scenario.hass,
        [(row.entity_id, observation.timestamp(), 1100, conflict)],
    )
    if conflict:
        await scenario.assert_deferred("history contains conflicting serials", caplog)
    else:
        ids, _ = await scenario.reconcile()
        migrated = scenario.registry.async_get(row.entity_id)
        assert migrated.unique_id == capacity_unique_id(ids[PATH])
        assert migrated.disabled_by is er.RegistryEntryDisabler.USER


@pytest.mark.asyncio
async def test_oversized_timestamp_tie_defers(scenario, monkeypatch, caplog):
    instance = await start_recorder(scenario.hass)
    row = scenario.legacy()
    monkeypatch.setattr(physical_disk_history, "_PAGE_SIZE", 2)
    await instance.async_add_executor_job(
        seed_history, scenario.hass, [(row.entity_id, utcnow().timestamp(), 3, False)]
    )
    await scenario.assert_deferred("safe timestamp tie limit", caplog)


@pytest.mark.asyncio
async def test_more_than_32_small_histories_share_the_migration_budget(scenario):
    instance = await start_recorder(scenario.hass)
    rows = []
    disks = scenario.coordinator.data["disks"]
    disks.clear()
    for index in range(33):
        path = f"/dev/fixture{index}"
        disks[path] = {**DISK, "serial": f"fixture-disk-{index}"}
        row = scenario.legacy(path)
        rows.append(row)
        scenario.record(row, disks[path]["serial"])
        scenario.restore(row)

    await instance.async_block_till_done()
    ids, _ = await scenario.reconcile()
    assert len(ids) == 33
    for path, row in zip(disks, rows, strict=True):
        assert scenario.registry.async_get(row.entity_id).unique_id == (
            capacity_unique_id(ids[path])
        )


@pytest.mark.asyncio
async def test_missing_queue_api_after_startup_uses_committed_history(
    scenario, monkeypatch
):
    instance = await start_recorder(scenario.hass)
    monkeypatch.setattr(instance, "async_get_queued_states", None, raising=False)
    row = scenario.legacy()
    scenario.record(row)
    scenario.restore(row)
    ids, _ = await scenario.reconcile()
    assert scenario.registry.async_get(row.entity_id).unique_id == (
        capacity_unique_id(ids[PATH])
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", [False], indirect=True)
async def test_v523_uppercase_capacity_survives_platform_reload(scenario):
    instance = await start_recorder(scenario.hass)
    identities, bindings = plan_disks(
        scenario.entry.entry_id, scenario.coordinator.data["disks"], {}
    )
    scenario.coordinator.data["physical_disk_ids"] = identities
    identifier = identities[PATH]
    old_uid = f"{identifier}_capacity"
    assert old_uid != capacity_unique_id(identifier)
    device = scenario.devices.async_get_or_create(
        config_entry_id=scenario.entry.entry_id,
        identifiers={(DOMAIN, identifier)},
        name="Physical disk",
    )
    row = scenario.registry.async_get_or_create(
        "sensor",
        DOMAIN,
        old_uid,
        suggested_object_id="custom_disk_capacity",
        config_entry=scenario.entry,
        device_id=device.id,
    )
    row = scenario.registry.async_update_entity(
        row.entity_id, name="Custom disk capacity", icon="mdi:harddisk"
    )
    row = scenario.registry.async_update_entity_options(
        row.entity_id, "sensor", {"display_precision": 3}
    )
    scenario.hass.config_entries.async_update_entry(
        scenario.entry, data={**scenario.entry.data, BINDINGS_KEY: bindings}
    )
    scenario.record(row)
    await physical_disk_history._async_flush_recorder(scenario.hass, instance)
    scenario.restore(row)

    # Seed the existing long-term statistic under the pre-upgrade entity ID.
    def seed_statistic():
        with recorder_helper.session_scope(hass=scenario.hass) as session:
            meta = StatisticsMeta(statistic_id=row.entity_id, source="recorder")
            session.add(meta)
            session.flush()
            session.add(
                Statistics(
                    metadata_id=meta.id, start_ts=utcnow().timestamp(), mean=119.24
                )
            )

    await instance.async_add_executor_job(seed_statistic)

    async def setup_capacity(hass, entry, add_entities):
        def only_capacity(entities):
            add_entities(
                [entity for entity in entities if type(entity) is ProxmoxDiskSensor]
            )

        await async_setup_entry(hass, entry, only_capacity)

    platform = EntityPlatform(
        hass=scenario.hass,
        logger=logging.getLogger(__name__),
        domain="sensor",
        platform_name=DOMAIN,
        platform=SimpleNamespace(async_setup_entry=setup_capacity),
        scan_interval=timedelta(seconds=30),
        entity_namespace=None,
    )

    async def setup_platform():
        assert await platform.async_setup_entry(scenario.entry)
        assert list(platform.entities) == [row.entity_id]
        assert float(scenario.hass.states.get(row.entity_id).state) == 119.24
        assert scenario.registry.async_get_entity_id("sensor", DOMAIN, old_uid) is None
        migrated = scenario.registry.async_get(row.entity_id)
        assert (migrated.id, migrated.name, migrated.icon, migrated.device_id) == (
            row.id,
            row.name,
            row.icon,
            device.id,
        )
        assert migrated.options["sensor"]["display_precision"] == 3

    await setup_platform()
    after = scenario.snapshot()
    await platform.async_reset()
    assert not platform.entities
    await setup_platform()
    registry_after, devices_after, bindings_after = scenario.snapshot()
    assert registry_after == after[0]
    assert {device.id for device in devices_after} == {device.id for device in after[1]}
    assert bindings_after == after[2]

    history = await instance.async_add_executor_job(
        get_last_state_changes, scenario.hass, 3, row.entity_id
    )
    assert any(state.state == "119.24" for state in history[row.entity_id])

    def read_statistic():
        from sqlalchemy import select

        with recorder_helper.session_scope(hass=scenario.hass) as session:
            return session.scalar(
                select(Statistics.mean)
                .join(StatisticsMeta, Statistics.metadata_id == StatisticsMeta.id)
                .where(StatisticsMeta.statistic_id == row.entity_id)
            )

    assert await instance.async_add_executor_job(read_statistic) == 119.24
    await platform.async_reset()


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["edit", "purge"])
async def test_prior_observation_without_current_ownership_proof_defers(
    scenario, monkeypatch, caplog, reason
):
    instance = await start_recorder(scenario.hass)
    observation = utcnow() - timedelta(days=14)
    with monkeypatch.context() as clock:
        clock.setattr(er, "utcnow", lambda: observation - timedelta(days=1))
        row = scenario.legacy()

    await instance.async_add_executor_job(
        seed_history,
        scenario.hass,
        [(row.entity_id, observation.timestamp(), 1, False)],
    )
    if reason == "purge":
        instance.queue_task(PurgeTask(utcnow() - timedelta(days=10), False, False))
    else:
        scenario.registry.async_update_entity(row.entity_id, name="Edited in settings")
    await scenario.assert_deferred("cannot be proved", caplog)


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", [False], indirect=True)
async def test_existing_uppercase_and_lowercase_rows_conflict(scenario, caplog):
    identities, _ = plan_disks(
        scenario.entry.entry_id, scenario.coordinator.data["disks"], {}
    )
    uid = capacity_unique_id(identities[PATH])
    for spelling in (uid, f"{identities[PATH]}_capacity"):
        scenario.registry.async_get_or_create(
            "sensor", DOMAIN, spelling, config_entry=scenario.entry
        )
    await scenario.assert_deferred("capacity identifiers conflict", caplog)


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", [False], indirect=True)
async def test_persisted_identifiers_cannot_share_a_canonical_capacity_id(
    scenario, caplog
):
    identities, bindings = plan_disks(
        scenario.entry.entry_id, scenario.coordinator.data["disks"], {}
    )
    identifier = identities[PATH]
    second_serial = "fixture-disk-B"
    scenario.coordinator.data["disks"]["/dev/sdb"] = {**DISK, "serial": second_serial}
    bindings[identifier.lower()] = {"serial": second_serial}
    scenario.hass.config_entries.async_update_entry(
        scenario.entry, data={**scenario.entry.data, BINDINGS_KEY: bindings}
    )
    await scenario.assert_deferred("capacity identifiers conflict", caplog)


@pytest.mark.asyncio
async def test_overlapping_recorder_migrations_have_one_writer(
    scenario,
    monkeypatch,
):
    instance = await start_recorder(scenario.hass)
    row = scenario.legacy()
    scenario.record(row)
    scenario.restore(row)
    query = instance.async_add_executor_job
    both_read = asyncio.Event()
    arrivals = 0

    async def read_then_wait(*args):
        nonlocal arrivals
        result = await query(*args)
        arrivals += 1
        if arrivals == 2:
            both_read.set()
        await asyncio.wait_for(both_read.wait(), 4)
        return result

    monkeypatch.setattr(instance, "async_add_executor_job", read_then_wait)
    first, second = await asyncio.gather(scenario.reconcile(), scenario.reconcile())
    assert sum(bool(ids) for ids, _ in (first, second)) == 1
    identities = first[0] or second[0]
    assert scenario.registry.async_get(row.entity_id).unique_id == (
        capacity_unique_id(identities[PATH])
    )


@pytest.mark.asyncio
async def test_recorder_timeout_defers_without_registry_changes(
    scenario, monkeypatch, caplog
):
    caplog.set_level("DEBUG", logger=physical_disk_history.__name__)
    instance = await start_recorder(scenario.hass)
    row = scenario.legacy()
    scenario.record(row)
    scenario.restore(row)
    monkeypatch.setattr(physical_disk_history, "_TIMEOUT_SECONDS", 0.05)

    # Match the Recorder executor signature while simulating an unresponsive query.
    async def blocked_query(*_):
        await asyncio.Event().wait()

    monkeypatch.setattr(instance, "async_add_executor_job", blocked_query)
    await scenario.assert_deferred("Recorder is unavailable", caplog)
    assert "TimeoutError" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("is_physical", [False, True])
async def test_device_created_during_history_read(scenario, monkeypatch, is_physical):
    """Only changes to devices participating in this migration invalidate proof."""
    instance = await start_recorder(scenario.hass)
    row = scenario.legacy()
    scenario.record(row)
    scenario.restore(row)
    query = instance.async_add_executor_job
    identifier = (
        "proxmox_physical_disk_v2_appeared_during_query"
        if is_physical
        else "proxmox_unrelated_node_details"
    )

    async def create_device(*args):
        result = await query(*args)
        scenario.devices.async_get_or_create(
            config_entry_id=scenario.entry.entry_id,
            identifiers={(DOMAIN, identifier)},
        )
        return result

    monkeypatch.setattr(instance, "async_add_executor_job", create_device)
    identities, _ = await scenario.reconcile()
    current_row = scenario.registry.async_get(row.entity_id)
    if is_physical:
        assert not identities
        assert current_row is row
        assert BINDINGS_KEY not in scenario.entry.data
    else:
        assert current_row.id == row.id
        assert current_row.unique_id == capacity_unique_id(identities[PATH])
