"""Bounded Recorder evidence for legacy physical disk capacity entities."""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta

from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.util.dt import utcnow
from homeassistant.util.json import json_loads_object

from .physical_disks import DiskIdentityError, hardware_value

_LOGGER = logging.getLogger(__name__)
_MAX_AGE = timedelta(days=7)
_MAX_ROWS = 1024
_MAX_ENTITIES = 32
_TIMEOUT_SECONDS = 5
_UNAVAILABLE_STATES = {STATE_UNAVAILABLE, STATE_UNKNOWN}


def _read_serials(hass, requests, end):
    # Import the optional Recorder schema only in its executor.
    from homeassistant.components.recorder.db_schema import (
        SHARED_ATTR_OR_LEGACY_ATTRIBUTES,
        StateAttributes,
        States,
        StatesMeta,
    )
    from homeassistant.helpers.recorder import session_scope
    from sqlalchemy import select

    result = {}
    with session_scope(hass=hass, read_only=True) as session:
        for entity_id, start in requests.items():
            metadata_id = (
                select(StatesMeta.metadata_id)
                .where(StatesMeta.entity_id == entity_id)
                .scalar_subquery()
            )
            statement = (
                select(States.state, SHARED_ATTR_OR_LEGACY_ATTRIBUTES)
                .select_from(States)
                .outerjoin(
                    StateAttributes,
                    States.attributes_id == StateAttributes.attributes_id,
                )
                .where(
                    States.metadata_id == metadata_id,
                    States.last_updated_ts > start,
                    States.last_updated_ts <= end,
                )
                .order_by(States.last_updated_ts.desc(), States.state_id.desc())
                .limit(_MAX_ROWS + 1)
            )
            states = session.execute(statement).all()
            if len(states) > _MAX_ROWS:
                raise DiskIdentityError(
                    "Legacy disk history exceeds the safe query limit"
                )

            serial = None
            observed_serials = set()
            for state, raw_attributes in states:
                attributes = json_loads_object(raw_attributes) if raw_attributes else {}
                if attributes.get("restored"):
                    continue
                observed = hardware_value(attributes.get("Serial"))
                if observed:
                    observed_serials.add(observed.casefold())
                    if len(observed_serials) > 1:
                        raise DiskIdentityError(
                            "Legacy disk history contains conflicting serials"
                        )
                if state in _UNAVAILABLE_STATES:
                    continue
                if serial is None:
                    if state is None or not observed:
                        raise DiskIdentityError(
                            "Latest legacy disk observation lacks a serial"
                        )
                    serial = observed
            if serial is not None:
                result[entity_id] = serial
    return result


def _check_startup_queue(queued, requests):
    # While HA is starting, Recorder cannot commit its queued state changes.
    # Defer if one could invalidate the on-disk evidence.
    if queued is None:
        raise DiskIdentityError(
            "Recorder changed readiness during legacy disk migration"
        )
    for entity_id, states in queued.items():
        if len(states) > _MAX_ROWS or any(
            state is None
            or (
                state.last_updated.timestamp() > requests[entity_id]
                and not state.attributes.get("restored")
                and (
                    state.state not in _UNAVAILABLE_STATES
                    or hardware_value(state.attributes.get("Serial"))
                )
            )
            for state in states
        ):
            raise DiskIdentityError("Legacy disk has uncommitted startup observations")


async def async_legacy_serials(hass, registry, rows):
    """Read evidence without transferring it across Registry ownership changes."""
    now = utcnow()
    states = {row.entity_id: hass.states.get(row.entity_id) for row in rows}
    serials = {}
    requests = {}
    for row in rows:
        entity_id = row.entity_id
        # Recorder indexes history by entity_id, which can be reused. Any
        # Registry modification may mark a rename, recreation or owner change.
        ownership_start = max(row.created_at, row.modified_at)
        state = states[entity_id]
        if (
            state is not None
            and not state.attributes.get("restored")
            and state.state not in _UNAVAILABLE_STATES
            and state.last_updated > ownership_start
            and (serial := hardware_value(state.attributes.get("Serial")))
        ):
            serials[entity_id] = serial
        else:
            requests[entity_id] = max(ownership_start, now - _MAX_AGE).timestamp()
    if not requests:
        return serials
    if len(requests) > _MAX_ENTITIES:
        raise DiskIdentityError("Too many legacy disks require Recorder evidence")

    try:
        from homeassistant.helpers.recorder import get_instance

        recorder = get_instance(hass)
        if (
            not recorder.async_db_ready.done()
            or not recorder.async_db_ready.result()
            or not recorder.enabled
            or not recorder.recording
            or any(
                recorder.entity_filter and not recorder.entity_filter(entity_id)
                for entity_id in requests
            )
        ):
            raise DiskIdentityError("Recorder is unavailable for legacy disk evidence")
        async with asyncio.timeout(_TIMEOUT_SECONDS):
            queued = recorder.async_get_queued_states(requests)
            if queued is None:
                await recorder.async_block_till_done()
            else:
                _check_startup_queue(queued, requests)
            serials.update(
                await recorder.async_add_executor_job(
                    _read_serials,
                    hass,
                    requests,
                    now.timestamp(),
                )
            )
            if queued is not None:
                _check_startup_queue(
                    recorder.async_get_queued_states(requests), requests
                )
    except DiskIdentityError:
        raise
    # Recorder failures must defer migration without logging raw query data.
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("Could not read legacy disk history (%s)", type(err).__name__)
        raise DiskIdentityError(
            "Recorder is unavailable for legacy disk evidence"
        ) from None

    if any(
        registry.async_get(row.entity_id) is not row
        or hass.states.get(row.entity_id) is not states[row.entity_id]
        for row in rows
    ):
        raise DiskIdentityError(
            "Legacy disk ownership or state changed during migration"
        )
    if not recorder.enabled or not recorder.recording:
        raise DiskIdentityError("Recorder stopped during legacy disk migration")
    return serials
