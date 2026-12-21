"""Zigbee2MQTT lock provider for keymaster."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field, replace
import json
import logging
from typing import TYPE_CHECKING, Any

from custom_components.keymaster.const import CONF_SLOTS, CONF_START
from custom_components.keymaster.exceptions import LockDisconnected, LockOperationFailed
from custom_components.keymaster.failure_history import Operation, Reason, Step
from homeassistant.components import mqtt
from homeassistant.components.mqtt import DOMAIN as MQTT_DOMAIN, mqtt_config_entry_enabled
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError

from ._base import BaseLockProvider, CodeSlot, ConnectionCallback, LockEventCallback

if TYPE_CHECKING:
    from custom_components.keymaster.lock import KeymasterLock

_LOGGER = logging.getLogger(__name__)


def _mqtt_payload_pin_has_code_value(value: Any) -> bool:
    """Check if the payload pin_code has a valid code value."""
    if value is None:
        return False
    if isinstance(value, bool):
        return False
    if isinstance(value, int | float):
        return True
    if isinstance(value, str):
        return value.strip() != ""
    return False


def _get_pin_code_value(value: Any) -> str | None:
    """Get pin code string value if valid, otherwise None."""
    if _mqtt_payload_pin_has_code_value(value):
        return str(value)
    return None


@dataclass
class Zigbee2MQTTLockProvider(BaseLockProvider):
    """Zigbee2MQTT lock provider implementation."""

    _usercodes_cache: dict[int, CodeSlot] = field(default_factory=dict, init=False, repr=False)
    _pending_usercode_futures: dict[int, asyncio.Future[CodeSlot]] = field(
        default_factory=dict, init=False, repr=False
    )
    _lock_event_callback: LockEventCallback | None = field(default=None, init=False, repr=False)
    _initial_state_received: asyncio.Event | None = field(default=None, init=False, repr=False)
    state_wait_timeout: float = field(default=1.0, init=False, repr=False)

    @property
    def domain(self) -> str:
        """Return the integration domain."""
        return MQTT_DOMAIN

    @property
    def supports_push_updates(self) -> bool:
        """Zigbee2MQTT supports real-time event updates."""
        return True

    @property
    def lock_event_label_is_authoritative(self) -> bool:
        """Zigbee2MQTT action payloads can arrive with the pre-operation state."""
        return True

    @property
    def supports_connection_status(self) -> bool:
        """Zigbee2MQTT can report connection status."""
        return True

    @property
    def base_topic(self) -> str | None:
        """Get the base topic dynamically from the device name or identifiers."""
        device_entry = self.get_device_entry()
        if not device_entry:
            return None

        # Prefer device_entry.name if set to a string
        if isinstance(device_entry.name, str) and device_entry.name:
            return f"zigbee2mqtt/{device_entry.name}"

        # Fallback to extracting IEEE address identifier suffix if available
        for domain, identifier in device_entry.identifiers:
            if domain == MQTT_DOMAIN and identifier.startswith("zigbee2mqtt_"):
                ieee_suffix = identifier[len("zigbee2mqtt_") :]
                if ieee_suffix:
                    return f"zigbee2mqtt/{ieee_suffix}"

        return None

    @property
    def set_topic(self) -> str | None:
        """Get the set topic dynamically."""
        base = self.base_topic
        return f"{base}/set" if base else None

    @property
    def get_topic(self) -> str | None:
        """Get the get topic dynamically."""
        base = self.base_topic
        return f"{base}/get" if base else None

    @property
    def state_topic(self) -> str | None:
        """Get the state topic dynamically."""
        return self.base_topic

    async def _async_publish(self, topic: str, payload: str, *, step: Step) -> None:
        """Publish a message to MQTT with error handling."""
        if not mqtt_config_entry_enabled(self.hass):
            self._record_attempt_failure(Reason.DISCONNECTED, step=step)
            raise LockDisconnected("MQTT integration config entry is not enabled")

        try:
            await mqtt.async_publish(self.hass, topic, payload, qos=1, retain=False)
        except OSError as err:
            self._record_attempt_failure(Reason.DISCONNECTED, type(err), step=step)
            raise LockDisconnected(f"Failed to publish to MQTT: {err}") from err
        except HomeAssistantError as err:
            self._record_attempt_failure(Reason.SERVICE_FAILED, type(err), step=step)
            raise LockOperationFailed(f"Failed to publish to MQTT: {err}") from err

    async def async_connect(self) -> bool:
        """Connect to the Zigbee2MQTT lock."""
        self._connected = False
        self._initial_state_received = asyncio.Event()

        if not self._validate_zigbee2mqtt_device():
            return False

        # Subscribe to lock's state topic to cache user code updates
        @callback
        def handle_state_message(msg: mqtt.ReceiveMessage) -> None:
            """Handle incoming state updates."""
            try:
                payload = json.loads(msg.payload)
            except ValueError:
                return
            if not isinstance(payload, dict):
                return

            self._handle_state_payload(payload)
            if self._initial_state_received:
                self._initial_state_received.set()

        # Listen to state topic for code changes
        state_topic = self.state_topic
        if not state_topic:
            _LOGGER.error("[Zigbee2MQTTProvider] Base topic could not be derived from device name")
            return False

        self._listeners.append(
            await mqtt.async_subscribe(self.hass, state_topic, handle_state_message)
        )

        self._connected = True
        _LOGGER.debug(
            "[Zigbee2MQTTProvider] Connected to lock %s (base_topic: %s)",
            self.lock_entity_id,
            self.base_topic,
        )
        return True

    def _validate_zigbee2mqtt_device(self) -> bool:
        """Validate that the configured lock entity is a Zigbee2MQTT MQTT device."""
        lock_entry = self.entity_registry.async_get(self.lock_entity_id)
        if not lock_entry:
            _LOGGER.error(
                "[Zigbee2MQTTProvider] Can't find lock in Entity Registry: %s",
                self.lock_entity_id,
            )
            return False

        if lock_entry.platform != MQTT_DOMAIN:
            _LOGGER.error(
                "[Zigbee2MQTTProvider] Lock platform is not mqtt: %s (%s)",
                self.lock_entity_id,
                lock_entry.platform,
            )
            return False

        self.lock_config_entry_id = lock_entry.config_entry_id

        # Verify device is a Zigbee2MQTT device via identifiers
        device_entry = self.get_device_entry()
        if not device_entry:
            _LOGGER.error(
                "[Zigbee2MQTTProvider] Can't find lock device in Device Registry: %s",
                self.lock_entity_id,
            )
            return False

        is_z2m = False
        for domain, identifier in device_entry.identifiers:
            if domain == MQTT_DOMAIN and identifier.startswith("zigbee2mqtt_"):
                is_z2m = True
                break

        if not is_z2m:
            _LOGGER.error(
                "[Zigbee2MQTTProvider] Lock device is not a Zigbee2MQTT device: %s",
                self.lock_entity_id,
            )
            return False

        return True

    def _handle_state_payload(self, payload: dict[str, Any]) -> None:
        """Handle a decoded Zigbee2MQTT state payload."""
        action = payload.get("action")
        action_slot_num = payload.get("action_user")
        if action or action_slot_num:
            self.hass.async_create_task(self._async_handle_action(action, action_slot_num, payload))

        # Parse bulk users list if available.
        if "users" in payload and isinstance(payload["users"], dict):
            self._handle_bulk_users_payload(payload["users"])

        if "pin_code" in payload and isinstance(payload["pin_code"], dict):
            self._handle_pin_code_payload(payload["pin_code"])

    def _handle_bulk_users_payload(self, users: dict[str, Any]) -> None:
        """Update cached slots from a Zigbee2MQTT bulk users payload."""
        for slot_str, info in users.items():
            try:
                km_slot_num = int(slot_str)
            except ValueError:
                continue
            if not isinstance(info, dict):
                continue

            self._cache_slot_and_resolve(self._code_slot_from_bulk_user(km_slot_num, info))

    def _code_slot_from_bulk_user(self, slot_num: int, info: dict[str, Any]) -> CodeSlot:
        """Create a code slot from one bulk users payload entry."""
        status = info.get("status")
        if "pin_code" not in info:
            in_use = status == "enabled"
            code = None
        else:
            code_val = info["pin_code"]
            code = _get_pin_code_value(code_val)
            in_use = bool(code and status == "enabled")

        return CodeSlot(
            slot_num=slot_num,
            code=code,
            in_use=in_use,
        )

    def _handle_pin_code_payload(self, pin_data: dict[str, Any]) -> None:
        """Update cached slots from a Zigbee2MQTT single pin_code payload."""
        user_slot = pin_data.get("user")
        if isinstance(user_slot, int):
            self._cache_slot_and_resolve(self._code_slot_from_pin_data(user_slot, pin_data))

    def _code_slot_from_pin_data(self, user_slot: int, pin_data: dict[str, Any]) -> CodeSlot:
        """Create a code slot from one single pin_code payload."""
        user_enabled = pin_data.get("user_enabled", False)
        if "pin_code" not in pin_data:
            return CodeSlot(
                slot_num=user_slot,
                code=None,
                in_use=bool(user_enabled),
            )

        code_val = pin_data["pin_code"]
        code = _get_pin_code_value(code_val)
        in_use = bool(code and user_enabled)
        return CodeSlot(
            slot_num=user_slot,
            code=code,
            in_use=in_use,
        )

    def _cache_slot_and_resolve(self, slot_data: CodeSlot) -> None:
        """Cache a code slot and resolve any pending query future."""
        slot_num = slot_data.slot_num
        self._usercodes_cache[slot_num] = slot_data
        if slot_num in self._pending_usercode_futures:
            fut = self._pending_usercode_futures[slot_num]
            if not fut.done():
                fut.set_result(slot_data)

    async def async_is_connected(self) -> bool:
        """Check if Zigbee2MQTT lock connection is active."""
        if not self.base_topic:
            self._connected = False
            return False

        # Verify entity exists and is still registered as mqtt domain
        lock_entry = self.entity_registry.async_get(self.lock_entity_id)
        if not lock_entry or lock_entry.platform != MQTT_DOMAIN:
            self._connected = False
            return False

        # Verify lock entity state is available
        state = self.hass.states.get(self.lock_entity_id)
        if not state or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            self._connected = False
            return False

        self._connected = True
        return True

    async def _async_query_slot(self, slot_num: int) -> CodeSlot:
        """Query a single slot and wait for its response."""
        get_topic = self.get_topic
        if not get_topic:
            raise LockDisconnected("No topic derived")

        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        self._pending_usercode_futures[slot_num] = fut

        try:
            payload = {"pin_code": {"user": slot_num}}
            await self._async_publish(get_topic, json.dumps(payload), step=Step.READ_CODES)
            return await asyncio.wait_for(fut, timeout=10.0)
        except TimeoutError as err:
            _LOGGER.error(
                "[Zigbee2MQTTProvider] Timeout querying slot %s",
                slot_num,
            )
            raise LockOperationFailed(f"Timeout querying slot {slot_num}") from err
        finally:
            self._pending_usercode_futures.pop(slot_num, None)

    async def async_get_usercodes(self) -> list[CodeSlot]:
        """Get all user codes from the Zigbee2MQTT lock."""
        if not self.base_topic:
            self._record_failure(Operation.READ, Reason.DISCONNECTED)
            _LOGGER.error("[Zigbee2MQTTProvider] Not connected to lock")
            return []

        # Wait for the initial state message (retained message) to arrive and populate the cache
        if (
            self._initial_state_received
            and not self._initial_state_received.is_set()
            and self.state_wait_timeout > 0
        ):
            try:
                await asyncio.wait_for(
                    self._initial_state_received.wait(), timeout=self.state_wait_timeout
                )
            except TimeoutError:
                _LOGGER.debug("[Zigbee2MQTTProvider] Timeout waiting for initial state message")

        slot_start = self.keymaster_config_entry.data.get(CONF_START, 1)
        slot_count = self.keymaster_config_entry.data.get(CONF_SLOTS, 0)

        # Query only the slots not present in the cache
        missing_slots = [
            i for i in range(slot_start, slot_start + slot_count) if i not in self._usercodes_cache
        ]

        if missing_slots:
            self._record_cached_slots(
                set(range(slot_start, slot_start + slot_count)) - set(missing_slots)
            )
            coros = [self._async_query_slot(i) for i in missing_slots]
            results = await asyncio.gather(*coros, return_exceptions=True)
            for slot_num, res in zip(missing_slots, results, strict=False):
                self._handle_usercode_query_result(slot_num, res)
        else:
            self._record_cached_read()

        result: list[CodeSlot] = []
        for i in range(slot_start, slot_start + slot_count):
            slot_data = self._usercodes_cache.get(i)
            if slot_data:
                # Even a non-retained message resolving a query can contain republished cache.
                result.append(replace(slot_data, observed=False))
        return result

    def _handle_usercode_query_result(self, slot_num: int, res: CodeSlot | BaseException) -> None:
        """Handle one slot query result using most-specific-first matching."""
        match res:
            case CodeSlot():
                self._usercodes_cache[slot_num] = res
            case LockDisconnected():
                cause = res.__cause__
                self._record_failure(
                    Operation.READ,
                    Reason.DISCONNECTED,
                    slot=slot_num,
                    exception_type=type(cause) if cause is not None else type(res),
                    step=Step.READ_CODES,
                )
                _LOGGER.warning("[Zigbee2MQTTProvider] Error querying slot %s: %s", slot_num, res)
            case LockOperationFailed():
                cause = res.__cause__
                self._record_failure(
                    Operation.READ,
                    Reason.SERVICE_FAILED,
                    slot=slot_num,
                    exception_type=type(cause) if cause is not None else type(res),
                    step=Step.READ_CODES,
                )
                _LOGGER.warning("[Zigbee2MQTTProvider] Error querying slot %s: %s", slot_num, res)
            case HomeAssistantError():
                self._record_failure(
                    Operation.READ,
                    Reason.SERVICE_FAILED,
                    slot=slot_num,
                    exception_type=type(res),
                    step=Step.READ_CODES,
                )
                _LOGGER.warning(
                    "[Zigbee2MQTTProvider] Error querying slot %s: %s",
                    slot_num,
                    res,
                )
            case Exception():
                self._record_failure(
                    Operation.READ,
                    Reason.SERVICE_FAILED,
                    slot=slot_num,
                    exception_type=type(res),
                    step=Step.READ_CODES,
                )
                _LOGGER.error(
                    "[Zigbee2MQTTProvider] Unexpected error querying slot %s: %s",
                    slot_num,
                    res,
                )
            case BaseException():
                raise res

    async def async_get_usercode(self, slot_num: int) -> CodeSlot | None:
        """Get a specific user code from the lock cache."""
        return self._usercodes_cache.get(slot_num)

    async def async_refresh_usercode(self, slot_num: int) -> CodeSlot | None:
        """Return the cached code without marking a device read as recovered."""
        self._record_cached_read()
        return await self.async_get_usercode(slot_num)

    async def async_set_usercode(self, slot_num: int, code: str, name: str | None = None) -> bool:
        """Set user code on a slot."""
        set_topic = self.set_topic
        if not set_topic:
            self._record_failure(Operation.SET, Reason.DISCONNECTED, slot=slot_num)
            _LOGGER.error("[Zigbee2MQTTProvider] Not connected to lock")
            return False

        payload = {
            "pin_code": {
                "user": slot_num,
                "user_type": "unrestricted",
                "user_enabled": True,
                "pin_code": code,
            }
        }
        await self._async_publish(set_topic, json.dumps(payload), step=Step.UPDATE)

        self._usercodes_cache[slot_num] = CodeSlot(
            slot_num=slot_num,
            code=code,
            in_use=True,
        )
        return True

    async def async_clear_usercode(self, slot_num: int) -> bool:
        """Clear user code from a slot."""
        set_topic = self.set_topic
        if not set_topic:
            self._record_failure(Operation.CLEAR, Reason.DISCONNECTED, slot=slot_num)
            _LOGGER.error("[Zigbee2MQTTProvider] Not connected to lock")
            return False

        payload = {
            "pin_code": {
                "user": slot_num,
                "user_type": "unrestricted",
                "user_enabled": False,
                "pin_code": None,
            }
        }
        await self._async_publish(set_topic, json.dumps(payload), step=Step.DELETE)

        self._usercodes_cache[slot_num] = CodeSlot(
            slot_num=slot_num,
            code=None,
            in_use=False,
        )
        return True

    async def _async_handle_action(
        self, action: Any, slot_num: Any, payload: dict[str, Any] | None = None
    ) -> None:
        """Handle keypad action events."""
        if not isinstance(slot_num, int):
            return

        if not isinstance(payload, dict):
            payload = {}
        action_source_name = payload.get("action_source_name")
        action_source = payload.get("action_source")
        is_keypad = (
            action_source_name == "keypad"
            or action_source == 0
            or (isinstance(action, str) and action.startswith("keypad_"))
        )

        if self._lock_event_callback:
            if is_keypad and action in ("keypad_unlock", "unlock"):
                await self._lock_event_callback(slot_num, "Unlocked via Keypad", 1)
            elif is_keypad and action in ("keypad_lock", "lock"):
                await self._lock_event_callback(slot_num, "Keypad Lock", 5)

        if action in ("pin_code_added", "pin_code_deleted"):
            # Re-query the slot so the cache reflects the keypad-side change.
            get_topic = self.get_topic
            if get_topic:
                await self._async_publish(
                    get_topic, json.dumps({"pin_code": {"user": slot_num}}), step=Step.READ_CODES
                )

    def subscribe_lock_events(
        self, kmlock: KeymasterLock, callback: LockEventCallback
    ) -> Callable[[], None]:
        """Subscribe to keypad lock/unlock events."""
        self._lock_event_callback = callback

        def unsubscribe() -> None:
            """Unsubscribe from lock events."""
            if self._lock_event_callback == callback:
                self._lock_event_callback = None

        return unsubscribe

    def subscribe_connection_events(self, callback: ConnectionCallback) -> Callable[[], None]:
        """Subscribe to availability events (connection status monitoring)."""
        return lambda: None
