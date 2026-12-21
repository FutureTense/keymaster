"""ZHA lock provider for keymaster."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import contextlib
from dataclasses import dataclass, field, replace
import logging
import time
from typing import TYPE_CHECKING, Any

from zigpy.zcl.clusters.closures import DoorLock

from custom_components.keymaster.const import (
    CONF_SKIP_PIN_READS,
    CONF_SLOTS,
    CONF_START,
    COORDINATOR,
    DOMAIN,
)
from custom_components.keymaster.failure_history import Operation, Reason, Step
from homeassistant.components.zha.const import DOMAIN as ZHA_DOMAIN
from homeassistant.components.zha.helpers import get_zha_gateway_proxy
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import Event, EventStateChangedData, callback as ha_callback
from homeassistant.helpers.event import async_track_state_change_event

from ._base import BaseLockProvider, CodeSlot, ConnectionCallback, LockEventCallback

if TYPE_CHECKING:
    from custom_components.keymaster.lock import KeymasterLock

_LOGGER = logging.getLogger(__name__)

ZCL_DUPLICATE_CODE_STATUS = 3
PIN_READ_TIMEOUT_SECONDS = 20
PIN_READ_CONSECUTIVE_TIMEOUT_THRESHOLD = 2
PIN_READ_COOLDOWN_SECONDS = 3600


def _parse_operation_event_args(args: Any) -> tuple[Any, Any, Any]:
    """Extract code slot, operation, and source from ZHA operation event args."""
    code_slot = None
    operation = None
    source = None

    if isinstance(args, dict):
        # Real zha_event uses ZCL field names, not display labels.
        code_slot = args.get("user_id")
        operation = args.get("operation_event_code")
        source = args.get("operation_event_source")
    elif isinstance(args, list | tuple):
        if len(args) >= 3:
            operation = args[0]
            source = args[1]
            code_slot = args[2]

    return code_slot, operation, source


def _operation_event_value(operation: Any) -> DoorLock.OperationEvent | None:
    """Convert a raw ZHA operation event to a DoorLock operation enum value."""
    op_val = None
    if operation is not None:
        try:
            op_val = DoorLock.OperationEvent(int(operation))
        except TypeError:
            with contextlib.suppress(KeyError):
                op_val = DoorLock.OperationEvent[str(operation)]
        except ValueError:
            with contextlib.suppress(KeyError):
                op_val = DoorLock.OperationEvent[str(operation)]
    return op_val


def _operation_event_source_value(source: Any) -> DoorLock.OperationEventSource | None:
    """Convert a raw ZHA operation event source to a DoorLock source enum value."""
    src_val = None
    if source is not None:
        try:
            src_val = DoorLock.OperationEventSource(int(source))
        except TypeError:
            with contextlib.suppress(KeyError):
                src_val = DoorLock.OperationEventSource[str(source)]
        except ValueError:
            with contextlib.suppress(KeyError):
                src_val = DoorLock.OperationEventSource[str(source)]
    return src_val


def _operation_event_label_action(
    op_val: DoorLock.OperationEvent | None,
    src_val: DoorLock.OperationEventSource | None,
    operation: Any,
    source: Any,
) -> tuple[str, int | None]:
    """Return a keymaster event label and action code for a ZHA operation event."""
    is_keypad = src_val == DoorLock.OperationEventSource.Keypad
    is_unlock = op_val in {
        DoorLock.OperationEvent.Unlock,
        DoorLock.OperationEvent.KeyUnlock,
        DoorLock.OperationEvent.Manual_Unlock,
        DoorLock.OperationEvent.ScheduleUnlock,
    }
    is_lock = op_val in {
        DoorLock.OperationEvent.Lock,
        DoorLock.OperationEvent.KeyLock,
        DoorLock.OperationEvent.Manual_Lock,
        DoorLock.OperationEvent.ScheduleLock,
        DoorLock.OperationEvent.AutoLock,
        DoorLock.OperationEvent.OnTouchLock,
    }

    if is_keypad:
        if is_unlock:
            event_label = "Unlocked via Keypad"
            action_code = 1
        elif is_lock:
            event_label = "Keypad Lock"
            action_code = 5
        else:
            event_label = f"Keypad {operation}"
            action_code = None
    elif is_unlock:
        event_label = "Unlocked via RF"
        action_code = None
    elif is_lock:
        event_label = "Locked via RF"
        action_code = None
    else:
        event_label = f"Lock Event: {operation} via {source}"
        action_code = None

    return event_label, action_code


@dataclass
class ZHALockProvider(BaseLockProvider):
    """ZHA lock provider implementation."""

    # Platform-specific state (non-init fields)
    _device_ieee: str | None = field(default=None, init=False, repr=False)
    _door_lock_cluster: DoorLock | None = field(default=None, init=False, repr=False)
    _endpoint_id: int | None = field(default=None, init=False, repr=False)
    _usercodes_cache: dict[int, CodeSlot] = field(default_factory=dict, init=False, repr=False)
    _event_unsub: Callable[[], None] | None = field(default=None, init=False, repr=False)
    _consecutive_pin_read_timeouts: int = field(default=0, init=False, repr=False)
    _pin_read_cooldown_until: float | None = field(default=None, init=False, repr=False)
    _pin_read_cooldown_expired_once: bool = field(default=False, init=False, repr=False)

    @property
    def domain(self) -> str:
        """Return the integration domain."""
        return ZHA_DOMAIN

    @property
    def supports_push_updates(self) -> bool:
        """ZHA supports real-time events."""
        return True

    @property
    def lock_event_label_is_authoritative(self) -> bool:
        """ZHA operation reports describe the operation before entity state updates."""
        return True

    @property
    def supports_connection_status(self) -> bool:
        """ZHA can report connection status."""
        return True

    async def async_connect(self) -> bool:
        """Connect to the ZHA lock."""
        self._connected = False
        self._door_lock_cluster = None
        self._endpoint_id = None

        lock_entry = self.entity_registry.async_get(self.lock_entity_id)
        if not lock_entry:
            _LOGGER.error(
                "Can't find lock in entity registry: %s",
                self.lock_entity_id,
            )
            return False

        if lock_entry.platform != ZHA_DOMAIN:
            _LOGGER.error(
                "Lock platform is not zha: %s (%s)",
                self.lock_entity_id,
                lock_entry.platform,
            )
            return False

        self.lock_config_entry_id = lock_entry.config_entry_id

        device_entry = self.get_device_entry()
        if not device_entry:
            _LOGGER.error(
                "Can't find lock device in Device Registry: %s",
                self.lock_entity_id,
            )
            return False

        # Find the ZHA IEEE address in identifiers
        device_ieee = None
        for domain, identifier in device_entry.identifiers:
            if domain == ZHA_DOMAIN:
                device_ieee = identifier
                break

        if not device_ieee:
            _LOGGER.error(
                "Lock device has no ZHA IEEE identifier: %s",
                self.lock_entity_id,
            )
            return False

        self._device_ieee = device_ieee

        # Try to find the DoorLock cluster
        cluster = self._get_door_lock_cluster()
        if not cluster:
            _LOGGER.warning(
                "DoorLock cluster not found on connect for lock %s",
                self.lock_entity_id,
            )

        self._connected = True
        _LOGGER.debug(
            "Connected to lock %s (device_ieee: %s)",
            self.lock_entity_id,
            self._device_ieee,
        )
        return True

    def _get_gateway(self) -> Any | None:
        """Return the ZHA gateway proxy, or None if unavailable."""
        if get_zha_gateway_proxy is None:
            return None
        try:
            return get_zha_gateway_proxy(self.hass)
        except KeyError:
            return None
        except ValueError:
            return None

    def _get_door_lock_cluster(self) -> DoorLock | None:
        """Return the DoorLock cluster for this device, caching the result."""
        if self._door_lock_cluster is not None:
            return self._door_lock_cluster

        gateway = self._get_gateway()
        if not gateway:
            return None

        try:
            entity_ref = gateway.get_entity_reference(self.lock_entity_id)
        except AttributeError:
            entity_ref = None

        if not entity_ref:
            _LOGGER.debug("Could not find entity reference for %s", self.lock_entity_id)
            return None

        device_proxy = getattr(entity_ref, "device_proxy", None)
        if not device_proxy:
            entity_data = getattr(entity_ref, "entity_data", None)
            if entity_data:
                device_proxy = getattr(entity_data, "device_proxy", None)

        if not device_proxy:
            _LOGGER.debug("Could not find device proxy for %s", self.lock_entity_id)
            return None

        device = getattr(device_proxy, "device", None)
        if not device:
            _LOGGER.debug("Could not find device on device proxy for %s", self.lock_entity_id)
            return None

        zigpy_device = getattr(device, "device", device)

        for endpoint_id, endpoint in getattr(zigpy_device, "endpoints", {}).items():
            if endpoint_id == 0:
                continue
            for cluster in getattr(endpoint, "in_clusters", {}).values():
                if cluster.cluster_id == DoorLock.cluster_id:
                    self._door_lock_cluster = cluster
                    self._endpoint_id = endpoint_id
                    _LOGGER.debug(
                        "Found DoorLock cluster on endpoint %s for %s",
                        endpoint_id,
                        self.lock_entity_id,
                    )
                    return cluster

        _LOGGER.warning("Could not find DoorLock cluster for %s", self.lock_entity_id)
        return None

    async def async_is_connected(self) -> bool:
        """Check if ZHA lock is connected."""
        if not self._device_ieee:
            self._connected = False
            return False

        # Verify entity exists and is still registered as ZHA domain
        lock_entry = self.entity_registry.async_get(self.lock_entity_id)
        if not lock_entry or lock_entry.platform != ZHA_DOMAIN:
            self._connected = False
            return False

        # Verify lock entity state is available
        state = self.hass.states.get(self.lock_entity_id)
        if not state or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            self._connected = False
            return False

        self._connected = True
        return True

    async def async_get_usercodes(self) -> list[CodeSlot]:
        """Get all user codes from ZHA lock."""
        if not self._connected:
            self._record_failure(Operation.READ, Reason.DISCONNECTED)
            _LOGGER.error("Not connected to lock")
            return []

        cluster = self._get_door_lock_cluster()
        if not cluster:
            self._record_failure(Operation.READ, Reason.DISCONNECTED)
            _LOGGER.error("DoorLock cluster not available")
            return []

        slot_start = self.keymaster_config_entry.data.get(CONF_START, 1)
        slot_count = self.keymaster_config_entry.data.get(CONF_SLOTS, 0)

        if self.keymaster_config_entry.data.get(CONF_SKIP_PIN_READS, False) or (
            self._is_pin_read_in_cooldown()
        ):
            self._record_cached_read()
            return [
                self._usercodes_cache.get(
                    slot_num, CodeSlot(slot_num=slot_num, code=None, in_use=False)
                )
                for slot_num in range(slot_start, slot_start + slot_count)
            ]

        result: list[CodeSlot] = []
        for slot_num in range(slot_start, slot_start + slot_count):
            res = None
            try:
                async with asyncio.timeout(PIN_READ_TIMEOUT_SECONDS):
                    res = await cluster.get_pin_code(slot_num)
                self._record_pin_read_success()
                if res is None:
                    self._record_failure(
                        Operation.READ,
                        Reason.MALFORMED_RESPONSE,
                        slot=slot_num,
                        step=Step.READ_CODES,
                    )
                _LOGGER.debug(
                    "Lock %s slot %s get_pin_code: %s",
                    self.lock_entity_id,
                    slot_num,
                    res,
                )
            except TimeoutError:
                self._record_failure(
                    Operation.READ,
                    Reason.VERIFICATION_FAILED,
                    slot=slot_num,
                    exception_type=TimeoutError,
                    step=Step.READ_CODES,
                )
                _LOGGER.warning(
                    "Lock %s: timed out reading slot %s; using cache",
                    self.lock_entity_id,
                    slot_num,
                )
                if self._record_pin_read_timeout():
                    result.extend(
                        replace(
                            self._usercodes_cache.get(remaining_slot, CodeSlot(remaining_slot)),
                            observed=False,
                        )
                        for remaining_slot in range(slot_num, slot_start + slot_count)
                    )
                    return result
            except Exception as e:  # noqa: BLE001
                self._record_failure(
                    Operation.READ,
                    Reason.SERVICE_FAILED,
                    slot=slot_num,
                    exception_type=type(e),
                    step=Step.READ_CODES,
                )
                _LOGGER.warning(
                    "Lock %s: could not read slot %s (%s); using cache",
                    self.lock_entity_id,
                    slot_num,
                    e,
                )

            # A ZCL DefaultResponse (e.g. UNSUP_CLUSTER_COMMAND) has a 'status'
            # field but no 'user_status'. The lock does not support get_pin_code;
            # treat this the same as a failed read and fall back to cache.
            if res is not None and hasattr(res, "status") and not hasattr(res, "user_status"):
                self._record_failure(
                    Operation.READ, Reason.SERVICE_FAILED, slot=slot_num, step=Step.READ_CODES
                )
                _LOGGER.debug(
                    "Lock %s slot %s get_pin_code returned error response %s; using cache",
                    self.lock_entity_id,
                    slot_num,
                    res,
                )
                res = None

            if res is None:
                result.append(
                    replace(
                        self._usercodes_cache.get(slot_num, CodeSlot(slot_num)),
                        observed=False,
                    )
                )
                continue

            observed = self._is_valid_pin_response(res)
            if not observed:
                self._record_failure(
                    Operation.READ, Reason.MALFORMED_RESPONSE, slot=slot_num, step=Step.READ_CODES
                )
            user_status, pin_code = self._parse_pin_response(res)
            if user_status == DoorLock.UserStatus.Enabled:
                # ZHA locks typically don't return PIN bytes on read (write-only
                # security design). If the lock confirms the slot is Enabled but
                # returns no code, fall back to the optimistic cache so the
                # coordinator doesn't see a mismatch and retry indefinitely.
                # Note: in_use=True with code=None is deliberate when cache is empty;
                # coordinator will fall back to local/refresh paths correctly.
                effective_code = pin_code or (
                    self._usercodes_cache[slot_num].code
                    if slot_num in self._usercodes_cache
                    else None
                )
                slot = CodeSlot(
                    slot_num=slot_num,
                    code=effective_code,
                    in_use=True,
                    observed=observed,
                    pin_readable=bool(pin_code),
                )
            else:
                slot = CodeSlot(
                    slot_num=slot_num,
                    observed=observed and user_status == DoorLock.UserStatus.Available,
                )
            self._usercodes_cache[slot_num] = slot
            result.append(slot)

        return result

    async def async_get_usercode(self, slot_num: int) -> CodeSlot | None:
        """Get a specific user code from cache."""
        return self._usercodes_cache.get(slot_num)

    def _is_pin_read_in_cooldown(self) -> bool:
        """Return True if PIN reads are temporarily skipped due to timeouts."""
        if self._pin_read_cooldown_until is None:
            return False
        if time.monotonic() < self._pin_read_cooldown_until:
            return True
        self._pin_read_cooldown_until = None
        self._consecutive_pin_read_timeouts = 0
        self._pin_read_cooldown_expired_once = True
        return False

    def _record_pin_read_timeout(self) -> bool:
        """Record a PIN read timeout and return True if reads should be skipped."""
        self._consecutive_pin_read_timeouts += 1
        if self._pin_read_cooldown_expired_once:
            self.hass.config_entries.async_update_entry(
                self.keymaster_config_entry,
                data={**self.keymaster_config_entry.data, CONF_SKIP_PIN_READS: True},
            )
            _LOGGER.warning(
                "Lock %s: get_pin_code timed out again after cooldown; "
                "enabling 'Skip PIN reads' option",
                self.lock_entity_id,
            )
            return True
        if self._consecutive_pin_read_timeouts >= PIN_READ_CONSECUTIVE_TIMEOUT_THRESHOLD:
            self._pin_read_cooldown_until = time.monotonic() + PIN_READ_COOLDOWN_SECONDS
            _LOGGER.warning(
                "Lock %s: %s consecutive get_pin_code timeouts; skipping PIN reads for %s seconds",
                self.lock_entity_id,
                self._consecutive_pin_read_timeouts,
                PIN_READ_COOLDOWN_SECONDS,
            )
            return True
        return False

    def _record_pin_read_success(self) -> None:
        """Reset PIN read timeout tracking after a successful response."""
        self._consecutive_pin_read_timeouts = 0
        self._pin_read_cooldown_until = None
        self._pin_read_cooldown_expired_once = False

    async def async_refresh_usercode(self, slot_num: int) -> CodeSlot | None:
        """Bypass integration cache and query the device directly."""
        if not self._connected:
            self._record_failure(Operation.READ, Reason.DISCONNECTED, slot=slot_num)
            return None
        if self.keymaster_config_entry.data.get(CONF_SKIP_PIN_READS, False) or (
            self._is_pin_read_in_cooldown()
        ):
            self._record_cached_read()
            return self._usercodes_cache.get(slot_num)
        cluster = self._get_door_lock_cluster()
        if not cluster:
            self._record_failure(Operation.READ, Reason.DISCONNECTED, slot=slot_num)
            return None

        res = None
        try:
            async with asyncio.timeout(PIN_READ_TIMEOUT_SECONDS):
                res = await cluster.get_pin_code(slot_num)
            self._record_pin_read_success()
        except TimeoutError:
            self._record_failure(
                Operation.READ,
                Reason.VERIFICATION_FAILED,
                slot=slot_num,
                exception_type=TimeoutError,
                step=Step.READ_CODES,
            )
            _LOGGER.warning(
                "Lock %s: timed out reading slot %s; using cache",
                self.lock_entity_id,
                slot_num,
            )
            self._record_pin_read_timeout()
            return self._unobserved_cached_slot(slot_num)
        except Exception as e:  # noqa: BLE001
            self._record_failure(
                Operation.READ,
                Reason.SERVICE_FAILED,
                slot=slot_num,
                exception_type=type(e),
                step=Step.READ_CODES,
            )
            _LOGGER.warning(
                "Lock %s: could not read slot %s (%s); using cache",
                self.lock_entity_id,
                slot_num,
                e,
            )
            return self._unobserved_cached_slot(slot_num)

        # A ZCL DefaultResponse (e.g. UNSUP_CLUSTER_COMMAND) has a 'status'
        # field but no 'user_status'. Treat as failed read -> use cache.
        if hasattr(res, "status") and not hasattr(res, "user_status"):
            self._record_failure(
                Operation.READ, Reason.SERVICE_FAILED, slot=slot_num, step=Step.READ_CODES
            )
            _LOGGER.debug(
                "Lock %s slot %s get_pin_code returned error response %s; using cache",
                self.lock_entity_id,
                slot_num,
                res,
            )
            return self._unobserved_cached_slot(slot_num)

        observed = self._is_valid_pin_response(res)
        if not observed:
            self._record_failure(
                Operation.READ, Reason.MALFORMED_RESPONSE, slot=slot_num, step=Step.READ_CODES
            )
        user_status, pin_code = self._parse_pin_response(res)
        if user_status == DoorLock.UserStatus.Enabled:
            # ZHA locks typically don't return PIN bytes on read (write-only
            # security design). Fall back to the optimistic cache if the lock
            # confirms Enabled but returns no code.
            # Note: in_use=True with code=None is deliberate when cache is empty;
            # coordinator will fall back to local/refresh paths correctly.
            effective_code = pin_code or (
                self._usercodes_cache[slot_num].code if slot_num in self._usercodes_cache else None
            )
            slot = CodeSlot(
                slot_num=slot_num,
                code=effective_code,
                in_use=True,
                observed=observed,
                pin_readable=bool(pin_code),
            )
        else:
            slot = CodeSlot(
                slot_num=slot_num,
                observed=observed and user_status == DoorLock.UserStatus.Available,
            )
        self._usercodes_cache[slot_num] = slot
        return slot

    def _unobserved_cached_slot(self, slot_num: int) -> CodeSlot | None:
        """Return cached reconciliation data without claiming a device read."""
        slot = self._usercodes_cache.get(slot_num)
        return replace(slot, observed=False) if slot is not None else None

    async def async_set_usercode(self, slot_num: int, code: str, name: str | None = None) -> bool:
        """Set user code on ZHA lock."""
        cluster = self._get_door_lock_cluster()
        if not cluster:
            self._record_failure(Operation.SET, Reason.DISCONNECTED, slot=slot_num)
            _LOGGER.error("DoorLock cluster not available")
            return False

        try:
            result = await cluster.set_pin_code(
                slot_num,
                DoorLock.UserStatus.Enabled,
                DoorLock.UserType.Unrestricted,
                code,
            )
            _LOGGER.debug(
                "Lock %s slot %s set_pin_code result: %s",
                self.lock_entity_id,
                slot_num,
                result,
            )
            status = getattr(result, "status", None)
            if status is None and isinstance(result, list | tuple) and len(result) > 0:
                status = result[0]
            if status is not None and status != 0:
                return self._handle_set_pin_status(status, slot_num, code)
            self._usercodes_cache[slot_num] = CodeSlot(
                slot_num=slot_num,
                code=code,
                in_use=True,
            )
        except Exception as err:
            self._record_failure(
                Operation.SET,
                Reason.SERVICE_FAILED,
                slot=slot_num,
                exception_type=type(err),
                step=Step.UPDATE,
            )
            _LOGGER.exception(
                "Error setting user code on lock %s slot %s",
                self.lock_entity_id,
                slot_num,
            )
            return False
        else:
            return True

    def _handle_set_pin_status(self, status: Any, slot_num: int, code: str) -> bool:
        """Handle a non-success set_pin_code status."""
        # Some ZHA locks (e.g. Yale YRD210) return ZCL_DUPLICATE_CODE_STATUS (3)
        # when set_pin_code is called on a slot that already holds that same code.
        # If the code is already in use in a different slot, this is a genuine
        # duplicate PIN error across slots and the write failed (so we return False,
        # which is a behavior change to enforce duplicate rejection).
        # Note: This cross-slot duplicate detection is best-effort and cache-dependent;
        # on a cold start with an empty cache, it may not be detected and will soft-succeed.
        if int(status) == ZCL_DUPLICATE_CODE_STATUS:
            duplicate_elsewhere = any(
                slot.in_use and slot.code == code
                for s_num, slot in self._usercodes_cache.items()
                if s_num != slot_num
            )
            if duplicate_elsewhere:
                self._record_failure(
                    Operation.SET, Reason.VALIDATION_FAILED, slot=slot_num, step=Step.UPDATE
                )
                _LOGGER.warning(
                    "Lock %s slot %s set_pin_code returned status %s "
                    "(Duplicate PIN); code already exists in another slot",
                    self.lock_entity_id,
                    slot_num,
                    status,
                )
                return False

            _LOGGER.debug(
                "Lock %s slot %s set_pin_code returned status %s "
                "(Duplicate PIN); treating as success (likely already set in this slot)",
                self.lock_entity_id,
                slot_num,
                status,
            )
            self._usercodes_cache[slot_num] = CodeSlot(
                slot_num=slot_num,
                code=code,
                in_use=True,
            )
            return True
        _LOGGER.error(
            "Lock %s slot %s set_pin_code rejected: status %s",
            self.lock_entity_id,
            slot_num,
            status,
        )
        self._record_failure(Operation.SET, Reason.SERVICE_FAILED, slot=slot_num, step=Step.UPDATE)
        return False

    async def async_clear_usercode(self, slot_num: int) -> bool:
        """Clear user code from ZHA lock."""
        cluster = self._get_door_lock_cluster()
        if not cluster:
            self._record_failure(Operation.CLEAR, Reason.DISCONNECTED, slot=slot_num)
            _LOGGER.error("DoorLock cluster not available")
            return False

        try:
            result = await cluster.clear_pin_code(slot_num)
            _LOGGER.debug(
                "Lock %s slot %s clear_pin_code result: %s",
                self.lock_entity_id,
                slot_num,
                result,
            )
            status = getattr(result, "status", None)
            if status is None and isinstance(result, list | tuple) and len(result) > 0:
                status = result[0]
            if status is not None and status != 0:
                self._record_failure(
                    Operation.CLEAR, Reason.SERVICE_FAILED, slot=slot_num, step=Step.DELETE
                )
                _LOGGER.error(
                    "Lock %s slot %s clear_pin_code rejected: status %s",
                    self.lock_entity_id,
                    slot_num,
                    status,
                )
                return False
            self._usercodes_cache[slot_num] = CodeSlot(
                slot_num=slot_num,
                code=None,
                in_use=False,
            )
        except Exception as err:
            self._record_failure(
                Operation.CLEAR,
                Reason.SERVICE_FAILED,
                slot=slot_num,
                exception_type=type(err),
                step=Step.DELETE,
            )
            _LOGGER.exception(
                "Error clearing user code on lock %s slot %s",
                self.lock_entity_id,
                slot_num,
            )
            return False
        else:
            return True

    @staticmethod
    def _is_valid_pin_response(result: Any) -> bool:
        """Check response shape and status without retaining provider data."""
        if hasattr(result, "user_status"):
            status = result.user_status
        elif isinstance(result, list | tuple) and len(result) >= 4:
            status = result[1]
        else:
            return False
        return status in tuple(DoorLock.UserStatus)

    @staticmethod
    def _parse_pin_response(result: Any) -> tuple[int, str]:
        """Extract (user_status, pin_code) from a get_pin_code response."""
        if hasattr(result, "user_status"):
            pin = getattr(result, "code", "") or ""
            if isinstance(pin, bytes):
                pin = pin.decode("utf-8", errors="ignore")
            return result.user_status, str(pin)
        if isinstance(result, list | tuple) and len(result) >= 4:
            pin = result[3]
            if isinstance(pin, bytes):
                pin = pin.decode("utf-8", errors="ignore")
            return result[1], str(pin) if pin else ""
        return DoorLock.UserStatus.Available, ""

    def subscribe_lock_events(
        self, kmlock: KeymasterLock, callback: LockEventCallback
    ) -> Callable[[], None]:
        """Subscribe to ZHA lock events."""
        if self._event_unsub is not None:
            return self._event_unsub

        @ha_callback
        def handle_zha_event(event: Event) -> None:
            """Handle incoming ZHA events."""
            self._handle_zha_event(event, callback)

        unsub = self.hass.bus.async_listen("zha_event", handle_zha_event)
        self._listeners.append(unsub)

        def unsubscribe() -> None:
            unsub()
            if unsub in self._listeners:
                self._listeners.remove(unsub)
            self._event_unsub = None

        self._event_unsub = unsubscribe
        return unsubscribe

    def _handle_zha_event(self, event: Event, callback: LockEventCallback) -> None:
        """Handle incoming ZHA events."""
        device_ieee = event.data.get("device_ieee")
        if device_ieee != self._device_ieee:
            return

        command = event.data.get("command")
        if command == "programming_event_notification":
            self._handle_zha_programming_event()
            return

        if command != "operation_event_notification":
            return

        self._handle_zha_operation_event(event, callback)

    def _handle_zha_programming_event(self) -> None:
        """Handle incoming ZHA programming events."""
        coordinator = None
        if DOMAIN in self.hass.data:
            coordinator = self.hass.data[DOMAIN].get(COORDINATOR)
        if coordinator:
            self.hass.async_create_task(
                coordinator.async_refresh(),
                f"Refresh {self.lock_entity_id} after ZHA programming event",
            )

    def _handle_zha_operation_event(self, event: Event, callback: LockEventCallback) -> None:
        """Handle incoming ZHA operation events."""
        args = event.data.get("args", {})
        code_slot, operation, source = _parse_operation_event_args(args)

        # user_id == 0 is a master/system event, not a slot operation
        if code_slot is None or code_slot == 0:
            return

        op_val = _operation_event_value(operation)
        src_val = _operation_event_source_value(source)
        event_label, action_code = _operation_event_label_action(op_val, src_val, operation, source)

        self.hass.async_create_task(callback(code_slot, event_label, action_code))

    def subscribe_connection_events(self, callback: ConnectionCallback) -> Callable[[], None]:
        """Notify on lock entity availability transitions."""

        @ha_callback
        def _state_changed(event: Event[EventStateChangedData]) -> None:
            new_state = event.data.get("new_state")
            connected = bool(
                new_state and new_state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN)
            )
            self._connected = connected
            callback(connected)

        unsub = async_track_state_change_event(self.hass, [self.lock_entity_id], _state_changed)
        self._listeners.append(unsub)
        return unsub

    def get_platform_data(self) -> dict[str, Any]:
        """Get ZHA-specific diagnostic data."""
        data = super().get_platform_data()
        data.update(
            {
                "device_ieee": self._device_ieee,
                "lock_config_entry_id": self.lock_config_entry_id,
            }
        )
        return data
