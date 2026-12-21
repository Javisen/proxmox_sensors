"""One native update entity for each explicitly enrolled physical Sidecar."""

import asyncio
import logging

from aiohttp import ClientError
from homeassistant.components.update import UpdateEntity, UpdateEntityFeature
from homeassistant.exceptions import HomeAssistantError
from .const import DOMAIN
from .sidecar_control import sidecar_node_device
from .sidecar_owner import CONTROL_KEY, control_identity_owner

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass, entry, async_add_entities):
    platform = entry.data.get("platform_type")
    if platform == "PVE":
        control = entry.data.get(CONTROL_KEY)
        if not control:
            return
        try:
            owner = control_identity_owner(hass, control["id"])
        except ValueError:
            old_id, new_id = hass.data.get(DOMAIN, {}).get(
                "_sidecar_owner_handoff", {},
            ).get(control["id"], (None, None))
            old = hass.config_entries.async_get_entry(old_id) if old_id else None
            if (new_id != entry.entry_id or old is None
                    or old.data.get("platform_type") != "SIDECAR"
                    or old.data.get("sidecar_control_id") != control["id"]):
                _LOGGER.error("Ambiguous Sidecar control identity; update entity not loaded")
                return
            try:
                owner = control_identity_owner(hass, control["id"], exclude=(old_id,))
            except ValueError:
                _LOGGER.error("Ambiguous Sidecar control identity; update entity not loaded")
                return
        except (KeyError, TypeError):
            _LOGGER.error("Invalid Sidecar control identity; update entity not loaded")
            return
        if owner is None or owner.entry_id != entry.entry_id:
            _LOGGER.error("Sidecar control belongs to another entry; update entity not loaded")
            return
        node_device = sidecar_node_device(hass, entry.entry_id)
        if node_device is None:
            _LOGGER.error("Paired PVE node device is unavailable; Sidecar update entity not loaded")
            return
        from .sidecar_control import SidecarControlClient
        from .sidecar_releases import SidecarReleaseFeed

        runtime = hass.data[DOMAIN]
        feed = runtime.get("_sidecar_release_feed")
        if feed is None:
            feed = SidecarReleaseFeed(hass)
            runtime["_sidecar_release_feed"] = feed
        client = SidecarControlClient(
            hass, control["host"], control["fingerprint"], control["secret"],
            port=control.get("port", 9443), ca_pem=control.get("ca_pem"),
        )
    elif platform == "SIDECAR":
        runtime = hass.data[DOMAIN][entry.entry_id]
        client, feed = runtime["client"], runtime["feed"]
        node_device = None
    else:
        return
    async_add_entities(
        [SidecarControlUpdate(entry, client, feed, node_device)],
        update_before_add=True,
    )


class SidecarControlUpdate(UpdateEntity):
    _attr_has_entity_name = True
    _attr_name = "Sidecar"
    _attr_translation_key = "sidecar_control"
    _attr_icon = "mdi:package-up"
    _attr_supported_features = UpdateEntityFeature.INSTALL

    def __init__(self, entry, client, feed, node_device=None):
        self.client = client
        self.feed = feed
        control = entry.data.get(CONTROL_KEY)
        self.identity = control["id"] if control else entry.data["sidecar_control_id"]
        host = control["host"] if control else entry.data["host"]
        self._attr_unique_id = f"sidecar_control_{self.identity}_update"
        self.device_entry = node_device
        self._attr_device_info = None if node_device else {
            "identifiers": {(DOMAIN, f"sidecar_control_{self.identity}")},
            "name": f"Sidecar Update: {host}",
            "manufacturer": "Proxmox Extended Sensors",
            "model": "Sidecar Update Control",
        }
        self._attr_installed_version = None
        self._attr_available = False
        self._attr_in_progress = False
        self._last_status = None
        self._last_status_at = 0

    @property
    def latest_version(self):
        latest = self.feed.latest_version
        installed = self.installed_version
        if installed and latest:
            try:
                if tuple(map(int, installed.split("."))) > tuple(map(int, latest.split("."))):
                    return installed
            except ValueError:
                pass
        return latest

    @property
    def extra_state_attributes(self):
        return {"update_status": self._last_status} if self._last_status else {}

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.async_on_remove(self.feed.subscribe(self.async_write_ha_state))

    async def async_update(self):
        try:
            info = await self.client.async_info()
            if info.get("id") != self.identity or info.get("protocol") != 1:
                raise ValueError("Sidecar control identity changed")
            version = await self.client.async_monitor_version()
            status = await self.client.async_status()
        except (ClientError, TimeoutError, ValueError) as err:
            _LOGGER.debug("Sidecar update control unavailable: %s", type(err).__name__)
            self._attr_available = False
            return
        self._attr_installed_version = version
        self._last_status = status.get("state")
        updated_at = status.get("updated_at")
        self._last_status_at = updated_at if isinstance(updated_at, (int, float)) else 0
        self._attr_in_progress = self._last_status in ("checking", "installing")
        self._attr_available = True

    async def async_install(self, version=None, backup=False, **kwargs):
        if version is not None and version != self.latest_version:
            raise ValueError("Only the official latest Sidecar release can be installed")
        previous_status_at = self._last_status_at
        result = await self.client.async_install()
        if result.get("state") not in ("accepted", "queued"):
            raise ValueError("Sidecar update request was not accepted")
        self._attr_in_progress = True
        self.async_write_ha_state()
        try:
            for _attempt in range(45):
                await asyncio.sleep(2)
                await self.async_update()
                self._attr_in_progress = True
                self.async_write_ha_state()
                if self._last_status_at <= previous_status_at:
                    continue
                if self._last_status in ("installed", "current"):
                    return
                if self._last_status in ("rolled_back", "rollback_failed", "failed"):
                    raise HomeAssistantError("Sidecar update failed; inspect update_status")
            raise HomeAssistantError("Sidecar update did not finish within 90 seconds")
        finally:
            self._attr_in_progress = False
            self.async_write_ha_state()
