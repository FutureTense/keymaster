"""Tests for Keymaster's cached diagnostics payload."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.keymaster import diagnostics
from custom_components.keymaster.const import CONF_PARENT_ENTRY_ID, COORDINATOR, DOMAIN
from custom_components.keymaster.diagnostics import async_get_config_entry_diagnostics
from custom_components.keymaster.failure_history import (
    Operation,
    Reason,
    get_history,
    start_history,
)
from custom_components.keymaster.lock import KeymasterCodeSlot, KeymasterLock
from homeassistant.components.diagnostics import _register_diagnostics_platform
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component


@pytest.fixture
def mock_hass_http():
    """Allow the diagnostics HTTP test to initialize the real HTTP component."""
    return


async def test_missing_runtime_is_not_reported_as_empty_success(hass: HomeAssistant) -> None:
    """Unloaded entries have an explicit unavailable history and lock."""
    entry = MockConfigEntry(domain=DOMAIN, data={"start_from": 1, "slots": 2})
    entry.add_to_hass(hass)
    result = await async_get_config_entry_diagnostics(hass, entry)
    assert result["availability"]["coordinator"] is False
    assert result["failure_history"] is None
    assert result["lock"] is None
    json.dumps(result)


async def test_payload_privacy_and_selected_component(hass: HomeAssistant) -> None:
    """Snapshot only the selected entry while anonymizing its connected component."""
    parent = MockConfigEntry(domain=DOMAIN, entry_id="parent-id", data={})
    selected = MockConfigEntry(
        domain=DOMAIN,
        entry_id="selected-id",
        state=ConfigEntryState.LOADED,
        data={
            CONF_PARENT_ENTRY_ID: "parent-id",
            "start_from": 1,
            "slots": 1,
            "lockname": "SECRET_LOCK_NAME",
            "redact_pin_codes": False,
            "redact_slot_names": False,
            "credential": "SECRET_CREDENTIAL",
        },
    )
    child = MockConfigEntry(
        domain=DOMAIN, entry_id="child-id", data={CONF_PARENT_ENTRY_ID: "selected-id"}
    )
    unrelated = MockConfigEntry(domain=DOMAIN, entry_id="unrelated-id", data={})
    for entry in (parent, selected, child, unrelated):
        entry.add_to_hass(hass)
    lock = KeymasterLock(
        lock_name="SECRET_LOCK_NAME",
        lock_entity_id="lock.SECRET_ENTITY",
        keymaster_config_entry_id=selected.entry_id,
        parent_config_entry_id=parent.entry_id,
        code_slots={
            1: KeymasterCodeSlot(number=1, name="SECRET_SLOT_NAME", pin="SECRET_PIN"),
        },
        redact_pin_codes=False,
        redact_slot_names=False,
    )
    lock.provider = MagicMock(
        domain="zha", supports_push_updates=True, supports_connection_status=True
    )
    coordinator = SimpleNamespace(
        kmlocks={selected.entry_id: lock},
        last_exception=ValueError("SECRET_EXCEPTION"),
        last_update_success=False,
        _consecutive_failures={},
        _next_retry_time={},
        async_refresh=AsyncMock(),
    )
    hass.data.setdefault(DOMAIN, {})[COORDINATOR] = coordinator
    start_history(hass, selected.entry_id)
    history = get_history(hass, selected.entry_id)
    assert history is not None
    history.fail(Operation.SET, Reason.SERVICE_FAILED, slot=1)
    with patch.object(type(hass.services), "async_call") as service:
        result = await async_get_config_entry_diagnostics(hass, selected)
    service.assert_not_called()
    coordinator.async_refresh.assert_not_awaited()
    lock.provider.async_get_usercodes.assert_not_called()
    assert lock.code_slots is not None
    assert lock.code_slots[1].pin == "SECRET_PIN"
    assert len(history.records) == 1
    encoded = json.dumps(result)
    for secret in (
        "SECRET_LOCK_NAME",
        "SECRET_ENTITY",
        "SECRET_SLOT_NAME",
        "SECRET_PIN",
        "SECRET_EXCEPTION",
        "parent-id",
        "selected-id",
        "child-id",
        "unrelated-id",
    ):
        assert secret not in encoded
    assert result["lock"]["slots"][0]["pin_configured"] is True
    assert result["lock"]["slots"][0]["inherits_from_parent"] is True
    assert len(result["topology"]["nodes"]) == 3
    assert len(result["topology"]["links"]) == 2
    assert result["shared_coordinator"]["last_exception_class"] == "ValueError"


async def test_missing_related_entry_is_anonymized(hass: HomeAssistant) -> None:
    """A missing parent remains an anonymous, explicitly unavailable node."""
    entry = MockConfigEntry(
        domain=DOMAIN, entry_id="selected", data={CONF_PARENT_ENTRY_ID: "missing-parent"}
    )
    entry.add_to_hass(hass)
    result = await async_get_config_entry_diagnostics(hass, entry)
    assert result["topology"]["nodes"] == [
        {"label": "lock_1", "entry_available": True},
        {"label": "lock_2", "entry_available": False},
    ]
    assert result["topology"]["links"] == [{"parent": "lock_2", "child": "lock_1"}]
    assert "missing-parent" not in json.dumps(result)


async def test_cyclic_topology_is_finite_and_excludes_unrelated_missing_parent(
    hass: HomeAssistant,
) -> None:
    """Cycles terminate and dangling references outside the component are omitted."""
    entries = [
        MockConfigEntry(domain=DOMAIN, entry_id="a", data={CONF_PARENT_ENTRY_ID: "b"}),
        MockConfigEntry(domain=DOMAIN, entry_id="b", data={CONF_PARENT_ENTRY_ID: "c"}),
        MockConfigEntry(domain=DOMAIN, entry_id="c", data={CONF_PARENT_ENTRY_ID: "a"}),
        MockConfigEntry(
            domain=DOMAIN, entry_id="unrelated", data={CONF_PARENT_ENTRY_ID: "missing-parent"}
        ),
    ]
    for entry in entries:
        entry.add_to_hass(hass)
    topology = (await async_get_config_entry_diagnostics(hass, entries[0]))["topology"]
    assert len(topology["nodes"]) == 3
    assert len(topology["links"]) == 3
    assert all(node["entry_available"] for node in topology["nodes"])
    assert "missing-parent" not in json.dumps(topology)


@pytest.mark.parametrize(
    ("lock_state", "door_state", "expected_lock", "expected_door"),
    [
        ("jammed", "unavailable", "jammed", "unavailable"),
        ("open", "closed", "open", "closed"),
        ("opening", "on", "opening", "on"),
        ("SECRET_STATE", "SECRET_STATE", None, None),
    ],
)
async def test_diagnostics_reports_current_cached_entity_states(
    hass: HomeAssistant,
    lock_state: str,
    door_state: str,
    expected_lock: str | None,
    expected_door: str | None,
) -> None:
    """Current cached states override stale stable states without exposing entity data."""
    entry = MockConfigEntry(domain=DOMAIN, state=ConfigEntryState.LOADED)
    entry.add_to_hass(hass)
    lock = KeymasterLock(
        lock_name="SECRET_NAME",
        lock_entity_id="lock.test_lock",
        door_sensor_entity_id="binary_sensor.test_door",
        keymaster_config_entry_id=entry.entry_id,
        lock_state="locked",
        door_state="closed",
    )
    hass.data.setdefault(DOMAIN, {})[COORDINATOR] = SimpleNamespace(
        kmlocks={entry.entry_id: lock},
        last_exception=None,
        last_update_success=True,
        _consecutive_failures={},
        _next_retry_time={},
    )
    hass.states.async_set(lock.lock_entity_id, lock_state, {"friendly_name": "SECRET_NAME"})
    assert lock.door_sensor_entity_id is not None
    hass.states.async_set(lock.door_sensor_entity_id, door_state, {"token": "SECRET_TOKEN"})
    result = await async_get_config_entry_diagnostics(hass, entry)
    assert result["lock"]["lock_state"] == expected_lock
    assert result["lock"]["door_state"] == expected_door
    assert "SECRET" not in json.dumps(result)
    assert lock.lock_state == "locked"
    assert lock.door_state == "closed"


async def test_http_download_redacts_nonpersistent_repair_name(
    hass: HomeAssistant, hass_client
) -> None:
    """The actual HA download omits PINs, names, credentials and repair placeholders."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="ENTRY_SELECTED",
        state=ConfigEntryState.LOADED,
        data={
            "start_from": 1,
            "slots": 1,
            "lockname": "SECRET_LOCK_NAME",
            "redact_pin_codes": False,
            "redact_slot_names": False,
            "credential": "SECRET_CREDENTIAL",
        },
    )
    entry.add_to_hass(hass)
    lock = KeymasterLock(
        lock_name="SECRET_LOCK_NAME",
        lock_entity_id="lock.SECRET_ENTITY",
        keymaster_config_entry_id=entry.entry_id,
        code_slots={
            1: KeymasterCodeSlot(number=1, name="SECRET_SLOT_NAME", pin="SECRET_PIN"),
        },
        redact_pin_codes=False,
        redact_slot_names=False,
    )
    hass.data.setdefault(DOMAIN, {})[COORDINATOR] = SimpleNamespace(
        kmlocks={entry.entry_id: lock},
        last_exception=ValueError("SECRET_CREDENTIAL"),
        last_update_success=False,
        _consecutive_failures={},
        _next_retry_time={},
    )
    assert await async_setup_component(hass, "http", {})
    assert await async_setup_component(hass, "diagnostics", {})
    _register_diagnostics_platform(hass, DOMAIN, diagnostics)
    ir.async_create_issue(
        hass,
        DOMAIN,
        "large_lock_configuration_ENTRY_SELECTED",
        is_fixable=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key="large_lock_configuration",
        translation_placeholders={"lock_name": "SECRET_LOCK_NAME"},
    )
    ir.async_create_issue(
        hass,
        DOMAIN,
        "large_lock_configuration_OTHER_ENTRY",
        is_fixable=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key="large_lock_configuration",
        translation_placeholders={"lock_name": "SECRET_OTHER_LOCK"},
    )
    client = await hass_client()
    response = await client.get(f"/api/diagnostics/config_entry/{entry.entry_id}")
    assert response.status == 200
    content = await response.text()
    for secret in (
        "SECRET_LOCK_NAME",
        "SECRET_SLOT_NAME",
        "SECRET_PIN",
        "SECRET_CREDENTIAL",
        "SECRET_ENTITY",
        "SECRET_OTHER_LOCK",
    ):
        assert secret not in content
    assert "ENTRY_SELECTED" in response.headers["Content-Disposition"]
    assert "large_lock_configuration_ENTRY_SELECTED" in content
    assert "large_lock_configuration_OTHER_ENTRY" in content
