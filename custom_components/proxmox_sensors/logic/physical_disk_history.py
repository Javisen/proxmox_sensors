"""Bounded Recorder evidence for legacy physical disk capacity entities."""

from __future__ import annotations

import asyncio
import logging
from time import monotonic

from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import callback
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util.dt import utcnow
from homeassistant.util.json import json_loads_object

from .physical_disks import DiskIdentityError, hardware_value

_LOGGER = logging.getLogger(__name__)
# Keep the old migration-wide allowance of 32 * 1024 rows. Charge a full
# page even for an empty result, so short histories also bound SQL round trips.
_PAGE_SIZE = 128
_MAX_PAGES = (32 * 1024) // (_PAGE_SIZE + 1)
_MAX_QUEUED_STATES = 1024
_TIMEOUT_SECONDS = 5
_UNAVAILABLE_STATES = {STATE_UNAVAILABLE, STATE_UNKNOWN}


def _read_serials(hass, requests, end, deadline):
    # Recorder's optional SQL schema is isolated here, on its own executor.
    from homeassistant.components.recorder.db_schema import (
        SHARED_ATTR_OR_LEGACY_ATTRIBUTES,
        StateAttributes,
        States,
        StatesMeta,
    )
    from homeassistant.helpers.recorder import session_scope
    from sqlalchemy import select

    result = {}
    pages = 0
    with session_scope(hass=hass, read_only=True) as session:

        def fetch(statement):
            nonlocal pages
            if pages == _MAX_PAGES:
                raise DiskIdentityError(
                    "Legacy disk history exceeds the safe query limit"
                )
            # The worker may finish a statement after the caller times out.
            # In that case it must not issue any further page queries.
            if monotonic() >= deadline:
                raise TimeoutError
            pages += 1
            return session.execute(statement.limit(_PAGE_SIZE + 1)).all()

        for entity_id, start in requests.items():
            metadata_id = (
                select(StatesMeta.metadata_id)
                .where(StatesMeta.entity_id == entity_id)
                .scalar_subquery()
            )
            statement = (
                select(
                    States.last_updated_ts,
                    States.state_id,
                    States.state,
                    SHARED_ATTR_OR_LEGACY_ATTRIBUTES,
                )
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
            )
            ordered = statement.order_by(States.last_updated_ts.desc())
            page = ordered
            serial = None
            observed_serial = None
            while True:
                states = fetch(page)
                next_timestamp = None
                if len(states) > _PAGE_SIZE:
                    next_timestamp = states[_PAGE_SIZE - 1].last_updated_ts
                    if next_timestamp == states[-1].last_updated_ts:
                        # The Recorder index orders by timestamp only. Fetch this
                        # tie without SQL sorting so a large tie cannot force the
                        # server to sort every row before applying LIMIT.
                        tied = fetch(
                            statement.where(States.last_updated_ts == next_timestamp)
                        )
                        if len(tied) > _PAGE_SIZE:
                            raise DiskIdentityError(
                                "Legacy disk history exceeds the safe timestamp tie limit"
                            )
                        states = [
                            row
                            for row in states
                            if row.last_updated_ts > next_timestamp
                        ] + tied
                    else:
                        states.pop()
                states.sort(
                    key=lambda row: (row.last_updated_ts, row.state_id), reverse=True
                )
                for _, _, state, raw_attributes in states:
                    attributes = (
                        json_loads_object(raw_attributes) if raw_attributes else {}
                    )
                    if attributes.get("restored"):
                        continue
                    observed = hardware_value(attributes.get("Serial"))
                    if observed:
                        key = observed.casefold()
                        if observed_serial is not None and key != observed_serial:
                            raise DiskIdentityError(
                                "Legacy disk history contains conflicting serials"
                            )
                        observed_serial = key
                    if state not in _UNAVAILABLE_STATES and serial is None:
                        if state is None or not observed:
                            raise DiskIdentityError(
                                "Latest legacy disk observation lacks a serial"
                            )
                        serial = observed
                if next_timestamp is None:
                    break
                page = ordered.where(States.last_updated_ts < next_timestamp)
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
        if len(states) > _MAX_QUEUED_STATES or any(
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


async def _async_flush_recorder(hass, recorder):
    # The optional commit future can be None after the worker has dequeued an
    # event but before writing it. Always place a barrier behind prior events.
    from homeassistant.components.recorder.tasks import SynchronizeTask

    committed = hass.loop.create_future()
    recorder.queue_task(SynchronizeTask(committed))
    await committed


async def async_legacy_serials(hass, registry, rows):
    """Read evidence without transferring it across Registry ownership changes."""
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
            requests[entity_id] = ownership_start.timestamp()
    if not requests:
        return serials
    if len(requests) > _MAX_PAGES:
        raise DiskIdentityError("Too many legacy disks require Recorder evidence")

    changed = False

    @callback
    def mark_changed(_event):
        nonlocal changed
        changed = True

    unsubscribe = async_track_state_change_event(hass, requests, mark_changed)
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
        deadline = monotonic() + _TIMEOUT_SECONDS
        async with asyncio.timeout(_TIMEOUT_SECONDS):
            inspect_queue = getattr(recorder, "async_get_queued_states", None)
            if inspect_queue is None and not recorder.async_recorder_ready.is_set():
                raise DiskIdentityError(
                    "Recorder cannot prove startup history yet; retry after startup"
                )
            queued = inspect_queue(requests) if inspect_queue is not None else None
            if queued is None:
                await _async_flush_recorder(hass, recorder)
            else:
                _check_startup_queue(queued, requests)
            serials.update(
                await recorder.async_add_executor_job(
                    _read_serials,
                    hass,
                    requests,
                    utcnow().timestamp(),
                    deadline,
                )
            )
            if queued is not None:
                _check_startup_queue(inspect_queue(requests), requests)
    except DiskIdentityError:
        raise
    # Recorder failures must defer migration without logging raw query data.
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("Could not read legacy disk history (%s)", type(err).__name__)
        raise DiskIdentityError(
            "Recorder is unavailable for legacy disk evidence"
        ) from None
    finally:
        unsubscribe()

    if changed or any(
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
