"""Tests for the Zigbee2MQTT lock provider."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, NamedTuple
from unittest.mock import ANY, AsyncMock, MagicMock, PropertyMock, patch

import pytest

from custom_components.keymaster.const import CONF_SLOTS, CONF_START
from custom_components.keymaster.exceptions import LockDisconnected, LockOperationFailed
from custom_components.keymaster.failure_history import (
    FailureAttempt,
    Operation,
    Reason,
    get_history,
    start_history,
)
from custom_components.keymaster.providers._base import CodeSlot
from custom_components.keymaster.providers.zigbee2mqtt import (
    Zigbee2MQTTLockProvider,
    _get_pin_code_value,
    _mqtt_payload_pin_has_code_value,
)
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr, entity_registry as er


class ReceiveMessage(NamedTuple):
    """Mock MQTT receive message."""

    topic: str
    payload: str
    qos: int
    retain: bool


@pytest.fixture
def mock_hass():
    """Create a mock Home Assistant instance."""
    hass = MagicMock(spec=HomeAssistant)
    hass.config_entries = MagicMock()
    hass.data = {}
    hass.states = MagicMock()

    def async_create_task(coro):
        return asyncio.create_task(coro)

    hass.async_create_task = MagicMock(side_effect=async_create_task)
    return hass


@pytest.fixture
def mock_entity_registry():
    """Create a mock entity registry."""
    reg = MagicMock(spec=er.EntityRegistry)
    reg.async_get.return_value = None
    return reg


@pytest.fixture
def mock_device_registry():
    """Create a mock device registry."""
    reg = MagicMock(spec=dr.DeviceRegistry)
    reg.async_get.return_value = None
    return reg


@pytest.fixture
def mock_config_entry():
    """Create a mock keymaster config entry."""
    entry = MagicMock()
    entry.entry_id = "keymaster_test_entry"
    entry.data = {CONF_START: 1, CONF_SLOTS: 6}
    return entry


@pytest.fixture
def provider(mock_hass, mock_entity_registry, mock_device_registry, mock_config_entry):
    """Create a Zigbee2MQTTLockProvider instance."""
    prov = Zigbee2MQTTLockProvider(
        hass=mock_hass,
        lock_entity_id="lock.test_lock",
        keymaster_config_entry=mock_config_entry,
        device_registry=mock_device_registry,
        entity_registry=mock_entity_registry,
    )
    prov.state_wait_timeout = 0.0
    return prov


@pytest.fixture(autouse=True)
def mock_mqtt_enabled():
    """Mock mqtt_config_entry_enabled to return True by default."""
    with patch(
        "custom_components.keymaster.providers.zigbee2mqtt.mqtt_config_entry_enabled",
        return_value=True,
    ) as mock:
        yield mock


async def test_failure_history_for_failed_slot_query(provider, mock_hass):
    """MQTT query failures retain the class but not its message."""
    start_history(mock_hass, provider.keymaster_config_entry.entry_id)
    provider._handle_usercode_query_result(2, LockOperationFailed("SECRET_PIN"))
    history = get_history(mock_hass, provider.keymaster_config_entry.entry_id)
    assert history is not None
    assert history.records[0].reason == Reason.SERVICE_FAILED
    assert history.records[0].slot == 2
    assert "SECRET_PIN" not in repr(history.records)


async def test_mqtt_publish_disconnect_preserves_cause_class(provider, mock_hass):
    """A child-task publish error is classified without retaining its secret message."""
    start_history(mock_hass, provider.keymaster_config_entry.entry_id)
    history = get_history(mock_hass, provider.keymaster_config_entry.entry_id)
    assert history is not None
    provider.keymaster_config_entry.data[CONF_SLOTS] = 1
    setup_successful_connect(provider, mock_hass)
    with (
        patch(
            "homeassistant.components.mqtt.async_publish",
            AsyncMock(side_effect=OSError("SECRET")),
        ),
        FailureAttempt(history, Operation.READ) as attempt,
    ):
        assert await provider.async_get_usercodes() == []
    assert attempt.recorded
    assert [(r.slot, r.reason, r.exception_class) for r in history.records] == [
        (1, Reason.DISCONNECTED, "OSError")
    ]
    assert "SECRET" not in repr(history.records)


async def test_mqtt_publish_service_failures_preserve_distinct_causes(provider, mock_hass):
    """Wrapped service failures retain their class and do not coalesce across causes."""
    start_history(mock_hass, provider.keymaster_config_entry.entry_id)
    history = get_history(mock_hass, provider.keymaster_config_entry.entry_id)
    assert history is not None
    provider.keymaster_config_entry.data[CONF_SLOTS] = 1
    setup_successful_connect(provider, mock_hass)
    with patch(
        "homeassistant.components.mqtt.async_publish",
        AsyncMock(side_effect=[HomeAssistantError("SECRET"), ServiceValidationError("SECRET")]),
    ):
        for _ in range(2):
            with FailureAttempt(history, Operation.READ):
                await provider.async_get_usercodes()
    assert [(r.reason, r.exception_class) for r in history.records] == [
        (Reason.SERVICE_FAILED, "HomeAssistantError"),
        (Reason.SERVICE_FAILED, "ServiceValidationError"),
    ]
    assert "SECRET" not in repr(history.records)


@pytest.mark.parametrize(
    ("error", "raised", "reason"),
    [
        (OSError("SECRET"), LockDisconnected, Reason.DISCONNECTED),
        (ServiceValidationError("SECRET"), LockOperationFailed, Reason.SERVICE_FAILED),
    ],
)
async def test_wrapped_write_failure_records_source_once(
    provider, mock_hass, error, raised, reason
):
    """A provider-specific source failure suppresses the generic attempt fallback."""
    start_history(mock_hass, provider.keymaster_config_entry.entry_id)
    history = get_history(mock_hass, provider.keymaster_config_entry.entry_id)
    assert history is not None
    setup_successful_connect(provider, mock_hass)
    with (
        patch("homeassistant.components.mqtt.async_publish", AsyncMock(side_effect=error)),
        pytest.raises(raised),
        FailureAttempt(history, Operation.SET, 2),
    ):
        await provider.async_set_usercode(2, "SECRET_PIN")
    assert len(history.records) == 1
    assert (history.records[0].reason, history.records[0].exception_class) == (
        reason,
        type(error).__name__,
    )
    assert "SECRET" not in repr(history.records)


async def test_unrelated_disconnect_without_cause(provider, mock_hass):
    """A disconnected query without a chained cause keeps its own class."""
    start_history(mock_hass, provider.keymaster_config_entry.entry_id)
    provider._handle_usercode_query_result(1, LockDisconnected("SECRET"))
    history = get_history(mock_hass, provider.keymaster_config_entry.entry_id)
    assert history is not None
    assert history.records[0].reason == Reason.DISCONNECTED
    assert history.records[0].exception_class == "LockDisconnected"


async def test_cached_slot_refresh_does_not_close_failure_run(provider, mock_hass):
    """A forced-refresh fallback reads cache only and cannot establish recovery."""
    start_history(mock_hass, provider.keymaster_config_entry.entry_id)
    history = get_history(mock_hass, provider.keymaster_config_entry.entry_id)
    assert history is not None
    history.fail(Operation.READ, Reason.DISCONNECTED, slot=2)
    provider._usercodes_cache[2] = CodeSlot(2, None, True)
    with FailureAttempt(history, Operation.READ, 2) as attempt:
        assert await provider.async_refresh_usercode(2) == CodeSlot(2, None, True)
    assert attempt.cached_only
    history.fail(Operation.READ, Reason.DISCONNECTED, slot=2)
    assert len(history.records) == 1
    assert history.records[0].count == 2


async def test_mixed_read_identifies_cached_slots(provider, mock_hass):
    """A read mixing cached and queried slots identifies only the cached slots."""
    start_history(mock_hass, provider.keymaster_config_entry.entry_id)
    history = get_history(mock_hass, provider.keymaster_config_entry.entry_id)
    assert history is not None
    provider.keymaster_config_entry.data[CONF_SLOTS] = 2
    provider._usercodes_cache[1] = CodeSlot(1, "1234", True)
    setup_successful_connect(provider, mock_hass)
    with (
        patch.object(
            provider, "_async_query_slot", AsyncMock(return_value=CodeSlot(2, None, False))
        ),
        FailureAttempt(history, Operation.READ) as attempt,
    ):
        await provider.async_get_usercodes()
    assert not attempt.cached_only
    assert attempt.cached_slots == {1}


def setup_successful_connect(
    provider,
    mock_hass,
    device_name="my_lock",
    identifiers=None,
):
    """Set up registry and entity mocks for a successful connection."""
    if identifiers is None:
        identifiers = {("mqtt", "zigbee2mqtt_my_lock")}

    # 1. Entity Registry Setup
    lock_entry = MagicMock()
    lock_entry.config_entry_id = "mqtt_config_entry_id"
    lock_entry.platform = "mqtt"
    lock_entry.device_id = "my_lock_device_id"
    provider.entity_registry.async_get.return_value = lock_entry

    # 2. Device Registry Setup
    device_entry = MagicMock()
    device_entry.identifiers = identifiers
    device_entry.name = device_name
    provider.device_registry.async_get.return_value = device_entry


async def connect_provider(provider, mock_hass):
    """Successfully connect the provider in tests."""
    setup_successful_connect(provider, mock_hass)
    with patch(
        "homeassistant.components.mqtt.async_subscribe", new_callable=AsyncMock
    ) as mock_subscribe:
        mock_subscribe.return_value = lambda: None
        result = await provider.async_connect()
        assert result is True
        return mock_subscribe


class TestProperties:
    """Test Zigbee2MQTTLockProvider properties."""

    def test_domain(self, provider):
        """Test domain property."""
        assert provider.domain == "mqtt"

    def test_supports_push_updates(self, provider):
        """Test supports_push_updates property."""
        assert provider.supports_push_updates is True

    def test_supports_connection_status(self, provider):
        """Test supports_connection_status property."""
        assert provider.supports_connection_status is True

    def test_lock_event_label_is_authoritative(self, provider):
        """Test lock_event_label_is_authoritative property."""
        assert provider.lock_event_label_is_authoritative is True


class TestConnect:
    """Test Zigbee2MQTTLockProvider async_connect."""

    async def test_connect_success(self, provider, mock_hass):
        """Test successful connection and dynamic topic derivation."""
        mock_subscribe = await connect_provider(provider, mock_hass)

        assert provider.connected is True
        assert provider.base_topic == "zigbee2mqtt/my_lock"
        assert provider.set_topic == "zigbee2mqtt/my_lock/set"
        assert provider.get_topic == "zigbee2mqtt/my_lock/get"
        assert provider.state_topic == "zigbee2mqtt/my_lock"
        mock_subscribe.assert_called_once_with(mock_hass, "zigbee2mqtt/my_lock", ANY)

    async def test_connect_success_rename_device(self, provider, mock_hass):
        """Test that device rename behavior handles identifiers and name fallbacks."""
        # 1. With device_entry.name set, base_topic reflects the device's friendly name
        await connect_provider(provider, mock_hass)
        assert provider.base_topic == "zigbee2mqtt/my_lock"

        device_entry = provider.device_registry.async_get.return_value
        device_entry.name = "new_lock_name"

        assert provider.base_topic == "zigbee2mqtt/new_lock_name"

        # 2. When device_entry.name is None/empty, fallback to zigbee2mqtt identifier suffix
        device_entry.name = None
        assert provider.base_topic == "zigbee2mqtt/my_lock"
        assert provider.set_topic == "zigbee2mqtt/my_lock/set"
        assert provider.get_topic == "zigbee2mqtt/my_lock/get"
        assert provider.state_topic == "zigbee2mqtt/my_lock"

    async def test_connect_entity_not_found(self, provider):
        """Test connection fails when lock entity is not found in Entity Registry."""
        provider.entity_registry.async_get.return_value = None

        with patch("custom_components.keymaster.providers.zigbee2mqtt._LOGGER.error") as mock_log:
            result = await provider.async_connect()

        assert result is False
        assert provider.connected is False
        mock_log.assert_called_once_with(
            "[Zigbee2MQTTProvider] Can't find lock in Entity Registry: %s",
            "lock.test_lock",
        )

    async def test_connect_platform_not_mqtt(self, provider):
        """Test connection fails when lock entity platform is not mqtt."""
        lock_entry = MagicMock()
        lock_entry.platform = "zwave_js"
        provider.entity_registry.async_get.return_value = lock_entry

        with patch("custom_components.keymaster.providers.zigbee2mqtt._LOGGER.error") as mock_log:
            result = await provider.async_connect()

        assert result is False
        assert provider.connected is False
        mock_log.assert_called_once_with(
            "[Zigbee2MQTTProvider] Lock platform is not mqtt: %s (%s)",
            "lock.test_lock",
            "zwave_js",
        )

    async def test_connect_device_not_found(self, provider):
        """Test connection fails when lock device is not found in registry."""
        lock_entry = MagicMock()
        lock_entry.config_entry_id = "mqtt_config_entry_id"
        lock_entry.platform = "mqtt"
        lock_entry.device_id = "my_lock_device_id"
        provider.entity_registry.async_get.return_value = lock_entry
        provider.device_registry.async_get.return_value = None

        with patch("custom_components.keymaster.providers.zigbee2mqtt._LOGGER.error") as mock_log:
            result = await provider.async_connect()

        assert result is False
        assert provider.connected is False
        mock_log.assert_called_once_with(
            "[Zigbee2MQTTProvider] Can't find lock device in Device Registry: %s",
            "lock.test_lock",
        )

    async def test_connect_platform_not_z2m(self, provider, mock_hass):
        """Test connection fails when lock device is not a Z2M device."""
        setup_successful_connect(provider, mock_hass, identifiers={("mqtt", "not_z2m_device")})
        with patch("custom_components.keymaster.providers.zigbee2mqtt._LOGGER.error") as mock_log:
            result = await provider.async_connect()
        assert result is False
        assert provider.connected is False
        mock_log.assert_called_once_with(
            "[Zigbee2MQTTProvider] Lock device is not a Zigbee2MQTT device: %s",
            "lock.test_lock",
        )

    async def test_connect_handles_bulk_users_message(self, provider, mock_hass):
        """Test that incoming bulk users messages update the cache."""
        setup_successful_connect(provider, mock_hass)

        callback_captured: Any = None

        def mock_subscribe(hass, topic, callback_fn):
            nonlocal callback_captured
            callback_captured = callback_fn
            return lambda: None

        with patch(
            "homeassistant.components.mqtt.async_subscribe", new_callable=AsyncMock
        ) as mock_sub:
            mock_sub.side_effect = mock_subscribe
            await provider.async_connect()

        assert callback_captured is not None

        payload = {
            "users": {
                "1": {"pin_code": "1234", "status": "enabled"},
                "2": {"pin_code": "", "status": "disabled"},
                "3": {"status": "disabled"},
                "4": {"status": "enabled"},
                "5": {"pin_code": 0, "status": "enabled"},
                "6": {"pin_code": True, "status": "enabled"},
                "invalid": {"pin_code": "0000", "status": "enabled"},
            }
        }
        msg = ReceiveMessage("zigbee2mqtt/my_lock", json.dumps(payload), 0, False)

        callback_captured(msg)

        # Check cache
        assert provider._usercodes_cache[1] == CodeSlot(slot_num=1, code="1234", in_use=True)
        assert provider._usercodes_cache[2] == CodeSlot(slot_num=2, code=None, in_use=False)
        assert provider._usercodes_cache[3] == CodeSlot(slot_num=3, code=None, in_use=False)
        assert provider._usercodes_cache[4] == CodeSlot(slot_num=4, code=None, in_use=True)
        assert provider._usercodes_cache[5] == CodeSlot(slot_num=5, code="0", in_use=True)
        assert provider._usercodes_cache[6] == CodeSlot(slot_num=6, code=None, in_use=False)
        assert "invalid" not in provider._usercodes_cache

    async def test_connect_handles_single_pin_code_message(self, provider, mock_hass):
        """Test that incoming single pin code messages update the cache."""
        setup_successful_connect(provider, mock_hass)

        callback_captured: Any = None

        def mock_subscribe(hass, topic, callback_fn):
            nonlocal callback_captured
            callback_captured = callback_fn
            return lambda: None

        with patch(
            "homeassistant.components.mqtt.async_subscribe", new_callable=AsyncMock
        ) as mock_sub:
            mock_sub.side_effect = mock_subscribe
            await provider.async_connect()

        # Test single updates.
        payload1 = {"pin_code": {"user": 1, "pin_code": "5678", "user_enabled": True}}
        callback_captured(ReceiveMessage("zigbee2mqtt/my_lock", json.dumps(payload1), 0, False))
        assert provider._usercodes_cache[1] == CodeSlot(slot_num=1, code="5678", in_use=True)

        payload2 = {"pin_code": {"user": 2, "user_enabled": True}}
        callback_captured(ReceiveMessage("zigbee2mqtt/my_lock", json.dumps(payload2), 0, False))
        assert provider._usercodes_cache[2] == CodeSlot(slot_num=2, code=None, in_use=True)

        payload3 = {"pin_code": {"user": 3, "user_enabled": False}}
        callback_captured(ReceiveMessage("zigbee2mqtt/my_lock", json.dumps(payload3), 0, False))
        assert provider._usercodes_cache[3] == CodeSlot(slot_num=3, code=None, in_use=False)

        payload4 = {"pin_code": {"user": 4, "pin_code": 0, "user_enabled": True}}
        callback_captured(ReceiveMessage("zigbee2mqtt/my_lock", json.dumps(payload4), 0, False))
        assert provider._usercodes_cache[4] == CodeSlot(slot_num=4, code="0", in_use=True)

        payload5 = {"pin_code": {"user": 5, "pin_code": False, "user_enabled": True}}
        callback_captured(ReceiveMessage("zigbee2mqtt/my_lock", json.dumps(payload5), 0, False))
        assert provider._usercodes_cache[5] == CodeSlot(slot_num=5, code=None, in_use=False)

    async def test_connect_ignores_invalid_json(self, provider, mock_hass):
        """Test that invalid json payloads are handled gracefully."""
        setup_successful_connect(provider, mock_hass)

        callback_captured = None

        def mock_subscribe(hass, topic, callback_fn):
            nonlocal callback_captured
            callback_captured = callback_fn
            return lambda: None

        with patch(
            "homeassistant.components.mqtt.async_subscribe", new_callable=AsyncMock
        ) as mock_sub:
            mock_sub.side_effect = mock_subscribe
            await provider.async_connect()

        msg = ReceiveMessage("zigbee2mqtt/my_lock", "invalid json", 0, False)

        assert callback_captured is not None
        with patch("custom_components.keymaster.providers.zigbee2mqtt._LOGGER.error") as mock_log:
            callback_captured(msg)
        assert len(provider._usercodes_cache) == 0
        assert provider._initial_state_received is not None
        assert not provider._initial_state_received.is_set()
        mock_log.assert_not_called()

    async def test_connect_ignores_non_object_json(self, provider, mock_hass):
        """Test that non-object JSON payloads are ignored gracefully."""
        setup_successful_connect(provider, mock_hass)

        callback_captured = None

        def mock_subscribe(hass, topic, callback_fn):
            nonlocal callback_captured
            callback_captured = callback_fn
            return lambda: None

        with patch(
            "homeassistant.components.mqtt.async_subscribe", new_callable=AsyncMock
        ) as mock_sub:
            mock_sub.side_effect = mock_subscribe
            await provider.async_connect()

        assert callback_captured is not None
        callback_captured(ReceiveMessage("zigbee2mqtt/my_lock", "[1, 2, 3]", 0, False))

        assert provider._usercodes_cache == {}
        assert provider._initial_state_received is not None
        assert not provider._initial_state_received.is_set()
        provider.hass.async_create_task.assert_not_called()

    async def test_connect_valid_dict_json_sets_initial_state(self, provider, mock_hass):
        """Test that a valid JSON object payload marks the initial state received."""
        setup_successful_connect(provider, mock_hass)

        callback_captured = None

        def mock_subscribe(hass, topic, callback_fn):
            nonlocal callback_captured
            callback_captured = callback_fn
            return lambda: None

        with patch(
            "homeassistant.components.mqtt.async_subscribe", new_callable=AsyncMock
        ) as mock_sub:
            mock_sub.side_effect = mock_subscribe
            await provider.async_connect()

        assert callback_captured is not None
        assert provider._initial_state_received is not None
        assert not provider._initial_state_received.is_set()

        payload = {"users": {"1": {"pin_code": "1234", "status": "enabled"}}}
        callback_captured(ReceiveMessage("zigbee2mqtt/my_lock", json.dumps(payload), 0, False))

        assert provider._usercodes_cache[1] == CodeSlot(slot_num=1, code="1234", in_use=True)
        assert provider._initial_state_received.is_set()

    async def test_get_usercodes_waits_after_only_malformed_payloads(self, provider, mock_hass):
        """Test malformed payloads do not skip the retained-state wait."""
        mock_subscribe = await connect_provider(provider, mock_hass)
        callback_captured = mock_subscribe.call_args[0][2]
        provider.state_wait_timeout = 0.05

        callback_captured(ReceiveMessage("zigbee2mqtt/my_lock", "invalid json", 0, False))

        async def mock_query_slot(slot_num):
            return CodeSlot(slot_num=slot_num, code=f"{slot_num}" * 4, in_use=True)

        with patch.object(provider, "_async_query_slot", side_effect=mock_query_slot) as mock_query:
            task = asyncio.create_task(provider.async_get_usercodes())
            await asyncio.sleep(0.01)
            assert not task.done()

            result = await task

        assert mock_query.call_count == 6
        assert len(result) == 6
        assert result[0] == CodeSlot(slot_num=1, code="1111", in_use=True)

    def test_cache_slot_and_resolve_resolves_pending_future_once(self, provider):
        """Test caching a slot resolves a pending future only while it is not done."""
        future = MagicMock()
        future.done.side_effect = [False, True]
        slot_data = CodeSlot(slot_num=1, code="1234", in_use=True)
        provider._pending_usercode_futures[1] = future

        provider._cache_slot_and_resolve(slot_data)
        provider._cache_slot_and_resolve(slot_data)

        assert provider._usercodes_cache[1] == slot_data
        future.set_result.assert_called_once_with(slot_data)

    def test_cache_slot_and_resolve_skips_done_future(self, provider):
        """Test caching a slot does not resolve an already-done pending future."""
        future = MagicMock()
        future.done.return_value = True
        slot_data = CodeSlot(slot_num=2, code=None, in_use=False)
        provider._pending_usercode_futures[2] = future

        provider._cache_slot_and_resolve(slot_data)

        assert provider._usercodes_cache[2] == slot_data
        future.set_result.assert_not_called()

    def test_handle_bulk_users_payload_skips_invalid_entries(self, provider):
        """Test invalid bulk users entries skip only those slots."""
        provider._handle_bulk_users_payload(
            {
                "bad": {"pin_code": "0000", "status": "enabled"},
                "2": "not a dict",
                "1": {"pin_code": "1234", "status": "enabled"},
            }
        )

        assert provider._usercodes_cache == {1: CodeSlot(slot_num=1, code="1234", in_use=True)}

    def test_code_slot_payload_pin_absent_and_present_branches(self, provider):
        """Test pin_code-absent branches differ from present-without-value branches."""
        assert provider._code_slot_from_bulk_user(1, {"status": "enabled"}) == CodeSlot(
            slot_num=1, code=None, in_use=True
        )
        assert provider._code_slot_from_bulk_user(
            2, {"pin_code": "", "status": "enabled"}
        ) == CodeSlot(slot_num=2, code=None, in_use=False)
        assert provider._code_slot_from_pin_data(3, {"user": 3, "user_enabled": True}) == CodeSlot(
            slot_num=3, code=None, in_use=True
        )
        assert provider._code_slot_from_pin_data(
            4, {"user": 4, "pin_code": "", "user_enabled": True}
        ) == CodeSlot(slot_num=4, code=None, in_use=False)


class TestIsConnected:
    """Test Zigbee2MQTTLockProvider async_is_connected."""

    async def test_is_connected_not_connected_initially(self, provider):
        """Test it returns False before connection."""
        assert await provider.async_is_connected() is False

    async def test_is_connected_success(self, provider, mock_hass):
        """Test it returns True when connected and registry confirms."""
        await connect_provider(provider, mock_hass)
        mock_state = MagicMock()
        mock_state.state = "locked"
        mock_hass.states.get.return_value = mock_state
        assert await provider.async_is_connected() is True

    async def test_is_connected_state_unavailable(self, provider, mock_hass):
        """Test it returns False when state is unavailable."""
        await connect_provider(provider, mock_hass)
        mock_state = MagicMock()
        mock_state.state = STATE_UNAVAILABLE
        mock_hass.states.get.return_value = mock_state
        assert await provider.async_is_connected() is False
        assert provider.connected is False

    async def test_is_connected_state_unknown(self, provider, mock_hass):
        """Test it returns False when state is unknown."""
        await connect_provider(provider, mock_hass)
        mock_state = MagicMock()
        mock_state.state = STATE_UNKNOWN
        mock_hass.states.get.return_value = mock_state
        assert await provider.async_is_connected() is False
        assert provider.connected is False

    async def test_is_connected_state_none(self, provider, mock_hass):
        """Test it returns False when state is None."""
        await connect_provider(provider, mock_hass)
        mock_hass.states.get.return_value = None
        assert await provider.async_is_connected() is False
        assert provider.connected is False

    async def test_is_connected_registry_missing(self, provider, mock_hass):
        """Test it returns False if entity is removed from registry."""
        await connect_provider(provider, mock_hass)
        provider.entity_registry.async_get.return_value = None

        assert await provider.async_is_connected() is False
        assert provider.connected is False

    async def test_is_connected_platform_changed(self, provider, mock_hass):
        """Test it returns False if entity platform changes."""
        await connect_provider(provider, mock_hass)
        lock_entry = MagicMock()
        lock_entry.platform = "other"
        provider.entity_registry.async_get.return_value = lock_entry

        assert await provider.async_is_connected() is False
        assert provider.connected is False


class TestUsercodeOperations:
    """Test user code operations in Zigbee2MQTTLockProvider."""

    async def test_get_usercodes_not_connected(self, provider):
        """Test get_usercodes returns empty list when not connected."""
        result = await provider.async_get_usercodes()
        assert result == []

    async def test_get_usercodes_success(self, provider, mock_hass):
        """Test get_usercodes queries slots concurrently and resolves futures.

        Keymaster slots are 1-based; Z2M user indices are also 1-based.
        """
        mock_subscribe = await connect_provider(provider, mock_hass)
        callback_captured = mock_subscribe.call_args[0][2]

        publish_calls = []

        async def mock_publish(hass, topic, payload, qos=0, retain=False):
            publish_calls.append((topic, payload))
            parsed = json.loads(payload)
            km_slot = parsed["pin_code"]["user"]

            response_payload = {
                "pin_code": {
                    "user": km_slot,
                    "pin_code": f"pin_{km_slot}",
                    "user_enabled": True,
                }
            }
            msg = ReceiveMessage("zigbee2mqtt/my_lock", json.dumps(response_payload), 0, False)
            callback_captured(msg)

        with patch("homeassistant.components.mqtt.async_publish", side_effect=mock_publish):
            result = await provider.async_get_usercodes()

            # Keymaster slots 1-6
            assert len(publish_calls) == 6
            for i in range(1, 7):
                assert (
                    "zigbee2mqtt/my_lock/get",
                    json.dumps({"pin_code": {"user": i}}),
                ) in publish_calls

            assert len(result) == 6
            assert result[0] == CodeSlot(slot_num=1, code="pin_1", in_use=True)
            assert result[5] == CodeSlot(slot_num=6, code="pin_6", in_use=True)

    async def test_get_usercodes_timeout_no_cache_returns_empty(self, provider, mock_hass):
        """Test that get_usercodes returns an empty list when query times out with no cache."""
        await connect_provider(provider, mock_hass)

        with (
            patch("homeassistant.components.mqtt.async_publish", new_callable=AsyncMock),
            patch("asyncio.wait_for", side_effect=asyncio.TimeoutError),
        ):
            result = await provider.async_get_usercodes()
            assert result == []

    async def test_get_usercodes_timeout_with_cache_uses_cache(self, provider, mock_hass):
        """Test that get_usercodes falls back to cache when query times out."""
        await connect_provider(provider, mock_hass)

        # Pre-populate cache for all 6 slots (Keymaster 1-based)
        for i in range(1, 7):
            provider._usercodes_cache[i] = CodeSlot(slot_num=i, code=f"cached_{i}", in_use=True)

        with (
            patch("homeassistant.components.mqtt.async_publish", new_callable=AsyncMock),
            patch("asyncio.wait_for", side_effect=asyncio.TimeoutError),
        ):
            result = await provider.async_get_usercodes()

        assert len(result) == 6
        for i in range(1, 7):
            assert result[i - 1] == CodeSlot(slot_num=i, code=f"cached_{i}", in_use=True)

    async def test_get_usercode_cached(self, provider):
        """Test get_usercode retrieves from cache."""
        provider._usercodes_cache[3] = CodeSlot(slot_num=3, code="5678", in_use=True)

        result = await provider.async_get_usercode(3)
        assert result == CodeSlot(slot_num=3, code="5678", in_use=True)

        result_missing = await provider.async_get_usercode(4)
        assert result_missing is None

    async def test_set_usercode_not_connected(self, provider):
        """Test set_usercode returns False when not connected."""
        result = await provider.async_set_usercode(1, "1234")
        assert result is False

    async def test_set_usercode_success(self, provider, mock_hass):
        """Test set_usercode publishes correct payload and updates cache.

        Keymaster slot 2 → Z2M user 2.
        """
        await connect_provider(provider, mock_hass)

        with patch(
            "homeassistant.components.mqtt.async_publish", new_callable=AsyncMock
        ) as mock_publish:
            result = await provider.async_set_usercode(2, "4321", "Test User")

            assert result is True
            expected_payload = json.dumps(
                {
                    "pin_code": {
                        "user": 2,
                        "user_type": "unrestricted",
                        "user_enabled": True,
                        "pin_code": "4321",
                    }
                }
            )
            mock_publish.assert_called_once_with(
                mock_hass,
                "zigbee2mqtt/my_lock/set",
                expected_payload,
                qos=1,
                retain=False,
            )
            # Cache is keyed by Keymaster slot number
            assert provider._usercodes_cache[2] == CodeSlot(slot_num=2, code="4321", in_use=True)

    async def test_set_usercode_publish_failure_oserror(self, provider, mock_hass):
        """Test that OSError on publish raises LockDisconnected."""
        await connect_provider(provider, mock_hass)

        with patch(
            "homeassistant.components.mqtt.async_publish", side_effect=OSError("Network down")
        ):
            with pytest.raises(LockDisconnected):
                await provider.async_set_usercode(2, "1234")

            assert 2 not in provider._usercodes_cache

    async def test_set_usercode_publish_failure_haerror(self, provider, mock_hass):
        """Test that HomeAssistantError on publish raises LockOperationFailed."""
        await connect_provider(provider, mock_hass)

        with patch(
            "homeassistant.components.mqtt.async_publish",
            side_effect=HomeAssistantError("Publish failed"),
        ):
            with pytest.raises(LockOperationFailed):
                await provider.async_set_usercode(2, "1234")

            assert 2 not in provider._usercodes_cache

    async def test_set_usercode_mqtt_disabled(self, provider, mock_hass):
        """Test that set_usercode raises LockDisconnected when MQTT is disabled."""
        await connect_provider(provider, mock_hass)

        with patch(
            "custom_components.keymaster.providers.zigbee2mqtt.mqtt_config_entry_enabled",
            return_value=False,
        ):
            with pytest.raises(LockDisconnected):
                await provider.async_set_usercode(2, "1234")

            assert 2 not in provider._usercodes_cache

    async def test_clear_usercode_not_connected(self, provider):
        """Test clear_usercode returns False when not connected."""
        result = await provider.async_clear_usercode(1)
        assert result is False

    async def test_clear_usercode_success(self, provider, mock_hass):
        """Test clear_usercode publishes correct shape payload and updates cache.

        Keymaster slot 2 → Z2M user 2.
        """
        await connect_provider(provider, mock_hass)

        provider._usercodes_cache[2] = CodeSlot(slot_num=2, code="4321", in_use=True)

        with patch(
            "homeassistant.components.mqtt.async_publish", new_callable=AsyncMock
        ) as mock_publish:
            result = await provider.async_clear_usercode(2)

            assert result is True
            expected_payload = json.dumps(
                {
                    "pin_code": {
                        "user": 2,
                        "user_type": "unrestricted",
                        "user_enabled": False,
                        "pin_code": None,
                    }
                }
            )
            mock_publish.assert_called_once_with(
                mock_hass,
                "zigbee2mqtt/my_lock/set",
                expected_payload,
                qos=1,
                retain=False,
            )
            # Cache is keyed by Keymaster slot number
            assert provider._usercodes_cache[2] == CodeSlot(slot_num=2, code=None, in_use=False)

    async def test_get_usercodes_uses_cache_directly(self, provider, mock_hass):
        """Test that get_usercodes returns cache directly without publishing."""
        await connect_provider(provider, mock_hass)

        for i in range(1, 7):
            provider._usercodes_cache[i] = CodeSlot(slot_num=i, code=f"cached_{i}", in_use=True)

        with patch(
            "homeassistant.components.mqtt.async_publish", new_callable=AsyncMock
        ) as mock_publish:
            result = await provider.async_get_usercodes()

        assert mock_publish.call_count == 0
        assert len(result) == 6
        for i in range(1, 7):
            assert result[i - 1] == CodeSlot(slot_num=i, code=f"cached_{i}", in_use=True)

    async def test_get_usercodes_fallback_to_query_on_missing_cache_slot(self, provider, mock_hass):
        """Test that get_usercodes falls back to query only for slots missing from cache."""
        mock_subscribe = await connect_provider(provider, mock_hass)
        callback_captured = mock_subscribe.call_args[0][2]

        # Pre-populate slots 1-5
        for i in range(1, 6):
            provider._usercodes_cache[i] = CodeSlot(slot_num=i, code=f"cached_{i}", in_use=True)

        publish_calls = []

        async def mock_publish(hass, topic, payload, qos=0, retain=False):
            publish_calls.append((topic, payload))
            parsed = json.loads(payload)
            km_slot = parsed["pin_code"]["user"]
            response_payload = {
                "pin_code": {
                    "user": km_slot,
                    "pin_code": f"queried_{km_slot}",
                    "user_enabled": True,
                }
            }
            msg = ReceiveMessage("zigbee2mqtt/my_lock", json.dumps(response_payload), 0, False)
            callback_captured(msg)

        with patch("homeassistant.components.mqtt.async_publish", side_effect=mock_publish):
            result = await provider.async_get_usercodes()

        # Should only query slot 6
        assert len(publish_calls) == 1
        assert publish_calls[0] == (
            "zigbee2mqtt/my_lock/get",
            json.dumps({"pin_code": {"user": 6}}),
        )
        assert len(result) == 6
        for i in range(1, 6):
            assert result[i - 1] == CodeSlot(slot_num=i, code=f"cached_{i}", in_use=True)
        assert result[5] == CodeSlot(slot_num=6, code="queried_6", in_use=True)

    async def test_get_usercodes_waits_for_initial_state(self, provider, mock_hass):
        """Test that get_usercodes waits for the initial state message to arrive."""
        mock_subscribe = await connect_provider(provider, mock_hass)
        callback_captured = mock_subscribe.call_args[0][2]

        provider.state_wait_timeout = 0.5

        async def run_get_usercodes():
            return await provider.async_get_usercodes()

        with patch(
            "homeassistant.components.mqtt.async_publish", new_callable=AsyncMock
        ) as mock_publish:
            task = asyncio.create_task(run_get_usercodes())
            await asyncio.sleep(0.1)

            # Not finished yet because it is waiting for initial state message
            assert not task.done()

            # Now send the initial state message (containing users)
            response_payload = {
                "users": {
                    "1": {"pin_code": "pin_1", "status": "enabled"},
                    "2": {"pin_code": "pin_2", "status": "enabled"},
                    "3": {"pin_code": "pin_3", "status": "enabled"},
                    "4": {"pin_code": "pin_4", "status": "enabled"},
                    "5": {"pin_code": "pin_5", "status": "enabled"},
                    "6": {"pin_code": "pin_6", "status": "enabled"},
                }
            }
            msg = ReceiveMessage("zigbee2mqtt/my_lock", json.dumps(response_payload), 0, False)
            callback_captured(msg)

            result = await task

        # Should not have published anything to get topic
        assert mock_publish.call_count == 0
        assert len(result) == 6
        for i in range(1, 7):
            assert result[i - 1] == CodeSlot(slot_num=i, code=f"pin_{i}", in_use=True)


class TestLockEvents:
    """Test lock event subscription."""

    async def test_subscribe_lock_events(self, provider, mock_hass):
        """Test subscribing to keypad unlock/lock events works and triggers callback."""
        mock_subscribe = await connect_provider(provider, mock_hass)
        captured_callback = mock_subscribe.call_args[0][2]

        mock_callback = AsyncMock()
        mock_kmlock = MagicMock()

        unsubscribe_fn = provider.subscribe_lock_events(mock_kmlock, mock_callback)

        # 1. Keypad unlock event.
        payload_unlock = {
            "action": "keypad_unlock",
            "action_user": 3,
        }
        msg_unlock = ReceiveMessage("zigbee2mqtt/my_lock", json.dumps(payload_unlock), 0, False)
        captured_callback(msg_unlock)
        await asyncio.sleep(0.01)

        mock_callback.assert_called_once_with(3, "Unlocked via Keypad", 1)
        mock_callback.reset_mock()

        # 2. Keypad lock event.
        payload_lock = {
            "action": "keypad_lock",
            "action_user": 4,
        }
        msg_lock = ReceiveMessage("zigbee2mqtt/my_lock", json.dumps(payload_lock), 0, False)
        captured_callback(msg_lock)
        await asyncio.sleep(0.01)

        mock_callback.assert_called_once_with(4, "Keypad Lock", 5)

        unsubscribe_fn()

    async def test_subscribe_lock_events_ignores_other_actions(self, provider, mock_hass):
        """Test subscribing to keypad unlock/lock events ignores other actions."""
        mock_subscribe = await connect_provider(provider, mock_hass)
        captured_callback = mock_subscribe.call_args[0][2]

        mock_callback = AsyncMock()
        mock_kmlock = MagicMock()

        provider.subscribe_lock_events(mock_kmlock, mock_callback)

        # RF unlock/lock action
        payload1 = {"action": "unlock", "action_user": 3}
        captured_callback(ReceiveMessage("zigbee2mqtt/my_lock", json.dumps(payload1), 0, False))

        payload2 = {"action": "keypad_unlock"}  # Missing user
        captured_callback(ReceiveMessage("zigbee2mqtt/my_lock", json.dumps(payload2), 0, False))

        payload3 = {"action": "keypad_lock", "action_user": "invalid"}  # User not int
        captured_callback(ReceiveMessage("zigbee2mqtt/my_lock", json.dumps(payload3), 0, False))

        captured_callback(ReceiveMessage("zigbee2mqtt/my_lock", "invalid json", 0, False))

        await asyncio.sleep(0.01)
        mock_callback.assert_not_called()

    async def test_keypad_pin_changed_requeries_slot(self, provider, mock_hass):
        """Test that pin_code_added/deleted triggers a get request to query the slot."""
        mock_subscribe = await connect_provider(provider, mock_hass)
        captured_callback = mock_subscribe.call_args[0][2]

        mock_callback = AsyncMock()
        mock_kmlock = MagicMock()
        provider.subscribe_lock_events(mock_kmlock, mock_callback)

        payload = {
            "action": "pin_code_added",
            "action_user": 5,
        }
        msg = ReceiveMessage("zigbee2mqtt/my_lock", json.dumps(payload), 0, False)

        with patch(
            "homeassistant.components.mqtt.async_publish", new_callable=AsyncMock
        ) as mock_pub:
            captured_callback(msg)
            await asyncio.sleep(0.01)
            mock_pub.assert_called_once_with(
                mock_hass,
                "zigbee2mqtt/my_lock/get",
                json.dumps({"pin_code": {"user": 5}}),
                qos=1,
                retain=False,
            )

    def test_subscribe_connection_events(self, provider):
        """Test subscribing to connection events returns a dummy unsubscribe function."""
        callback = MagicMock()
        unsub = provider.subscribe_connection_events(callback)
        assert callable(unsub)
        unsub()


def test_pin_has_code_value():
    """Test the standalone pin helper functions."""

    assert _mqtt_payload_pin_has_code_value(None) is False
    assert _mqtt_payload_pin_has_code_value(True) is False
    assert _mqtt_payload_pin_has_code_value(False) is False
    assert _mqtt_payload_pin_has_code_value([]) is False
    assert _mqtt_payload_pin_has_code_value("   ") is False
    assert _mqtt_payload_pin_has_code_value(0) is True
    assert _mqtt_payload_pin_has_code_value("1234") is True

    assert _get_pin_code_value(None) is None
    assert _get_pin_code_value(True) is None
    assert _get_pin_code_value("1234") == "1234"


class TestCoverageExtra:
    """Extra tests to achieve 100% test coverage."""

    async def test_get_usercodes_success_bulk(self, provider, mock_hass):
        """Test get_usercodes queries slots concurrently and resolves futures via bulk users message.

        Keymaster queries slot N → publishes Z2M user N.
        Z2M bulk response key N → Keymaster slot N.
        """
        mock_subscribe = await connect_provider(provider, mock_hass)
        callback_captured = mock_subscribe.call_args[0][2]

        publish_calls = []

        async def mock_publish(hass, topic, payload, qos=0, retain=False):
            publish_calls.append((topic, payload))
            parsed = json.loads(payload)
            km_slot = parsed["pin_code"]["user"]

            # Z2M responds with bulk update keyed by user index
            response_payload = {
                "users": {
                    str(km_slot): {
                        "pin_code": f"pin_{km_slot}",
                        "status": "enabled",
                    }
                }
            }
            msg = ReceiveMessage("zigbee2mqtt/my_lock", json.dumps(response_payload), 0, False)
            callback_captured(msg)

        with patch("homeassistant.components.mqtt.async_publish", side_effect=mock_publish):
            result = await provider.async_get_usercodes()

            assert len(result) == 6
            assert result[0] == CodeSlot(slot_num=1, code="pin_1", in_use=True)
            assert result[5] == CodeSlot(slot_num=6, code="pin_6", in_use=True)

    async def test_get_usercodes_disabled_no_pin_resolves_future(self, provider, mock_hass):
        """Test that single pin update with user_enabled=False and no pin_code resolves future."""
        mock_subscribe = await connect_provider(provider, mock_hass)
        callback_captured = mock_subscribe.call_args[0][2]

        async def mock_publish(hass, topic, payload, qos=0, retain=False):
            parsed = json.loads(payload)
            km_slot = parsed["pin_code"]["user"]

            # Z2M response echoes the user index without pin_code (disabled)
            response_payload = {
                "pin_code": {
                    "user": km_slot,
                    "user_enabled": False,
                }
            }
            msg = ReceiveMessage("zigbee2mqtt/my_lock", json.dumps(response_payload), 0, False)
            callback_captured(msg)

        with patch("homeassistant.components.mqtt.async_publish", side_effect=mock_publish):
            result = await provider.async_get_usercodes()
            assert len(result) == 6
            assert result[0] == CodeSlot(slot_num=1, code=None, in_use=False)
            assert not result[0].observed

    async def test_get_usercodes_enabled_no_pin_resolves_future(self, provider, mock_hass):
        """Test that single pin update with user_enabled=True and no pin_code resolves future."""
        mock_subscribe = await connect_provider(provider, mock_hass)
        callback_captured = mock_subscribe.call_args[0][2]

        async def mock_publish(hass, topic, payload, qos=0, retain=False):
            parsed = json.loads(payload)
            km_slot = parsed["pin_code"]["user"]

            # Z2M response echoes the user index without pin_code (enabled)
            response_payload = {
                "pin_code": {
                    "user": km_slot,
                    "user_enabled": True,
                }
            }
            msg = ReceiveMessage("zigbee2mqtt/my_lock", json.dumps(response_payload), 0, False)
            callback_captured(msg)

        with patch("homeassistant.components.mqtt.async_publish", side_effect=mock_publish):
            result = await provider.async_get_usercodes()
            assert len(result) == 6
            assert result[0] == CodeSlot(slot_num=1, code=None, in_use=True)
            assert result[5] == CodeSlot(slot_num=6, code=None, in_use=True)

    async def test_subscribe_lock_events_returns_unsubscribe(self, provider, mock_hass):
        """Test subscribing to events returns unsubscribe function."""
        await connect_provider(provider, mock_hass)
        mock_callback = AsyncMock()
        mock_kmlock = MagicMock()
        unsubscribe_fn = provider.subscribe_lock_events(mock_kmlock, mock_callback)
        assert provider._lock_event_callback == mock_callback
        assert callable(unsubscribe_fn)
        unsubscribe_fn()
        assert provider._lock_event_callback is None

    async def test_async_query_slot_missing_get_topic(self, provider, mock_hass):
        """Test that _async_query_slot raises LockDisconnected when get_topic is missing."""
        await connect_provider(provider, mock_hass)

        with patch(
            "custom_components.keymaster.providers.zigbee2mqtt.Zigbee2MQTTLockProvider.get_topic",
            new_callable=PropertyMock,
        ) as mock_get_topic:
            mock_get_topic.return_value = None
            with pytest.raises(LockDisconnected):
                await provider._async_query_slot(1)

    async def test_connect_missing_state_topic(self, provider, mock_hass):
        """Test that async_connect returns False when state_topic cannot be derived."""
        setup_successful_connect(
            provider, mock_hass, device_name="", identifiers={("mqtt", "zigbee2mqtt_")}
        )
        result = await provider.async_connect()
        assert result is False

    async def test_handles_single_pin_code_message_with_null(self, provider, mock_hass):
        """Test that incoming single pin code messages with null pin_code update the cache correctly."""
        setup_successful_connect(provider, mock_hass)

        callback_captured: Any = None

        def mock_subscribe(hass, topic, callback_fn):
            nonlocal callback_captured
            callback_captured = callback_fn
            return lambda: None

        with patch(
            "homeassistant.components.mqtt.async_subscribe", new_callable=AsyncMock
        ) as mock_sub:
            mock_sub.side_effect = mock_subscribe
            await provider.async_connect()

        # Test single updates with null pin_code.
        payload1 = {"pin_code": {"user": 1, "pin_code": None, "user_enabled": True}}
        callback_captured(ReceiveMessage("zigbee2mqtt/my_lock", json.dumps(payload1), 0, False))
        assert provider._usercodes_cache[1] == CodeSlot(slot_num=1, code=None, in_use=False)

    async def test_async_query_slot_timeout_raises(self, provider, mock_hass):
        """Test that _async_query_slot raises LockOperationFailed on timeout."""
        await connect_provider(provider, mock_hass)
        provider._usercodes_cache[1] = CodeSlot(slot_num=1, code="1234", in_use=True)
        with (
            patch("homeassistant.components.mqtt.async_publish", new_callable=AsyncMock),
            patch("asyncio.wait_for", side_effect=asyncio.TimeoutError),
            pytest.raises(LockOperationFailed),
        ):
            await provider._async_query_slot(1)

    async def test_get_usercodes_wait_for_initial_state_timeout(self, provider, mock_hass):
        """Test that get_usercodes times out waiting for initial state and continues."""
        await connect_provider(provider, mock_hass)
        provider.state_wait_timeout = 0.05  # small timeout

        with (
            patch("homeassistant.components.mqtt.async_publish", new_callable=AsyncMock),
            patch.object(
                provider, "_async_query_slot", return_value=CodeSlot(1, "1111", True)
            ) as mock_query,
        ):
            result = await provider.async_get_usercodes()
            assert len(result) == 6
            mock_query.assert_called()

    async def test_get_usercodes_unexpected_exceptions(self, provider, mock_hass):
        """Test that get_usercodes handles unexpected exceptions and BaseException."""
        await connect_provider(provider, mock_hass)

        # 1. Test unexpected Exception
        with (
            patch.object(provider, "_async_query_slot", side_effect=ValueError("Unexpected")),
            patch("custom_components.keymaster.providers.zigbee2mqtt._LOGGER.error") as mock_logger,
        ):
            result = await provider.async_get_usercodes()
            assert result == []
            mock_logger.assert_called()

        # 2. Test BaseException
        class CustomBaseException(BaseException):
            """Custom BaseException for testing."""

        with (
            patch.object(provider, "_async_query_slot", side_effect=CustomBaseException),
            pytest.raises(CustomBaseException),
        ):
            await provider.async_get_usercodes()

    async def test_get_usercodes_preserves_ordered_query_result_handling(
        self,
        provider,
        mock_hass,
        caplog,
    ):
        """Test query result handling preserves specific-before-generic exception order."""
        await connect_provider(provider, mock_hass)
        caplog.set_level(logging.DEBUG)

        with patch.object(
            provider,
            "_async_query_slot",
            side_effect=[
                CodeSlot(1, "1111", True),
                HomeAssistantError("expected"),
                RuntimeError("unexpected"),
                CodeSlot(4, "4444", True),
                CodeSlot(5, "5555", True),
                CodeSlot(6, "6666", True),
            ],
        ):
            result = await provider.async_get_usercodes()

        assert provider._usercodes_cache[1] == CodeSlot(1, "1111", True)
        assert CodeSlot(1, "1111", True) in result
        assert CodeSlot(4, "4444", True) in result
        warning_messages = [
            record.getMessage() for record in caplog.records if record.levelno == logging.WARNING
        ]
        error_messages = [
            record.getMessage() for record in caplog.records if record.levelno == logging.ERROR
        ]
        assert "[Zigbee2MQTTProvider] Error querying slot 2: expected" in warning_messages
        assert not any("slot 2" in message for message in error_messages)
        assert (
            "[Zigbee2MQTTProvider] Unexpected error querying slot 3: unexpected" in error_messages
        )

    async def test_base_topic_prefers_device_name_over_ieee_identifier(self, provider, mock_hass):
        """Test that base_topic prefers device_entry.name over identifier suffix."""
        setup_successful_connect(
            provider,
            mock_hass,
            device_name="Front Door Lock",
            identifiers={("mqtt", "zigbee2mqtt_0x000d6f001933df17")},
        )
        assert provider.base_topic == "zigbee2mqtt/Front Door Lock"

    async def test_async_handle_action_with_action_source_name(self, provider):
        """Test _async_handle_action handling action: unlock with action_source_name: keypad."""
        callback = AsyncMock()
        provider._lock_event_callback = callback

        payload = {
            "action": "unlock",
            "action_source": 0,
            "action_source_name": "keypad",
            "action_user": 1,
        }
        await provider._async_handle_action("unlock", 1, payload)
        callback.assert_called_once_with(1, "Unlocked via Keypad", 1)

    async def test_async_handle_action_with_action_source_lock(self, provider):
        """Test _async_handle_action handling action: lock with action_source: 0."""
        callback = AsyncMock()
        provider._lock_event_callback = callback

        payload = {
            "action": "lock",
            "action_source": 0,
            "action_user": 2,
        }
        await provider._async_handle_action("lock", 2, payload)
        callback.assert_called_once_with(2, "Keypad Lock", 5)

    async def test_async_handle_action_with_non_dict_payload(self, provider):
        """Test _async_handle_action handles non-dict payloads without crashing."""
        callback = AsyncMock()
        provider._lock_event_callback = callback

        # Pass invalid payload types (None, list, int)
        await provider._async_handle_action("keypad_unlock", 1, None)
        callback.assert_called_once_with(1, "Unlocked via Keypad", 1)
        callback.reset_mock()

        await provider._async_handle_action("keypad_lock", 2, "not a dict")
        callback.assert_called_once_with(2, "Keypad Lock", 5)

    async def test_async_handle_action_ignores_non_keypad_source(self, provider):
        """Test that RF/app-sourced unlock does not raise a keypad event."""
        callback = AsyncMock()
        provider._lock_event_callback = callback

        payload = {
            "action": "unlock",
            "action_source": 1,
            "action_source_name": "rf",
            "action_user": 1,
        }
        await provider._async_handle_action("unlock", 1, payload)
        callback.assert_not_called()

    async def test_async_handle_action_ignores_bare_action_without_source(self, provider):
        """Test that a bare unlock with no source information is not attributed."""
        callback = AsyncMock()
        provider._lock_event_callback = callback

        await provider._async_handle_action("unlock", 1, {"action": "unlock", "action_user": 1})
        callback.assert_not_called()

    async def test_base_topic_ignores_name_by_user(self, provider, mock_hass):
        """Test that an HA-side rename (name_by_user) does not change the topic."""
        setup_successful_connect(
            provider,
            mock_hass,
            device_name="Front Door Lock",
            identifiers={("mqtt", "zigbee2mqtt_0x000d6f001933df17")},
        )
        device_entry = provider.device_registry.async_get.return_value
        device_entry.name_by_user = "Custom User Name"
        assert provider.base_topic == "zigbee2mqtt/Front Door Lock"

    async def test_base_topic_fallback_to_identifier_when_device_name_empty(
        self, provider, mock_hass
    ):
        """Test fallback to identifier when device name and name_by_user are empty."""
        setup_successful_connect(
            provider,
            mock_hass,
            device_name=None,
            identifiers={("mqtt", "zigbee2mqtt_0x000d6f001933df17")},
        )
        device_entry = provider.device_registry.async_get.return_value
        device_entry.name_by_user = None
        device_entry.name = None
        assert provider.base_topic == "zigbee2mqtt/0x000d6f001933df17"
