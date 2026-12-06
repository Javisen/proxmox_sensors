"""One cached release-manifest request shared by all PVE Sidecar update entities."""

import asyncio
from datetime import timedelta
import json
import logging

from aiohttp import ClientError, ClientTimeout
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_time_interval

from .logic.sidecar_releases import KNOWN_STABLE_VERSION, latest_stable_version

_LOGGER = logging.getLogger(__name__)
MANIFEST_URL = (
    "https://raw.githubusercontent.com/Javisen/proxmox_sensors/"
    "main/scripts/sidecar-versions.json"
)
REFRESH_INTERVAL = timedelta(hours=6)


class SidecarReleaseFeed:
    def __init__(self, hass):
        self.hass = hass
        self.latest_version = KNOWN_STABLE_VERSION
        self.last_remote_version = None
        self._listeners = set()
        self._timer = None
        self._lock = asyncio.Lock()

    def subscribe(self, callback):
        self._listeners.add(callback)
        if self._timer is None:

            async def _refresh(_now):
                await self.async_refresh()

            self._timer = async_track_time_interval(
                self.hass,
                _refresh,
                REFRESH_INTERVAL,
            )
            self.hass.async_create_task(self.async_refresh())

        def unsubscribe():
            self._listeners.discard(callback)
            if not self._listeners and self._timer is not None:
                self._timer()
                self._timer = None

        return unsubscribe

    async def async_refresh(self):
        if self._lock.locked():
            return
        async with self._lock:
            try:
                session = async_get_clientsession(self.hass)
                async with session.get(
                    MANIFEST_URL, timeout=ClientTimeout(total=5)
                ) as response:
                    response.raise_for_status()
                    raw = await response.content.read(4097)
                    if len(raw) > 4096:
                        raise ValueError("Sidecar release manifest too large")
                    version = latest_stable_version(json.loads(raw))
            except (ClientError, TimeoutError, ValueError, UnicodeError) as err:
                _LOGGER.debug("Sidecar release manifest unavailable: %s", err)
                return
            if version is not None:
                self.last_remote_version = version
            latest = max(
                (KNOWN_STABLE_VERSION, self.last_remote_version),
                key=lambda value: tuple(map(int, value.split("."))) if value else (-1,),
            )
            if latest != self.latest_version:
                self.latest_version = latest
                for callback in tuple(self._listeners):
                    callback()
