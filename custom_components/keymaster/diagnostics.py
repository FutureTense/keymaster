"""Privacy-safe, cached Keymaster diagnostics."""

from __future__ import annotations

from collections import deque
from typing import Any

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant

from .const import (
    CONF_ADVANCED_DATE_RANGE,
    CONF_ADVANCED_DAY_OF_WEEK,
    CONF_AKUVOX_NON_PAGINATED_USER_LIST,
    CONF_PARENT_ENTRY_ID,
    CONF_SKIP_PIN_READS,
    CONF_SLOTS,
    CONF_START,
    COORDINATOR,
    DEFAULT_ADVANCED_DATE_RANGE,
    DEFAULT_ADVANCED_DAY_OF_WEEK,
    DEFAULT_AKUVOX_NON_PAGINATED_USER_LIST,
    DEFAULT_SKIP_PIN_READS,
    DOMAIN,
    Synced,
)
from .failure_history import HISTORY_LIMIT, get_history
from .lock import KeymasterCodeSlot

_PROVIDERS = {
    "zwave_js": "zwave_js",
    "mqtt": "zigbee2mqtt",
    "zha": "zha",
    "schlage": "schlage",
    "local_akuvox": "akuvox",
}
_LOCK_STATES = frozenset(
    {
        "locked",
        "unlocked",
        "locking",
        "unlocking",
        "open",
        "opening",
        "jammed",
        "unknown",
        "unavailable",
    }
)
_DOOR_STATES = frozenset({"open", "closed", "on", "off", "unknown", "unavailable"})


def _cached_state(
    hass: HomeAssistant, entity_id: str | None, allowed: frozenset[str]
) -> str | None:
    """Return only an allowlisted state from Home Assistant's state machine."""
    state = hass.states.get(entity_id) if entity_id else None
    return state.state if state is not None and state.state in allowed else None


def _topology(hass: HomeAssistant, selected: ConfigEntry) -> dict[str, Any]:
    """Build only the selected entry's connected component, with local labels."""
    entries = {entry.entry_id: entry for entry in hass.config_entries.async_entries(DOMAIN)}
    entries[selected.entry_id] = selected
    edges = {
        (parent, entry.entry_id)
        for entry in entries.values()
        if isinstance((parent := entry.data.get(CONF_PARENT_ENTRY_ID)), str)
        and parent
        and parent != entry.entry_id
    }
    labels = {selected.entry_id: "lock_1"}
    pending = deque([selected.entry_id])
    while pending:
        current = pending.popleft()
        neighbors = sorted(
            child if parent == current else parent
            for parent, child in edges
            if current in (parent, child)
        )
        for neighbor in neighbors:
            if neighbor not in labels:
                labels[neighbor] = f"lock_{len(labels) + 1}"
                pending.append(neighbor)
    return {
        "selected": "lock_1",
        "nodes": [
            {"label": label, "entry_available": entry_id in entries}
            for entry_id, label in labels.items()
        ],
        "links": [
            {"parent": labels[parent], "child": labels[child]}
            for parent, child in sorted(edges)
            if parent in labels and child in labels
        ],
    }


def _slot(slot: KeymasterCodeSlot, masked: bool, has_parent: bool) -> dict[str, Any]:
    """Serialize only safe slot fields."""
    accepted_at = slot.last_code_set_at
    observed_at = slot.occupancy_observed_at
    return {
        "number": slot.number,
        "enabled": slot.enabled,
        "active": slot.active,
        "sync_state": slot.synced.value if isinstance(slot.synced, Synced) else None,
        "occupied": slot.lock_in_use,
        "pin_unreadable": slot.pin_unreadable,
        "masked": masked,
        "pin_configured": bool(slot.pin),
        "override_parent": slot.override_parent,
        "inherits_from_parent": has_parent and not slot.override_parent,
        "count_limit_enabled": slot.accesslimit_count_enabled,
        "date_range_enabled": slot.accesslimit_date_range_enabled,
        "day_of_week_enabled": slot.accesslimit_day_of_week_enabled,
        "days": [
            {
                "day": day,
                "enabled": settings.dow_enabled,
                "time_limit_enabled": settings.limit_by_time,
                "include": settings.include_exclude,
            }
            for day, settings in sorted((slot.accesslimit_day_of_week or {}).items())
        ],
        "last_code_set_at": accepted_at.isoformat() if accepted_at is not None else None,
        "last_accepted_operation": slot.last_accepted_operation.value
        if slot.last_accepted_operation is not None
        else None,
        "occupancy_observed_at": observed_at.isoformat() if observed_at is not None else None,
        "observed_occupied": slot.observed_occupied,
        "observed_pin_readable": slot.observed_pin_readable,
        "post_write_occupied": slot.observed_occupied
        if accepted_at is not None and observed_at is not None and observed_at > accepted_at
        else None,
        "sync_op_started_at": slot.sync_op_started_at.isoformat()
        if slot.sync_op_started_at
        else None,
    }


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, config_entry: ConfigEntry
) -> dict[str, Any]:
    """Return a read-only snapshot for one entry."""
    data = config_entry.data
    coordinator = hass.data.get(DOMAIN, {}).get(COORDINATOR)
    loaded = config_entry.state == ConfigEntryState.LOADED
    lock = (
        coordinator.kmlocks.get(config_entry.entry_id)
        if coordinator is not None and loaded
        else None
    )
    history = get_history(hass, config_entry.entry_id) if loaded else None
    provider = lock.provider if lock is not None else None
    domain = provider.domain if provider is not None else None
    settings = {
        key: data.get(key, default) if type(data.get(key, default)) is bool else None
        for key, default in (
            (CONF_SKIP_PIN_READS, DEFAULT_SKIP_PIN_READS),
            (CONF_ADVANCED_DATE_RANGE, DEFAULT_ADVANCED_DATE_RANGE),
            (CONF_ADVANCED_DAY_OF_WEEK, DEFAULT_ADVANCED_DAY_OF_WEEK),
            (CONF_AKUVOX_NON_PAGINATED_USER_LIST, DEFAULT_AKUVOX_NON_PAGINATED_USER_LIST),
        )
    }
    payload: dict[str, Any] = {
        "schema_version": 1,
        "availability": {
            "entry_state": config_entry.state.value,
            "coordinator": coordinator is not None,
            "lock": lock is not None,
            "provider": provider is not None,
            "history": history is not None,
        },
        "configuration": {
            "provider": _PROVIDERS.get(domain) if isinstance(domain, str) else None,
            "start": data.get(CONF_START) if type(data.get(CONF_START)) is int else None,
            "slots": data.get(CONF_SLOTS) if type(data.get(CONF_SLOTS)) is int else None,
            **settings,
        },
        "topology": _topology(hass, config_entry),
        "shared_coordinator": None,
        "lock": None,
        "failure_history": None,
    }
    if coordinator is not None:
        exception = coordinator.last_exception
        payload["shared_coordinator"] = {
            "last_update_success": coordinator.last_update_success,
            "last_exception_class": type(exception).__name__ if exception is not None else None,
        }
    if lock is not None:
        payload["lock"] = {
            "connected": lock.connected,
            "lock_state": _cached_state(hass, lock.lock_entity_id, _LOCK_STATES),
            "door_state": _cached_state(hass, lock.door_sensor_entity_id, _DOOR_STATES),
            "provider_capabilities": {
                "push_updates": provider.supports_push_updates,
                "connection_status": provider.supports_connection_status,
            }
            if provider is not None
            else None,
            "autolock_enabled": lock.autolock_enabled,
            "autolock_timer": {
                "state": lock.autolock_timer.state.value,
                "running": lock.autolock_timer.is_running,
            }
            if lock.autolock_timer is not None
            else None,
            "retry_lock": lock.retry_lock,
            "pending_retry_lock": lock.pending_retry_lock,
            "consecutive_connection_failures": coordinator._consecutive_failures.get(  # noqa: SLF001
                config_entry.entry_id, 0
            ),
            "next_connection_retry_at": (
                retry_time.isoformat()
                if (retry_time := coordinator._next_retry_time.get(config_entry.entry_id))  # noqa: SLF001
                else None
            ),
            "slots": [
                _slot(
                    slot,
                    number in lock.masked_code_slots,
                    bool(lock.parent_config_entry_id or lock.parent_name),
                )
                for number, slot in sorted(lock.code_slots.items())
            ]
            if lock.code_slots is not None
            else None,
        }
    if history is not None:
        payload["failure_history"] = {
            "limit": HISTORY_LIMIT,
            "records": [
                {
                    "operation": record.operation.value,
                    "slot": record.slot,
                    "reason": record.reason.value,
                    "phase": record.phase.value,
                    "step": record.step.value if record.step is not None else None,
                    "detail": record.detail.value if record.detail is not None else None,
                    "exception_class": record.exception_class,
                    "first_seen": record.first_seen.isoformat(),
                    "last_seen": record.last_seen.isoformat(),
                    "count": record.count,
                }
                for record in history.records
            ],
        }
    return payload
