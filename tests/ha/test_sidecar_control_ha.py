"""Run with the isolated Home Assistant Core review environments."""

import asyncio
import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
import uuid

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.proxmox_sensors.config_flow import ProxmoxConfigFlow
from custom_components.proxmox_sensors.options_flow import ProxmoxOptionsFlow
from custom_components.proxmox_sensors.sidecar_control import (
    SidecarControlClient, device_for_entry_identifier, sidecar_node_device,
)
from custom_components.proxmox_sensors.update import SidecarControlUpdate


def enrollment(identity, port=9443):
    return f"pes-sidecar://192.0.2.10:{port}/{identity}?fp={'a' * 64}&code={'B' * 32}"


def test_node_device_resolution_uses_selected_entry_and_rejects_ambiguity():
    identity = str(uuid.uuid4())
    node_entry = SimpleNamespace(
        entry_id="selected-node", domain="proxmox_sensors",
        data={"platform_type": "PVE", "node": "node_a",
              "pve_local_identity_version": 1, "pve_identity_id": identity},
        options={},
    )
    other_entry = SimpleNamespace(
        entry_id="other-node", domain="proxmox_sensors",
        data={"platform_type": "PVE", "node": "node_a",
              "pve_local_identity_version": 1, "pve_identity_id": str(uuid.uuid4())},
        options={},
    )
    selected_device = SimpleNamespace(
        id="selected-device",
        identifiers={("proxmox_sensors", f"proxmox_node_{identity}_node_a")},
    )
    other_device = SimpleNamespace(id="other-device", identifiers=selected_device.identifiers)
    config_entries = SimpleNamespace(
        async_get_entry=lambda entry_id: node_entry if entry_id == node_entry.entry_id else other_entry,
        async_entries=lambda _domain: [node_entry, other_entry],
    )
    hass = SimpleNamespace(config_entries=config_entries)
    with patch("custom_components.proxmox_sensors.sidecar_control.dr.async_get", return_value=object()), \
         patch("custom_components.proxmox_sensors.sidecar_control.dr.async_entries_for_config_entry", return_value=[selected_device]) as entries:
        assert sidecar_node_device(hass, node_entry.entry_id) is selected_device
    entries.assert_called_once()
    assert entries.call_args.args[1] == node_entry.entry_id
    with patch("custom_components.proxmox_sensors.sidecar_control.dr.async_get", return_value=object()), \
         patch("custom_components.proxmox_sensors.sidecar_control.dr.async_entries_for_config_entry", return_value=[selected_device, other_device]):
        assert sidecar_node_device(hass, node_entry.entry_id) is None


@pytest.mark.asyncio
async def test_control_client_uses_enrolled_port_and_legacy_default():
    class Response:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        def raise_for_status(self):
            return None

        content = SimpleNamespace(read=AsyncMock(return_value=b'{"protocol":1}'))

    session = SimpleNamespace(request=Mock(return_value=Response()))
    with patch("custom_components.proxmox_sensors.sidecar_control.async_get_clientsession", return_value=session):
        client = SidecarControlClient(object(), "192.0.2.10", "a" * 64, port=9444)
        await client.async_info()
        assert session.request.call_args.args[1] == "https://192.0.2.10:9444/info"
        legacy = SidecarControlClient(object(), "192.0.2.10", "a" * 64)
        await legacy.async_info()
        assert session.request.call_args.args[1] == "https://192.0.2.10:9443/info"


@pytest.mark.asyncio
async def test_options_repair_preserves_entry_and_entity_identity():
    identity = str(uuid.uuid4())
    entry = SimpleNamespace(
        entry_id="existing-sidecar-entry",
        data={"platform_type": "SIDECAR", "sidecar_control_id": identity,
              "host": "192.0.2.10", "sidecar_control_fingerprint": "0" * 64,
              "sidecar_control_secret": "old-secret"},
    )
    updated = Mock()
    reload = AsyncMock()
    flow = SimpleNamespace(
        config_entry=entry,
        hass=SimpleNamespace(config_entries=SimpleNamespace(
            async_update_entry=updated, async_reload=reload,
        )),
        async_create_entry=lambda **kwargs: kwargs,
        async_show_form=lambda **kwargs: kwargs,
    )
    other_identity = str(uuid.uuid4())
    with patch("custom_components.proxmox_sensors.options_flow.SidecarControlClient") as client:
        rejected = await ProxmoxOptionsFlow.async_step_sidecar_control_options(
            flow, {"enrollment": enrollment(other_identity)},
        )
    assert rejected["errors"]["base"] == "sidecar_identity_changed"
    client.assert_not_called()
    updated.assert_not_called()

    class Client:
        def __init__(self, *_args, port=9443):
            assert port == 9444

        async def async_trust(self):
            return "trusted-ca"

        async def async_pair(self, _code, expected_id):
            assert expected_id == identity
            return "new-secret"

    with patch("custom_components.proxmox_sensors.options_flow.SidecarControlClient", Client):
        await ProxmoxOptionsFlow.async_step_sidecar_control_options(
            flow, {"enrollment": enrollment(identity, 9444)},
        )
    update_data = updated.call_args.kwargs["data"]
    assert update_data["sidecar_control_id"] == identity
    assert update_data["sidecar_control_port"] == 9444
    assert update_data["sidecar_control_secret"] == "new-secret"
    assert update_data["sidecar_control_ca_pem"] == "trusted-ca"
    reload.assert_awaited_once_with(entry.entry_id)


@pytest.mark.asyncio
async def test_native_update_uses_distinct_identity_and_reports_rollback():
    identity = str(uuid.uuid4())
    entry = SimpleNamespace(data={"sidecar_control_id": identity, "host": "192.0.2.10"})
    statuses = iter([
        {"state": "installed", "updated_at": 0},
        {"state": "checking", "updated_at": 9999999999},
        {"state": "rolled_back", "updated_at": 9999999999},
    ])
    client = SimpleNamespace(
        async_info=AsyncMock(return_value={"id": identity, "protocol": 1}),
        async_monitor_version=AsyncMock(return_value="1.1.1"),
        async_status=AsyncMock(side_effect=lambda: next(statuses)),
        async_install=AsyncMock(return_value={"state": "accepted"}),
    )
    entity = SidecarControlUpdate(entry, client, SimpleNamespace(latest_version="1.2.0"))
    entity.async_write_ha_state = Mock()
    assert entity.unique_id == f"sidecar_control_{identity}_update"
    assert entity.device_info["identifiers"] == {("proxmox_sensors", f"sidecar_control_{identity}")}
    with patch.object(asyncio, "sleep", AsyncMock()):
        with pytest.raises(HomeAssistantError, match="failed"):
            await entity.async_install()
    assert client.async_install.await_count == 1
    assert not entity.in_progress


@pytest.mark.asyncio
async def test_native_update_reports_installed_version_and_result():
    identity = str(uuid.uuid4())
    entry = SimpleNamespace(data={"sidecar_control_id": identity, "host": "192.0.2.10"})
    client = SimpleNamespace(
        async_info=AsyncMock(return_value={"id": identity, "protocol": 1}),
        async_monitor_version=AsyncMock(return_value="1.2.0"),
        async_status=AsyncMock(return_value={"state": "installed", "updated_at": 1000}),
        async_install=AsyncMock(return_value={"state": "accepted"}),
    )
    entity = SidecarControlUpdate(entry, client, SimpleNamespace(latest_version="1.2.0"))
    entity.async_write_ha_state = Mock()
    with patch.object(asyncio, "sleep", AsyncMock()):
        await entity.async_install()
    assert entity.installed_version == "1.2.0"
    assert entity.extra_state_attributes["update_status"] == "installed"
    assert not entity.in_progress


def test_linked_update_uses_existing_node_without_changing_unique_id():
    identity = str(uuid.uuid4())
    entry = SimpleNamespace(
        entry_id="paired-control",
        data={"sidecar_control_id": identity, "host": "192.0.2.10"},
    )
    node_device = SimpleNamespace(id="existing-node-device")
    entity = SidecarControlUpdate(
        entry, object(), SimpleNamespace(latest_version="1.2.0"), node_device,
    )
    assert entity.unique_id == f"sidecar_control_{identity}_update"
    assert entity.device_entry is node_device
    assert entity.device_info is None


@pytest.mark.asyncio
async def test_pve_options_keep_cluster_and_sidecar_actions_in_both_orders():
    entry = SimpleNamespace(data={"platform_type": "PVE"})
    paired = {}
    flow = SimpleNamespace(
        config_entry=entry,
        _paired_sidecars_for_node=lambda: paired,
        async_show_menu=lambda **kwargs: kwargs,
    )
    before = await ProxmoxOptionsFlow.async_step_init(flow)
    assert before["menu_options"] == ["settings", "pair_sidecar", "associate_cluster"]
    paired["existing-control"] = "Sidecar"
    after_sidecar = await ProxmoxOptionsFlow.async_step_init(flow)
    assert after_sidecar["menu_options"] == [
        "settings", "pair_sidecar", "associate_cluster", "manage_sidecar",
    ]
    entry.data["cluster_scope_id"] = str(uuid.uuid4())
    entry.data["cluster_scope_state"] = "active"
    after_cluster = await ProxmoxOptionsFlow.async_step_init(flow)
    assert after_cluster["menu_options"] == after_sidecar["menu_options"]
    paired.clear()
    cluster_first = await ProxmoxOptionsFlow.async_step_init(flow)
    assert cluster_first["menu_options"] == before["menu_options"]
    paired["existing-control"] = "Sidecar"
    paired_after_cluster = await ProxmoxOptionsFlow.async_step_init(flow)
    assert paired_after_cluster["menu_options"] == after_cluster["menu_options"]
