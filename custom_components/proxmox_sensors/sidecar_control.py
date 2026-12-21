"""Pinned HTTPS client for the independent Sidecar update broker."""

import asyncio
import json
import ssl

from aiohttp import ClientTimeout, Fingerprint
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers import device_registry as dr

from .const import CONF_NODE, CONF_PLATFORM_TYPE, DOMAIN
from .logic.pve_local_identity import pve_local_identity_context, node_device_identifier
from .logic.pve_devices import resolve_node_device_context
from .logic.sidecar_control import decode_secret, signed_headers


def device_for_entry_identifier(hass, entry_id, identifier):
    registry = dr.async_get(hass)
    matches = [
        device for device in dr.async_entries_for_config_entry(registry, entry_id)
        if identifier in device.identifiers
    ]
    if len(matches) > 1:
        raise ValueError("Ambiguous device identifier in one Config Entry")
    return matches[0] if matches else None


def sidecar_node_device(hass, node_entry_id):
    """Resolve an explicitly selected PVE entry to its existing node device."""
    if not isinstance(node_entry_id, str) or not node_entry_id:
        return None
    entry = hass.config_entries.async_get_entry(node_entry_id)
    if entry is None or entry.domain != DOMAIN or entry.data.get(CONF_PLATFORM_TYPE) != "PVE":
        return None
    try:
        registry = dr.async_get(hass)
        context = resolve_node_device_context(
            pve_local_identity_context(entry, hass.config_entries.async_entries(DOMAIN)),
            entry, registry,
        )
        device = device_for_entry_identifier(
            hass, entry.entry_id,
            (DOMAIN, node_device_identifier(context, entry.data[CONF_NODE])),
        )
    except (KeyError, ValueError):
        return None
    return device


class SidecarControlClient:
    def __init__(self, hass, host, fingerprint, secret=None, port=9443, ca_pem=None):
        self.hass = hass
        self.host = host
        self.port = port
        self.fingerprint = Fingerprint(bytes.fromhex(fingerprint))
        self._ssl = ssl.create_default_context(cadata=ca_pem) if ca_pem else self.fingerprint
        self.secret = decode_secret(secret) if secret is not None else None
        self._lock = asyncio.Lock()

    async def _request(self, method, path, *, headers=None, json_body=None):
        session = async_get_clientsession(self.hass)
        options = {
            "ssl": self._ssl,
            "timeout": ClientTimeout(total=8),
            "headers": headers or {},
        }
        if json_body is not None:
            options["json"] = json_body
        elif method == "POST":
            options["data"] = b""
        async with session.request(method, f"https://{self.host}:{self.port}{path}", **options) as response:
            response.raise_for_status()
            raw = await response.content.read(4097)
            if len(raw) > 4096:
                raise ValueError("Sidecar control response too large")
            payload = json.loads(raw)
            if not isinstance(payload, dict):
                raise ValueError("Invalid Sidecar control response")
            return payload

    async def async_info(self):
        return await self._request("GET", "/info")

    async def async_trust(self):
        result = await self._request("GET", "/trust")
        ca_pem = result.get("ca_pem")
        if not isinstance(ca_pem, str) or len(ca_pem) > 4096:
            raise ValueError("Invalid Sidecar control trust anchor")
        try:
            self._ssl = ssl.create_default_context(cadata=ca_pem)
        except ssl.SSLError as err:
            raise ValueError("Invalid Sidecar control trust anchor") from err
        await self.async_info()
        return ca_pem

    async def async_pair(self, code, expected_id):
        info = await self.async_info()
        if info.get("id") != expected_id or info.get("protocol") != 1:
            raise ValueError("Sidecar control identity mismatch")
        result = await self._request("POST", "/pair", json_body={"code": code})
        if result.get("id") != expected_id:
            raise ValueError("Sidecar control pairing identity mismatch")
        decode_secret(result.get("secret"))
        return result["secret"]

    async def _authenticated(self, method, path):
        if self.secret is None:
            raise ValueError("Sidecar control is not paired")
        challenge = await self._request("GET", "/challenge")
        nonce = challenge.get("nonce")
        timestamp = challenge.get("server_time")
        if not isinstance(timestamp, int):
            raise ValueError("Invalid Sidecar challenge time")
        headers = signed_headers(self.secret, method, path, nonce, timestamp)
        return await self._request(method, path, headers=headers)

    async def async_status(self):
        return await self._authenticated("GET", "/status")

    async def async_install(self):
        async with self._lock:
            return await self._authenticated("POST", "/update")

    async def async_monitor_version(self):
        session = async_get_clientsession(self.hass)
        async with session.get(
            f"http://{self.host}:9000/health?compat=1",
            timeout=ClientTimeout(total=5),
        ) as response:
            response.raise_for_status()
            raw = await response.content.read(4097)
            if len(raw) > 4096:
                raise ValueError("Sidecar compatibility response too large")
            payload = json.loads(raw)
            version = payload.get("version") if isinstance(payload, dict) else None
            if not isinstance(version, str):
                raise ValueError("Invalid Sidecar version response")
            return version
