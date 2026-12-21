"""Schlage WiFi lock provider for keymaster.

Schlage locks manage access codes by name rather than numeric slot numbers.
This provider bridges that gap by tagging code names with a slot prefix
in the format ``[KM:<slot>] <friendly name>``.  Pre-existing codes
discovered on the lock are automatically tagged and assigned to the next
available slot number.

All lock operations go through the Home Assistant Schlage integration
services (``schlage.get_codes``, ``schlage.add_code``,
``schlage.delete_code``) rather than importing pyschlage directly.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, field
import logging
import re
from typing import Any, cast

from custom_components.keymaster.const import CONF_SLOTS, CONF_START
from custom_components.keymaster.exceptions import UsercodeReadError
from custom_components.keymaster.failure_history import Detail, Operation, Phase, Reason, Step
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from ._base import BaseLockProvider, CodeSlot

_LOGGER = logging.getLogger(__name__)

SCHLAGE_DOMAIN = "schlage"

# Regex to parse the keymaster slot tag from code names.
# Format: [KM:XX] Friendly Name
_SLOT_TAG_RE = re.compile(r"^\[KM:(\d+)\]\s*(.*)")
_UNMANAGEABLE_CODE_NAME_RES = (re.compile(r"^HomeKit-", re.IGNORECASE),)

_TaggedCode = tuple[str, str, int, str]
_UntaggedCode = tuple[str, str, str]
_PartitionedCodes = tuple[list[_TaggedCode], list[_UntaggedCode], set[int], int]


def _make_tagged_name(slot_num: int, name: str | None = None) -> str:
    """Create a tagged code name with keymaster slot number."""
    base = name or f"Code Slot {slot_num}"
    return f"[KM:{slot_num}] {base}"


def _parse_tag(name: str) -> tuple[int | None, str]:
    """Parse a keymaster slot tag from a code name.

    Returns ``(slot_num, friendly_name)`` when a tag is present, or
    ``(None, original_name)`` when no tag is found.
    """
    match = _SLOT_TAG_RE.match(name)
    if match:
        return int(match.group(1)), match.group(2)
    return None, name


def _is_manageable_code(name: str) -> bool:
    """Return True if *name* appears manageable by keymaster."""
    # Tagged codes are always managed by Keymaster regardless of their name.
    if _parse_tag(name)[0] is not None:
        return True
    return not any(pattern.match(name) for pattern in _UNMANAGEABLE_CODE_NAME_RES)


def _duplicate_detail(error: Exception) -> Detail | None:
    """Recognize only the structured Schlage duplicate keys."""
    if isinstance(error, HomeAssistantError):
        if error.translation_key == "schlage_name_exists":
            return Detail.DUPLICATE_NAME
        if error.translation_key == "schlage_code_exists":
            return Detail.DUPLICATE_PIN
    return None


def _is_masked_pin(pin: str) -> bool:
    """Return True if a PIN looks masked or placeholder (e.g. '****', empty)."""
    if not pin:
        return True
    # Only treat '*' repeated as masked; allow real all-zero PINs like '0000'.
    return len(set(pin)) == 1 and pin[0] == "*"


def _get_schlage_locks(coordinator: Any) -> Mapping[str, Any] | None:
    """Return the Schlage coordinator's lock mapping across HA data-shape changes.

    HA < 2026.9 stored a ``SchlageData`` dataclass exposing ``locks``.
    HA >= 2026.9 stores ``dict[str, LockData]`` directly (core commit fc49ae5).
    """
    data = getattr(coordinator, "data", None)
    if data is None:
        return None
    locks = getattr(data, "locks", None)
    if isinstance(locks, Mapping):
        return locks
    if isinstance(data, Mapping):
        return data
    return None


def _partition_codes(
    codes: dict[str, dict[str, str]],
) -> _PartitionedCodes:
    """Partition Schlage codes into tagged and untagged collections."""
    assigned_slots: set[int] = set()
    # (code_id, pin, slot, friendly_name)
    tagged: list[_TaggedCode] = []
    # (code_id, pin, original_name)
    untagged: list[_UntaggedCode] = []
    skipped_unmanageable_count = 0

    for code_id, code_data in codes.items():
        name = code_data.get("name", "")
        pin = code_data.get("code", "")
        if not _is_manageable_code(name):
            skipped_unmanageable_count += 1
            continue
        slot_num, friendly_name = _parse_tag(name)
        if slot_num is not None:
            tagged.append((code_id, pin, slot_num, friendly_name))
            assigned_slots.add(slot_num)
        else:
            untagged.append((code_id, pin, name))

    return tagged, untagged, assigned_slots, skipped_unmanageable_count


@dataclass
class SchlageLockProvider(BaseLockProvider):
    """Schlage WiFi lock provider implementation.

    Codes on Schlage locks are identified by friendly name, not by slot
    number.  This provider assigns virtual slot numbers by embedding a
    ``[KM:<slot>]`` tag in each code's name.
    """

    _schlage_device_id: str | None = field(default=None, init=False, repr=False)
    _skipped_unmanageable_count: int | None = field(default=None, init=False, repr=False)

    @property
    def domain(self) -> str:
        """Return the integration domain."""
        return SCHLAGE_DOMAIN

    @property
    def supports_connection_status(self) -> bool:
        """Whether provider can report lock connection status."""
        return True

    def _get_schlage_coordinator(self, lock_entry: Any) -> Any | None:
        """Return the loaded Schlage coordinator for the lock entry."""
        self.lock_config_entry_id = lock_entry.config_entry_id
        if not self.lock_config_entry_id:
            _LOGGER.error(
                "[SchlageProvider] Lock has no config entry: %s",
                self.lock_entity_id,
            )
            return None

        schlage_entry = self.hass.config_entries.async_get_entry(self.lock_config_entry_id)
        if not schlage_entry:
            _LOGGER.error(
                "[SchlageProvider] Can't find Schlage config entry: %s",
                self.lock_config_entry_id,
            )
            return None

        if getattr(schlage_entry, "state", None) != ConfigEntryState.LOADED:
            _LOGGER.debug(
                "[SchlageProvider] Schlage config entry %s is not loaded yet (state: %s)",
                self.lock_config_entry_id,
                getattr(schlage_entry, "state", None),
            )
            return None

        coordinator = getattr(schlage_entry, "runtime_data", None)
        if coordinator is None:
            _LOGGER.debug(
                "[SchlageProvider] Schlage coordinator runtime_data not yet available: %s",
                self.lock_config_entry_id,
            )
            return None

        return coordinator

    def _get_schlage_device_id(self, lock_entry: Any) -> str | None:
        """Return the Schlage device identifier for the lock entry."""
        device_entry = None
        if lock_entry.device_id:
            device_entry = self.device_registry.async_get(lock_entry.device_id)
        if not device_entry:
            _LOGGER.error(
                "[SchlageProvider] Can't find lock in Device Registry: %s",
                self.lock_entity_id,
            )
            return None

        schlage_device_id: str | None = None
        for identifier in device_entry.identifiers:
            if identifier[0] == SCHLAGE_DOMAIN:
                schlage_device_id = identifier[1]
                break

        if not schlage_device_id:
            _LOGGER.error(
                "[SchlageProvider] Unable to get Schlage device ID for lock: %s",
                self.lock_entity_id,
            )
            return None

        return schlage_device_id

    def _schlage_lock_exists(self, coordinator: Any, schlage_device_id: str) -> bool:
        """Return whether the Schlage lock is present in coordinator data."""
        locks = _get_schlage_locks(coordinator)
        if locks is None:
            _LOGGER.error(
                "[SchlageProvider] Can't access Schlage coordinator data",
            )
            return False
        if schlage_device_id not in locks:
            _LOGGER.error(
                "[SchlageProvider] Lock %s not found in Schlage coordinator data",
                schlage_device_id,
            )
            return False

        return True

    async def async_connect(self) -> bool:
        """Connect to the Schlage lock."""
        self._connected = False

        lock_entry = self.entity_registry.async_get(self.lock_entity_id)
        if not lock_entry:
            _LOGGER.error(
                "[SchlageProvider] Can't find lock in Entity Registry: %s",
                self.lock_entity_id,
            )
            return False

        coordinator = self._get_schlage_coordinator(lock_entry)
        if coordinator is None:
            return False

        schlage_device_id = self._get_schlage_device_id(lock_entry)
        if not schlage_device_id:
            return False

        if not self._schlage_lock_exists(coordinator, schlage_device_id):
            return False

        self._schlage_device_id = schlage_device_id
        self._connected = True
        _LOGGER.debug(
            "[SchlageProvider] Connected to lock %s (device_id %s)",
            self.lock_entity_id,
            schlage_device_id,
        )
        return True

    async def async_is_connected(self) -> bool:
        """Check if Schlage lock connection is active."""
        if not self._schlage_device_id:
            self._connected = False
            return False

        lock_entry = self.entity_registry.async_get(self.lock_entity_id)
        if not lock_entry or not lock_entry.config_entry_id:
            self._connected = False
            return False

        schlage_entry = self.hass.config_entries.async_get_entry(lock_entry.config_entry_id)
        if not schlage_entry or getattr(schlage_entry, "state", None) != ConfigEntryState.LOADED:
            self._connected = False
            return False

        coordinator = getattr(schlage_entry, "runtime_data", None)
        if coordinator is None or getattr(coordinator, "data", None) is None:
            self._connected = False
            return False

        locks = _get_schlage_locks(coordinator)
        self._connected = bool(locks and self._schlage_device_id in locks)
        return self._connected

    async def _async_get_codes(self) -> dict[str, dict[str, str]] | None:
        """Call ``schlage.get_codes`` and return the response dict.

        Returns a dict mapping access-code IDs to ``{"name": ..., "code": ...}``,
        which is the lock's complete code list.  Returns ``None`` when the
        service call fails or the response is invalid.
        """
        try:
            response = await self.hass.services.async_call(
                SCHLAGE_DOMAIN,
                "get_codes",
                target={"entity_id": self.lock_entity_id},
                blocking=True,
                return_response=True,
            )
        except HomeAssistantError as e:
            self._record_attempt_failure(Reason.SERVICE_FAILED, type(e), step=Step.READ_CODES)
            _LOGGER.error(
                "[SchlageProvider] Failed to get codes: %s: %s",
                e.__class__.__qualname__,
                e,
            )
            return None

        if not isinstance(response, dict) or not response:
            self._record_attempt_failure(Reason.MALFORMED_RESPONSE, step=Step.READ_CODES)
            _LOGGER.error("[SchlageProvider] Invalid get_codes response")
            return None

        # Platform entity services wrap the response per entity_id.
        entity_response = response.get(self.lock_entity_id, response)
        if not isinstance(entity_response, dict) or not all(
            isinstance(code_data, dict)
            and isinstance(code_data.get("name"), str)
            and isinstance(code_data.get("code"), str)
            for code_data in entity_response.values()
        ):
            self._record_attempt_failure(Reason.MALFORMED_RESPONSE, step=Step.READ_CODES)
            _LOGGER.error("[SchlageProvider] Invalid get_codes response")
            return None
        return cast(dict[str, dict[str, str]], entity_response)

    async def _async_delete_code(self, name: str) -> None:
        """Delete a code by its *full* name (including any KM tag)."""
        await self.hass.services.async_call(
            SCHLAGE_DOMAIN,
            "delete_code",
            service_data={"name": name},
            target={"entity_id": self.lock_entity_id},
            blocking=True,
        )

    async def _async_add_code(self, name: str, code: str) -> None:
        """Add a new code with the given name and PIN."""
        await self.hass.services.async_call(
            SCHLAGE_DOMAIN,
            "add_code",
            service_data={"name": name, "code": code},
            target={"entity_id": self.lock_entity_id},
            blocking=True,
        )

    def _log_unmanageable_code_count(self, skipped_count: int) -> None:
        """Log unmanageable code count changes without repeating on every refresh."""
        if skipped_count == self._skipped_unmanageable_count:
            return

        self._skipped_unmanageable_count = skipped_count
        log_method = _LOGGER.warning if skipped_count > 0 else _LOGGER.debug
        log_method(
            "[SchlageProvider] Skipped %d Schlage codes that are not managed by keymaster; "
            "view all codes on the lock in the Schlage integration",
            skipped_count,
        )

    def _append_tagged_codes(
        self,
        tagged: list[_TaggedCode],
        managed_range: set[int],
        slot_start: int,
        slot_count: int,
        result: list[CodeSlot],
    ) -> None:
        """Append already-tagged managed codes to the result list."""
        # Emit already-tagged codes that fall within the managed range.
        # Sort by code_id for deterministic dedup, then keep the first per slot.
        tagged.sort(key=lambda t: t[0])
        seen_slots: set[int] = set()
        for code_id, pin, slot_num, friendly_name in tagged:
            if slot_num not in managed_range:
                _LOGGER.debug(
                    "[SchlageProvider] Ignoring tagged code slot %d: outside managed range %d-%d",
                    slot_num,
                    slot_start,
                    slot_start + slot_count - 1,
                )
                continue
            if slot_num in seen_slots:
                _LOGGER.warning(
                    "[SchlageProvider] Duplicate tag for slot %d (code_id=%s, name='%s'); "
                    "skipping in favor of earlier entry",
                    slot_num,
                    code_id,
                    self.redact_name(friendly_name),
                )
                continue
            seen_slots.add(slot_num)
            result.append(
                CodeSlot(
                    slot_num=slot_num,
                    code=pin or None,
                    in_use=bool(pin),
                    name=friendly_name,
                )
            )

    async def _async_tag_untagged_code(
        self, original_name: str, pin: str, prospective_slot: int, tagged_name: str
    ) -> bool:
        """Tag an untagged Schlage code on the lock.

        Deletes the untagged code first before adding the tagged replacement to prevent
        duplicate-PIN collisions (schlage_code_exists) with Home Assistant core's Schlage
        service validator.

        If the tagged add fails, a rollback attempts to re-add the original untagged code.
        Note: If both the tagged add and the rollback add fail, the original code has already
        been deleted and cannot be recovered automatically; the code is lost from the lock.
        """
        if _is_masked_pin(pin):
            _LOGGER.debug(
                "[SchlageProvider] Skipping untaggable code '%s' (slot %d): "
                "PIN appears masked or empty",
                self.redact_name(original_name),
                prospective_slot,
            )
            return False

        try:
            await self._async_delete_code(original_name)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            self._record_failure(
                Operation.READ,
                Reason.SERVICE_FAILED,
                slot=prospective_slot,
                exception_type=type(e),
                step=Step.DELETE,
            )
            err_msg = "[REDACTED]" if self.redact_slot_names else str(e)
            _LOGGER.error(
                "[SchlageProvider] Failed to remove untagged code '%s' before tagging slot %d: %s: %s",
                self.redact_name(original_name),
                prospective_slot,
                e.__class__.__qualname__,
                err_msg,
            )
            return False

        try:
            await self._async_add_code(tagged_name, pin)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            self._record_failure(
                Operation.READ,
                Reason.SERVICE_FAILED,
                slot=prospective_slot,
                exception_type=type(e),
                step=Step.ADD,
                detail=_duplicate_detail(e),
            )
            err_msg = "[REDACTED]" if self.redact_slot_names else str(e)
            _LOGGER.error(
                "[SchlageProvider] Failed to tag code '%s' for slot %d: %s: %s",
                self.redact_name(original_name),
                prospective_slot,
                e.__class__.__qualname__,
                err_msg,
            )
            _LOGGER.info(
                "[SchlageProvider] Attempting rollback of untagged code '%s' for slot %d",
                self.redact_name(original_name),
                prospective_slot,
            )
            try:
                await self._async_add_code(original_name, pin)
            except asyncio.CancelledError:
                raise
            except Exception as rollback_err:  # noqa: BLE001
                self._record_failure(
                    Operation.READ,
                    Reason.ROLLBACK_FAILED,
                    slot=prospective_slot,
                    phase=Phase.ROLLBACK,
                    exception_type=type(rollback_err),
                    step=Step.RESTORE,
                    detail=_duplicate_detail(rollback_err),
                )
                # If rollback also fails, the code has been removed and cannot be recovered.
                rollback_err_msg = "[REDACTED]" if self.redact_slot_names else str(rollback_err)
                _LOGGER.error(
                    "[SchlageProvider] Rollback failed for untagged code '%s' (slot %d): %s: %s",
                    self.redact_name(original_name),
                    prospective_slot,
                    rollback_err.__class__.__qualname__,
                    rollback_err_msg,
                )
            return False

        return True

    async def _async_assign_untagged_codes(
        self,
        untagged: list[_UntaggedCode],
        assigned_slots: set[int],
        managed_range: set[int],
        slot_start: int,
        result: list[CodeSlot],
    ) -> bool:
        """Assign virtual slots to untagged codes and append successful tags.

        Returns False if a tagging write failed, since the lock may no
        longer match the codes that were read.
        """
        # Assign virtual slots to untagged codes and tag them on the lock.
        # Only codes that are successfully tagged get a managed slot; masked
        # PINs and tagging failures are skipped to avoid slot drift.
        next_slot = slot_start
        snapshot_current = True
        for _code_id, pin, original_name in untagged:
            if not original_name or not original_name.strip():
                _LOGGER.debug(
                    "[SchlageProvider] Skipping code with empty/whitespace name",
                )
                continue

            while next_slot in assigned_slots and next_slot in managed_range:
                next_slot += 1
            if next_slot not in managed_range:
                _LOGGER.debug(
                    "[SchlageProvider] No managed slot available for untagged code '%s'; "
                    "leaving untouched",
                    self.redact_name(original_name),
                )
                continue

            prospective_slot = next_slot
            tagged_name = _make_tagged_name(prospective_slot, original_name)

            tagged_successfully = await self._async_tag_untagged_code(
                original_name, pin, prospective_slot, tagged_name
            )
            if not tagged_successfully:
                # Masked PINs are skipped without writing to the lock.
                if not _is_masked_pin(pin):
                    snapshot_current = False
                continue

            slot_num = prospective_slot
            assigned_slots.add(slot_num)
            next_slot += 1
            _LOGGER.debug(
                "[SchlageProvider] Tagged code '%s' as slot %d: '%s'",
                self.redact_name(original_name),
                slot_num,
                self.redact_name(tagged_name),
            )
            result.append(
                CodeSlot(
                    slot_num=slot_num,
                    code=pin or None,
                    # This code was just successfully added to the lock, so it is in use.
                    in_use=True,
                    name=original_name,
                    observed=False,
                )
            )
        return snapshot_current

    async def async_get_usercodes(self) -> list[CodeSlot]:
        """Get all user codes from the Schlage lock.

        Codes already bearing a ``[KM:<slot>]`` tag are mapped to the
        embedded slot number.  Untagged codes are assigned to the next
        available slot and their names are updated on the lock to include
        the tag (via delete + re-add with the same PIN).

        Only codes whose slot numbers fall within the configured managed
        range are returned.  Tagged codes outside the range and untagged
        codes that cannot be assigned to a managed slot are left untouched.
        After a successful read, every other managed slot is reported as
        vacant (``in_use=False``).

        Raises:
            UsercodeReadError: The codes could not be read, or a tagging write
                failed so the lock may no longer match what was read.  Codes
                that were read are attached as ``observed``.

        """
        codes = await self._async_get_codes()
        if codes is None:
            self._record_failure(
                Operation.READ, Reason.INCOMPLETE_READ, fallback=True, step=Step.READ_CODES
            )
            raise UsercodeReadError("Unable to read Schlage codes")

        # Determine the managed slot range from the keymaster config.
        slot_start: int = self.keymaster_config_entry.data.get(CONF_START, 1)
        slot_count: int = self.keymaster_config_entry.data.get(CONF_SLOTS, 0)
        managed_range = set(range(slot_start, slot_start + slot_count))

        result: list[CodeSlot] = []
        tagged, untagged, assigned_slots, skipped_count = _partition_codes(codes)
        self._log_unmanageable_code_count(skipped_count)
        self._append_tagged_codes(tagged, managed_range, slot_start, slot_count, result)
        snapshot_current = await self._async_assign_untagged_codes(
            untagged, assigned_slots, managed_range, slot_start, result
        )

        if not snapshot_current:
            self._record_failure(Operation.READ, Reason.INCOMPLETE_READ, fallback=True)
            raise UsercodeReadError(
                "Schlage codes changed while tagging untagged codes", observed=result
            )

        reported = {code_slot.slot_num for code_slot in result}
        result.extend(
            CodeSlot(slot_num=slot_num, code=None, in_use=False)
            for slot_num in sorted(managed_range - reported)
        )
        return result

    async def async_get_usercode(self, slot_num: int) -> CodeSlot | None:
        """Get a specific user code from the lock."""
        codes = await self._async_get_codes()
        if codes is None:
            return None
        for code_data in codes.values():
            name = code_data.get("name", "")
            parsed_slot, friendly_name = _parse_tag(name)
            if parsed_slot == slot_num:
                pin = code_data.get("code", "")
                status = code_data.get("status")
                in_use = bool(status) if status is not None else bool(pin)
                return CodeSlot(
                    slot_num=slot_num,
                    code=pin or None,
                    in_use=in_use,
                    name=friendly_name,
                )
        return None

    async def async_set_usercode(self, slot_num: int, code: str, name: str | None = None) -> bool:
        """Set user code on a virtual slot.

        If a code already exists for the given slot it is replaced.
        """
        codes = await self._async_get_codes()
        if codes is None:
            self._record_failure(
                Operation.SET,
                Reason.INCOMPLETE_READ,
                slot=slot_num,
                fallback=True,
                step=Step.READ_CODES,
            )
            _LOGGER.error(
                "[SchlageProvider] Unable to read codes before setting slot %s",
                slot_num,
            )
            return False

        # Look for an existing code on this slot so we can preserve its
        # friendly name when the caller doesn't supply one, and preserve
        # the existing PIN for rollback if the replacement add fails.
        existing_full_name: str | None = None
        existing_friendly_name: str | None = None
        existing_pin: str | None = None
        for code_data in codes.values():
            code_name = code_data.get("name", "")
            parsed_slot, friendly = _parse_tag(code_name)
            if parsed_slot == slot_num:
                existing_full_name = code_name
                existing_friendly_name = friendly
                existing_pin = code_data.get("code")
                break

        effective_name = name or existing_friendly_name
        tagged_name = _make_tagged_name(slot_num, effective_name)

        if existing_full_name:
            try:
                await self._async_delete_code(existing_full_name)
            except HomeAssistantError as e:
                self._record_failure(
                    Operation.SET,
                    Reason.SERVICE_FAILED,
                    slot=slot_num,
                    exception_type=type(e),
                    step=Step.DELETE,
                )
                _LOGGER.error(
                    "[SchlageProvider] Failed to remove existing code '%s' before updating slot %s: %s",
                    self.redact_name(existing_full_name),
                    slot_num,
                    e,
                )
                return False

        try:
            await self._async_add_code(tagged_name, code)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            self._record_failure(
                Operation.SET,
                Reason.VALIDATION_FAILED
                if isinstance(e, ServiceValidationError)
                else Reason.SERVICE_FAILED,
                slot=slot_num,
                exception_type=type(e),
                step=Step.ADD,
                detail=_duplicate_detail(e),
            )
            err_msg = "[REDACTED]" if self.redact_slot_names else str(e)
            _LOGGER.error(
                "[SchlageProvider] Failed to set usercode on slot %s: %s: %s",
                slot_num,
                e.__class__.__qualname__,
                err_msg,
            )
            if existing_full_name:
                if existing_pin and not _is_masked_pin(existing_pin):
                    _LOGGER.info(
                        "[SchlageProvider] Attempting rollback of slot %s to '%s'",
                        slot_num,
                        self.redact_name(existing_full_name),
                    )
                    try:
                        await self._async_add_code(existing_full_name, existing_pin)
                    except asyncio.CancelledError:
                        raise
                    except Exception as rollback_err:  # noqa: BLE001
                        self._record_failure(
                            Operation.SET,
                            Reason.ROLLBACK_FAILED,
                            slot=slot_num,
                            phase=Phase.ROLLBACK,
                            exception_type=type(rollback_err),
                            step=Step.RESTORE,
                            detail=_duplicate_detail(rollback_err),
                        )
                        rollback_err_msg = (
                            "[REDACTED]" if self.redact_slot_names else str(rollback_err)
                        )
                        _LOGGER.error(
                            "[SchlageProvider] Rollback failed for slot %s: %s: %s",
                            slot_num,
                            rollback_err.__class__.__qualname__,
                            rollback_err_msg,
                        )
                else:
                    self._record_failure(
                        Operation.SET,
                        Reason.ROLLBACK_UNAVAILABLE,
                        slot=slot_num,
                        phase=Phase.ROLLBACK,
                        step=Step.RESTORE,
                    )
                    _LOGGER.error(
                        "[SchlageProvider] Existing code '%s' was deleted from slot %s, "
                        "but cannot be restored because its PIN was missing or masked",
                        self.redact_name(existing_full_name),
                        slot_num,
                    )
            return False

        _LOGGER.debug("[SchlageProvider] Set usercode on slot %s", slot_num)
        return True

    async def async_clear_usercode(self, slot_num: int) -> bool:
        """Clear user code from a virtual slot."""
        codes = await self._async_get_codes()
        if codes is None:
            self._record_failure(
                Operation.CLEAR,
                Reason.INCOMPLETE_READ,
                slot=slot_num,
                fallback=True,
                step=Step.READ_CODES,
            )
            _LOGGER.error(
                "[SchlageProvider] Unable to read codes before clearing slot %s",
                slot_num,
            )
            return False
        target_name: str | None = None
        for code_data in codes.values():
            parsed_slot, _ = _parse_tag(code_data.get("name", ""))
            if parsed_slot == slot_num:
                target_name = code_data.get("name", "")
                break

        if not target_name:
            _LOGGER.debug(
                "[SchlageProvider] No code found for slot %s, already clear",
                slot_num,
            )
            return True

        try:
            await self._async_delete_code(target_name)
        except HomeAssistantError as e:
            self._record_failure(
                Operation.CLEAR,
                Reason.SERVICE_FAILED,
                slot=slot_num,
                exception_type=type(e),
                step=Step.DELETE,
            )
            _LOGGER.error(
                "[SchlageProvider] Failed to clear usercode from slot %s: %s: %s",
                slot_num,
                e.__class__.__qualname__,
                e,
            )
            return False

        _LOGGER.debug("[SchlageProvider] Cleared usercode from slot %s", slot_num)
        return True

    def get_platform_data(self) -> dict[str, Any]:
        """Get Schlage-specific diagnostic data."""
        data = super().get_platform_data()
        data.update(
            {
                "schlage_device_id": self._schlage_device_id,
                "lock_config_entry_id": self.lock_config_entry_id,
            }
        )
        return data
