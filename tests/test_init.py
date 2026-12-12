"""Test keymaster init."""

import logging
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.keymaster import async_setup_entry, async_unload_entry, delete_coordinator
from custom_components.keymaster.const import (
    CONF_ADVANCED_DATE_RANGE,
    CONF_ADVANCED_DAY_OF_WEEK,
    CONF_ALARM_LEVEL_OR_USER_CODE_ENTITY_ID,
    CONF_ALARM_TYPE_OR_ACCESS_CONTROL_ENTITY_ID,
    CONF_DOOR_SENSOR_ENTITY_ID,
    CONF_HIDE_PINS,
    CONF_LOCK_ENTITY_ID,
    CONF_LOCK_NAME,
    CONF_NOTIFY_SCRIPT_NAME,
    CONF_PARENT,
    CONF_PARENT_ENTRY_ID,
    CONF_SLOTS,
    CONF_START,
    COORDINATOR,
    DEFAULT_ADVANCED_DATE_RANGE,
    DEFAULT_ADVANCED_DAY_OF_WEEK,
    DOMAIN,
    LOCK_COORDINATORS,
    STRATEGY_PATH,
)
from custom_components.keymaster.coordinator import KeymasterCoordinator, KeymasterLockCoordinator
from custom_components.keymaster.failure_history import (
    Operation,
    Reason,
    get_history,
    start_history,
)
from custom_components.keymaster.lock import KeymasterLock
from homeassistant.components.lovelace.const import DOMAIN as LOVELACE_DOMAIN
from homeassistant.components.lovelace.resources import ResourceStorageCollection
from homeassistant.components.sensor import DOMAIN as SENSOR_DOMAIN
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.util.dt import utcnow

from .const import CONFIG_DATA

NETWORK_READY_ENTITY = "binary_sensor.frontdoor_network"
KWIKSET_910_LOCK_ENTITY = "lock.smart_code_with_home_connect_technology"
# NETWORK_READY_ENTITY = "binary_sensor.keymaster_zwave_network_ready"

_LOGGER = logging.getLogger(__name__)

# Keymaster creates: lock_name + autolock_timer + synced * num_slots
# CONFIG_DATA has 6 slots → 2 + 6 = 8 keymaster sensors
# (last_used moved from sensor to event platform)
KEYMASTER_SENSOR_COUNT = 8


def _build_entry_data(lock_name: str, lock_entity_id: str) -> dict:
    """Build minimal config entry data for async_setup_entry tests."""
    return {
        CONF_ALARM_LEVEL_OR_USER_CODE_ENTITY_ID: None,
        CONF_ALARM_TYPE_OR_ACCESS_CONTROL_ENTITY_ID: None,
        CONF_LOCK_ENTITY_ID: lock_entity_id,
        CONF_LOCK_NAME: lock_name,
        CONF_DOOR_SENSOR_ENTITY_ID: None,
        CONF_SLOTS: 1,
        CONF_START: 1,
        CONF_NOTIFY_SCRIPT_NAME: None,
        CONF_HIDE_PINS: False,
        CONF_ADVANCED_DATE_RANGE: DEFAULT_ADVANCED_DATE_RANGE,
        CONF_ADVANCED_DAY_OF_WEEK: DEFAULT_ADVANCED_DAY_OF_WEEK,
    }


async def test_setup_entry(
    hass,
    *,
    lock_kwikset_910,
    mock_zwavejs_get_usercodes,
    mock_zwavejs_clear_usercode,
    mock_zwavejs_set_usercode,
    integration,
):
    """Test setting up entities."""
    baseline = len(hass.states.async_entity_ids(SENSOR_DOMAIN))

    entry = MockConfigEntry(domain=DOMAIN, title="frontdoor", data=CONFIG_DATA, version=3)

    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert len(hass.states.async_entity_ids(SENSOR_DOMAIN)) == baseline + KEYMASTER_SENSOR_COUNT

    lock_coordinator = hass.data[DOMAIN][LOCK_COORDINATORS][entry.entry_id]
    assert isinstance(lock_coordinator, KeymasterLockCoordinator)
    assert lock_coordinator.manager is hass.data[DOMAIN][COORDINATOR]

    entries = hass.config_entries.async_entries(DOMAIN)
    assert len(entries) == 1

    # Verify migration from version 3 to 4
    assert entries[0].version == 4

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_setup_entry_core_state(
    hass,
    *,
    lock_kwikset_910,
    mock_zwavejs_get_usercodes,
    mock_zwavejs_clear_usercode,
    mock_zwavejs_set_usercode,
    integration,
):
    """Test setting up entities."""
    with patch.object(hass, "state", return_value="STARTING"):
        baseline = len(hass.states.async_entity_ids(SENSOR_DOMAIN))

        entry = MockConfigEntry(domain=DOMAIN, title="frontdoor", data=CONFIG_DATA, version=3)

        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        assert len(hass.states.async_entity_ids(SENSOR_DOMAIN)) == baseline + KEYMASTER_SENSOR_COUNT
        entries = hass.config_entries.async_entries(DOMAIN)
        assert len(entries) == 1

        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def test_unload_entry(
    hass,
    mock_async_call_later,
    lock_kwikset_910,
    integration,
):
    """Test unloading entities."""
    baseline = len(hass.states.async_entity_ids(SENSOR_DOMAIN))

    entry = MockConfigEntry(domain=DOMAIN, title="frontdoor", data=CONFIG_DATA, version=3)

    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert len(hass.states.async_entity_ids(SENSOR_DOMAIN)) == baseline + KEYMASTER_SENSOR_COUNT
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert len(hass.states.async_entity_ids(SENSOR_DOMAIN)) == baseline + KEYMASTER_SENSOR_COUNT
    assert len(hass.states.async_entity_ids(DOMAIN)) == 0

    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert len(hass.states.async_entity_ids(SENSOR_DOMAIN)) == baseline


async def test_unload_entry_preserves_pending_all_lock_notification(hass) -> None:
    """Test unloading one entry does not drop shared coordinator notifications."""
    entry = MockConfigEntry(domain=DOMAIN, title="frontdoor", data=CONFIG_DATA, version=3)
    other_entry = MockConfigEntry(
        domain=DOMAIN,
        title="backdoor",
        data={**CONFIG_DATA, CONF_LOCK_NAME: "backdoor"},
        version=3,
    )
    entry.add_to_hass(hass)
    other_entry.add_to_hass(hass)
    coordinator = KeymasterCoordinator(hass)
    coordinator.kmlocks[entry.entry_id] = KeymasterLock(
        lock_name="frontdoor",
        lock_entity_id="lock.frontdoor",
        keymaster_config_entry_id=entry.entry_id,
    )
    listener = Mock()
    coordinator.async_get_lock_coordinator(entry.entry_id).async_add_listener(listener)
    coordinator.async_schedule_all_lock_notifications()
    pending_handle = coordinator._notify_handle
    assert pending_handle is not None
    hass.data.setdefault(DOMAIN, {})[COORDINATOR] = coordinator

    async def unload_platform(*_: object) -> bool:
        return True

    cancel_unlock_timer = Mock()
    cancel_lock_timer = Mock()
    coordinator._pending_keypad_unlock_notifications[entry.entry_id] = cancel_unlock_timer
    coordinator._pending_keypad_lock_notifications[entry.entry_id] = cancel_lock_timer

    with (
        patch.object(
            hass.config_entries,
            "async_forward_entry_unload",
            side_effect=unload_platform,
        ),
        patch(
            "custom_components.keymaster.async_cleanup_strategy_resource",
            new_callable=AsyncMock,
        ),
    ):
        assert await async_unload_entry(hass, entry)

    assert not pending_handle.cancelled()
    cancel_unlock_timer.assert_called_once()
    cancel_lock_timer.assert_called_once()
    assert entry.entry_id not in coordinator._pending_keypad_unlock_notifications
    assert entry.entry_id not in coordinator._pending_keypad_lock_notifications

    await hass.async_block_till_done()

    listener.assert_called_once()
    assert not coordinator._pending_notify_all_entry_ids
    await coordinator.async_shutdown()


async def test_unload_clears_only_the_unloaded_entries_history(hass) -> None:
    """Unloading one lock cannot erase another lock's failure history."""
    entry = MockConfigEntry(domain=DOMAIN, data=CONFIG_DATA, version=3)
    other = MockConfigEntry(domain=DOMAIN, data=CONFIG_DATA, version=3)
    entry.add_to_hass(hass)
    other.add_to_hass(hass)
    start_history(hass, entry.entry_id)
    start_history(hass, other.entry_id)
    history = get_history(hass, other.entry_id)
    assert history is not None
    history.fail(Operation.READ, Reason.INCOMPLETE_READ)
    with patch.object(
        hass.config_entries, "async_forward_entry_unload", new_callable=AsyncMock, return_value=True
    ):
        assert await async_unload_entry(hass, entry)
    assert get_history(hass, entry.entry_id) is None
    assert get_history(hass, other.entry_id) is history
    assert len(history.records) == 1


@pytest.mark.parametrize("failure_stage", ["device", "flush"])
async def test_setup_failure_discards_entry_history(hass, failure_stage) -> None:
    """Setup failures before and after platform forwarding discard only this history."""
    entry = MockConfigEntry(domain=DOMAIN, data=CONFIG_DATA, version=4)
    entry.add_to_hass(hass)
    coordinator = MagicMock()
    coordinator.kmlocks = {}
    coordinator.add_lock = AsyncMock()
    device_error = RuntimeError("device") if failure_stage == "device" else None
    flush_error = RuntimeError("flush") if failure_stage == "flush" else None
    with (
        patch("custom_components.keymaster.async_setup_services", new_callable=AsyncMock),
        patch(
            "custom_components.keymaster.async_register_strategy_resource", new_callable=AsyncMock
        ),
        patch(
            "custom_components.keymaster._async_get_or_create_coordinator",
            new_callable=AsyncMock,
            return_value=coordinator,
        ),
        patch("custom_components.keymaster.async_get_or_create_device", side_effect=device_error),
        patch(
            "custom_components.keymaster._async_apply_large_lock_repairs", new_callable=AsyncMock
        ),
        patch.object(hass.config_entries, "async_forward_entry_setups", new_callable=AsyncMock),
        patch("custom_components.keymaster.async_generate_lovelace", new_callable=AsyncMock),
        patch(
            "custom_components.keymaster._flush_pending_save_after_setup",
            new_callable=AsyncMock,
            side_effect=flush_error,
        ),
        pytest.raises(RuntimeError),
    ):
        await async_setup_entry(hass, entry)
    assert get_history(hass, entry.entry_id) is None


async def test_notify_script_name_slugified(hass):
    """Test that default notify script name is slugified for lock names with spaces."""
    config_data = {
        CONF_ALARM_LEVEL_OR_USER_CODE_ENTITY_ID: "sensor.fake",
        CONF_ALARM_TYPE_OR_ACCESS_CONTROL_ENTITY_ID: "sensor.fake",
        CONF_LOCK_ENTITY_ID: "lock.akuvox_relay_a",
        CONF_LOCK_NAME: "Akuvox Relay A",
        CONF_DOOR_SENSOR_ENTITY_ID: "binary_sensor.fake",
        CONF_SLOTS: 1,
        CONF_START: 1,
        CONF_NOTIFY_SCRIPT_NAME: None,
        CONF_HIDE_PINS: False,
    }
    entry = MockConfigEntry(domain=DOMAIN, title="Akuvox Relay A", data=config_data, version=4)
    entry.add_to_hass(hass)

    # async_setup_entry updates config data before coordinator setup.
    # We only need to verify the config update, so patch services and coordinator setup.
    hass.data.setdefault(DOMAIN, {})
    with (
        patch(
            "custom_components.keymaster.async_setup_services",
            new_callable=AsyncMock,
        ),
        patch(
            "custom_components.keymaster.KeymasterCoordinator",
        ) as mock_coordinator_class,
    ):
        mock_coordinator = mock_coordinator_class.return_value
        mock_coordinator.add_lock = AsyncMock()
        # Will fail at async_forward_entry_setups but config data is already updated
        with pytest.raises((AttributeError, TypeError)):
            await async_setup_entry(hass, entry)

    assert entry.data[CONF_NOTIFY_SCRIPT_NAME] == "keymaster_akuvox_relay_a_manual_notify"


async def test_parent_title_resolves_to_parent_entry_id_during_setup(hass):
    """Test parent title resolution is used during setup."""
    parent_data = _build_entry_data("front_door", "lock.front_door")
    parent_entry = MockConfigEntry(domain=DOMAIN, title="Front Door", data=parent_data, version=4)
    parent_entry.add_to_hass(hass)

    child_data = _build_entry_data("garage_door", "lock.garage_door")
    child_data[CONF_PARENT] = "Front Door"
    child_data[CONF_PARENT_ENTRY_ID] = None
    child_entry = MockConfigEntry(domain=DOMAIN, title="Garage Door", data=child_data, version=4)
    child_entry.add_to_hass(hass)

    hass.data.setdefault(DOMAIN, {})

    with (
        patch("custom_components.keymaster.async_setup_services", new_callable=AsyncMock),
        patch("custom_components.keymaster.KeymasterCoordinator") as mock_coordinator_class,
        patch("custom_components.keymaster.dr.async_get") as mock_device_registry_get,
        patch(
            "custom_components.keymaster.async_generate_lovelace",
            new_callable=AsyncMock,
        ) as mock_generate_lovelace,
        patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            new_callable=AsyncMock,
        ),
    ):
        mock_coordinator = mock_coordinator_class.return_value
        mock_coordinator.initial_setup = AsyncMock()
        mock_coordinator.async_refresh = AsyncMock()
        mock_coordinator.last_update_success = True
        mock_coordinator.kmlocks = {}
        mock_coordinator.add_lock = AsyncMock()
        mock_coordinator.async_flush_pending_save_data_if_setup_complete = AsyncMock()

        mock_device_registry = Mock()
        mock_device_registry.async_get_or_create = Mock()
        mock_parent_device = Mock(id="parent_device_123")
        mock_device_registry.async_get_device_by_identifier = Mock(return_value=mock_parent_device)
        mock_device_registry.async_get_device = Mock(return_value=mock_parent_device)
        mock_device_registry_get.return_value = mock_device_registry

        assert await async_setup_entry(hass, child_entry)

    assert child_entry.data[CONF_PARENT_ENTRY_ID] == parent_entry.entry_id

    add_lock_await_args = mock_coordinator.add_lock.await_args
    assert add_lock_await_args is not None
    add_lock_call = add_lock_await_args.kwargs
    assert add_lock_call["update"] is False
    assert add_lock_call["kmlock"].parent_name == "Front Door"
    assert add_lock_call["kmlock"].parent_config_entry_id == parent_entry.entry_id

    device_registry_call = mock_device_registry.async_get_or_create.call_args.kwargs
    assert device_registry_call["via_device_id"] == "parent_device_123"
    assert "via_device" not in device_registry_call
    mock_device_registry.async_get_device_by_identifier.assert_called_once_with(
        (DOMAIN, parent_entry.entry_id), config_entry_id=parent_entry.entry_id
    )

    lovelace_await_args = mock_generate_lovelace.await_args
    assert lovelace_await_args is not None
    lovelace_call = lovelace_await_args.kwargs
    assert lovelace_call["spec"].parent_config_entry_id == parent_entry.entry_id


async def test_self_referential_parent_entry_id_clears_during_setup(hass):
    """Test setup clears a parent entry ID that points to its own entry."""
    entry_id = "self-referential-entry"
    entry_data = _build_entry_data("front_door", "lock.front_door")
    entry_data[CONF_PARENT] = "Ghost Parent"
    entry_data[CONF_PARENT_ENTRY_ID] = entry_id
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Front Door",
        data=entry_data,
        entry_id=entry_id,
        version=4,
    )
    entry.add_to_hass(hass)

    hass.data.setdefault(DOMAIN, {})

    with (
        patch("custom_components.keymaster.async_setup_services", new_callable=AsyncMock),
        patch("custom_components.keymaster.KeymasterCoordinator") as mock_coordinator_class,
        patch("custom_components.keymaster.dr.async_get") as mock_device_registry_get,
        patch(
            "custom_components.keymaster.async_generate_lovelace",
            new_callable=AsyncMock,
        ) as mock_generate_lovelace,
        patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            new_callable=AsyncMock,
        ),
    ):
        mock_coordinator = mock_coordinator_class.return_value
        mock_coordinator.initial_setup = AsyncMock()
        mock_coordinator.async_refresh = AsyncMock()
        mock_coordinator.last_update_success = True
        mock_coordinator.kmlocks = {}
        mock_coordinator.add_lock = AsyncMock()
        mock_coordinator.async_flush_pending_save_data_if_setup_complete = AsyncMock()

        mock_device_registry = Mock(spec=["async_get_or_create", "async_get_device_by_identifier"])
        mock_device_registry.async_get_or_create = Mock()
        mock_device_registry_get.return_value = mock_device_registry

        assert await async_setup_entry(hass, entry)

    assert entry.data[CONF_PARENT_ENTRY_ID] is None

    add_lock_await_args = mock_coordinator.add_lock.await_args
    assert add_lock_await_args is not None
    add_lock_call = add_lock_await_args.kwargs
    assert add_lock_call["kmlock"].parent_config_entry_id is None

    device_registry_call = mock_device_registry.async_get_or_create.call_args.kwargs
    assert device_registry_call["via_device_id"] is None

    lovelace_await_args = mock_generate_lovelace.await_args
    assert lovelace_await_args is not None
    lovelace_call = lovelace_await_args.kwargs
    assert lovelace_call["spec"].parent_config_entry_id is None


async def test_parent_title_resolution_does_not_match_current_entry(hass):
    """Test parent title resolution does not set an entry as its own parent."""
    entry_id = "self-title-match-entry"
    entry_data = _build_entry_data("Front Door", "lock.front_door")
    entry_data[CONF_PARENT] = "Front Door"
    entry_data[CONF_PARENT_ENTRY_ID] = None
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Front Door",
        data=entry_data,
        entry_id=entry_id,
        version=4,
    )
    entry.add_to_hass(hass)

    hass.data.setdefault(DOMAIN, {})

    with (
        patch("custom_components.keymaster.async_setup_services", new_callable=AsyncMock),
        patch("custom_components.keymaster.KeymasterCoordinator") as mock_coordinator_class,
        patch("custom_components.keymaster.dr.async_get") as mock_device_registry_get,
        patch("custom_components.keymaster.async_generate_lovelace", new_callable=AsyncMock),
        patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            new_callable=AsyncMock,
        ),
    ):
        mock_coordinator = mock_coordinator_class.return_value
        mock_coordinator.initial_setup = AsyncMock()
        mock_coordinator.async_refresh = AsyncMock()
        mock_coordinator.last_update_success = True
        mock_coordinator.kmlocks = {}
        mock_coordinator.add_lock = AsyncMock()
        mock_coordinator.async_flush_pending_save_data_if_setup_complete = AsyncMock()

        mock_device_registry = Mock(spec=["async_get_or_create", "async_get_device_by_identifier"])
        mock_device_registry.async_get_or_create = Mock()
        mock_device_registry_get.return_value = mock_device_registry

        assert await async_setup_entry(hass, entry)

    assert entry.data[CONF_PARENT_ENTRY_ID] is None
    add_lock_await_args = mock_coordinator.add_lock.await_args
    assert add_lock_await_args is not None
    assert add_lock_await_args.kwargs["kmlock"].parent_config_entry_id is None


async def test_parent_title_resolution_prefers_matching_sibling_entry(hass):
    """Test parent title resolution skips self and continues to a matching sibling."""
    current_entry_id = "current-shared-name-entry"
    parent_entry_id = "genuine-parent-entry"
    current_data = _build_entry_data("Shared Door", "lock.shared_door_current")
    current_data[CONF_PARENT] = "Shared Door"
    current_data[CONF_PARENT_ENTRY_ID] = None
    current_entry = MockConfigEntry(
        domain=DOMAIN,
        title="Shared Door",
        data=current_data,
        entry_id=current_entry_id,
        version=4,
    )
    parent_data = _build_entry_data("Shared Door", "lock.shared_door_parent")
    parent_entry = MockConfigEntry(
        domain=DOMAIN,
        title="Shared Door",
        data=parent_data,
        entry_id=parent_entry_id,
        version=4,
    )
    current_entry.add_to_hass(hass)
    parent_entry.add_to_hass(hass)
    async_entries = hass.config_entries.async_entries

    hass.data.setdefault(DOMAIN, {})

    with (
        patch("custom_components.keymaster.async_setup_services", new_callable=AsyncMock),
        patch("custom_components.keymaster.KeymasterCoordinator") as mock_coordinator_class,
        patch("custom_components.keymaster.dr.async_get") as mock_device_registry_get,
        patch("custom_components.keymaster.async_generate_lovelace", new_callable=AsyncMock),
        patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            new_callable=AsyncMock,
        ),
        patch.object(
            hass.config_entries,
            "async_entries",
            side_effect=lambda domain=None, *args, **kwargs: (
                [current_entry, parent_entry]
                if domain == DOMAIN
                else async_entries(domain, *args, **kwargs)
            ),
        ),
    ):
        mock_coordinator = mock_coordinator_class.return_value
        mock_coordinator.initial_setup = AsyncMock()
        mock_coordinator.async_refresh = AsyncMock()
        mock_coordinator.last_update_success = True
        mock_coordinator.kmlocks = {}
        mock_coordinator.add_lock = AsyncMock()
        mock_coordinator.async_flush_pending_save_data_if_setup_complete = AsyncMock()

        mock_device_registry = Mock(spec=["async_get_or_create", "async_get_device_by_identifier"])
        mock_device_registry.async_get_or_create = Mock()
        mock_parent_device = Mock(id="parent_device_123")
        mock_device_registry.async_get_device_by_identifier = Mock(return_value=mock_parent_device)
        mock_device_registry_get.return_value = mock_device_registry

        assert await async_setup_entry(hass, current_entry)

    assert current_entry.data[CONF_PARENT_ENTRY_ID] == parent_entry_id
    add_lock_await_args = mock_coordinator.add_lock.await_args
    assert add_lock_await_args is not None
    assert add_lock_await_args.kwargs["kmlock"].parent_config_entry_id == parent_entry_id
    mock_device_registry.async_get_device_by_identifier.assert_called_once_with(
        (DOMAIN, parent_entry_id), config_entry_id=parent_entry_id
    )


async def test_parent_via_device_fallback_for_older_ha_versions(hass):
    """Test legacy via_device fallback when async_get_device_by_identifier is not present."""
    parent_data = _build_entry_data("front_door", "lock.front_door")
    parent_entry = MockConfigEntry(domain=DOMAIN, title="Front Door", data=parent_data, version=4)
    parent_entry.add_to_hass(hass)

    child_data = _build_entry_data("garage_door", "lock.garage_door")
    child_data[CONF_PARENT] = "Front Door"
    child_data[CONF_PARENT_ENTRY_ID] = parent_entry.entry_id
    child_entry = MockConfigEntry(domain=DOMAIN, title="Garage Door", data=child_data, version=4)
    child_entry.add_to_hass(hass)

    hass.data.setdefault(DOMAIN, {})

    with (
        patch("custom_components.keymaster.async_setup_services", new_callable=AsyncMock),
        patch("custom_components.keymaster.KeymasterCoordinator") as mock_coordinator_class,
        patch("custom_components.keymaster.dr.async_get") as mock_device_registry_get,
        patch(
            "custom_components.keymaster.async_generate_lovelace",
            new_callable=AsyncMock,
        ),
        patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            new_callable=AsyncMock,
        ),
    ):
        mock_coordinator = mock_coordinator_class.return_value
        mock_coordinator.initial_setup = AsyncMock()
        mock_coordinator.async_refresh = AsyncMock()
        mock_coordinator.last_update_success = True
        mock_coordinator.kmlocks = {}
        mock_coordinator.add_lock = AsyncMock()
        mock_coordinator.async_flush_pending_save_data_if_setup_complete = AsyncMock()

        mock_device_registry = Mock(spec=["async_get_or_create"])
        mock_device_registry_get.return_value = mock_device_registry

        assert await async_setup_entry(hass, child_entry)

    device_registry_call = mock_device_registry.async_get_or_create.call_args.kwargs
    assert device_registry_call["via_device"] == (DOMAIN, parent_entry.entry_id)
    assert "via_device_id" not in device_registry_call


async def test_parent_device_not_registered_yet_skips_via_device_id(hass):
    """Test via_device_id is omitted when parent entry exists but parent device is not yet registered."""
    parent_data = _build_entry_data("front_door", "lock.front_door")
    parent_entry = MockConfigEntry(domain=DOMAIN, title="Front Door", data=parent_data, version=4)
    parent_entry.add_to_hass(hass)

    child_data = _build_entry_data("garage_door", "lock.garage_door")
    child_data[CONF_PARENT] = "Front Door"
    child_data[CONF_PARENT_ENTRY_ID] = parent_entry.entry_id
    child_entry = MockConfigEntry(domain=DOMAIN, title="Garage Door", data=child_data, version=4)
    child_entry.add_to_hass(hass)

    hass.data.setdefault(DOMAIN, {})

    with (
        patch("custom_components.keymaster.async_setup_services", new_callable=AsyncMock),
        patch("custom_components.keymaster.KeymasterCoordinator") as mock_coordinator_class,
        patch("custom_components.keymaster.dr.async_get") as mock_device_registry_get,
        patch(
            "custom_components.keymaster.async_generate_lovelace",
            new_callable=AsyncMock,
        ),
        patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            new_callable=AsyncMock,
        ),
    ):
        mock_coordinator = mock_coordinator_class.return_value
        mock_coordinator.initial_setup = AsyncMock()
        mock_coordinator.async_refresh = AsyncMock()
        mock_coordinator.last_update_success = True
        mock_coordinator.kmlocks = {}
        mock_coordinator.add_lock = AsyncMock()
        mock_coordinator.async_flush_pending_save_data_if_setup_complete = AsyncMock()

        mock_device_registry = Mock()
        mock_device_registry.async_get_or_create = Mock()
        mock_device_registry.async_get_device_by_identifier = Mock(return_value=None)
        mock_device_registry_get.return_value = mock_device_registry

        assert await async_setup_entry(hass, child_entry)

    device_registry_call = mock_device_registry.async_get_or_create.call_args.kwargs
    assert "via_device_id" not in device_registry_call
    assert "via_device" not in device_registry_call
    mock_device_registry.async_get_device_by_identifier.assert_called_once_with(
        (DOMAIN, parent_entry.entry_id), config_entry_id=parent_entry.entry_id
    )


async def test_setup_entry_calls_add_lock_with_update_true_for_existing_lock(hass):
    """Test setup calls add_lock with update=True for an existing lock."""
    entry_data = _build_entry_data("front_door", "lock.front_door")
    entry = MockConfigEntry(domain=DOMAIN, title="Front Door", data=entry_data, version=4)
    entry.add_to_hass(hass)

    hass.data.setdefault(DOMAIN, {})

    with (
        patch("custom_components.keymaster.async_setup_services", new_callable=AsyncMock),
        patch("custom_components.keymaster.KeymasterCoordinator") as mock_coordinator_class,
        patch("custom_components.keymaster.dr.async_get") as mock_device_registry_get,
        patch("custom_components.keymaster.async_generate_lovelace", new_callable=AsyncMock),
        patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            new_callable=AsyncMock,
        ),
    ):
        mock_coordinator = mock_coordinator_class.return_value
        mock_coordinator.initial_setup = AsyncMock()
        mock_coordinator.async_refresh = AsyncMock()
        mock_coordinator.last_update_success = True
        mock_coordinator.add_lock = AsyncMock()
        mock_coordinator.kmlocks = {entry.entry_id: Mock()}
        mock_coordinator.async_flush_pending_save_data_if_setup_complete = AsyncMock()

        mock_device_registry = Mock()
        mock_device_registry.async_get_or_create = Mock()
        mock_device_registry_get.return_value = mock_device_registry

        assert await async_setup_entry(hass, entry)

    device_registry_call = mock_device_registry.async_get_or_create.call_args.kwargs
    assert device_registry_call["via_device_id"] is None

    add_lock_await_args = mock_coordinator.add_lock.await_args
    assert add_lock_await_args is not None
    add_lock_kwargs = add_lock_await_args.kwargs
    assert add_lock_kwargs["update"] is True


async def test_setup_failure_after_add_lock_flushes_pending_save(hass):
    """Test deferred save work is flushed when post-add setup fails."""
    entry_data = _build_entry_data("front_door", "lock.front_door")
    entry = MockConfigEntry(domain=DOMAIN, title="Front Door", data=entry_data, version=4)
    entry.add_to_hass(hass)

    hass.data.setdefault(DOMAIN, {})
    coordinator = Mock()
    coordinator.kmlocks = {}
    coordinator.add_lock = AsyncMock()
    coordinator.async_get_lock_coordinator = Mock(return_value=Mock())
    coordinator.async_flush_pending_save_data_if_setup_complete = AsyncMock()
    hass.data[DOMAIN][COORDINATOR] = coordinator

    with (
        patch("custom_components.keymaster.async_setup_services", new_callable=AsyncMock),
        patch("custom_components.keymaster.dr.async_get"),
        patch("custom_components.keymaster.async_update_large_lock_repair_issue"),
        patch(
            "custom_components.keymaster.async_update_all_large_lock_repair_issues",
            new_callable=AsyncMock,
        ),
        patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            new_callable=AsyncMock,
            side_effect=RuntimeError("platform failed"),
        ),
        pytest.raises(RuntimeError, match="platform failed"),
    ):
        await async_setup_entry(hass, entry)

    coordinator.add_lock.assert_awaited_once()
    coordinator.async_flush_pending_save_data_if_setup_complete.assert_awaited_once_with(
        entry.entry_id
    )


async def test_setup_failure_flush_error_does_not_mask_original_error(hass):
    """Test a failed deferred-save flush does not replace the setup failure."""
    entry_data = _build_entry_data("front_door", "lock.front_door")
    entry = MockConfigEntry(domain=DOMAIN, title="Front Door", data=entry_data, version=4)
    entry.add_to_hass(hass)

    hass.data.setdefault(DOMAIN, {})
    coordinator = Mock()
    coordinator.kmlocks = {}
    coordinator.add_lock = AsyncMock()
    coordinator.async_get_lock_coordinator = Mock(return_value=Mock())
    coordinator.async_flush_pending_save_data_if_setup_complete = AsyncMock(
        side_effect=RuntimeError("flush failed")
    )
    hass.data[DOMAIN][COORDINATOR] = coordinator

    with (
        patch("custom_components.keymaster.async_setup_services", new_callable=AsyncMock),
        patch("custom_components.keymaster.dr.async_get"),
        patch("custom_components.keymaster.async_update_large_lock_repair_issue"),
        patch(
            "custom_components.keymaster.async_update_all_large_lock_repair_issues",
            new_callable=AsyncMock,
        ),
        patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            new_callable=AsyncMock,
            side_effect=RuntimeError("platform failed"),
        ),
        pytest.raises(RuntimeError, match="platform failed"),
    ):
        await async_setup_entry(hass, entry)


async def test_unload_vs_remove_lock_preservation(
    hass,
    mock_async_call_later,
    lock_kwikset_910,
    integration,
):
    """Test that unloading does not delete the lock, but removing does."""

    entry = MockConfigEntry(domain=DOMAIN, title="frontdoor", data=CONFIG_DATA, version=3)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    coordinator = hass.data[DOMAIN][COORDINATOR]
    assert entry.entry_id in coordinator.kmlocks
    assert entry.entry_id in hass.data[DOMAIN][LOCK_COORDINATORS]

    # Set up a mock provider to ensure line 240 is covered
    kmlock = coordinator.kmlocks[entry.entry_id]
    mock_provider = AsyncMock()
    kmlock.provider = mock_provider

    # Unload should NOT delete the lock from the coordinator
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.entry_id in coordinator.kmlocks
    mock_provider.async_unload.assert_awaited_once()

    # Remove should delete the lock from the coordinator
    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.entry_id not in coordinator.kmlocks
    assert DOMAIN not in hass.data or entry.entry_id not in hass.data[DOMAIN].get(
        LOCK_COORDINATORS,
        {},
    )


async def test_delete_coordinator_with_data_none(hass) -> None:
    """Test that delete_coordinator removes the coordinator when coordinator.data is None."""
    coordinator = KeymasterCoordinator(hass)
    coordinator.data = None  # type: ignore[assignment]
    coordinator.async_remove_data = AsyncMock()
    coordinator.async_shutdown = AsyncMock()
    hass.data[DOMAIN] = {COORDINATOR: coordinator}

    # Simulate no other config entries exist
    entry = MockConfigEntry(domain=DOMAIN, title="Front Door", data={})
    entry.add_to_hass(hass)

    await delete_coordinator(hass, entry.entry_id, utcnow())

    assert DOMAIN not in hass.data
    coordinator.async_remove_data.assert_awaited_once()
    coordinator.async_shutdown.assert_awaited_once()


async def test_async_setup_entry_initial_setup_raises_exception(hass) -> None:
    """Test that async_setup_entry handles setup exception, pops coordinator, and raises ConfigEntryNotReady."""
    config_data = {
        CONF_ALARM_LEVEL_OR_USER_CODE_ENTITY_ID: "sensor.fake",
        CONF_ALARM_TYPE_OR_ACCESS_CONTROL_ENTITY_ID: "sensor.fake",
        CONF_LOCK_ENTITY_ID: "lock.akuvox_relay_a",
        CONF_LOCK_NAME: "Akuvox Relay A",
        CONF_DOOR_SENSOR_ENTITY_ID: "binary_sensor.fake",
        CONF_SLOTS: 1,
        CONF_START: 1,
        CONF_NOTIFY_SCRIPT_NAME: None,
        CONF_HIDE_PINS: False,
    }
    entry = MockConfigEntry(domain=DOMAIN, title="Akuvox Relay A", data=config_data, version=4)
    entry.add_to_hass(hass)

    hass.data.setdefault(DOMAIN, {})
    with (
        patch("custom_components.keymaster.async_setup_services", new_callable=AsyncMock),
        patch("custom_components.keymaster.KeymasterCoordinator") as mock_coordinator_class,
    ):
        mock_coordinator = mock_coordinator_class.return_value

        async def fail_initial_setup() -> None:
            history = get_history(hass, entry.entry_id)
            assert history is not None
            history.fail(Operation.CONNECT, Reason.DISCONNECTED)
            raise ValueError("Failed to connect")

        mock_coordinator.initial_setup = AsyncMock(side_effect=fail_initial_setup)

        with pytest.raises(ConfigEntryNotReady):
            await async_setup_entry(hass, entry)

        assert COORDINATOR not in hass.data[DOMAIN]
        assert get_history(hass, entry.entry_id) is None


async def test_async_setup_entry_setup_success_false(hass) -> None:
    """Test that async_setup_entry handles setup_success is False, pops coordinator, and raises ConfigEntryNotReady."""
    config_data = {
        CONF_ALARM_LEVEL_OR_USER_CODE_ENTITY_ID: "sensor.fake",
        CONF_ALARM_TYPE_OR_ACCESS_CONTROL_ENTITY_ID: "sensor.fake",
        CONF_LOCK_ENTITY_ID: "lock.akuvox_relay_a",
        CONF_LOCK_NAME: "Akuvox Relay A",
        CONF_DOOR_SENSOR_ENTITY_ID: "binary_sensor.fake",
        CONF_SLOTS: 1,
        CONF_START: 1,
        CONF_NOTIFY_SCRIPT_NAME: None,
        CONF_HIDE_PINS: False,
    }
    entry = MockConfigEntry(domain=DOMAIN, title="Akuvox Relay A", data=config_data, version=4)
    entry.add_to_hass(hass)

    hass.data.setdefault(DOMAIN, {})
    with (
        patch("custom_components.keymaster.async_setup_services", new_callable=AsyncMock),
        patch("custom_components.keymaster.KeymasterCoordinator") as mock_coordinator_class,
    ):
        mock_coordinator = mock_coordinator_class.return_value
        mock_coordinator.initial_setup = AsyncMock()
        mock_coordinator.async_refresh = AsyncMock()
        mock_coordinator.last_update_success = False
        mock_coordinator.last_exception = RuntimeError("Refresh failed")

        with pytest.raises(ConfigEntryNotReady):
            await async_setup_entry(hass, entry)

        assert COORDINATOR not in hass.data[DOMAIN]


@pytest.fixture(name="fake_lovelace_resources")
def fake_lovelace_resources_fixture(hass):
    """Install a fake Lovelace resource storage collection."""
    items: list[dict] = []
    resources = MagicMock(spec=ResourceStorageCollection)
    resources.loaded = True
    resources.async_items.side_effect = lambda: list(items)

    async def _create(data):
        item = {"id": f"res{len(items)}", **data}
        items.append(item)
        return item

    async def _delete(item_id):
        items[:] = [i for i in items if i["id"] != item_id]

    resources.async_create_item = AsyncMock(side_effect=_create)
    resources.async_delete_item = AsyncMock(side_effect=_delete)
    hass.data[LOVELACE_DOMAIN] = MagicMock()
    hass.data[LOVELACE_DOMAIN].resources = resources
    return items


async def test_reload_preserves_strategy_resource(
    hass,
    lock_kwikset_910,
    integration,
    fake_lovelace_resources,
) -> None:
    """Reloading the only keymaster entry must leave the strategy resource registered."""
    entry = MockConfigEntry(domain=DOMAIN, title="frontdoor", data=CONFIG_DATA, version=3)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id) is True
    await hass.async_block_till_done()
    assert [i for i in fake_lovelace_resources if i["url"] == STRATEGY_PATH]

    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    assert [i for i in fake_lovelace_resources if i["url"] == STRATEGY_PATH]
