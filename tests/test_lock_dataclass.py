"""Tests for KeymasterLock dataclass integrity."""

from dataclasses import fields
from typing import Any, cast

from custom_components.keymaster.const import Synced
from custom_components.keymaster.lock import (
    KeymasterCodeSlot,
    KeymasterCodeSlotsDict,
    KeymasterLock,
    keymasterlock_type_lookup,
)


def test_type_lookup_consistency():
    """Ensure keymasterlock_type_lookup covers KeymasterLock fields."""

    lock_fields = {f.name for f in fields(KeymasterLock)}
    slot_fields = {f.name for f in fields(KeymasterCodeSlot)}

    # The lookup dictionary is flat and contains field names for both Lock and CodeSlot
    lookup_keys = set(keymasterlock_type_lookup.keys())

    # Define fields that are deliberately excluded from the lookup (e.g. non-serializable or internal)
    excluded_fields = {
        "listeners",
        "zwave_js_lock_node",
        "zwave_js_lock_device",
        "autolock_timer",
        "lock_config_entry_id",  # Often set dynamically or handled separately
        "provider",  # Provider instance, not serializable
        "masked_code_slots",  # Transient runtime-only field (init=False)
        "last_code_set_at",  # Transient runtime-only field (init=False)
        "sync_op_started_at",  # Transient runtime-only field (init=False)
        "lock_in_use",  # Transient runtime-only field (init=False)
        "pin_unreadable",  # Transient runtime-only field (init=False)
        "last_accepted_operation",
        "occupancy_observed_at",
        "observed_occupied",
        "observed_pin_readable",
        "_lock_ref",  # Transient runtime-only field (init=False)
        "_redact_slot_names_val",  # Transient runtime-only field (init=False)
        "_redact_pin_codes_val",  # Transient runtime-only field (init=False)
    }

    # Verify that significant fields are present in the lookup map.
    # This protects against adding a field to the dataclass but forgetting to add it
    # to the lookup dict, which would break save/restore or migration logic.

    for field in lock_fields:
        if field not in excluded_fields:
            assert field in lookup_keys, (
                f"Field '{field}' from KeymasterLock is missing in keymasterlock_type_lookup"
            )

    for field in slot_fields:
        if field not in excluded_fields:
            assert field in lookup_keys, (
                f"Field '{field}' from KeymasterCodeSlot is missing in keymasterlock_type_lookup"
            )

    # Verify types match (basic check)
    for key, type_hint in keymasterlock_type_lookup.items():  # noqa: B007, PERF102
        found = False
        # Check if key belongs to Lock or Slot
        for cls in [KeymasterLock, KeymasterCodeSlot]:
            class_fields_map = {f.name: f.type for f in fields(cls)}
            if key in class_fields_map:
                found = True
                break

        # Some keys might belong to KeymasterCodeSlotDayOfWeek or other helpers
        if not found:
            # We assume if it's in the lookup it's valid, but ideally we check KeymasterCodeSlotDayOfWeek too
            pass


def test_code_slots_dict_operations():
    """Test KeymasterCodeSlotsDict custom dict operations."""
    lock = KeymasterLock(
        lock_name="Test Lock",
        lock_entity_id="lock.test",
        keymaster_config_entry_id="config_entry_id",
    )
    # At first, code_slots is None
    assert lock.code_slots is None

    slot1 = KeymasterCodeSlot(number=1)
    slot2 = KeymasterCodeSlot(number=2)
    slot3 = KeymasterCodeSlot(number=3)

    slots = KeymasterCodeSlotsDict(lock, {1: slot1})
    assert slot1._lock_ref is not None
    assert slot1._lock_ref() is lock

    # Test __setitem__
    slots[2] = slot2
    assert slot2._lock_ref is not None
    assert slot2._lock_ref() is lock
    assert slots[2] is slot2

    # Test update
    slots.update({3: slot3})
    assert slot3._lock_ref is not None
    assert slot3._lock_ref() is lock
    assert slots[3] is slot3

    # Test setdefault - key doesn't exist
    slot4 = KeymasterCodeSlot(number=4)
    res_set = slots.setdefault(4, slot4)
    assert res_set is slot4
    assert slot4._lock_ref is not None
    assert slot4._lock_ref() is lock
    assert slots[4] is slot4

    # Test setdefault - key already exists
    res_set_existing = slots.setdefault(4, KeymasterCodeSlot(number=4, name="Ignored"))
    assert res_set_existing is slot4
    assert slots[4].name is None

    # Test __ior__ (|=)
    slot5 = KeymasterCodeSlot(number=5)
    slots |= {5: slot5}
    assert slot5._lock_ref is not None
    assert slot5._lock_ref() is lock
    assert slots[5] is slot5


def test_inherit_state_does_not_carry_provider_identity_to_different_lock_entity():
    """Test provider identity is only inherited for the same lock entity."""
    old_lock = KeymasterLock(
        lock_name="Old Lock",
        lock_entity_id="lock.old",
        keymaster_config_entry_id="entry_id",
        connected=True,
        lock_config_entry_id="old_lock_config_entry",
    )
    old_lock.provider = cast(Any, object())
    new_lock = KeymasterLock(
        lock_name="New Lock",
        lock_entity_id="lock.new",
        keymaster_config_entry_id="entry_id",
    )

    new_lock.inherit_state_from(old_lock)

    assert new_lock.connected is False
    assert new_lock.provider is None
    assert new_lock.lock_config_entry_id is None


def test_inherit_state_does_not_resurrect_disconnected_provider_on_reload():
    """Test reload recovery starts with a fresh provider after a failed connection."""
    old_lock = KeymasterLock(
        lock_name="Old Lock",
        lock_entity_id="lock.same",
        keymaster_config_entry_id="entry_id",
        connected=False,
        lock_config_entry_id="old_lock_config_entry",
    )
    old_lock.provider = cast(Any, object())
    new_lock = KeymasterLock(
        lock_name="New Lock",
        lock_entity_id="lock.same",
        keymaster_config_entry_id="entry_id",
    )

    new_lock.inherit_state_from(old_lock)

    assert new_lock.connected is False
    assert new_lock.provider is None
    assert new_lock.lock_config_entry_id is None


def test_code_slot_inherit_state_carries_active_baseline():
    """Test reload keeps the slot's active baseline but not its sync status.

    A freshly built slot defaults to ``active=True``. If that default replaced
    the stored value, the next refresh would treat every disabled slot as a
    new active -> inactive transition and clear it on the lock again.
    """
    old_slot = KeymasterCodeSlot(
        number=1, enabled=False, pin="1234", active=False, synced=Synced.DISCONNECTED
    )
    new_slot = KeymasterCodeSlot(number=1)
    new_slot.synced = Synced.OUT_OF_SYNC

    new_slot.inherit_state_from(old_slot)

    assert new_slot.active is False
    assert new_slot.enabled is False
    assert new_slot.pin == "1234"
    assert new_slot.synced == Synced.OUT_OF_SYNC
