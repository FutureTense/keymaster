"""Tests for the Coordinator."""

import asyncio
from collections.abc import Callable, MutableMapping
from dataclasses import dataclass, field
from datetime import datetime as dt, time as dt_time, timedelta
import json
import random
import typing
from typing import Any, cast
from unittest.mock import AsyncMock, Mock, patch

import pytest

from custom_components.keymaster.bus_events import fire_unlock_state_changed
from custom_components.keymaster.const import (
    BACKOFF_FAILURE_THRESHOLD,
    BACKOFF_MAX_SECONDS,
    EVENT_KEYMASTER_CODE_SLOT_RESET,
    EVENT_KEYMASTER_LOCK_STATE_CHANGED,
)
from custom_components.keymaster.coordinator import KeymasterCoordinator
from custom_components.keymaster.helpers import Throttle
from custom_components.keymaster.lock import (
    KeymasterCodeSlot,
    KeymasterCodeSlotDayOfWeek,
    KeymasterLock,
)
from custom_components.keymaster.providers import CodeSlot
from custom_components.keymaster.providers._base import _active_verify_budget
from custom_components.keymaster.serialization import (
    decode_pin,
    dict_to_kmlocks,
    encode_pin,
    kmlocks_to_dict,
    migrate_legacy_json,
    process_loaded_data,
)
from homeassistant.components.lock.const import LockState
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_CLOSED, STATE_OPEN
from homeassistant.core import CoreState, Event, HomeAssistant, callback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util
from homeassistant.util.dt import utcnow


def validate_lock_relationship_invariants(
    coordinator: KeymasterCoordinator,
) -> list[str]:
    """Validate all lock relationship invariants hold.

    Returns list of violation messages. Empty list = all invariants hold.
    This helper would have caught the KeyError bug immediately.
    """
    violations: list[str] = []

    # Invariant 1: Every child_id in any parent's list must exist in kmlocks
    violations.extend(
        f"Orphaned child reference: parent {lock_id} references non-existent child {child_id}"
        for lock_id, lock in coordinator.kmlocks.items()
        for child_id in lock.child_config_entry_ids
        if child_id not in coordinator.kmlocks
    )

    # Invariant 2: Every parent_id referenced by a child must exist in kmlocks
    for lock_id, lock in coordinator.kmlocks.items():
        if lock.parent_config_entry_id:
            if lock.parent_config_entry_id not in coordinator.kmlocks:
                violations.append(
                    f"Invalid parent reference: child {lock_id} references "
                    f"non-existent parent {lock.parent_config_entry_id}",
                )

    # Invariant 3: Bidirectional consistency - if parent lists child, child must point to parent
    for lock_id, lock in coordinator.kmlocks.items():
        for child_id in lock.child_config_entry_ids:
            if child_id in coordinator.kmlocks:
                child = coordinator.kmlocks[child_id]
                if child.parent_config_entry_id != lock_id:
                    violations.append(
                        f"Bidirectional inconsistency: parent {lock_id} lists child {child_id}, "
                        f"but child points to parent {child.parent_config_entry_id}",
                    )

    # Invariant 4: If child points to parent, parent must list child
    for lock_id, lock in coordinator.kmlocks.items():
        if lock.parent_config_entry_id and lock.parent_config_entry_id in coordinator.kmlocks:
            parent = coordinator.kmlocks[lock.parent_config_entry_id]
            if lock_id not in parent.child_config_entry_ids:
                violations.append(
                    f"Missing child reference: child {lock_id} points to parent "
                    f"{lock.parent_config_entry_id}, but parent doesn't list child",
                )

    # Invariant 5: No duplicates in child lists
    for lock_id, lock in coordinator.kmlocks.items():
        if len(lock.child_config_entry_ids) != len(set(lock.child_config_entry_ids)):
            violations.append(
                f"Duplicate children: parent {lock_id} has duplicate entries in child list",
            )

    return violations


@pytest.fixture
def mock_hass():
    """Create a mock Home Assistant instance."""
    hass = Mock(spec=HomeAssistant)
    hass.state = CoreState.running
    hass.config_entries = Mock()
    hass.config = Mock()
    hass.config.path = Mock(return_value="/test/path")
    hass.bus = Mock()
    hass.bus.fire = Mock()
    hass.bus.async_fire = Mock()
    hass.states = Mock()
    hass.states.get = Mock(return_value=None)
    hass.loop = Mock()
    hass.loop.time = Mock(return_value=0.0)
    hass.loop.call_at = Mock(return_value=Mock(cancel=Mock()))
    return hass


@pytest.fixture
def mock_coordinator(mock_hass) -> Any:
    """Create a mock KeymasterCoordinator instance."""
    # Use patch to avoid calling the real __init__
    with patch.object(KeymasterCoordinator, "__init__", return_value=None):
        coordinator = KeymasterCoordinator(mock_hass)
        # Set up the necessary attributes manually
        coordinator.hass = mock_hass
        coordinator.kmlocks = {}
        coordinator._last_unlock_code_slot = {}
        coordinator._last_lock_code_slot = {}
        coordinator._pending_keypad_unlock_notifications = {}
        coordinator._pending_keypad_lock_notifications = {}
        coordinator._state_change_autolock_started = set()
        coordinator._pending_provider_unlock_event = set()
        coordinator._pending_provider_lock_event = set()
        # Use setattr to safely add the mock method
        setattr(coordinator, "delete_lock_by_config_entry_id", AsyncMock())
        setattr(coordinator, "async_set_updated_data", Mock())
        setattr(coordinator, "async_schedule_all_lock_notifications", Mock())
        setattr(coordinator, "async_schedule_keymaster_notifications", Mock())
        return coordinator


@pytest.fixture
def mock_config_entry():
    """Create a mock ConfigEntry."""
    config_entry = Mock(spec=ConfigEntry)
    config_entry.entry_id = "test_entry_id"
    return config_entry


@pytest.fixture
def mock_keymaster_lock():
    """Create a mock KeymasterLock."""
    lock = Mock(spec=KeymasterLock)
    lock.keymaster_config_entry_id = "test_entry_id"
    lock.lock_name = "Test Lock"
    return lock


class TestVerifyLockConfiguration:
    """Test cases for _verify_lock_configuration method."""

    async def test_verify_lock_configuration_with_valid_config_entry(
        self,
        mock_coordinator,
        mock_keymaster_lock,
        mock_config_entry,
    ):
        """Test that valid config entries are not deleted."""
        # Arrange
        mock_coordinator.kmlocks = {"test_entry_id": mock_keymaster_lock}
        mock_coordinator.hass.config_entries.async_get_entry.return_value = mock_config_entry

        # Act
        await mock_coordinator._verify_lock_configuration()

        # Assert
        mock_coordinator.hass.config_entries.async_get_entry.assert_called_once_with(
            "test_entry_id",
        )
        mock_coordinator.delete_lock_by_config_entry_id.assert_not_called()

    async def test_verify_lock_configuration_with_invalid_config_entry(
        self,
        mock_coordinator,
        mock_keymaster_lock,
    ):
        """Test that locks with invalid config entries are deleted."""
        # Arrange
        mock_coordinator.kmlocks = {"invalid_entry_id": mock_keymaster_lock}
        mock_coordinator.hass.config_entries.async_get_entry.return_value = None

        # Act
        await mock_coordinator._verify_lock_configuration()

        # Assert
        mock_coordinator.hass.config_entries.async_get_entry.assert_called_once_with(
            "test_entry_id",
        )
        mock_coordinator.delete_lock_by_config_entry_id.assert_called_once_with("test_entry_id")

    async def test_verify_lock_configuration_with_multiple_locks_mixed_validity(
        self,
        mock_coordinator,
        mock_config_entry,
    ):
        """Test verification with multiple locks where some have valid config entries and others don't."""
        # Arrange
        valid_lock = Mock(spec=KeymasterLock)
        valid_lock.keymaster_config_entry_id = "valid_entry_id"
        valid_lock.lock_name = "Valid Lock"

        invalid_lock = Mock(spec=KeymasterLock)
        invalid_lock.keymaster_config_entry_id = "invalid_entry_id"
        invalid_lock.lock_name = "Invalid Lock"

        mock_coordinator.kmlocks = {
            "valid_entry_id": valid_lock,
            "invalid_entry_id": invalid_lock,
        }

        def mock_get_entry(entry_id):
            if entry_id == "valid_entry_id":
                return mock_config_entry
            return None

        mock_coordinator.hass.config_entries.async_get_entry.side_effect = mock_get_entry

        # Act
        await mock_coordinator._verify_lock_configuration()

        # Assert
        assert mock_coordinator.hass.config_entries.async_get_entry.call_count == 2
        mock_coordinator.delete_lock_by_config_entry_id.assert_called_once_with("invalid_entry_id")

    async def test_verify_lock_configuration_with_empty_kmlocks(self, mock_coordinator):
        """Test that verification works correctly when there are no locks."""
        # Arrange
        mock_coordinator.kmlocks = {}

        # Act
        await mock_coordinator._verify_lock_configuration()

        # Assert
        mock_coordinator.hass.config_entries.async_get_entry.assert_not_called()
        mock_coordinator.delete_lock_by_config_entry_id.assert_not_called()

    async def test_verify_lock_configuration_with_all_valid_locks(
        self,
        mock_coordinator,
        mock_config_entry,
    ):
        """Test verification when all locks have valid config entries."""
        # Arrange
        lock1 = Mock(spec=KeymasterLock)
        lock1.keymaster_config_entry_id = "entry_id_1"
        lock1.lock_name = "Lock 1"

        lock2 = Mock(spec=KeymasterLock)
        lock2.keymaster_config_entry_id = "entry_id_2"
        lock2.lock_name = "Lock 2"

        mock_coordinator.kmlocks = {"entry_id_1": lock1, "entry_id_2": lock2}
        mock_coordinator.hass.config_entries.async_get_entry.return_value = mock_config_entry

        # Act
        await mock_coordinator._verify_lock_configuration()

        # Assert
        assert mock_coordinator.hass.config_entries.async_get_entry.call_count == 2
        mock_coordinator.delete_lock_by_config_entry_id.assert_not_called()

    async def test_verify_lock_configuration_with_all_invalid_locks(self, mock_coordinator):
        """Test verification when all locks have invalid config entries."""
        # Arrange
        lock1 = Mock(spec=KeymasterLock)
        lock1.keymaster_config_entry_id = "invalid_entry_id_1"
        lock1.lock_name = "Invalid Lock 1"

        lock2 = Mock(spec=KeymasterLock)
        lock2.keymaster_config_entry_id = "invalid_entry_id_2"
        lock2.lock_name = "Invalid Lock 2"

        mock_coordinator.kmlocks = {
            "invalid_entry_id_1": lock1,
            "invalid_entry_id_2": lock2,
        }
        mock_coordinator.hass.config_entries.async_get_entry.return_value = None

        # Act
        await mock_coordinator._verify_lock_configuration()

        # Assert
        assert mock_coordinator.hass.config_entries.async_get_entry.call_count == 2
        assert mock_coordinator.delete_lock_by_config_entry_id.call_count == 2
        mock_coordinator.delete_lock_by_config_entry_id.assert_any_call("invalid_entry_id_1")
        mock_coordinator.delete_lock_by_config_entry_id.assert_any_call("invalid_entry_id_2")


class TestUpdateChildCodeSlots:
    """Test cases for _update_child_code_slots method - Issue #520 fix."""

    @pytest.fixture
    def mock_code_slot(self):
        """Create a mock code slot."""
        slot = Mock()
        slot.code_slot_num = 1
        slot.pin = "5979"
        slot.enabled = True
        slot.active = True
        slot.name = "Test Slot"
        return slot

    async def test_disabled_parent_slot_with_pin_no_mismatch(
        self,
        mock_coordinator,
        mock_keymaster_lock,
        mock_code_slot,
    ):
        """Test that disabled parent slot with PIN doesn't cause mismatch with cleared child."""
        # Arrange: Parent slot disabled but has PIN, child slot cleared
        mock_code_slot.enabled = False
        mock_code_slot.pin = "5979"

        child_lock = Mock(spec=KeymasterLock)
        child_lock.lock_name = "Child Lock"
        child_slot = Mock()
        child_slot.pin = None  # Child successfully cleared
        child_slot.enabled = False
        child_slot.active = True
        child_lock.code_slots = {1: child_slot}

        # Test the logic: parent_pin_for_comparison should be None when disabled
        parent_pin_for_comparison = (
            mock_code_slot.pin if (mock_code_slot.enabled and mock_code_slot.active) else None
        )
        child_pin = child_slot.pin

        # Verify no mismatch (both None)
        pin_mismatch = parent_pin_for_comparison != child_pin and not (
            child_pin and "*" in str(child_pin)
        )

        # Assert
        assert parent_pin_for_comparison is None
        assert child_pin is None
        assert pin_mismatch is False  # No mismatch!

    async def test_inactive_parent_slot_with_pin_no_mismatch(
        self,
        mock_coordinator,
        mock_keymaster_lock,
        mock_code_slot,
    ):
        """Test that inactive parent slot with PIN doesn't cause mismatch with cleared child."""
        # Arrange: Parent slot enabled but inactive (time restriction), child cleared
        mock_code_slot.enabled = True
        mock_code_slot.active = False
        mock_code_slot.pin = "5979"

        child_lock = Mock(spec=KeymasterLock)
        child_lock.lock_name = "Child Lock"
        child_slot = Mock()
        child_slot.pin = None  # Child successfully cleared
        child_slot.enabled = True
        child_slot.active = False
        child_lock.code_slots = {1: child_slot}

        # Test the logic: parent_pin_for_comparison should be None when inactive
        parent_pin_for_comparison = (
            mock_code_slot.pin if (mock_code_slot.enabled and mock_code_slot.active) else None
        )
        child_pin = child_slot.pin

        # Verify no mismatch
        pin_mismatch = parent_pin_for_comparison != child_pin and not (
            child_pin and "*" in str(child_pin)
        )

        # Assert
        assert parent_pin_for_comparison is None
        assert pin_mismatch is False

    async def test_enabled_active_parent_slot_normal_sync(
        self,
        mock_coordinator,
        mock_keymaster_lock,
        mock_code_slot,
    ):
        """Test that enabled+active parent slot continues normal sync behavior."""
        # Arrange: Parent enabled+active, child has different PIN
        mock_code_slot.enabled = True
        mock_code_slot.active = True
        mock_code_slot.pin = "5979"

        child_lock = Mock(spec=KeymasterLock)
        child_lock.lock_name = "Child Lock"
        child_slot = Mock()
        child_slot.pin = "1234"  # Different PIN - should trigger sync
        child_slot.enabled = True
        child_slot.active = True
        child_lock.code_slots = {1: child_slot}

        # Test the logic: parent_pin_for_comparison should be actual PIN when enabled+active
        parent_pin_for_comparison = (
            mock_code_slot.pin if (mock_code_slot.enabled and mock_code_slot.active) else None
        )
        child_pin = child_slot.pin

        # Verify mismatch detected
        pin_mismatch = parent_pin_for_comparison != child_pin and not (
            child_pin and "*" in str(child_pin)
        )

        # Assert
        assert parent_pin_for_comparison == "5979"
        assert pin_mismatch is True  # Mismatch detected!

    async def test_enabled_active_parent_matching_child_no_mismatch(
        self,
        mock_coordinator,
        mock_keymaster_lock,
        mock_code_slot,
    ):
        """Test that enabled+active parent with matching child PIN shows no mismatch."""
        # Arrange: Parent and child both have same PIN
        mock_code_slot.enabled = True
        mock_code_slot.active = True
        mock_code_slot.pin = "5979"

        child_lock = Mock(spec=KeymasterLock)
        child_lock.lock_name = "Child Lock"
        child_slot = Mock()
        child_slot.pin = "5979"  # Matching PIN
        child_slot.enabled = True
        child_slot.active = True
        child_lock.code_slots = {1: child_slot}

        # Test the logic
        parent_pin_for_comparison = (
            mock_code_slot.pin if (mock_code_slot.enabled and mock_code_slot.active) else None
        )
        child_pin = child_slot.pin

        # Verify no mismatch
        pin_mismatch = parent_pin_for_comparison != child_pin and not (
            child_pin and "*" in str(child_pin)
        )

        # Assert
        assert parent_pin_for_comparison == "5979"
        assert child_pin == "5979"
        assert pin_mismatch is False

    async def test_masked_child_response_ignored(
        self,
        mock_coordinator,
        mock_keymaster_lock,
        mock_code_slot,
    ):
        """Test that masked child responses are ignored (PR #515 behavior)."""
        # Arrange: Parent enabled+active, child returns masked response
        mock_code_slot.enabled = True
        mock_code_slot.active = True
        mock_code_slot.pin = "5979"

        child_lock = Mock(spec=KeymasterLock)
        child_lock.lock_name = "Child Lock"
        child_slot = Mock()
        child_slot.pin = "**********"  # Masked response from Schlage
        child_slot.enabled = True
        child_slot.active = True
        child_lock.code_slots = {1: child_slot}

        # Test the logic
        parent_pin_for_comparison = (
            mock_code_slot.pin if (mock_code_slot.enabled and mock_code_slot.active) else None
        )
        child_pin = child_slot.pin

        # Verify masked response ignored
        pin_mismatch = parent_pin_for_comparison != child_pin and not (
            child_pin and "*" in str(child_pin)
        )

        # Assert
        assert parent_pin_for_comparison == "5979"
        assert "*" in child_pin
        assert pin_mismatch is False  # Masked response ignored!


class TestRebuildLockRelationships:
    """Tests for _rebuild_lock_relationships method."""

    async def test_rebuild_with_orphaned_child_not_in_kmlocks(self, mock_coordinator):
        """Test that orphaned child not in kmlocks doesn't cause KeyError.

        This tests the fix for the bug where line 477 used child_config_entry_id
        instead of keymaster_config_entry_id when removing orphaned children.
        """
        # Arrange: Parent lock with child reference, but child not in kmlocks
        parent_lock = Mock(spec=KeymasterLock)
        parent_lock.keymaster_config_entry_id = "parent_id"
        parent_lock.lock_name = "Parent Lock"
        parent_lock.child_config_entry_ids = ["orphaned_child_id"]  # List, not set
        parent_lock.parent_config_entry_id = None

        # Only parent in kmlocks, child is missing (orphaned)
        mock_coordinator.kmlocks = {"parent_id": parent_lock}

        # Act: Call _rebuild_lock_relationships
        # This should NOT raise KeyError even though orphaned_child_id is not in kmlocks
        await mock_coordinator._rebuild_lock_relationships()

        # Assert: Orphaned child should be removed from parent's child list
        assert "orphaned_child_id" not in parent_lock.child_config_entry_ids

    async def test_rebuild_with_valid_parent_child_relationship(self, mock_coordinator):
        """Test that valid parent-child relationships are preserved."""
        # Arrange: Parent and child both in kmlocks with correct references
        parent_lock = Mock(spec=KeymasterLock)
        parent_lock.keymaster_config_entry_id = "parent_id"
        parent_lock.lock_name = "Parent Lock"
        parent_lock.child_config_entry_ids = ["child_id"]
        parent_lock.parent_config_entry_id = None

        child_lock = Mock(spec=KeymasterLock)
        child_lock.keymaster_config_entry_id = "child_id"
        child_lock.lock_name = "Child Lock"
        child_lock.child_config_entry_ids = []
        child_lock.parent_config_entry_id = "parent_id"

        mock_coordinator.kmlocks = {"parent_id": parent_lock, "child_id": child_lock}

        # Act
        await mock_coordinator._rebuild_lock_relationships()

        # Assert: Valid relationship should be preserved
        assert "child_id" in parent_lock.child_config_entry_ids
        assert child_lock.parent_config_entry_id == "parent_id"

    async def test_rebuild_prefers_explicit_parent_id_over_parent_name(self, mock_coordinator):
        """Test that explicit parent_config_entry_id wins over stale parent_name."""
        parent_a = Mock(spec=KeymasterLock)
        parent_a.keymaster_config_entry_id = "parent_a"
        parent_a.lock_name = "Front Door"
        parent_a.child_config_entry_ids = []
        parent_a.parent_config_entry_id = None
        parent_a.parent_name = None

        parent_b = Mock(spec=KeymasterLock)
        parent_b.keymaster_config_entry_id = "parent_b"
        parent_b.lock_name = "Back Door"
        parent_b.child_config_entry_ids = []
        parent_b.parent_config_entry_id = None
        parent_b.parent_name = None

        child = Mock(spec=KeymasterLock)
        child.keymaster_config_entry_id = "child"
        child.lock_name = "Child"
        child.child_config_entry_ids = []
        child.parent_config_entry_id = "parent_b"
        child.parent_name = "Front Door"

        mock_coordinator.kmlocks = {
            "parent_a": parent_a,
            "parent_b": parent_b,
            "child": child,
        }

        await mock_coordinator._rebuild_lock_relationships()

        assert child.parent_config_entry_id == "parent_b"
        assert "child" not in parent_a.child_config_entry_ids
        assert "child" in parent_b.child_config_entry_ids

    async def test_rebuild_falls_back_to_name_when_parent_entry_stale(self, mock_coordinator):
        """Test stale parent_config_entry_id falls back to parent_name matching."""
        parent = Mock(spec=KeymasterLock)
        parent.keymaster_config_entry_id = "parent_id"
        parent.lock_name = "Front Door"
        parent.child_config_entry_ids = []
        parent.parent_config_entry_id = None
        parent.parent_name = None

        child = Mock(spec=KeymasterLock)
        child.keymaster_config_entry_id = "child_id"
        child.lock_name = "Child Lock"
        child.child_config_entry_ids = []
        child.parent_config_entry_id = "deleted_parent_id"
        child.parent_name = "Front Door"

        mock_coordinator.kmlocks = {"parent_id": parent, "child_id": child}

        await mock_coordinator._rebuild_lock_relationships()

        assert child.parent_config_entry_id == "parent_id"
        assert "child_id" in parent.child_config_entry_ids

    async def test_rebuild_with_mismatched_parent(self, mock_coordinator):
        """Test that child with mismatched parent is removed from old parent."""
        # Arrange: Parent claims child, but child points to different parent
        old_parent_lock = Mock(spec=KeymasterLock)
        old_parent_lock.keymaster_config_entry_id = "old_parent_id"
        old_parent_lock.lock_name = "Old Parent Lock"
        old_parent_lock.child_config_entry_ids = ["child_id"]
        old_parent_lock.parent_config_entry_id = None

        child_lock = Mock(spec=KeymasterLock)
        child_lock.keymaster_config_entry_id = "child_id"
        child_lock.lock_name = "Child Lock"
        child_lock.child_config_entry_ids = []
        child_lock.parent_config_entry_id = "new_parent_id"  # Points to different parent!

        mock_coordinator.kmlocks = {
            "old_parent_id": old_parent_lock,
            "child_id": child_lock,
        }

        # Act
        await mock_coordinator._rebuild_lock_relationships()

        # Assert: Child should be removed from old parent's list
        assert "child_id" not in old_parent_lock.child_config_entry_ids

    async def test_rebuild_with_multiple_orphaned_children(self, mock_coordinator):
        """Test that multiple orphaned children are all cleaned up without errors."""
        # Arrange: Parent with multiple orphaned children (none exist in kmlocks)
        parent_lock = Mock(spec=KeymasterLock)
        parent_lock.keymaster_config_entry_id = "parent_id"
        parent_lock.lock_name = "Parent Lock"
        parent_lock.child_config_entry_ids = [
            "orphan1",
            "orphan2",
            "orphan3",
        ]
        parent_lock.parent_config_entry_id = None
        parent_lock.parent_name = None

        mock_coordinator.kmlocks = {"parent_id": parent_lock}

        # Act
        await mock_coordinator._rebuild_lock_relationships()

        # Assert: All orphans removed
        assert len(parent_lock.child_config_entry_ids) == 0

    async def test_rebuild_with_mixed_valid_and_orphaned_children(self, mock_coordinator):
        """Test cleanup when parent has both valid and orphaned children."""
        # Arrange
        parent_lock = Mock(spec=KeymasterLock)
        parent_lock.keymaster_config_entry_id = "parent_id"
        parent_lock.lock_name = "Parent Lock"
        parent_lock.child_config_entry_ids = [
            "valid_child",
            "orphan1",
            "orphan2",
        ]
        parent_lock.parent_config_entry_id = None
        parent_lock.parent_name = None

        valid_child = Mock(spec=KeymasterLock)
        valid_child.keymaster_config_entry_id = "valid_child"
        valid_child.lock_name = "Valid Child"
        valid_child.child_config_entry_ids = []
        valid_child.parent_config_entry_id = "parent_id"
        valid_child.parent_name = "Parent Lock"

        mock_coordinator.kmlocks = {
            "parent_id": parent_lock,
            "valid_child": valid_child,
        }

        # Act
        await mock_coordinator._rebuild_lock_relationships()

        # Assert: Only valid child remains
        assert "valid_child" in parent_lock.child_config_entry_ids
        assert "orphan1" not in parent_lock.child_config_entry_ids
        assert "orphan2" not in parent_lock.child_config_entry_ids
        assert len(parent_lock.child_config_entry_ids) == 1

    async def test_rebuild_with_empty_child_list(self, mock_coordinator):
        """Test that locks with empty child lists don't cause issues."""
        # Arrange
        parent_lock = Mock(spec=KeymasterLock)
        parent_lock.keymaster_config_entry_id = "parent_id"
        parent_lock.lock_name = "Parent Lock"
        parent_lock.child_config_entry_ids = []  # Empty list
        parent_lock.parent_config_entry_id = None
        parent_lock.parent_name = None

        mock_coordinator.kmlocks = {"parent_id": parent_lock}

        # Act - should not raise any errors
        await mock_coordinator._rebuild_lock_relationships()

        # Assert
        assert len(parent_lock.child_config_entry_ids) == 0

    async def test_rebuild_defensively_handles_existing_circular_references(self, mock_coordinator):
        """Test defensive handling of circular references from pre-existing data."""
        # Arrange: Lock A claims B as child, B claims A as child. The config flow
        # guard in _available_parent_locks prevents this state through the UI.
        lock_a = Mock(spec=KeymasterLock)
        lock_a.keymaster_config_entry_id = "lock_a"
        lock_a.lock_name = "Lock A"
        lock_a.child_config_entry_ids = ["lock_b"]
        lock_a.parent_config_entry_id = "lock_b"
        lock_a.parent_name = "Lock B"

        lock_b = Mock(spec=KeymasterLock)
        lock_b.keymaster_config_entry_id = "lock_b"
        lock_b.lock_name = "Lock B"
        lock_b.child_config_entry_ids = ["lock_a"]
        lock_b.parent_config_entry_id = "lock_a"
        lock_b.parent_name = "Lock A"

        mock_coordinator.kmlocks = {"lock_a": lock_a, "lock_b": lock_b}
        original_lock_a_parent = lock_a.parent_config_entry_id
        original_lock_b_parent = lock_b.parent_config_entry_id
        original_lock_a_children = lock_a.child_config_entry_ids.copy()
        original_lock_b_children = lock_b.child_config_entry_ids.copy()

        # Act
        await mock_coordinator._rebuild_lock_relationships()

        # Assert: The single-pass rebuild leaves the existing cycle unchanged
        # without duplicating child relationships.
        assert lock_a.parent_config_entry_id == original_lock_a_parent
        assert lock_b.parent_config_entry_id == original_lock_b_parent
        assert lock_a.child_config_entry_ids == original_lock_a_children
        assert lock_b.child_config_entry_ids == original_lock_b_children
        assert len(lock_a.child_config_entry_ids) == len(set(lock_a.child_config_entry_ids))
        assert len(lock_b.child_config_entry_ids) == len(set(lock_b.child_config_entry_ids))

    async def test_rebuild_preserves_parent_name_relationships(self, mock_coordinator):
        """Test that parent-child relationships via parent_name are established."""
        # Arrange: Child has parent_name but no parent_config_entry_id yet
        parent_lock = Mock(spec=KeymasterLock)
        parent_lock.keymaster_config_entry_id = "parent_id"
        parent_lock.lock_name = "Front Door"
        parent_lock.child_config_entry_ids = []
        parent_lock.parent_config_entry_id = None
        parent_lock.parent_name = None

        child_lock = Mock(spec=KeymasterLock)
        child_lock.keymaster_config_entry_id = "child_id"
        child_lock.lock_name = "Front Door Child"
        child_lock.child_config_entry_ids = []
        child_lock.parent_config_entry_id = None  # Not set yet
        child_lock.parent_name = "Front Door"  # Set by name

        mock_coordinator.kmlocks = {
            "parent_id": parent_lock,
            "child_id": child_lock,
        }

        # Act
        await mock_coordinator._rebuild_lock_relationships()

        # Assert: Relationship should be established
        assert child_lock.parent_config_entry_id == "parent_id"
        assert "child_id" in parent_lock.child_config_entry_ids

    async def test_rebuild_with_child_list_as_list_not_set(self, mock_coordinator):
        """Test handling when child_config_entry_ids is a list (default type)."""
        # Arrange: Using list (the actual type from lock.py)
        parent_lock = Mock(spec=KeymasterLock)
        parent_lock.keymaster_config_entry_id = "parent_id"
        parent_lock.lock_name = "Parent Lock"
        parent_lock.child_config_entry_ids = ["orphan1", "orphan2"]  # List
        parent_lock.parent_config_entry_id = None
        parent_lock.parent_name = None

        mock_coordinator.kmlocks = {"parent_id": parent_lock}

        # Act - should handle list iteration
        await mock_coordinator._rebuild_lock_relationships()

        # Assert: Orphans should be removed
        assert "orphan1" not in parent_lock.child_config_entry_ids
        assert "orphan2" not in parent_lock.child_config_entry_ids

    async def test_rebuild_idempotency(self, mock_coordinator):
        """Test that running rebuild multiple times produces same result."""
        # Arrange
        parent_lock = Mock(spec=KeymasterLock)
        parent_lock.keymaster_config_entry_id = "parent_id"
        parent_lock.lock_name = "Parent Lock"
        parent_lock.child_config_entry_ids = ["child_id", "orphan_id"]
        parent_lock.parent_config_entry_id = None
        parent_lock.parent_name = None

        child_lock = Mock(spec=KeymasterLock)
        child_lock.keymaster_config_entry_id = "child_id"
        child_lock.lock_name = "Child Lock"
        child_lock.child_config_entry_ids = []
        child_lock.parent_config_entry_id = "parent_id"
        child_lock.parent_name = "Parent Lock"

        mock_coordinator.kmlocks = {
            "parent_id": parent_lock,
            "child_id": child_lock,
        }

        # Act - Run multiple times
        await mock_coordinator._rebuild_lock_relationships()
        first_result = parent_lock.child_config_entry_ids.copy()

        await mock_coordinator._rebuild_lock_relationships()
        second_result = parent_lock.child_config_entry_ids.copy()

        await mock_coordinator._rebuild_lock_relationships()
        third_result = parent_lock.child_config_entry_ids.copy()

        # Assert: Results should be identical
        assert first_result == second_result == third_result
        assert "child_id" in first_result
        assert "orphan_id" not in first_result


class TestLockRelationshipInvariants:
    """Tests that validate system-wide invariants always hold.

    These tests would have caught the KeyError bug immediately by detecting
    orphaned child references that should have been cleaned up.
    """

    async def test_invariants_hold_after_rebuild(self, mock_coordinator):
        """Test that all relationship invariants hold after rebuild operation."""
        # Arrange: Complex scenario with orphaned children
        parent = Mock(spec=KeymasterLock)
        parent.keymaster_config_entry_id = "parent"
        parent.lock_name = "Parent"
        parent.child_config_entry_ids = ["child1", "orphan1", "orphan2"]
        parent.parent_config_entry_id = None

        child1 = Mock(spec=KeymasterLock)
        child1.keymaster_config_entry_id = "child1"
        child1.lock_name = "Child 1"
        child1.child_config_entry_ids = []
        child1.parent_config_entry_id = "parent"

        mock_coordinator.kmlocks = {"parent": parent, "child1": child1}

        # Act
        await mock_coordinator._rebuild_lock_relationships()

        # Assert: Validate ALL invariants
        violations = validate_lock_relationship_invariants(mock_coordinator)
        assert len(violations) == 0, f"Invariant violations detected: {violations}"

    async def test_invariants_hold_with_complex_hierarchy(self, mock_coordinator):
        """Test invariants with multiple parents, children, and orphans."""
        # Arrange: 2 parents, 3 children (2 valid, 1 orphan), 2 orphan references
        parent1 = Mock(spec=KeymasterLock)
        parent1.keymaster_config_entry_id = "parent1"
        parent1.lock_name = "Parent 1"
        parent1.child_config_entry_ids = ["child1", "orphan_ref_1"]
        parent1.parent_config_entry_id = None

        parent2 = Mock(spec=KeymasterLock)
        parent2.keymaster_config_entry_id = "parent2"
        parent2.lock_name = "Parent 2"
        parent2.child_config_entry_ids = ["child2", "child3", "orphan_ref_2"]
        parent2.parent_config_entry_id = None

        child1 = Mock(spec=KeymasterLock)
        child1.keymaster_config_entry_id = "child1"
        child1.lock_name = "Child 1"
        child1.child_config_entry_ids = []
        child1.parent_config_entry_id = "parent1"

        child2 = Mock(spec=KeymasterLock)
        child2.keymaster_config_entry_id = "child2"
        child2.lock_name = "Child 2"
        child2.child_config_entry_ids = []
        child2.parent_config_entry_id = "parent2"

        child3 = Mock(spec=KeymasterLock)
        child3.keymaster_config_entry_id = "child3"
        child3.lock_name = "Child 3"
        child3.child_config_entry_ids = []
        child3.parent_config_entry_id = "parent2"

        mock_coordinator.kmlocks = {
            "parent1": parent1,
            "parent2": parent2,
            "child1": child1,
            "child2": child2,
            "child3": child3,
        }

        # Act
        await mock_coordinator._rebuild_lock_relationships()

        # Assert: No violations
        violations = validate_lock_relationship_invariants(mock_coordinator)
        assert len(violations) == 0, f"Violations: {violations}"

    async def test_stress_random_lock_additions_and_removals(self, mock_coordinator):
        """Stress test: Randomly add/remove locks and verify no KeyError/RuntimeError.

        This test validates that _rebuild_lock_relationships never crashes even with
        random lock configurations. It would have caught both bugs we fixed.
        """
        mock_coordinator.kmlocks = {}
        parent_locks = []

        # Phase 1: Add parent locks first
        for i in range(5):
            lock = Mock(spec=KeymasterLock)
            lock.keymaster_config_entry_id = f"parent_{i}"
            lock.lock_name = f"Parent {i}"
            lock.child_config_entry_ids = []
            lock.parent_config_entry_id = None
            lock.parent_name = None
            mock_coordinator.kmlocks[lock.keymaster_config_entry_id] = lock
            parent_locks.append(lock)

        # Phase 2: Add child locks with parent_name references
        for i in range(15):
            lock = Mock(spec=KeymasterLock)
            lock.keymaster_config_entry_id = f"child_{i}"
            lock.lock_name = f"Child {i}"
            lock.child_config_entry_ids = []

            # Randomly assign parent via parent_name
            if random.random() > 0.3:
                parent = random.choice(parent_locks)
                lock.parent_name = parent.lock_name
                lock.parent_config_entry_id = None  # Not set yet
            else:
                lock.parent_name = None
                lock.parent_config_entry_id = None

            mock_coordinator.kmlocks[lock.keymaster_config_entry_id] = lock

        # Rebuild and check no crashes and consistent parent→child relationships
        await mock_coordinator._rebuild_lock_relationships()

        # Verify no parent lists non-existent children (would cause KeyError with bug)
        for lock in mock_coordinator.kmlocks.values():
            for child_id in lock.child_config_entry_ids:
                assert child_id in mock_coordinator.kmlocks, (
                    f"Parent {lock.keymaster_config_entry_id} lists non-existent child {child_id}"
                )

        # Phase 3: Randomly remove half the locks
        all_lock_ids = list(mock_coordinator.kmlocks.keys())
        locks_to_remove = random.sample(all_lock_ids, len(all_lock_ids) // 2)
        for lock_id in locks_to_remove:
            del mock_coordinator.kmlocks[lock_id]

        # Rebuild and verify no crashes (would fail with KeyError or RuntimeError with bugs)
        await mock_coordinator._rebuild_lock_relationships()

        # Verify no parent lists non-existent children after cleanup
        for lock in mock_coordinator.kmlocks.values():
            for child_id in lock.child_config_entry_ids:
                assert child_id in mock_coordinator.kmlocks, (
                    f"After removals: Parent {lock.keymaster_config_entry_id} lists non-existent child {child_id}"
                )

    async def test_exact_production_bug_scenario(self, mock_coordinator):
        """Reproduce the EXACT scenario that caused the production KeyError bug.

        This is a regression test - if this fails, we've reintroduced the bug.
        The bug: line 477 used child_config_entry_id instead of keymaster_config_entry_id
        when accessing kmlocks dict to remove orphaned child from parent's list.
        """
        # Arrange: Exact scenario from production
        # - Parent lock exists in kmlocks
        # - Parent's child_config_entry_ids list contains an orphaned child ID
        # - Orphaned child does NOT exist in kmlocks
        parent_lock = Mock(spec=KeymasterLock)
        parent_lock.keymaster_config_entry_id = "front_door_lock"
        parent_lock.lock_name = "Front Door"
        parent_lock.child_config_entry_ids = ["garage_lock"]  # Orphaned!
        parent_lock.parent_config_entry_id = None

        # Only parent exists - child is missing (orphaned)
        mock_coordinator.kmlocks = {"front_door_lock": parent_lock}

        # Act: This would have raised KeyError with the bug
        try:
            await mock_coordinator._rebuild_lock_relationships()
        except KeyError as e:
            pytest.fail(f"KeyError raised - bug still exists: {e}")

        # Assert: Orphaned child should be removed
        assert "garage_lock" not in parent_lock.child_config_entry_ids

        # Assert: All invariants hold
        violations = validate_lock_relationship_invariants(mock_coordinator)
        assert len(violations) == 0, f"Violations: {violations}"

    async def test_bidirectional_consistency_after_parent_change(self, mock_coordinator):
        """Test that bidirectional consistency maintained when child changes parent.

        Note: _rebuild_lock_relationships only removes mismatched children from parents.
        It does NOT add children to parents when child.parent_config_entry_id is set.
        Children are added via parent_name matching only.
        """
        # Arrange: parent2 incorrectly lists child, but child points to parent1
        parent1 = Mock(spec=KeymasterLock)
        parent1.keymaster_config_entry_id = "parent1"
        parent1.lock_name = "Parent 1"
        parent1.child_config_entry_ids = []  # Should have child but doesn't
        parent1.parent_config_entry_id = None
        parent1.parent_name = None

        parent2 = Mock(spec=KeymasterLock)
        parent2.keymaster_config_entry_id = "parent2"
        parent2.lock_name = "Parent 2"
        parent2.child_config_entry_ids = ["child"]  # Incorrectly claims child
        parent2.parent_config_entry_id = None
        parent2.parent_name = None

        child = Mock(spec=KeymasterLock)
        child.keymaster_config_entry_id = "child"
        child.lock_name = "Child"
        child.child_config_entry_ids = []
        child.parent_config_entry_id = "parent1"  # Points to parent1
        child.parent_name = "Parent 1"  # Uses parent_name for relationship

        mock_coordinator.kmlocks = {
            "parent1": parent1,
            "parent2": parent2,
            "child": child,
        }

        # Act
        await mock_coordinator._rebuild_lock_relationships()

        # Assert: parent2 should no longer list child (mismatch removed)
        assert "child" not in parent2.child_config_entry_ids

        # Assert: parent1 should now list child (via parent_name match)
        assert "child" in parent1.child_config_entry_ids

        # Assert: All invariants hold
        violations = validate_lock_relationship_invariants(mock_coordinator)
        assert len(violations) == 0, f"Violations: {violations}"


# ============================================================================
# Lock State Event Handler Tests
# ============================================================================


class TestLockStateEventHandlers:
    """Tests for lock state event handlers."""

    @pytest.fixture
    def mock_kmlock(self):
        """Create a mock KeymasterLock."""
        lock = Mock(spec=KeymasterLock)
        lock.keymaster_config_entry_id = "test_lock_id"
        lock.lock_name = "Front Door"
        lock.lock_entity_id = "lock.front_door"
        lock.lock_state = LockState.UNLOCKED
        lock.door_state = "closed"
        lock.autolock_timer = None
        lock.lock_notifications = False
        lock.door_notifications = False
        lock.notify_script_name = None
        lock.provider = Mock()
        lock.provider.supports_push_updates = True
        return lock

    async def test_lock_locked_basic_state_change(self, mock_coordinator, mock_kmlock):
        """Test _lock_locked updates lock state to LOCKED."""
        mock_coordinator._throttle = Mock()
        mock_coordinator._throttle.is_allowed = Mock(return_value=True)
        mock_kmlock.pending_retry_lock = True

        await mock_coordinator._lock_locked(mock_kmlock, source="manual")

        assert mock_kmlock.lock_state == LockState.LOCKED
        assert mock_kmlock.pending_retry_lock is False

    async def test_lock_locked_already_locked_no_change(self, mock_coordinator, mock_kmlock):
        """Test _lock_locked does nothing if already locked and no pending retry."""
        mock_kmlock.lock_state = LockState.LOCKED
        mock_kmlock.pending_retry_lock = False
        mock_coordinator._throttle = Mock()
        mock_coordinator._throttle.is_allowed = Mock(return_value=True)

        await mock_coordinator._lock_locked(mock_kmlock, source="manual")

        assert mock_kmlock.lock_state == LockState.LOCKED

    async def test_lock_locked_already_locked_clears_pending_retry(
        self, mock_coordinator, mock_kmlock
    ):
        """Test _lock_locked clears pending retry and notifications even if already locked."""
        mock_kmlock.lock_state = LockState.LOCKED
        mock_kmlock.pending_retry_lock = True
        mock_coordinator._throttle = Mock()
        mock_coordinator._throttle.is_allowed = Mock(return_value=True)

        with patch(
            "custom_components.keymaster.coordinator.dismiss_persistent_notification",
            new=AsyncMock(),
        ) as mock_dismiss:
            await mock_coordinator._lock_locked(mock_kmlock, source="manual")

            assert mock_kmlock.pending_retry_lock is False
            # door_open + door_closed + autolock_failed dismissed on lock success
            assert mock_dismiss.call_count == 3

    async def test_lock_locked_throttled(self, mock_coordinator, mock_kmlock):
        """Test _lock_locked respects throttling."""
        mock_coordinator._throttle = Mock()
        mock_coordinator._throttle.is_allowed = Mock(return_value=False)

        initial_state = mock_kmlock.lock_state
        await mock_coordinator._lock_locked(mock_kmlock, source="manual")

        assert mock_kmlock.lock_state == initial_state

    async def test_lock_locked_cancels_autolock_timer(self, mock_coordinator, mock_kmlock):
        """Test _lock_locked cancels autolock timer if running."""
        mock_kmlock.autolock_timer = AsyncMock()
        mock_kmlock.autolock_timer.cancel = AsyncMock()
        mock_coordinator._throttle = Mock()
        mock_coordinator._throttle.is_allowed = Mock(return_value=True)

        await mock_coordinator._lock_locked(mock_kmlock, source="manual")

        mock_kmlock.autolock_timer.cancel.assert_called_once()
        mock_coordinator.async_schedule_keymaster_notifications.assert_called_once()

    async def test_lock_locked_with_notifications(self, mock_coordinator, mock_kmlock):
        """Test _lock_locked sends notification when enabled."""
        mock_kmlock.lock_notifications = True
        mock_kmlock.notify_script_name = "notify_script"
        mock_kmlock.code_slots = {}
        mock_coordinator._throttle = Mock()
        mock_coordinator._throttle.is_allowed = Mock(return_value=True)

        with patch(
            "custom_components.keymaster.coordinator.send_manual_notification",
            new=AsyncMock(),
        ) as mock_notify:
            await mock_coordinator._lock_locked(
                mock_kmlock,
                source="keypad",
                event_label="Keypad Lock",
            )

            mock_notify.assert_called_once()
            call_kwargs = mock_notify.call_args.kwargs
            assert call_kwargs["title"] == "Front Door"
            assert call_kwargs["message"] == "Keypad Lock"

    async def test_lock_locked_with_code_slot_and_slot_name(self, mock_coordinator, mock_kmlock):
        """Test _lock_locked with code_slot_num formats notification and fires event with slot details."""
        mock_kmlock.lock_notifications = True
        mock_kmlock.notify_script_name = "notify_script"
        mock_kmlock.code_slots = {
            2: Mock(name="Alice", code="1234"),
        }
        mock_kmlock.code_slots[2].name = "Alice"
        mock_coordinator._throttle = Mock()
        mock_coordinator._throttle.is_allowed = Mock(return_value=True)

        with patch(
            "custom_components.keymaster.coordinator.send_manual_notification",
            new=AsyncMock(),
        ) as mock_notify:
            await mock_coordinator._lock_locked(
                mock_kmlock,
                code_slot_num=2,
                source="event",
                event_label="Keypad Lock",
                action_code=5,
            )

            mock_notify.assert_called_once()
            call_kwargs = mock_notify.call_args.kwargs
            assert call_kwargs["title"] == "Front Door"
            assert call_kwargs["message"] == "Keypad Lock by Alice [2]"

            mock_coordinator.hass.bus.fire.assert_called_once_with(
                "keymaster_lock_state_changed",
                event_data={
                    "notification_source": "event",
                    "lockname": "Front Door",
                    "entity_id": "lock.front_door",
                    "state": LockState.LOCKED,
                    "action_code": 5,
                    "action_text": "Keypad Lock",
                    "code_slot_num": 2,
                    "code_slot_name": "Alice",
                },
            )

    async def test_lock_locked_with_code_slot_without_name(self, mock_coordinator, mock_kmlock):
        """Test _lock_locked with unnamed code slot formats fallback message."""
        mock_kmlock.lock_notifications = True
        mock_kmlock.notify_script_name = "notify_script"
        mock_kmlock.code_slots = {
            3: Mock(name=None, code="5678"),
        }
        mock_kmlock.code_slots[3].name = None
        mock_coordinator._throttle = Mock()
        mock_coordinator._throttle.is_allowed = Mock(return_value=True)

        with patch(
            "custom_components.keymaster.coordinator.send_manual_notification",
            new=AsyncMock(),
        ) as mock_notify:
            await mock_coordinator._lock_locked(
                mock_kmlock,
                code_slot_num=3,
                source="event",
                event_label="Keypad Lock",
                action_code=5,
            )

            mock_notify.assert_called_once()
            call_kwargs = mock_notify.call_args.kwargs
            assert call_kwargs["title"] == "Front Door"
            assert call_kwargs["message"] == "Keypad Lock by Code Slot 3"

            mock_coordinator.hass.bus.fire.assert_called_once_with(
                "keymaster_lock_state_changed",
                event_data={
                    "notification_source": "event",
                    "lockname": "Front Door",
                    "entity_id": "lock.front_door",
                    "state": LockState.LOCKED,
                    "action_code": 5,
                    "action_text": "Keypad Lock",
                    "code_slot_num": 3,
                    "code_slot_name": "",
                },
            )

    async def test_lock_locked_with_invalid_code_slot_num_coerced_to_zero(
        self, mock_coordinator, mock_kmlock
    ):
        """Test _lock_locked coerces non-int code_slot_num to 0."""
        mock_kmlock.lock_notifications = False
        mock_coordinator._throttle = Mock()
        mock_coordinator._throttle.is_allowed = Mock(return_value=True)

        await mock_coordinator._lock_locked(
            mock_kmlock,
            code_slot_num=None,
            source="event",
            event_label="Keypad Lock",
            action_code=5,
        )

        mock_coordinator.hass.bus.fire.assert_called_once_with(
            "keymaster_lock_state_changed",
            event_data={
                "notification_source": "event",
                "lockname": "Front Door",
                "entity_id": "lock.front_door",
                "state": LockState.LOCKED,
                "action_code": 5,
                "action_text": "Keypad Lock",
                "code_slot_num": 0,
                "code_slot_name": "",
            },
        )

    async def test_lock_locked_with_unknown_code_slot(self, mock_coordinator, mock_kmlock):
        """Test _lock_locked with a slot number missing from code_slots."""
        mock_kmlock.lock_notifications = True
        mock_kmlock.notify_script_name = "notify_script"
        mock_kmlock.code_slots = {}
        mock_coordinator._throttle = Mock()
        mock_coordinator._throttle.is_allowed = Mock(return_value=True)

        with patch(
            "custom_components.keymaster.coordinator.send_manual_notification",
            new=AsyncMock(),
        ) as mock_notify:
            await mock_coordinator._lock_locked(
                mock_kmlock,
                code_slot_num=7,
                source="event",
                event_label="Keypad Lock",
                action_code=5,
            )

            assert mock_notify.call_args.kwargs["message"] == "Keypad Lock by Code Slot 7"
            assert (
                mock_coordinator.hass.bus.fire.call_args.kwargs["event_data"]["code_slot_name"]
                == ""
            )
            assert (
                mock_coordinator.hass.bus.fire.call_args.kwargs["event_data"]["code_slot_num"] == 7
            )

    async def test_lock_unlocked_unnamed_slot_emits_empty_code_slot_name(
        self, mock_coordinator, mock_kmlock
    ):
        """Test unnamed slots emit '' (not None) as code_slot_name on unlock."""
        mock_kmlock.code_slots = {2: Mock()}
        mock_kmlock.code_slots[2].name = None
        fire_unlock_state_changed(
            mock_coordinator.hass,
            mock_kmlock,
            code_slot_num=2,
            source="event",
            event_label="Keypad Unlock",
            action_code=6,
        )
        assert mock_coordinator.hass.bus.fire.call_args.kwargs["event_data"]["code_slot_name"] == ""

    async def test_lock_locked_supersede_sequence_no_duplicate_side_effects(
        self, mock_coordinator, mock_kmlock
    ):
        """Test slot=0 then slot>0 lock re-fires with slot info without duplicating side effects."""
        mock_coordinator._throttle = Throttle()
        mock_kmlock.lock_state = LockState.UNLOCKED
        mock_kmlock.pending_retry_lock = False
        mock_kmlock.lock_notifications = True
        mock_kmlock.notify_script_name = "notify_script"
        mock_kmlock.autolock_timer = None
        mock_kmlock.code_slots = {2: Mock(name="slot2")}
        mock_kmlock.code_slots[2].name = "Alice"
        # notifications disabled for this slot so supersede falls back to generic / does not re-notify
        mock_kmlock.code_slots[2].notifications = False

        with (
            patch(
                "custom_components.keymaster.coordinator.send_manual_notification",
                new=AsyncMock(),
            ) as mock_notify,
            patch(
                "custom_components.keymaster.coordinator.dismiss_persistent_notification",
                new=AsyncMock(),
            ),
        ):
            for slot in (0, 2):
                await mock_coordinator._lock_locked(
                    mock_kmlock,
                    code_slot_num=slot,
                    source="event",
                    event_label="Keypad Lock",
                    action_code=5,
                )

        # Both events reach the bus, the second with the corrected slot.
        fired = [
            call.kwargs["event_data"]["code_slot_num"]
            for call in mock_coordinator.hass.bus.fire.call_args_list
        ]
        assert fired == [0, 2]
        # Exactly one notification for one physical lock, and it is the generic
        # message from the slot=0 event -- the supersede must not re-notify.
        assert mock_notify.call_count == 1
        assert mock_notify.call_args.kwargs["message"] == "Keypad Lock"

    async def test_lock_locked_supersedes_slot_zero(self, mock_coordinator, mock_kmlock):
        """Test a slot>0 lock event supersedes a prior slot=0 lock event when already locked."""
        mock_kmlock.lock_state = LockState.LOCKED
        mock_kmlock.pending_retry_lock = False
        mock_kmlock.lock_notifications = True
        mock_kmlock.notify_script_name = "notify_script"
        mock_kmlock.code_slots = {
            2: Mock(name="Alice", code="1234"),
        }
        mock_kmlock.code_slots[2].name = "Alice"
        mock_kmlock.code_slots[2].notifications = False
        mock_coordinator._last_lock_code_slot[mock_kmlock.keymaster_config_entry_id] = 0

        with (
            patch(
                "custom_components.keymaster.coordinator.send_manual_notification",
                new=AsyncMock(),
            ),
            patch(
                "custom_components.keymaster.coordinator.dismiss_persistent_notification",
                new=AsyncMock(),
            ),
        ):
            await mock_coordinator._lock_locked(
                mock_kmlock,
                code_slot_num=2,
                source="event",
                event_label="Keypad Lock",
                action_code=5,
            )

        assert mock_coordinator._last_lock_code_slot[mock_kmlock.keymaster_config_entry_id] == 2
        mock_coordinator.hass.bus.fire.assert_called_once_with(
            "keymaster_lock_state_changed",
            event_data={
                "notification_source": "event",
                "lockname": "Front Door",
                "entity_id": "lock.front_door",
                "state": LockState.LOCKED,
                "action_code": 5,
                "action_text": "Keypad Lock",
                "code_slot_num": 2,
                "code_slot_name": "Alice",
            },
        )

    async def test_lock_locked_supersede_repeated_slot_no_refire(
        self, mock_coordinator, mock_kmlock
    ):
        """Test repeated slot>0 lock events do not repeatedly re-fire supersede."""
        mock_coordinator._throttle = Throttle()
        mock_kmlock.lock_state = LockState.UNLOCKED
        mock_kmlock.pending_retry_lock = False
        mock_kmlock.lock_notifications = False
        mock_kmlock.autolock_timer = None
        mock_kmlock.code_slots = {2: Mock(name="slot2")}
        mock_kmlock.code_slots[2].name = "Alice"
        mock_kmlock.code_slots[2].notifications = False

        for slot in (0, 2, 2):
            await mock_coordinator._lock_locked(
                mock_kmlock,
                code_slot_num=slot,
                source="event",
                event_label="Keypad Lock",
                action_code=5,
            )

        fired = [
            call.kwargs["event_data"]["code_slot_num"]
            for call in mock_coordinator.hass.bus.fire.call_args_list
        ]
        assert fired == [0, 2]

    async def test_lock_locked_initial_slot_gt_zero_no_supersede(
        self, mock_coordinator, mock_kmlock
    ):
        """Test initial slot>0 lock event does not trigger a supersede on repeated call."""
        mock_coordinator._throttle = Throttle()
        mock_kmlock.lock_state = LockState.UNLOCKED
        mock_kmlock.pending_retry_lock = False
        mock_kmlock.lock_notifications = False
        mock_kmlock.autolock_timer = None
        mock_kmlock.code_slots = {2: Mock(name="slot2")}
        mock_kmlock.code_slots[2].name = "Alice"
        mock_kmlock.code_slots[2].notifications = False

        await mock_coordinator._lock_locked(
            mock_kmlock,
            code_slot_num=2,
            source="event",
            event_label="Keypad Lock",
            action_code=5,
        )

        assert mock_coordinator.hass.bus.fire.call_count == 1
        assert mock_coordinator._last_lock_code_slot[mock_kmlock.keymaster_config_entry_id] == 2

        # A second slot=2 call while locked is ignored
        await mock_coordinator._lock_locked(
            mock_kmlock,
            code_slot_num=2,
            source="event",
            event_label="Keypad Lock",
            action_code=5,
        )
        assert mock_coordinator.hass.bus.fire.call_count == 1

    async def test_lock_locked_per_slot_notification_enabled(self, mock_coordinator, mock_kmlock):
        """Test lock notification sent when slot notifications enabled and lock_notifications disabled."""
        mock_coordinator._throttle = Throttle()
        mock_kmlock.lock_state = LockState.UNLOCKED
        mock_kmlock.pending_retry_lock = False
        mock_kmlock.lock_notifications = False
        mock_kmlock.notify_script_name = "notify_script"
        mock_kmlock.autolock_timer = None
        mock_kmlock.code_slots = {
            3: Mock(name="Alice", notifications=True),
        }
        mock_kmlock.code_slots[3].name = "Alice"
        mock_kmlock.code_slots[3].notifications = True

        with (
            patch(
                "custom_components.keymaster.coordinator.send_manual_notification",
                new=AsyncMock(),
            ) as mock_notify,
            patch(
                "custom_components.keymaster.coordinator.dismiss_persistent_notification",
                new=AsyncMock(),
            ),
        ):
            await mock_coordinator._lock_locked(
                mock_kmlock,
                code_slot_num=3,
                source="event",
                event_label="Keypad Lock",
                action_code=5,
            )

            mock_notify.assert_called_once()
            assert mock_notify.call_args.kwargs["message"] == "Keypad Lock by Alice [3]"

    async def test_lock_locked_supersedes_global_when_slot_notifications_enabled(
        self, mock_coordinator, mock_kmlock
    ):
        """Test per-slot lock notification supersedes global notification to prevent duplicates."""
        mock_coordinator._throttle = Throttle()
        mock_kmlock.lock_state = LockState.UNLOCKED
        mock_kmlock.pending_retry_lock = False
        mock_kmlock.lock_notifications = True
        mock_kmlock.notify_script_name = "notify_script"
        mock_kmlock.autolock_timer = None
        mock_kmlock.code_slots = {
            3: Mock(name="Alice", notifications=True),
        }
        mock_kmlock.code_slots[3].name = "Alice"
        mock_kmlock.code_slots[3].notifications = True

        with (
            patch(
                "custom_components.keymaster.coordinator.send_manual_notification",
                new=AsyncMock(),
            ) as mock_notify,
            patch(
                "custom_components.keymaster.coordinator.dismiss_persistent_notification",
                new=AsyncMock(),
            ),
        ):
            await mock_coordinator._lock_locked(
                mock_kmlock,
                code_slot_num=3,
                source="event",
                event_label="Keypad Lock",
                action_code=5,
            )

            # Only 1 notification should be dispatched, formatted for the slot
            assert mock_notify.call_count == 1
            assert mock_notify.call_args.kwargs["message"] == "Keypad Lock by Alice [3]"

    async def test_lock_locked_defers_keypad_lock_when_slot_notifications_exist(
        self, mock_coordinator, mock_kmlock
    ):
        """Test slot=0 Keypad Lock notification is deferred when slots have notifications enabled."""
        mock_coordinator._throttle = Throttle()
        mock_kmlock.lock_state = LockState.UNLOCKED
        mock_kmlock.pending_retry_lock = False
        mock_kmlock.lock_notifications = True
        mock_kmlock.notify_script_name = "notify_script"
        mock_kmlock.autolock_timer = None
        mock_kmlock.code_slots = {
            1: Mock(notifications=True),
        }
        mock_kmlock.code_slots[1].notifications = True

        with (
            patch(
                "custom_components.keymaster.coordinator.send_manual_notification",
                new=AsyncMock(),
            ) as mock_notify,
            patch(
                "custom_components.keymaster.coordinator.dismiss_persistent_notification",
                new=AsyncMock(),
            ),
        ):
            await mock_coordinator._lock_locked(
                mock_kmlock,
                code_slot_num=0,
                source="event",
                event_label="Keypad Lock",
                action_code=5,
            )

            # Deferred, so no notification sent immediately
            mock_notify.assert_not_called()
            assert (
                mock_kmlock.keymaster_config_entry_id
                in mock_coordinator._pending_keypad_lock_notifications
            )

    async def test_send_deferred_keypad_lock_notification(self, mock_coordinator, mock_kmlock):
        """Test deferred keypad lock callback fires global notification when uncancelled."""
        mock_kmlock.lock_notifications = True
        mock_kmlock.notify_script_name = "notify_script"
        mock_kmlock.code_slots = {}
        mock_coordinator._last_lock_code_slot[mock_kmlock.keymaster_config_entry_id] = 0
        mock_coordinator._pending_keypad_lock_notifications[
            mock_kmlock.keymaster_config_entry_id
        ] = Mock()

        with patch(
            "custom_components.keymaster.coordinator.send_manual_notification",
            new=AsyncMock(),
        ) as mock_notify:
            await mock_coordinator._send_deferred_keypad_lock_notification(
                mock_kmlock,
                "Keypad Lock",
                utcnow(),
            )

            mock_notify.assert_called_once()
            assert mock_notify.call_args.kwargs["message"] == "Keypad Lock"
            assert (
                mock_kmlock.keymaster_config_entry_id
                not in mock_coordinator._pending_keypad_lock_notifications
            )
            assert (
                mock_coordinator._last_lock_code_slot.get(mock_kmlock.keymaster_config_entry_id)
                is None
            )

    async def test_lock_locked_supersede_with_slot_notification(
        self, mock_coordinator, mock_kmlock
    ):
        """Test slot=0 deferred lock superseded by slot>0 with slot notifications dispatches slot notification."""
        mock_coordinator._throttle = Throttle()
        mock_kmlock.lock_state = LockState.UNLOCKED
        mock_kmlock.pending_retry_lock = False
        mock_kmlock.lock_notifications = True
        mock_kmlock.notify_script_name = "notify_script"
        mock_kmlock.autolock_timer = None
        mock_kmlock.code_slots = {
            2: Mock(name="Alice", notifications=True),
        }
        mock_kmlock.code_slots[2].name = "Alice"
        mock_kmlock.code_slots[2].notifications = True

        with (
            patch(
                "custom_components.keymaster.coordinator.send_manual_notification",
                new=AsyncMock(),
            ) as mock_notify,
            patch(
                "custom_components.keymaster.coordinator.dismiss_persistent_notification",
                new=AsyncMock(),
            ),
        ):
            # 1. First event: slot=0 (provisional) -> defers notification
            await mock_coordinator._lock_locked(
                mock_kmlock,
                code_slot_num=0,
                source="event",
                event_label="Keypad Lock",
                action_code=5,
            )
            assert mock_notify.call_count == 0
            assert (
                mock_kmlock.keymaster_config_entry_id
                in mock_coordinator._pending_keypad_lock_notifications
            )

            # 2. Second event: slot=2 (supersede) -> cancels deferral, sends slot notification
            await mock_coordinator._lock_locked(
                mock_kmlock,
                code_slot_num=2,
                source="event",
                event_label="Keypad Lock",
                action_code=5,
            )

            assert mock_notify.call_count == 1
            assert mock_notify.call_args.kwargs["message"] == "Keypad Lock by Alice [2]"
            assert (
                mock_kmlock.keymaster_config_entry_id
                not in mock_coordinator._pending_keypad_lock_notifications
            )

    async def test_lock_locked_supersede_without_slot_notification_falls_back_to_global(
        self, mock_coordinator, mock_kmlock
    ):
        """Test slot=0 deferred lock superseded by slot>0 without slot notifications dispatches global notification."""
        mock_coordinator._throttle = Throttle()
        mock_kmlock.lock_state = LockState.UNLOCKED
        mock_kmlock.pending_retry_lock = False
        mock_kmlock.lock_notifications = True
        mock_kmlock.notify_script_name = "notify_script"
        mock_kmlock.autolock_timer = None
        mock_kmlock.code_slots = {
            1: Mock(name="Bob", notifications=True),
            2: Mock(name="Alice", notifications=False),
        }
        mock_kmlock.code_slots[1].name = "Bob"
        mock_kmlock.code_slots[1].notifications = True
        mock_kmlock.code_slots[2].name = "Alice"
        mock_kmlock.code_slots[2].notifications = False

        with (
            patch(
                "custom_components.keymaster.coordinator.send_manual_notification",
                new=AsyncMock(),
            ) as mock_notify,
            patch(
                "custom_components.keymaster.coordinator.dismiss_persistent_notification",
                new=AsyncMock(),
            ),
        ):
            # 1. slot=0 deferred because slot 1 has notifications=True
            await mock_coordinator._lock_locked(
                mock_kmlock,
                code_slot_num=0,
                source="event",
                event_label="Keypad Lock",
                action_code=5,
            )
            assert mock_notify.call_count == 0

            # 2. slot=2 arrives (notifications=False). Cancels deferral, fallback sends global notification
            await mock_coordinator._lock_locked(
                mock_kmlock,
                code_slot_num=2,
                source="event",
                event_label="Keypad Lock",
                action_code=5,
            )

            assert mock_notify.call_count == 1
            assert mock_notify.call_args.kwargs["message"] == "Keypad Lock"

    async def test_lock_unlocked_starts_autolock_timer(self, mock_coordinator, mock_kmlock):
        """Test _lock_unlocked starts autolock timer and schedules data update."""
        mock_kmlock.lock_state = LockState.LOCKED
        mock_kmlock.autolock_enabled = True
        mock_kmlock.autolock_timer = AsyncMock()
        mock_kmlock.autolock_timer.start = AsyncMock()
        mock_kmlock.lock_notifications = False
        mock_kmlock.code_slots = {}
        mock_coordinator._throttle = Mock()
        mock_coordinator._throttle.is_allowed = Mock(return_value=True)
        # Coordinator now computes the duration before calling start();
        # bypass the sun.is_up + autolock_min_* lookup here.
        mock_coordinator.autolock_duration_seconds = Mock(return_value=300)

        await mock_coordinator._lock_unlocked(mock_kmlock, source="manual")

        mock_kmlock.autolock_timer.start.assert_called_once_with(duration=300)
        mock_coordinator.async_schedule_keymaster_notifications.assert_called_once()

    async def test_lock_unlocked_no_autolock_no_data_update(self, mock_coordinator, mock_kmlock):
        """Test _lock_unlocked does not push data update when autolock is disabled."""
        mock_kmlock.lock_state = LockState.LOCKED
        mock_kmlock.autolock_enabled = False
        mock_kmlock.autolock_timer = None
        mock_kmlock.lock_notifications = False
        mock_kmlock.code_slots = {}
        mock_coordinator._throttle = Mock()
        mock_coordinator._throttle.is_allowed = Mock(return_value=True)

        await mock_coordinator._lock_unlocked(mock_kmlock, source="manual")

        mock_coordinator.async_schedule_keymaster_notifications.assert_not_called()

    async def test_door_opened_basic_state_change(self, mock_coordinator, mock_kmlock):
        """Test _door_opened updates door state to open."""
        mock_kmlock.door_state = STATE_CLOSED
        mock_coordinator._throttle = Mock()
        mock_coordinator._throttle.is_allowed = Mock(return_value=True)

        await mock_coordinator._door_opened(mock_kmlock)

        assert mock_kmlock.door_state == STATE_OPEN

    async def test_door_opened_already_open_no_change(self, mock_coordinator, mock_kmlock):
        """Test _door_opened does nothing if already open."""
        mock_kmlock.door_state = STATE_OPEN
        mock_coordinator._throttle = Mock()
        mock_coordinator._throttle.is_allowed = Mock(return_value=True)

        await mock_coordinator._door_opened(mock_kmlock)

        assert mock_kmlock.door_state == STATE_OPEN

    async def test_door_opened_with_notifications(self, mock_coordinator, mock_kmlock):
        """Test _door_opened sends notification when enabled."""
        mock_kmlock.door_state = STATE_CLOSED
        mock_kmlock.door_notifications = True
        mock_kmlock.notify_script_name = "notify_script"
        mock_coordinator._throttle = Mock()
        mock_coordinator._throttle.is_allowed = Mock(return_value=True)

        with patch(
            "custom_components.keymaster.coordinator.send_manual_notification",
            new=AsyncMock(),
        ) as mock_notify:
            await mock_coordinator._door_opened(mock_kmlock)

            mock_notify.assert_called_once()
            call_kwargs = mock_notify.call_args.kwargs
            assert call_kwargs["title"] == "Front Door"
            assert "opened" in call_kwargs["message"].lower()

    async def test_door_opened_restarts_autolock_when_unlocked(self, mock_coordinator, mock_kmlock):
        """Test _door_opened restarts autolock timer when lock is unlocked."""
        mock_kmlock.door_state = STATE_CLOSED
        mock_kmlock.lock_state = LockState.UNLOCKED
        mock_kmlock.autolock_enabled = True
        mock_kmlock.pending_retry_lock = True
        mock_kmlock.autolock_timer = AsyncMock()
        mock_kmlock.autolock_timer.start = AsyncMock()
        mock_coordinator._throttle = Mock()
        mock_coordinator._throttle.is_allowed = Mock(return_value=True)
        mock_coordinator.autolock_duration_seconds = Mock(return_value=300)

        await mock_coordinator._door_opened(mock_kmlock)

        assert mock_kmlock.pending_retry_lock is False
        mock_kmlock.autolock_timer.start.assert_called_once_with(duration=300)
        mock_coordinator.async_schedule_keymaster_notifications.assert_called_once_with(
            [mock_kmlock.keymaster_config_entry_id]
        )

    async def test_door_opened_does_not_restart_autolock_when_locked(
        self, mock_coordinator, mock_kmlock
    ):
        """Test _door_opened does not restart autolock timer when lock is locked."""
        mock_kmlock.door_state = STATE_CLOSED
        mock_kmlock.lock_state = LockState.LOCKED
        mock_kmlock.autolock_enabled = True
        mock_kmlock.autolock_timer = AsyncMock()
        mock_kmlock.autolock_timer.start = AsyncMock()
        mock_coordinator._throttle = Mock()
        mock_coordinator._throttle.is_allowed = Mock(return_value=True)

        await mock_coordinator._door_opened(mock_kmlock)

        mock_kmlock.autolock_timer.start.assert_not_called()
        mock_coordinator.async_schedule_keymaster_notifications.assert_not_called()

    async def test_door_closed_basic_state_change(self, mock_coordinator, mock_kmlock):
        """Test _door_closed updates door state to closed."""
        mock_kmlock.door_state = STATE_OPEN
        mock_kmlock.retry_lock = False
        mock_coordinator._throttle = Mock()
        mock_coordinator._throttle.is_allowed = Mock(return_value=True)

        await mock_coordinator._door_closed(mock_kmlock)

        assert mock_kmlock.door_state == STATE_CLOSED

    async def test_door_closed_restarts_autolock_when_unlocked(self, mock_coordinator, mock_kmlock):
        """Test _door_closed restarts autolock timer when unlocked and not retrying."""
        mock_kmlock.door_state = STATE_OPEN
        mock_kmlock.lock_state = LockState.UNLOCKED
        mock_kmlock.autolock_enabled = True
        mock_kmlock.retry_lock = True
        mock_kmlock.pending_retry_lock = False
        mock_kmlock.autolock_timer = AsyncMock()
        mock_kmlock.autolock_timer.start = AsyncMock()
        mock_coordinator._throttle = Mock()
        mock_coordinator._throttle.is_allowed = Mock(return_value=True)
        mock_coordinator.autolock_duration_seconds = Mock(return_value=300)

        await mock_coordinator._door_closed(mock_kmlock)

        mock_kmlock.autolock_timer.start.assert_called_once_with(duration=300)
        mock_coordinator.async_schedule_keymaster_notifications.assert_called_once_with(
            [mock_kmlock.keymaster_config_entry_id]
        )

    async def test_door_closed_with_notifications(self, mock_coordinator, mock_kmlock):
        """Test _door_closed sends notification when enabled."""
        mock_kmlock.door_state = STATE_OPEN
        mock_kmlock.door_notifications = True
        mock_kmlock.notify_script_name = "notify_script"
        mock_kmlock.retry_lock = False
        mock_coordinator._throttle = Mock()
        mock_coordinator._throttle.is_allowed = Mock(return_value=True)

        with patch(
            "custom_components.keymaster.coordinator.send_manual_notification",
            new=AsyncMock(),
        ) as mock_notify:
            await mock_coordinator._door_closed(mock_kmlock)

            mock_notify.assert_called_once()
            call_kwargs = mock_notify.call_args.kwargs
            assert call_kwargs["title"] == "Front Door"
            assert "closed" in call_kwargs["message"].lower()

    async def test_door_closed_retry_lock_sends_notifications(self, mock_coordinator, mock_kmlock):
        """Test _door_closed dismisses door_open and sends door_closed notification."""
        mock_kmlock.door_state = STATE_OPEN
        mock_kmlock.lock_state = LockState.UNLOCKED
        mock_kmlock.autolock_enabled = True
        mock_kmlock.autolock_timer = AsyncMock()
        mock_kmlock.autolock_timer.start = AsyncMock()
        mock_kmlock.retry_lock = True
        mock_kmlock.pending_retry_lock = True
        mock_coordinator._throttle = Mock()
        mock_coordinator._throttle.is_allowed = Mock(return_value=True)
        mock_coordinator._lock_lock = AsyncMock()

        with (
            patch(
                "custom_components.keymaster.coordinator.dismiss_persistent_notification",
                new=AsyncMock(),
            ) as mock_dismiss,
            patch(
                "custom_components.keymaster.coordinator.send_persistent_notification",
                new=AsyncMock(),
            ) as mock_send,
        ):
            await mock_coordinator._door_closed(mock_kmlock)

            mock_dismiss.assert_called_once()
            assert "_autolock_door_open" in mock_dismiss.call_args.kwargs["notification_id"]
            mock_send.assert_called_once()
            assert "_autolock_door_closed" in mock_send.call_args.kwargs["notification_id"]
            assert "closed" in mock_send.call_args.kwargs["message"].lower()
            mock_kmlock.autolock_timer.start.assert_not_called()

    async def test_lock_locked_dismisses_retry_notifications(self, mock_coordinator, mock_kmlock):
        """Test _lock_locked dismisses all autolock-related persistent notifications."""
        mock_coordinator._throttle = Mock()
        mock_coordinator._throttle.is_allowed = Mock(return_value=True)

        with patch(
            "custom_components.keymaster.coordinator.dismiss_persistent_notification",
            new=AsyncMock(),
        ) as mock_dismiss:
            await mock_coordinator._lock_locked(mock_kmlock, source="manual")

            notification_ids = [
                call.kwargs["notification_id"] for call in mock_dismiss.call_args_list
            ]
            # door_open + door_closed + autolock_failed all dismissed on success
            assert any("_autolock_door_open" in nid for nid in notification_ids)
            assert any("_autolock_door_closed" in nid for nid in notification_ids)
            assert any("_autolock_failed" in nid for nid in notification_ids)

    async def test_timer_triggered_open_door_sends_notification(
        self, mock_coordinator, mock_kmlock
    ):
        """Test _timer_triggered sends persistent notification when door is open."""
        mock_kmlock.retry_lock = True
        mock_kmlock.door_state = STATE_OPEN

        with patch(
            "custom_components.keymaster.coordinator.send_persistent_notification",
            new=AsyncMock(),
        ) as mock_send:
            await mock_coordinator._timer_triggered(mock_kmlock, dt.now())

            assert mock_kmlock.pending_retry_lock is True
            mock_send.assert_called_once()
            assert "_autolock_door_open" in mock_send.call_args.kwargs["notification_id"]
            assert "unable to lock" in mock_send.call_args.kwargs["title"].lower()

    async def test_timer_triggered_closed_door_locks(self, mock_coordinator, mock_kmlock):
        """Test _timer_triggered calls _lock_lock when door is closed."""
        mock_kmlock.retry_lock = True
        mock_kmlock.door_state = STATE_CLOSED
        mock_coordinator._lock_lock = AsyncMock()

        await mock_coordinator._timer_triggered(mock_kmlock, dt.now())

        mock_coordinator._lock_lock.assert_called_once_with(kmlock=mock_kmlock)

    async def test_timer_triggered_action_failure_notifies_and_reraises(
        self, mock_coordinator, mock_kmlock
    ):
        """Surface a persistent notification AND re-raise on action failure.

        When _lock_lock raises, _timer_triggered must surface a notification
        so the user sees the failure (no UI signal otherwise until next HA
        restart) AND re-raise so AutolockTimer._fire enters its
        preserve-entry branch (otherwise the timer silently retires the
        store entry, losing replay-on-restart).
        """
        mock_kmlock.retry_lock = True
        mock_kmlock.door_state = STATE_CLOSED
        mock_coordinator._lock_lock = AsyncMock(side_effect=RuntimeError("lock unavailable"))

        with (
            patch(
                "custom_components.keymaster.coordinator.send_persistent_notification",
                new=AsyncMock(),
            ) as mock_send,
            pytest.raises(RuntimeError, match="lock unavailable"),
        ):
            await mock_coordinator._timer_triggered(mock_kmlock, dt.now())

        mock_send.assert_called_once()
        notification_id = mock_send.call_args.kwargs["notification_id"]
        assert "_autolock_failed" in notification_id

    async def test_rapid_unlock_lock_unlock_not_throttled(self, mock_coordinator, mock_kmlock):
        """Test unlock→lock→unlock within throttle window still starts the timer.

        Regression test: previously the throttle would swallow the second unlock
        because it was within the cooldown of the first, even though a lock event
        occurred in between.
        """
        mock_kmlock.lock_state = LockState.LOCKED
        mock_kmlock.autolock_enabled = True
        mock_kmlock.autolock_timer = AsyncMock()
        mock_kmlock.autolock_timer.start = AsyncMock()
        mock_kmlock.autolock_timer.cancel = AsyncMock()
        mock_kmlock.lock_notifications = False
        mock_kmlock.code_slots = {}
        mock_kmlock.pending_retry_lock = False
        mock_coordinator.autolock_duration_seconds = Mock(return_value=300)

        # Use a real Throttle with a long cooldown to force the race
        mock_coordinator._throttle = Throttle()
        throttle_seconds_patch = patch(
            "custom_components.keymaster.coordinator.THROTTLE_SECONDS", 60
        )

        with throttle_seconds_patch:
            # 1. Unlock — should start timer
            await mock_coordinator._lock_unlocked(mock_kmlock, source="event")
            assert mock_kmlock.lock_state == LockState.UNLOCKED
            assert mock_kmlock.autolock_timer.start.call_count == 1

            # 2. Lock — should cancel timer
            await mock_coordinator._lock_locked(mock_kmlock, source="event")
            assert mock_kmlock.lock_state == LockState.LOCKED
            mock_kmlock.autolock_timer.cancel.assert_called_once()

            # 3. Unlock again (within throttle window) — should NOT be throttled
            await mock_coordinator._lock_unlocked(mock_kmlock, source="event")
            assert mock_kmlock.lock_state == LockState.UNLOCKED
            assert mock_kmlock.autolock_timer.start.call_count == 2

    async def test_rapid_door_open_close_open_not_throttled(self, mock_coordinator, mock_kmlock):
        """Test open→close→open within throttle window still processes the second open.

        Mirrors the lock throttle reset test but for door sensor events.
        """
        mock_kmlock.door_state = STATE_CLOSED
        mock_kmlock.door_notifications = False
        mock_kmlock.retry_lock = False
        mock_kmlock.pending_retry_lock = False

        # Use a real Throttle with a long cooldown to force the race
        mock_coordinator._throttle = Throttle()
        throttle_seconds_patch = patch(
            "custom_components.keymaster.coordinator.THROTTLE_SECONDS", 60
        )

        with throttle_seconds_patch:
            # 1. Open — should process
            await mock_coordinator._door_opened(mock_kmlock)
            assert mock_kmlock.door_state == STATE_OPEN

            # 2. Close — should process
            await mock_coordinator._door_closed(mock_kmlock)
            assert mock_kmlock.door_state == STATE_CLOSED

            # 3. Open again (within throttle window) — should NOT be throttled
            await mock_coordinator._door_opened(mock_kmlock)
            assert mock_kmlock.door_state == STATE_OPEN

    async def test_handle_lock_state_change_unlocked(self, mock_coordinator, mock_kmlock):
        """Test _handle_lock_state_change starts autolock without notifications."""
        mock_kmlock.lock_state = LockState.LOCKED
        mock_kmlock.autolock_enabled = True
        mock_kmlock.autolock_timer = AsyncMock()
        mock_kmlock.autolock_timer.start = AsyncMock()
        mock_kmlock.lock_notifications = True
        mock_coordinator._lock_unlocked = AsyncMock()
        mock_coordinator._lock_locked = AsyncMock()
        mock_coordinator.autolock_duration_seconds = Mock(return_value=300)

        mock_old = Mock()
        mock_old.state = LockState.LOCKED
        mock_new = Mock()
        mock_new.state = LockState.UNLOCKED
        event = Mock()
        event.data = {
            "entity_id": "lock.front_door",
            "old_state": mock_old,
            "new_state": mock_new,
        }

        with patch(
            "custom_components.keymaster.coordinator.send_manual_notification",
            new=AsyncMock(),
        ) as mock_notify:
            await mock_coordinator._handle_lock_state_change(mock_kmlock, event)

        assert mock_kmlock.lock_state == LockState.UNLOCKED
        mock_kmlock.autolock_timer.start.assert_called_once_with(duration=300)
        mock_coordinator.async_schedule_keymaster_notifications.assert_called_once()
        mock_notify.assert_not_called()
        mock_coordinator._lock_unlocked.assert_not_called()
        mock_coordinator._lock_locked.assert_not_called()

    async def test_handle_lock_state_change_locked(self, mock_coordinator, mock_kmlock):
        """Test _handle_lock_state_change cancels autolock without notifications."""
        mock_kmlock.lock_state = LockState.UNLOCKED
        mock_kmlock.autolock_timer = AsyncMock()
        mock_kmlock.autolock_timer.cancel = AsyncMock()
        mock_kmlock.lock_notifications = True
        mock_coordinator._lock_unlocked = AsyncMock()
        mock_coordinator._lock_locked = AsyncMock()

        mock_old = Mock()
        mock_old.state = LockState.UNLOCKED
        mock_new = Mock()
        mock_new.state = LockState.LOCKED
        event = Mock()
        event.data = {
            "entity_id": "lock.front_door",
            "old_state": mock_old,
            "new_state": mock_new,
        }

        with patch(
            "custom_components.keymaster.coordinator.send_manual_notification",
            new=AsyncMock(),
        ) as mock_notify:
            await mock_coordinator._handle_lock_state_change(mock_kmlock, event)

        assert mock_kmlock.lock_state == LockState.LOCKED
        mock_kmlock.autolock_timer.cancel.assert_called_once()
        mock_coordinator.async_schedule_keymaster_notifications.assert_called_once()
        mock_notify.assert_not_called()
        mock_coordinator._lock_locked.assert_not_called()
        mock_coordinator._lock_unlocked.assert_not_called()

    async def test_handle_lock_state_change_unlocked_without_push_provider(
        self, mock_coordinator, mock_kmlock
    ):
        """Test state-change unlock path remains active without push provider events."""
        mock_kmlock.provider = None
        mock_coordinator._lock_unlocked = AsyncMock()
        mock_coordinator._lock_locked = AsyncMock()

        mock_old = Mock()
        mock_old.state = LockState.LOCKED
        mock_new = Mock()
        mock_new.state = LockState.UNLOCKED
        event = Mock()
        event.data = {
            "entity_id": "lock.front_door",
            "old_state": mock_old,
            "new_state": mock_new,
        }

        await mock_coordinator._handle_lock_state_change(mock_kmlock, event)

        mock_coordinator._lock_unlocked.assert_called_once_with(
            kmlock=mock_kmlock,
            source="state_change",
            event_label="Manual Unlock",
        )
        mock_coordinator._lock_locked.assert_not_called()

    async def test_handle_lock_state_change_locked_without_push_provider(
        self, mock_coordinator, mock_kmlock
    ):
        """Test state-change lock path remains active without push provider events."""
        mock_kmlock.provider = None
        mock_coordinator._lock_unlocked = AsyncMock()
        mock_coordinator._lock_locked = AsyncMock()

        mock_old = Mock()
        mock_old.state = LockState.UNLOCKED
        mock_new = Mock()
        mock_new.state = LockState.LOCKED
        event = Mock()
        event.data = {
            "entity_id": "lock.front_door",
            "old_state": mock_old,
            "new_state": mock_new,
        }

        await mock_coordinator._handle_lock_state_change(mock_kmlock, event)

        mock_coordinator._lock_locked.assert_called_once_with(
            kmlock=mock_kmlock,
            source="state_change",
            event_label="Manual Lock",
        )
        mock_coordinator._lock_unlocked.assert_not_called()

    async def test_handle_lock_state_change_no_change(self, mock_coordinator, mock_kmlock):
        """Test _handle_lock_state_change does nothing when state has not changed from kmlock's state."""
        mock_kmlock.lock_state = LockState.UNLOCKED
        mock_coordinator._lock_unlocked = AsyncMock()
        mock_coordinator._lock_locked = AsyncMock()

        mock_old = Mock()
        mock_old.state = LockState.LOCKED
        mock_new = Mock()
        mock_new.state = LockState.UNLOCKED
        event = Mock()
        event.data = {
            "entity_id": "lock.front_door",
            "old_state": mock_old,
            "new_state": mock_new,
        }

        await mock_coordinator._handle_lock_state_change(mock_kmlock, event)

        mock_coordinator._lock_unlocked.assert_not_called()
        mock_coordinator._lock_locked.assert_not_called()

    async def test_handle_lock_state_change_wrong_entity(self, mock_coordinator, mock_kmlock):
        """Test _handle_lock_state_change does nothing when the entity_id does not match."""
        mock_kmlock.lock_state = LockState.LOCKED
        mock_coordinator._lock_unlocked = AsyncMock()
        mock_coordinator._lock_locked = AsyncMock()

        mock_old = Mock()
        mock_old.state = LockState.LOCKED
        mock_new = Mock()
        mock_new.state = LockState.UNLOCKED
        event = Mock()
        event.data = {
            "entity_id": "lock.wrong_door",
            "old_state": mock_old,
            "new_state": mock_new,
        }

        await mock_coordinator._handle_lock_state_change(mock_kmlock, event)

        mock_coordinator._lock_unlocked.assert_not_called()
        mock_coordinator._lock_locked.assert_not_called()

    async def test_handle_lock_state_change_no_event(self, mock_coordinator, mock_kmlock):
        """Test _handle_lock_state_change does nothing when event is None."""
        mock_coordinator._lock_unlocked = AsyncMock()
        mock_coordinator._lock_locked = AsyncMock()

        await mock_coordinator._handle_lock_state_change(mock_kmlock, None)

        mock_coordinator._lock_unlocked.assert_not_called()
        mock_coordinator._lock_locked.assert_not_called()

    async def test_handle_lock_state_change_missing_states(self, mock_coordinator, mock_kmlock):
        """Test _handle_lock_state_change handles missing old_state and new_state gracefully."""
        mock_coordinator._lock_unlocked = AsyncMock()
        mock_coordinator._lock_locked = AsyncMock()

        event = Mock()
        event.data = {
            "entity_id": "lock.front_door",
        }

        await mock_coordinator._handle_lock_state_change(mock_kmlock, event)

        mock_coordinator._lock_unlocked.assert_not_called()
        mock_coordinator._lock_locked.assert_not_called()

    async def test_handle_lock_state_change_no_change_locked(self, mock_coordinator, mock_kmlock):
        """Test _handle_lock_state_change does nothing when lock is already locked."""
        mock_kmlock.lock_state = LockState.LOCKED
        mock_coordinator._lock_unlocked = AsyncMock()
        mock_coordinator._lock_locked = AsyncMock()

        mock_old = Mock()
        mock_old.state = LockState.UNLOCKED
        mock_new = Mock()
        mock_new.state = LockState.LOCKED
        event = Mock()
        event.data = {
            "entity_id": "lock.front_door",
            "old_state": mock_old,
            "new_state": mock_new,
        }

        await mock_coordinator._handle_lock_state_change(mock_kmlock, event)

        mock_coordinator._lock_unlocked.assert_not_called()
        mock_coordinator._lock_locked.assert_not_called()


# ============================================================================
# Timer Setup Tests
# ============================================================================


class TestSetupTimer:
    """Tests for _setup_timer passing timer_id and store to the timer."""

    @pytest.fixture
    def mock_coordinator(self, hass):
        """Create a coordinator instance with mocked internals."""
        coordinator = KeymasterCoordinator(hass)
        coordinator.async_set_updated_data = Mock()
        coordinator.async_schedule_keymaster_notifications = Mock()
        coordinator._initial_setup_done_event.set()
        return coordinator

    async def test_setup_timer_constructs_with_correct_args(self, mock_coordinator):
        """Wire AutolockTimer with the right args + call recover().

        Asserts timer_id, store, action, and get_kmlock closure resolution.
        """
        kmlock = KeymasterLock(
            lock_name="test_lock",
            lock_entity_id="lock.test",
            keymaster_config_entry_id="test_entry_123",
        )
        # Pre-populate self.kmlocks so the get_kmlock closure can resolve
        mock_coordinator.kmlocks["test_entry_123"] = kmlock

        mock_timer = AsyncMock()
        mock_timer.is_running = False

        with patch(
            "custom_components.keymaster.coordinator.AutolockTimer",
            return_value=mock_timer,
        ) as mock_cls:
            await mock_coordinator._setup_timer(kmlock)

        mock_cls.assert_called_once()
        call_kwargs = mock_cls.call_args.kwargs
        assert call_kwargs["timer_id"] == "test_entry_123_autolock"
        assert call_kwargs["store"] is mock_coordinator._timer_store
        # Bound methods compare equal but aren't `is` (each access binds anew)
        assert call_kwargs["action"] == mock_coordinator._timer_triggered
        # get_kmlock closure resolves the live kmlock from the dict
        assert call_kwargs["get_kmlock"]() is kmlock
        mock_timer.recover.assert_awaited_once()
        assert kmlock.autolock_timer is mock_timer

    async def test_setup_timer_pushes_data_when_timer_resumed(self, mock_coordinator):
        """Push a coordinator update when recovery leaves the timer running.

        If recover() leaves the timer ACTIVE (a persisted entry was found),
        _setup_timer schedules data so entities reflect the resumed state.
        """
        kmlock = KeymasterLock(
            lock_name="test_lock",
            lock_entity_id="lock.test",
            keymaster_config_entry_id="test_entry_123",
        )
        mock_coordinator.kmlocks["test_entry_123"] = kmlock

        mock_timer = AsyncMock()
        mock_timer.is_running = True

        with patch(
            "custom_components.keymaster.coordinator.AutolockTimer",
            return_value=mock_timer,
        ):
            await mock_coordinator._setup_timer(kmlock)

        mock_coordinator.async_schedule_keymaster_notifications.assert_called_once()

    async def test_setup_timer_skips_if_already_attached(self, mock_coordinator):
        """Noop if the kmlock already has a timer.

        Covers _update_lock transferring the timer from old → new: the
        replacement kmlock keeps the existing timer instance. _setup_timer
        must not construct a new one or call recover() (which would raise
        from non-FRESH state).
        """
        kmlock = KeymasterLock(
            lock_name="test_lock",
            lock_entity_id="lock.test",
            keymaster_config_entry_id="test_entry_123",
        )
        existing_timer = AsyncMock()
        kmlock.autolock_timer = existing_timer

        with patch("custom_components.keymaster.coordinator.AutolockTimer") as mock_cls:
            await mock_coordinator._setup_timer(kmlock)

        mock_cls.assert_not_called()
        existing_timer.recover.assert_not_called()
        assert kmlock.autolock_timer is existing_timer

    async def test_setup_timer_get_kmlock_resolves_replacement_after_reload(self, mock_coordinator):
        """get_kmlock resolves the live kmlock after reload swaps it.

        The closure resolves through self.kmlocks, so a config-entry
        reload that swaps the kmlock instance is visible to the timer at
        fire time. This is the structural fix for the "action mutates
        orphaned kmlock" race that drove the redesign.
        """
        old_kmlock = KeymasterLock(
            lock_name="test_lock",
            lock_entity_id="lock.test",
            keymaster_config_entry_id="entry_1",
        )
        new_kmlock = KeymasterLock(
            lock_name="test_lock",
            lock_entity_id="lock.test",
            keymaster_config_entry_id="entry_1",
        )
        mock_coordinator.kmlocks["entry_1"] = old_kmlock

        captured_get_kmlock: Callable[[], KeymasterLock] | None = None

        def capture(*args, **kwargs):
            nonlocal captured_get_kmlock
            captured_get_kmlock = kwargs["get_kmlock"]
            timer = AsyncMock()
            timer.is_running = False
            return timer

        with patch(
            "custom_components.keymaster.coordinator.AutolockTimer",
            side_effect=capture,
        ):
            await mock_coordinator._setup_timer(old_kmlock)

        assert captured_get_kmlock is not None
        assert captured_get_kmlock() is old_kmlock
        # Simulate reload: swap the kmlock in the coordinator's dict
        mock_coordinator.kmlocks["entry_1"] = new_kmlock
        assert captured_get_kmlock() is new_kmlock


# ============================================================================
# State Synchronization Tests
# ============================================================================


class TestStateSynchronization:
    """Tests for _update_door_and_lock_state state synchronization."""

    @pytest.fixture
    def mock_kmlock_with_entities(self):
        """Create a mock KeymasterLock with entity IDs."""
        lock = Mock(spec=KeymasterLock)
        lock.keymaster_config_entry_id = "test_lock_id"
        lock.lock_name = "Front Door"
        lock.lock_entity_id = "lock.front_door"
        lock.door_sensor_entity_id = "binary_sensor.front_door"
        lock.lock_state = LockState.UNLOCKED
        lock.door_state = "closed"
        return lock

    async def test_update_door_and_lock_state_syncs_lock_state(
        self,
        mock_coordinator,
        mock_kmlock_with_entities,
    ):
        """Test that lock state is synced from entity without triggering actions."""
        mock_kmlock_with_entities.lock_state = LockState.UNLOCKED
        mock_coordinator.kmlocks = {"test_lock_id": mock_kmlock_with_entities}

        # Mock the hass.states.get to return locked state
        mock_lock_state = Mock()
        mock_lock_state.state = LockState.LOCKED
        mock_coordinator.hass.states.get = Mock(return_value=mock_lock_state)

        await mock_coordinator._update_door_and_lock_state(trigger_actions_if_changed=False)

        assert mock_kmlock_with_entities.lock_state == LockState.LOCKED

    async def test_update_door_and_lock_state_syncs_door_state(
        self,
        mock_coordinator,
        mock_kmlock_with_entities,
    ):
        """Test that door state is synced from entity without triggering actions."""
        mock_kmlock_with_entities.door_state = STATE_CLOSED
        mock_coordinator.kmlocks = {"test_lock_id": mock_kmlock_with_entities}

        # Mock different returns for lock vs door entity
        def mock_states_get(entity_id):
            if entity_id == "lock.front_door":
                mock_state = Mock()
                mock_state.state = "locked"
                return mock_state
            if entity_id == "binary_sensor.front_door":
                mock_state = Mock()
                mock_state.state = STATE_OPEN
                return mock_state
            return None

        mock_coordinator.hass.states.get = Mock(side_effect=mock_states_get)

        await mock_coordinator._update_door_and_lock_state(trigger_actions_if_changed=False)

        assert mock_kmlock_with_entities.door_state == STATE_OPEN

    async def test_update_door_and_lock_state_triggers_lock_actions(
        self,
        mock_coordinator,
        mock_kmlock_with_entities,
    ):
        """Test that lock state changes trigger actions when requested."""
        mock_kmlock_with_entities.lock_state = LockState.UNLOCKED
        mock_coordinator.kmlocks = {"test_lock_id": mock_kmlock_with_entities}
        mock_coordinator._lock_locked = AsyncMock()

        # Mock lock entity showing locked state
        mock_lock_state = Mock()
        mock_lock_state.state = LockState.LOCKED
        mock_coordinator.hass.states.get = Mock(return_value=mock_lock_state)

        await mock_coordinator._update_door_and_lock_state(trigger_actions_if_changed=True)

        # Verify _lock_locked was called
        mock_coordinator._lock_locked.assert_called_once()
        call_kwargs = mock_coordinator._lock_locked.call_args.kwargs
        assert call_kwargs["kmlock"] == mock_kmlock_with_entities
        assert call_kwargs["source"] == "status_sync"

    async def test_update_door_and_lock_state_triggers_unlock_actions(
        self,
        mock_coordinator,
        mock_kmlock_with_entities,
    ):
        """Test that unlock state changes trigger actions when requested."""
        mock_kmlock_with_entities.lock_state = LockState.LOCKED
        mock_coordinator.kmlocks = {"test_lock_id": mock_kmlock_with_entities}
        mock_coordinator._lock_unlocked = AsyncMock()

        # Mock lock entity showing unlocked state
        mock_lock_state = Mock()
        mock_lock_state.state = LockState.UNLOCKED
        mock_coordinator.hass.states.get = Mock(return_value=mock_lock_state)

        await mock_coordinator._update_door_and_lock_state(trigger_actions_if_changed=True)

        # Verify _lock_unlocked was called
        mock_coordinator._lock_unlocked.assert_called_once()
        call_kwargs = mock_coordinator._lock_unlocked.call_args.kwargs
        assert call_kwargs["kmlock"] == mock_kmlock_with_entities

    async def test_update_door_and_lock_state_triggers_door_opened(
        self,
        mock_coordinator,
        mock_kmlock_with_entities,
    ):
        """Test that door open changes trigger actions when requested."""
        mock_kmlock_with_entities.lock_state = LockState.UNLOCKED
        mock_kmlock_with_entities.door_state = STATE_CLOSED
        mock_coordinator.kmlocks = {"test_lock_id": mock_kmlock_with_entities}
        mock_coordinator._door_opened = AsyncMock()

        # Mock different returns for lock vs door entity
        def mock_states_get(entity_id):
            if entity_id == "lock.front_door":
                mock_state = Mock()
                mock_state.state = LockState.UNLOCKED  # Keep lock state unchanged
                return mock_state
            if entity_id == "binary_sensor.front_door":
                mock_state = Mock()
                mock_state.state = STATE_OPEN  # Door state changes
                return mock_state
            return None

        mock_coordinator.hass.states.get = Mock(side_effect=mock_states_get)

        await mock_coordinator._update_door_and_lock_state(trigger_actions_if_changed=True)

        # Verify _door_opened was called
        mock_coordinator._door_opened.assert_called_once()

    async def test_update_door_and_lock_state_triggers_door_closed(
        self,
        mock_coordinator,
        mock_kmlock_with_entities,
    ):
        """Test that door closed changes trigger actions when requested."""
        mock_kmlock_with_entities.door_state = STATE_OPEN
        mock_coordinator.kmlocks = {"test_lock_id": mock_kmlock_with_entities}
        mock_coordinator._door_closed = AsyncMock()

        # Mock different returns for lock vs door entity
        def mock_states_get(entity_id):
            if entity_id == "lock.front_door":
                mock_state = Mock()
                mock_state.state = "unlocked"
                return mock_state
            if entity_id == "binary_sensor.front_door":
                mock_state = Mock()
                mock_state.state = STATE_CLOSED
                return mock_state
            return None

        mock_coordinator.hass.states.get = Mock(side_effect=mock_states_get)

        await mock_coordinator._update_door_and_lock_state(trigger_actions_if_changed=True)

        # Verify _door_closed was called
        mock_coordinator._door_closed.assert_called_once()

    async def test_update_door_and_lock_state_handles_missing_lock_entity(
        self,
        mock_coordinator,
        mock_kmlock_with_entities,
    ):
        """Test that missing lock entity is handled gracefully."""
        mock_kmlock_with_entities.lock_state = LockState.UNLOCKED
        mock_coordinator.kmlocks = {"test_lock_id": mock_kmlock_with_entities}

        # Mock hass.states.get to return None (entity doesn't exist)
        mock_coordinator.hass.states.get = Mock(return_value=None)

        # Should not raise exception
        await mock_coordinator._update_door_and_lock_state(trigger_actions_if_changed=False)

        # State should remain unchanged
        assert mock_kmlock_with_entities.lock_state == LockState.UNLOCKED

    async def test_update_door_and_lock_state_handles_empty_lock_entity_id(
        self,
        mock_coordinator,
        mock_kmlock_with_entities,
    ):
        """Test that empty lock entity ID is handled gracefully."""
        mock_kmlock_with_entities.lock_entity_id = ""
        mock_coordinator.kmlocks = {"test_lock_id": mock_kmlock_with_entities}

        # Should not raise exception
        await mock_coordinator._update_door_and_lock_state(trigger_actions_if_changed=False)

    async def test_update_door_and_lock_state_handles_no_door_sensor(
        self,
        mock_coordinator,
        mock_kmlock_with_entities,
    ):
        """Test that lock without door sensor is handled gracefully."""
        mock_kmlock_with_entities.door_sensor_entity_id = None
        mock_coordinator.kmlocks = {"test_lock_id": mock_kmlock_with_entities}

        mock_lock_state = Mock()
        mock_lock_state.state = LockState.LOCKED
        mock_coordinator.hass.states.get = Mock(return_value=mock_lock_state)

        # Should not raise exception
        await mock_coordinator._update_door_and_lock_state(trigger_actions_if_changed=False)

        # Lock state should be updated, door state unchanged
        assert mock_kmlock_with_entities.lock_state == LockState.LOCKED


class TestCoordinatorUtilities:
    """Test coordinator utility and getter functions."""

    async def test_count_locks_not_pending_delete_with_multiple_locks(self, mock_coordinator):
        """Test counting locks excluding pending delete."""
        # Create multiple locks with different states
        lock1 = Mock(spec=KeymasterLock)
        lock1.pending_delete = False
        lock1.keymaster_config_entry_id = "lock1_id"

        lock2 = Mock(spec=KeymasterLock)
        lock2.pending_delete = True  # This one is pending delete
        lock2.keymaster_config_entry_id = "lock2_id"

        lock3 = Mock(spec=KeymasterLock)
        lock3.pending_delete = False
        lock3.keymaster_config_entry_id = "lock3_id"

        mock_coordinator.kmlocks = {
            "lock1_id": lock1,
            "lock2_id": lock2,
            "lock3_id": lock3,
        }

        # Should count only locks not pending delete
        assert mock_coordinator.count_locks_not_pending_delete == 2

    async def test_count_locks_not_pending_delete_empty(self, mock_coordinator):
        """Test counting with no locks."""
        mock_coordinator.kmlocks = {}
        assert mock_coordinator.count_locks_not_pending_delete == 0

    async def test_count_locks_not_pending_delete_all_pending(self, mock_coordinator):
        """Test counting when all locks are pending delete."""
        lock1 = Mock(spec=KeymasterLock)
        lock1.pending_delete = True
        lock1.keymaster_config_entry_id = "lock1_id"

        lock2 = Mock(spec=KeymasterLock)
        lock2.pending_delete = True
        lock2.keymaster_config_entry_id = "lock2_id"

        mock_coordinator.kmlocks = {
            "lock1_id": lock1,
            "lock2_id": lock2,
        }

        assert mock_coordinator.count_locks_not_pending_delete == 0

    async def test_get_lock_by_config_entry_id_found(self, mock_coordinator, mock_keymaster_lock):
        """Test getting lock by config entry ID when it exists."""
        mock_keymaster_lock.keymaster_config_entry_id = "test_entry_id"
        mock_coordinator.kmlocks = {"test_entry_id": mock_keymaster_lock}
        mock_coordinator._initial_setup_done_event = AsyncMock()
        mock_coordinator._initial_setup_done_event.wait = AsyncMock()

        result = await mock_coordinator.get_lock_by_config_entry_id("test_entry_id")

        assert result == mock_keymaster_lock
        mock_coordinator._initial_setup_done_event.wait.assert_called_once()

    async def test_get_lock_by_config_entry_id_not_found(self, mock_coordinator):
        """Test getting lock by config entry ID when it doesn't exist."""
        mock_coordinator.kmlocks = {}
        mock_coordinator._initial_setup_done_event = AsyncMock()
        mock_coordinator._initial_setup_done_event.wait = AsyncMock()

        result = await mock_coordinator.get_lock_by_config_entry_id("nonexistent_id")

        assert result is None

    async def test_sync_get_lock_by_config_entry_id_found(
        self,
        mock_coordinator,
        mock_keymaster_lock,
    ):
        """Test synchronously getting lock by config entry ID."""
        mock_keymaster_lock.keymaster_config_entry_id = "test_entry_id"
        mock_coordinator.kmlocks = {"test_entry_id": mock_keymaster_lock}

        result = mock_coordinator.sync_get_lock_by_config_entry_id("test_entry_id")

        assert result == mock_keymaster_lock

    async def test_sync_get_lock_by_config_entry_id_not_found(self, mock_coordinator):
        """Test synchronously getting lock when it doesn't exist."""
        mock_coordinator.kmlocks = {}

        result = mock_coordinator.sync_get_lock_by_config_entry_id("nonexistent_id")

        assert result is None


class TestPinEncodeDecode:
    """Test cases for _encode_pin and _decode_pin static methods."""

    def test_encode_pin_basic(self):
        """Test encoding a PIN with a unique ID."""
        pin = "1234"
        unique_id = "test_entry_123"

        encoded = encode_pin(pin, unique_id)

        # Result should be base64 encoded
        assert encoded is not None
        assert isinstance(encoded, str)
        # Should be different from original
        assert encoded != pin

    def test_decode_pin_basic(self):
        """Test decoding an encoded PIN."""
        pin = "1234"
        unique_id = "test_entry_123"

        encoded = encode_pin(pin, unique_id)
        decoded = decode_pin(encoded, unique_id)

        assert decoded == pin

    def test_encode_decode_roundtrip(self):
        """Test that encode/decode is reversible for various PINs."""
        test_cases = [
            ("1234", "entry_1"),
            ("0000", "entry_2"),
            ("999999999", "long_entry_id_12345"),
            ("12345678", "short"),
        ]

        for pin, unique_id in test_cases:
            encoded = encode_pin(pin, unique_id)
            decoded = decode_pin(encoded, unique_id)
            assert decoded == pin, f"Failed for pin={pin}, unique_id={unique_id}"

    def test_encode_different_unique_ids_produce_different_results(self):
        """Test that different unique IDs produce different encodings."""
        pin = "1234"

        encoded1 = encode_pin(pin, "id_1")
        encoded2 = encode_pin(pin, "id_2")

        assert encoded1 != encoded2


class TestIsSlotActive:
    """Test cases for _is_slot_active static method."""

    @pytest.fixture
    def base_slot(self):
        """Create a basic enabled and active KeymasterCodeSlot."""
        return KeymasterCodeSlot(
            number=1,
            enabled=True,
            pin="1234",
            name="Test Slot",
        )

    async def test_slot_not_enabled_returns_false(self, base_slot):
        """Test that disabled slot returns False."""
        base_slot.enabled = False

        result = await KeymasterCoordinator._is_slot_active(base_slot)

        assert result is False

    async def test_slot_no_pin_returns_false(self, base_slot):
        """Test that slot without PIN returns False."""
        base_slot.pin = None

        result = await KeymasterCoordinator._is_slot_active(base_slot)

        assert result is False

    async def test_slot_empty_pin_returns_false(self, base_slot):
        """Test that slot with empty PIN returns False."""
        base_slot.pin = ""

        result = await KeymasterCoordinator._is_slot_active(base_slot)

        assert result is False

    async def test_slot_basic_enabled_returns_true(self, base_slot):
        """Test that basic enabled slot with PIN returns True."""
        result = await KeymasterCoordinator._is_slot_active(base_slot)

        assert result is True

    async def test_slot_access_count_zero_returns_false(self, base_slot):
        """Test that slot with access count enabled and zero count returns False."""
        base_slot.accesslimit_count_enabled = True
        base_slot.accesslimit_count = 0.0

        result = await KeymasterCoordinator._is_slot_active(base_slot)

        assert result is False

    async def test_slot_access_count_positive_returns_true(self, base_slot):
        """Test that slot with positive access count returns True."""
        base_slot.accesslimit_count_enabled = True
        base_slot.accesslimit_count = 5  # Must be int, not float

        result = await KeymasterCoordinator._is_slot_active(base_slot)

        assert result is True

    async def test_slot_not_keymaster_code_slot_returns_false(self):
        """Test that non-KeymasterCodeSlot returns False."""
        result = await KeymasterCoordinator._is_slot_active("not a slot")  # type: ignore[arg-type]

        assert result is False

    async def test_slot_date_range_future_start_returns_false(self, base_slot):
        """Test that slot with future start date returns False."""
        base_slot.accesslimit_date_range_enabled = True
        base_slot.accesslimit_date_range_start = dt.now().astimezone() + timedelta(days=1)
        base_slot.accesslimit_date_range_end = dt.now().astimezone() + timedelta(days=7)

        result = await KeymasterCoordinator._is_slot_active(base_slot)

        assert result is False

    async def test_slot_date_range_past_end_returns_false(self, base_slot):
        """Test that slot with past end date returns False."""
        base_slot.accesslimit_date_range_enabled = True
        base_slot.accesslimit_date_range_start = dt.now().astimezone() - timedelta(days=7)
        base_slot.accesslimit_date_range_end = dt.now().astimezone() - timedelta(days=1)

        result = await KeymasterCoordinator._is_slot_active(base_slot)

        assert result is False

    async def test_slot_date_range_within_returns_true(self, base_slot):
        """Test that slot within date range returns True."""
        base_slot.accesslimit_date_range_enabled = True
        base_slot.accesslimit_date_range_start = dt.now().astimezone() - timedelta(days=1)
        base_slot.accesslimit_date_range_end = dt.now().astimezone() + timedelta(days=1)

        result = await KeymasterCoordinator._is_slot_active(base_slot)

        assert result is True

    async def test_slot_day_of_week_disabled_day_returns_false(self, base_slot, freezer):
        """Test that slot scheduled with current weekday disabled returns False."""
        freezer.move_to("2026-11-06 14:00:00")
        base_slot.accesslimit_day_of_week_enabled = True
        current_dow = dt_util.now().weekday()

        base_slot.accesslimit_day_of_week = {
            i: KeymasterCodeSlotDayOfWeek(
                day_of_week_num=i,
                day_of_week_name="Day",
                dow_enabled=(i != current_dow),
            )
            for i in range(7)
        }

        result = await KeymasterCoordinator._is_slot_active(base_slot)
        assert result is False

    async def test_slot_day_of_week_enabled_day_returns_true(self, base_slot, freezer):
        """Test that slot scheduled with current weekday enabled returns True."""
        freezer.move_to("2026-11-06 14:00:00")
        base_slot.accesslimit_day_of_week_enabled = True
        current_dow = dt_util.now().weekday()

        base_slot.accesslimit_day_of_week = {
            i: KeymasterCodeSlotDayOfWeek(
                day_of_week_num=i,
                day_of_week_name="Day",
                dow_enabled=(i == current_dow),
            )
            for i in range(7)
        }

        result = await KeymasterCoordinator._is_slot_active(base_slot)
        assert result is True

    async def test_slot_day_of_week_uses_ha_timezone_weekday(self, base_slot, freezer):
        """Test that weekday uses HA configured timezone rather than UTC process clock.

        When it is Friday 21:00 in America/Los_Angeles (UTC-8), the UTC process time
        is Saturday 05:00 (2026-11-07 05:00:00 UTC).
        The weekday in HA local time is 4 (Friday), not 5 (Saturday).
        """
        pacific_tz = dt_util.get_time_zone("America/Los_Angeles")
        assert pacific_tz is not None
        dt_util.set_default_time_zone(pacific_tz)

        # Freeze clock to 2026-11-07 05:00:00 UTC.
        # dt.now().astimezone().weekday() in UTC is 5 (Saturday).
        # dt_util.now() in America/Los_Angeles is 2026-11-06 21:00:00-08:00 (Friday, weekday 4).
        freezer.move_to("2026-11-07 05:00:00")

        base_slot.accesslimit_day_of_week_enabled = True
        # Configure slot to only be enabled on Friday (4)
        base_slot.accesslimit_day_of_week = {
            i: KeymasterCodeSlotDayOfWeek(
                day_of_week_num=i,
                day_of_week_name="Day",
                dow_enabled=(i == 4),
            )
            for i in range(7)
        }

        result = await KeymasterCoordinator._is_slot_active(base_slot)
        assert result is True

        # If enabled on Saturday (5) only, it must be inactive in Pacific time
        base_slot.accesslimit_day_of_week[4].dow_enabled = False
        base_slot.accesslimit_day_of_week[5].dow_enabled = True
        result = await KeymasterCoordinator._is_slot_active(base_slot)
        assert result is False

    async def test_slot_time_of_day_includes_window_uses_ha_timezone(self, base_slot, freezer):
        """Test time-of-day include window uses HA configured timezone (issue #855).

        At 13:57 Pacific (21:57 UTC), a slot limited to 09:00-21:00 should be active.
        """
        pacific_tz = dt_util.get_time_zone("America/Los_Angeles")
        assert pacific_tz is not None
        dt_util.set_default_time_zone(pacific_tz)

        # Freeze clock to 2026-11-06 21:57:00 UTC (13:57 Pacific)
        freezer.move_to("2026-11-06 21:57:00")
        today_index = dt_util.now().weekday()
        assert today_index == 4  # Friday

        base_slot.accesslimit_day_of_week_enabled = True
        base_slot.accesslimit_day_of_week = {
            i: KeymasterCodeSlotDayOfWeek(
                day_of_week_num=i,
                day_of_week_name="Day",
                dow_enabled=True,
                limit_by_time=True,
                include_exclude=True,  # include mode
                time_start=dt_time(9, 0),
                time_end=dt_time(21, 0),
            )
            for i in range(7)
        }

        # 13:57 Pacific is within 09:00 - 21:00
        result = await KeymasterCoordinator._is_slot_active(base_slot)
        assert result is True

        # If outside the window (e.g. 08:00 - 13:00)
        base_slot.accesslimit_day_of_week[today_index].time_end = dt_time(13, 0)
        result = await KeymasterCoordinator._is_slot_active(base_slot)
        assert result is False

    async def test_slot_time_of_day_excludes_window(self, base_slot, freezer):
        """Test time-of-day exclude window uses HA configured timezone."""
        pacific_tz = dt_util.get_time_zone("America/Los_Angeles")
        assert pacific_tz is not None
        dt_util.set_default_time_zone(pacific_tz)

        # Freeze clock to 2026-11-06 21:57:00 UTC (13:57 Pacific)
        freezer.move_to("2026-11-06 21:57:00")
        today_index = dt_util.now().weekday()

        base_slot.accesslimit_day_of_week_enabled = True
        base_slot.accesslimit_day_of_week = {
            i: KeymasterCodeSlotDayOfWeek(
                day_of_week_num=i,
                day_of_week_name="Day",
                dow_enabled=True,
                limit_by_time=True,
                include_exclude=False,  # exclude mode: inactive during window
                time_start=dt_time(9, 0),
                time_end=dt_time(15, 0),
            )
            for i in range(7)
        }

        # 13:57 Pacific is inside excluded window [09:00, 15:00] -> inactive
        result = await KeymasterCoordinator._is_slot_active(base_slot)
        assert result is False

        # Outside excluded window [14:00, 21:00] -> active
        base_slot.accesslimit_day_of_week[today_index].time_start = dt_time(14, 0)
        base_slot.accesslimit_day_of_week[today_index].time_end = dt_time(21, 0)
        result = await KeymasterCoordinator._is_slot_active(base_slot)
        assert result is True

    async def test_slot_time_of_day_invalid_time_types(self, base_slot, freezer):
        """Test that invalid time_start or time_end types return False when limit_by_time is True."""
        freezer.move_to("2026-11-06 14:00:00")
        base_slot.accesslimit_day_of_week_enabled = True
        current_dow = dt_util.now().weekday()

        # Include mode with None times
        base_slot.accesslimit_day_of_week = {
            i: KeymasterCodeSlotDayOfWeek(
                day_of_week_num=i,
                day_of_week_name="Day",
                dow_enabled=True,
                limit_by_time=True,
                include_exclude=True,
                time_start=None,
                time_end=None,
            )
            for i in range(7)
        }
        result = await KeymasterCoordinator._is_slot_active(base_slot)
        assert result is False

        # Exclude mode with None times
        base_slot.accesslimit_day_of_week[current_dow].include_exclude = False
        result = await KeymasterCoordinator._is_slot_active(base_slot)
        assert result is False


class TestDictToKmlocksConversion:
    """Test cases for _dict_to_kmlocks conversion method."""

    @pytest.fixture
    def coordinator_for_conversion(self, mock_hass):
        """Create coordinator for testing conversion."""
        with patch.object(KeymasterCoordinator, "__init__", return_value=None):
            coord = KeymasterCoordinator(mock_hass)
            coord.hass = mock_hass
            return coord

    def test_dict_to_kmlocks_non_dataclass_returns_data(self, coordinator_for_conversion):
        """Test that non-dataclass data is returned as-is."""
        result = dict_to_kmlocks({"key": "value"}, str)

        assert result == {"key": "value"}

    def test_dict_to_kmlocks_simple_dataclass(self, coordinator_for_conversion):
        """Test converting a simple dict to dataclass."""
        data = {
            "day_of_week_num": 0,
            "day_of_week_name": "monday",
            "dow_enabled": True,
            "limit_by_time": False,
            "include_exclude": True,
            "time_start": None,
            "time_end": None,
        }

        result = dict_to_kmlocks(data, KeymasterCodeSlotDayOfWeek)

        assert isinstance(result, KeymasterCodeSlotDayOfWeek)
        assert result.day_of_week_num == 0
        assert result.dow_enabled is True

    def test_dict_to_kmlocks_skips_init_false_fields(self, coordinator_for_conversion):
        """Transient (init=False) fields are excluded from deserialization."""
        data = {
            "lock_name": "Test",
            "lock_entity_id": "lock.test",
            "keymaster_config_entry_id": "entry_1",
        }
        result = dict_to_kmlocks(data, KeymasterLock)

        assert isinstance(result, KeymasterLock)
        # masked_code_slots is init=False, so gets its default (empty set)
        assert result.masked_code_slots == set()

    def test_reload_inherits_missing_child_config_entry_ids_as_empty_list(
        self,
        coordinator_for_conversion,
    ):
        """Stored locks missing child IDs reload without inheriting None."""
        stored_lock = {
            "lock_name": "Test",
            "lock_entity_id": "lock.test",
            "keymaster_config_entry_id": "entry_1",
            "code_slots": {},
        }
        old_lock = dict_to_kmlocks(stored_lock, KeymasterLock)
        new_lock = KeymasterLock(
            lock_name="Test",
            lock_entity_id="lock.test",
            keymaster_config_entry_id="entry_1",
            code_slots={},
        )

        new_lock.inherit_state_from(old_lock)

        assert new_lock.child_config_entry_ids == []

    def test_dict_to_kmlocks_converts_datetime_and_time_strings(
        self,
        coordinator_for_conversion,
    ):
        """Temporal ISO strings convert to datetime and time instances."""
        data = {
            "number": 1,
            "accesslimit_date_range_start": "2025-01-15T12:30:00",
            "time_start": "08:30:00",
        }

        slot = dict_to_kmlocks(data, KeymasterCodeSlot)
        day = dict_to_kmlocks(data, KeymasterCodeSlotDayOfWeek)

        assert slot.accesslimit_date_range_start == dt(2025, 1, 15, 12, 30, 0)
        assert day.time_start == dt_time(8, 30, 0)

    def test_dict_to_kmlocks_preserves_malformed_datetime_string(
        self,
        coordinator_for_conversion,
    ):
        """Malformed temporal strings remain unchanged instead of raising."""
        data = {"number": 1, "accesslimit_date_range_start": "not-a-datetime"}

        result = dict_to_kmlocks(data, KeymasterCodeSlot)

        assert result.accesslimit_date_range_start == "not-a-datetime"

    def test_dict_to_kmlocks_converts_mapping_dataclass_values_and_int_keys(
        self,
        coordinator_for_conversion,
    ):
        """Mapping dataclass values recurse and digit-string int keys are coerced."""
        data = {
            "number": 1,
            "accesslimit_day_of_week": {
                "0": {
                    "day_of_week_num": 0,
                    "day_of_week_name": "monday",
                    "dow_enabled": False,
                },
                "not-digit": {
                    "day_of_week_num": 1,
                    "day_of_week_name": "tuesday",
                },
            },
        }

        result = dict_to_kmlocks(data, KeymasterCodeSlot)

        assert isinstance(result.accesslimit_day_of_week[0], KeymasterCodeSlotDayOfWeek)
        assert result.accesslimit_day_of_week[0].dow_enabled is False
        assert isinstance(
            result.accesslimit_day_of_week["not-digit"],
            KeymasterCodeSlotDayOfWeek,
        )

    def test_dict_to_kmlocks_copies_plain_mapping_values_without_key_coercion(
        self,
        coordinator_for_conversion,
    ):
        """Plain mapping values are copied and string keys remain strings."""

        @dataclass
        class PlainMapping:
            values: dict[str, int]

        data = {"values": {"1": 1, "two": 2}}

        with patch.dict(
            "custom_components.keymaster.serialization.keymasterlock_type_lookup",
            {"values": MutableMapping[str, int]},
        ):
            result = dict_to_kmlocks(data, PlainMapping)

        assert result.values == {"1": 1, "two": 2}

    def test_dict_to_kmlocks_mapping_non_dict_value_does_not_fall_through(
        self,
        coordinator_for_conversion,
    ):
        """Mapping-typed non-dict values are not processed as dataclasses or lists."""

        @dataclass
        class Inner:
            value: int

        @dataclass
        class MappingWithListValue:
            ambiguous: Any

        data = {"ambiguous": [{"value": 1}, "plain"]}

        with patch.dict(
            "custom_components.keymaster.serialization.keymasterlock_type_lookup",
            {"ambiguous": MutableMapping[Inner, str]},
        ):
            result = dict_to_kmlocks(data, MappingWithListValue)

        assert result.ambiguous == [{"value": 1}, "plain"]

    def test_dict_to_kmlocks_mapping_without_type_args_preserves_value(
        self,
        coordinator_for_conversion,
    ):
        """Mapping-typed fields without key/value args pass through unchanged."""

        @dataclass
        class BareMapping:
            ambiguous: Any

        data = {"ambiguous": {"1": "one"}}

        with patch.dict(
            "custom_components.keymaster.serialization.keymasterlock_type_lookup",
            {"ambiguous": typing.MutableMapping},
        ):
            result = dict_to_kmlocks(data, BareMapping)

        assert result.ambiguous == {"1": "one"}

    def test_dict_to_kmlocks_converts_nested_dataclass_field(
        self,
        coordinator_for_conversion,
    ):
        """Nested dataclass fields recurse when serialized as dictionaries."""

        @dataclass
        class Inner:
            value: int

        @dataclass
        class Outer:
            inner: Any

        data = {"inner": {"value": 1}}

        with patch.dict(
            "custom_components.keymaster.serialization.keymasterlock_type_lookup",
            {"inner": Inner},
        ):
            result = dict_to_kmlocks(data, Outer)

        assert result.inner == Inner(value=1)

    def test_dict_to_kmlocks_preserves_list_when_item_type_is_not_dataclass(
        self,
        coordinator_for_conversion,
    ):
        """Lists are unchanged when their item type is not a dataclass."""

        @dataclass
        class ListContainer:
            items: list

        data = {"items": [{"value": 1}, "plain"]}

        with patch.dict(
            "custom_components.keymaster.serialization.keymasterlock_type_lookup",
            {"items": list[int]},
        ):
            result = dict_to_kmlocks(data, ListContainer)

        assert result.items == [{"value": 1}, "plain"]

    def test_dict_to_kmlocks_optional_union_unwraps_single_non_none_type(
        self,
        coordinator_for_conversion,
    ):
        """Optional-style Unions unwrap only when one non-None type remains."""

        @dataclass
        class OptionalDate:
            maybe_timestamp: Any

        data = {"maybe_timestamp": "2025-01-15T12:30:00"}

        with patch.dict(
            "custom_components.keymaster.serialization.keymasterlock_type_lookup",
            {"maybe_timestamp": typing.Union[dt, None]},  # noqa: UP007
        ):
            result = dict_to_kmlocks(data, OptionalDate)

        assert result.maybe_timestamp == dt(2025, 1, 15, 12, 30, 0)

    def test_dict_to_kmlocks_union_with_multiple_non_none_types_stays_wrapped(
        self,
        coordinator_for_conversion,
    ):
        """Multi-type Unions are not unwrapped or converted."""

        @dataclass
        class MultiTypeUnion:
            maybe_timestamp: Any

        timestamp = "2025-01-15T12:30:00"
        data = {"maybe_timestamp": timestamp}

        with patch.dict(
            "custom_components.keymaster.serialization.keymasterlock_type_lookup",
            {"maybe_timestamp": typing.Union[dt, str, None]},  # noqa: UP007
        ):
            result = dict_to_kmlocks(data, MultiTypeUnion)

        assert result.maybe_timestamp == timestamp

    def test_dict_to_kmlocks_converts_list_dataclasses_and_preserves_plain_items(
        self,
        coordinator_for_conversion,
    ):
        """Lists recurse only for dict items when their item type is a dataclass."""

        @dataclass
        class Inner:
            value: int

        @dataclass
        class ListContainer:
            items: list

        data = {"items": [{"value": 1}, "plain"]}

        with patch.dict(
            "custom_components.keymaster.serialization.keymasterlock_type_lookup",
            {"items": list[Inner]},
        ):
            result = dict_to_kmlocks(data, ListContainer)

        assert result.items == [Inner(value=1), "plain"]

    def test_dict_to_kmlocks_round_trips_kmlocks_to_dict_output(
        self,
        coordinator_for_conversion,
    ):
        """Serialized lock output deserializes back to the expected dataclasses."""
        lock = KeymasterLock(
            lock_name="Test",
            lock_entity_id="lock.test",
            keymaster_config_entry_id="entry_1",
            code_slots={
                1: KeymasterCodeSlot(
                    number=1,
                    accesslimit_date_range_start=dt(2025, 1, 15, 12, 30, 0),
                    accesslimit_day_of_week={
                        0: KeymasterCodeSlotDayOfWeek(
                            day_of_week_num=0,
                            day_of_week_name="monday",
                            time_start=dt_time(8, 30, 0),
                        ),
                    },
                ),
            },
        )

        stored = cast(dict[str, Any], kmlocks_to_dict(lock))
        result = dict_to_kmlocks(stored, KeymasterLock)

        assert isinstance(result, KeymasterLock)
        assert result.code_slots is not None
        result_slot = result.code_slots[1]
        assert isinstance(result_slot, KeymasterCodeSlot)
        assert result_slot.accesslimit_date_range_start == dt(2025, 1, 15, 12, 30, 0)
        assert result_slot.accesslimit_day_of_week is not None
        assert isinstance(
            result_slot.accesslimit_day_of_week[0],
            KeymasterCodeSlotDayOfWeek,
        )
        assert result_slot.accesslimit_day_of_week[0].time_start == dt_time(8, 30, 0)


class TestKmlocksToDict:
    """Test cases for _kmlocks_to_dict conversion method."""

    @pytest.fixture
    def coordinator_for_dict(self, mock_hass):
        """Create coordinator for testing dict conversion."""
        with patch.object(KeymasterCoordinator, "__init__", return_value=None):
            coord = KeymasterCoordinator(mock_hass)
            coord.hass = mock_hass
            return coord

    def test_kmlocks_to_dict_non_dataclass(self, coordinator_for_dict):
        """Test that non-dataclass is returned as-is."""
        result = kmlocks_to_dict("just a string")

        assert result == "just a string"

    def test_kmlocks_to_dict_skips_init_false_fields(self, coordinator_for_dict):
        """Transient (init=False) fields are excluded from serialization."""
        lock = KeymasterLock(
            lock_name="Test",
            lock_entity_id="lock.test",
            keymaster_config_entry_id="entry_1",
        )
        lock.masked_code_slots.add(1)

        result = kmlocks_to_dict(lock)

        assert isinstance(result, dict)
        assert "masked_code_slots" not in result

    def test_kmlocks_to_dict_with_datetime(self, coordinator_for_dict):
        """Test conversion of datetime objects to ISO strings."""

        @dataclass
        class TestClass:
            timestamp: dt

        instance = TestClass(timestamp=dt(2025, 1, 15, 12, 30, 0))

        result = kmlocks_to_dict(instance)

        assert isinstance(result, dict)
        assert result["timestamp"] == "2025-01-15T12:30:00"

    def test_kmlocks_to_dict_with_time(self, coordinator_for_dict):
        """Test conversion of time objects to ISO strings."""

        @dataclass
        class TestClass:
            start_time: dt_time

        instance = TestClass(start_time=dt_time(8, 30, 0))

        result = kmlocks_to_dict(instance)

        assert isinstance(result, dict)
        assert result["start_time"] == "08:30:00"

    def test_kmlocks_to_dict_with_nested_list(self, coordinator_for_dict):
        """Test conversion of dataclass with nested list."""

        @dataclass
        class Inner:
            value: int

        @dataclass
        class Outer:
            items: list = field(default_factory=list)

        inner1 = Inner(value=1)
        inner2 = Inner(value=2)
        instance = Outer(items=[inner1, inner2])

        result = kmlocks_to_dict(instance)

        assert isinstance(result, dict)
        assert len(result["items"]) == 2
        assert result["items"][0]["value"] == 1
        assert result["items"][1]["value"] == 2

    def test_kmlocks_to_dict_with_nested_dict(self, coordinator_for_dict):
        """Test conversion of dataclass with nested dict."""

        @dataclass
        class Inner:
            name: str

        @dataclass
        class Outer:
            slots: dict = field(default_factory=dict)

        instance = Outer(slots={1: Inner(name="slot1"), 2: Inner(name="slot2")})

        result = kmlocks_to_dict(instance)

        assert isinstance(result, dict)
        assert result["slots"][1]["name"] == "slot1"
        assert result["slots"][2]["name"] == "slot2"

    def test_kmlocks_to_dict_preserves_ordered_field_serialization(self, coordinator_for_dict):
        """Test field serialization preserves temporal, collection, and scalar semantics."""

        @dataclass
        class Inner:
            value: int

        @dataclass
        class Outer:
            timestamp: dt
            start_time: dt_time
            items: list
            slots: dict
            name: str

        timestamp = dt(2025, 1, 15, 12, 30, 0)
        start_time = dt_time(8, 30, 0)
        instance = Outer(
            timestamp=timestamp,
            start_time=start_time,
            items=[Inner(value=1), "plain-list-item"],
            slots={"nested": Inner(value=2), "plain": "plain-dict-value"},
            name="plain-scalar",
        )

        result = kmlocks_to_dict(instance)

        assert isinstance(result, dict)
        assert result["timestamp"] == timestamp.isoformat()
        assert isinstance(result["timestamp"], str)
        assert result["start_time"] == start_time.isoformat()
        assert result["items"] == [{"value": 1}, "plain-list-item"]
        assert result["slots"] == {"nested": {"value": 2}, "plain": "plain-dict-value"}
        assert result["name"] == "plain-scalar"


class TestStorageAndMigration:
    """Test cases for Home Assistant Store persistence and legacy JSON migration."""

    @pytest.fixture
    def coordinator_for_storage(self, mock_hass):
        """Create coordinator with mocked storage for testing."""
        with patch.object(KeymasterCoordinator, "__init__", return_value=None):
            coord = KeymasterCoordinator(mock_hass)
            coord.hass = mock_hass
            coord.kmlocks = {}
            coord._prev_kmlocks_dict = {}
            coord._save_lock = asyncio.Lock()
            coord._store = AsyncMock()
            return coord

    @pytest.fixture
    def sample_lock_dict(self):
        """Return a sample lock dictionary for testing."""
        return {
            "entry1": {
                "lock_name": "Front Door",
                "lock_entity_id": "lock.front_door",
                "keymaster_config_entry_id": "entry1",
                "parent_config_entry_id": None,
                "parent_name": None,
                "child_config_entry_ids": [],
                "alarm_type_or_access_control_sensor": None,
                "alarm_level_or_user_code_sensor": None,
                "door_sensor_entity_id": None,
                "code_slots": {
                    "1": {
                        "number": 1,
                        "name": "User 1",
                        "enabled": True,
                        "pin": "1234",
                    },
                },
            },
        }

    # Tests for _async_load_data

    @pytest.mark.asyncio
    async def test_load_data_from_empty_store(self, coordinator_for_storage):
        """Test loading data when Store is empty returns empty dict."""
        coordinator_for_storage._store.async_load = AsyncMock(return_value=None)
        coordinator_for_storage.hass.config.path = Mock(
            return_value="/fake/path/custom_components/keymaster/json_kmlocks",
        )

        with patch("pathlib.Path.exists", return_value=False):
            result = await coordinator_for_storage._async_load_data()

        assert result == {}
        coordinator_for_storage._store.async_load.assert_called_once()

    @pytest.mark.asyncio
    async def test_load_data_from_store_with_data(self, coordinator_for_storage, sample_lock_dict):
        """Test loading data from Store with existing data."""
        coordinator_for_storage._store.async_load = AsyncMock(return_value=sample_lock_dict)
        coordinator_for_storage.hass.config.path = Mock(
            return_value="/fake/path/custom_components/keymaster/json_kmlocks",
        )

        with patch("pathlib.Path.exists", return_value=False):
            result = await coordinator_for_storage._async_load_data()

        assert "entry1" in result
        assert isinstance(result["entry1"], KeymasterLock)
        assert result["entry1"].lock_name == "Front Door"

    # Tests for _async_save_data

    @pytest.mark.asyncio
    async def test_save_data_skips_when_unchanged(self, coordinator_for_storage):
        """Test that save is skipped when data hasn't changed."""
        coordinator_for_storage._prev_kmlocks_dict = {}
        coordinator_for_storage.kmlocks = {}

        await coordinator_for_storage._async_save_data()

        coordinator_for_storage._store.async_save.assert_not_called()

    @pytest.mark.asyncio
    async def test_save_data_saves_when_changed(self, coordinator_for_storage):
        """Test that data is saved when it has changed."""
        coordinator_for_storage._prev_kmlocks_dict = {}
        lock = KeymasterLock(
            lock_name="Test Lock",
            lock_entity_id="lock.test",
            keymaster_config_entry_id="entry1",
            code_slots={},
        )
        coordinator_for_storage.kmlocks = {"entry1": lock}

        await coordinator_for_storage._async_save_data()

        coordinator_for_storage._store.async_save.assert_called_once()
        saved_data = coordinator_for_storage._store.async_save.call_args[0][0]
        assert "entry1" in saved_data
        assert saved_data["entry1"]["lock_name"] == "Test Lock"

    @pytest.mark.asyncio
    async def test_save_data_excludes_non_serializable_fields(self, coordinator_for_storage):
        """Test that non-serializable fields are excluded from saved data."""
        coordinator_for_storage._prev_kmlocks_dict = {}
        lock = KeymasterLock(
            lock_name="Test Lock",
            lock_entity_id="lock.test",
            keymaster_config_entry_id="entry1",
            code_slots={},
            autolock_timer=Mock(),  # Non-serializable
            listeners=[Mock()],  # Non-serializable
            provider=Mock(),  # Non-serializable
        )
        coordinator_for_storage.kmlocks = {"entry1": lock}

        await coordinator_for_storage._async_save_data()

        saved_data = coordinator_for_storage._store.async_save.call_args[0][0]
        assert "autolock_timer" not in saved_data["entry1"]
        assert "listeners" not in saved_data["entry1"]
        assert "provider" not in saved_data["entry1"]

    @pytest.mark.asyncio
    async def test_save_data_encodes_pins(self, coordinator_for_storage):
        """Test that PINs are encoded before saving."""
        coordinator_for_storage._prev_kmlocks_dict = {}
        lock = KeymasterLock(
            lock_name="Test Lock",
            lock_entity_id="lock.test",
            keymaster_config_entry_id="entry1",
            code_slots={
                1: KeymasterCodeSlot(number=1, pin="1234"),
            },
        )
        coordinator_for_storage.kmlocks = {"entry1": lock}

        await coordinator_for_storage._async_save_data()

        saved_data = coordinator_for_storage._store.async_save.call_args[0][0]
        saved_pin = saved_data["entry1"]["code_slots"][1]["pin"]
        # PIN should be encoded (base64), not plain text
        assert saved_pin != "1234"
        assert saved_pin is not None

    # Tests for async_remove_data

    @pytest.mark.asyncio
    async def test_remove_data(self, coordinator_for_storage):
        """Test removing stored data."""
        await coordinator_for_storage.async_remove_data()

        coordinator_for_storage._store.async_remove.assert_called_once()

    # Tests for _migrate_legacy_json

    def test_migrate_legacy_json_success(self, coordinator_for_storage, sample_lock_dict, tmp_path):
        """Test successful migration of legacy JSON file."""
        # Create a temporary JSON file
        json_folder = tmp_path / "json_kmlocks"
        json_folder.mkdir()
        json_file = json_folder / "keymaster_kmlocks.json"

        with json_file.open("w") as f:
            json.dump(sample_lock_dict, f)

        result = migrate_legacy_json(json_file, str(json_folder))

        # File should be deleted
        assert not json_file.exists()
        # Folder should be deleted (it's empty)
        assert not json_folder.exists()
        # Data should be returned
        assert "entry1" in result
        assert isinstance(result["entry1"], KeymasterLock)

    def test_migrate_legacy_json_empty_file(self, coordinator_for_storage, tmp_path):
        """Test migration of empty legacy JSON file."""
        json_folder = tmp_path / "json_kmlocks"
        json_folder.mkdir()
        json_file = json_folder / "keymaster_kmlocks.json"

        with json_file.open("w") as f:
            json.dump({}, f)

        result = migrate_legacy_json(json_file, str(json_folder))

        # File should be deleted
        assert not json_file.exists()
        # Empty dict is valid result
        assert result == {}

    def test_migrate_legacy_json_invalid_json(self, coordinator_for_storage, tmp_path):
        """Test migration handles invalid JSON gracefully."""
        json_folder = tmp_path / "json_kmlocks"
        json_folder.mkdir()
        json_file = json_folder / "keymaster_kmlocks.json"

        with json_file.open("w") as f:
            f.write("not valid json {{{")

        result = migrate_legacy_json(json_file, str(json_folder))

        # File should still be deleted
        assert not json_file.exists()
        # Empty dict returned on error
        assert result == {}

    def test_migrate_legacy_json_folder_not_deleted_if_not_empty(
        self,
        coordinator_for_storage,
        tmp_path,
    ):
        """Test that folder is not deleted if it contains other files."""
        json_folder = tmp_path / "json_kmlocks"
        json_folder.mkdir()
        json_file = json_folder / "keymaster_kmlocks.json"
        other_file = json_folder / "other_file.txt"

        with json_file.open("w") as f:
            json.dump({}, f)
        other_file.write_text("some content")

        migrate_legacy_json(json_file, str(json_folder))

        # JSON file should be deleted
        assert not json_file.exists()
        # Folder should NOT be deleted (has other files)
        assert json_folder.exists()
        assert other_file.exists()

    # Tests for _process_loaded_data

    def test_process_loaded_data_decodes_pins(self, coordinator_for_storage):
        """Test that encoded PINs are decoded when loading."""
        # Encode a PIN the same way _async_save_data would
        encoded_pin = encode_pin("1234", "entry1")

        config = {
            "entry1": {
                "lock_name": "Test Lock",
                "lock_entity_id": "lock.test",
                "keymaster_config_entry_id": "entry1",
                "code_slots": {
                    "1": {
                        "number": 1,
                        "pin": encoded_pin,
                    },
                },
            },
        }

        result = process_loaded_data(config)

        assert result["entry1"].code_slots is not None
        assert result["entry1"].code_slots[1].pin == "1234"

    def test_process_loaded_data_adds_runtime_fields(self, coordinator_for_storage):
        """Test that runtime fields are initialized when loading."""
        config = {
            "entry1": {
                "lock_name": "Test Lock",
                "lock_entity_id": "lock.test",
                "keymaster_config_entry_id": "entry1",
                "code_slots": {},
            },
        }

        result = process_loaded_data(config)

        assert result["entry1"].autolock_timer is None
        assert result["entry1"].listeners == []

    # Integration test: save and reload cycle

    @pytest.mark.asyncio
    async def test_save_and_reload_cycle(self, coordinator_for_storage):
        """Test that data survives a save/reload cycle correctly."""
        # Create a lock with a PIN
        original_lock = KeymasterLock(
            lock_name="Test Lock",
            lock_entity_id="lock.test",
            keymaster_config_entry_id="entry1",
            code_slots={
                1: KeymasterCodeSlot(number=1, name="User 1", pin="5678", enabled=True),
            },
        )
        coordinator_for_storage.kmlocks = {"entry1": original_lock}
        coordinator_for_storage._prev_kmlocks_dict = {}

        # Save the data
        await coordinator_for_storage._async_save_data()

        # Get what was saved
        saved_data = coordinator_for_storage._store.async_save.call_args[0][0]

        # Simulate reload by processing the saved data
        reloaded = process_loaded_data(saved_data)

        # Verify the data matches
        assert reloaded["entry1"].lock_name == "Test Lock"
        assert reloaded["entry1"].code_slots is not None
        assert reloaded["entry1"].code_slots[1].name == "User 1"
        assert reloaded["entry1"].code_slots[1].pin == "5678"
        assert reloaded["entry1"].code_slots[1].enabled is True


class TestUpdateLockDataBackoff:
    """Test exponential backoff for failed lock connections in _update_lock_data."""

    @pytest.fixture
    def backoff_coordinator(self, mock_hass):
        """Create a coordinator with backoff attributes initialized."""
        with patch.object(KeymasterCoordinator, "__init__", return_value=None):
            coordinator = KeymasterCoordinator(mock_hass)
            coordinator.hass = mock_hass
            coordinator.kmlocks = {}
            coordinator._consecutive_failures = {}
            coordinator._next_retry_time = {}
            coordinator._usercode_read_failed_entry_ids = set()
            return coordinator

    @pytest.fixture
    def disconnected_lock(self):
        """Create a mock lock that fails to connect."""
        lock = Mock(spec=KeymasterLock)
        lock.keymaster_config_entry_id = "test_entry"
        lock.lock_name = "Test Lock"
        lock.connected = False
        lock.provider = None
        return lock

    @pytest.fixture
    def connected_lock(self):
        """Create a mock lock that connects successfully."""
        lock = Mock(spec=KeymasterLock)
        lock.keymaster_config_entry_id = "test_entry"
        lock.lock_name = "Test Lock"
        lock.connected = True
        lock.provider = AsyncMock()
        lock.provider.async_get_usercodes = AsyncMock(return_value=[])
        lock.code_slots = {}
        return lock

    async def test_tracks_consecutive_failures(self, backoff_coordinator, disconnected_lock):
        """Test failure counter increments on each failed connection."""
        # Arrange
        entry_id = "test_entry"
        backoff_coordinator.kmlocks = {entry_id: disconnected_lock}
        backoff_coordinator.get_lock_by_config_entry_id = AsyncMock(return_value=disconnected_lock)
        backoff_coordinator._connect_and_update_lock = AsyncMock()

        # Act — two consecutive failures
        await backoff_coordinator._update_lock_data(entry_id)
        await backoff_coordinator._update_lock_data(entry_id)

        # Assert
        assert backoff_coordinator._consecutive_failures[entry_id] == 2

    async def test_backoff_activates_after_threshold(self, backoff_coordinator, disconnected_lock):
        """Test backoff engages after BACKOFF_FAILURE_THRESHOLD consecutive failures."""
        # Arrange
        entry_id = "test_entry"
        backoff_coordinator.kmlocks = {entry_id: disconnected_lock}
        backoff_coordinator.get_lock_by_config_entry_id = AsyncMock(return_value=disconnected_lock)
        backoff_coordinator._connect_and_update_lock = AsyncMock()

        # Act — reach the threshold
        for _ in range(BACKOFF_FAILURE_THRESHOLD):
            await backoff_coordinator._update_lock_data(entry_id)

        # Assert — backoff should now be set
        assert entry_id in backoff_coordinator._next_retry_time
        assert backoff_coordinator._next_retry_time[entry_id] > dt.now().astimezone()

    async def test_skips_update_during_backoff(self, backoff_coordinator, disconnected_lock):
        """Test _update_lock_data returns early when in backoff period."""
        # Arrange
        entry_id = "test_entry"
        backoff_coordinator.kmlocks = {entry_id: disconnected_lock}
        backoff_coordinator.get_lock_by_config_entry_id = AsyncMock(return_value=disconnected_lock)
        mock_connect = AsyncMock()
        backoff_coordinator._connect_and_update_lock = mock_connect

        # Set a backoff time far in the future
        backoff_coordinator._next_retry_time[entry_id] = dt.now().astimezone() + timedelta(hours=1)

        # Act
        await backoff_coordinator._update_lock_data(entry_id)

        # Assert — _connect_and_update_lock should NOT have been called
        mock_connect.assert_not_called()

    async def test_retries_after_backoff_expires(self, backoff_coordinator, disconnected_lock):
        """Test _update_lock_data retries when backoff period has expired."""
        # Arrange
        entry_id = "test_entry"
        backoff_coordinator.kmlocks = {entry_id: disconnected_lock}
        backoff_coordinator.get_lock_by_config_entry_id = AsyncMock(return_value=disconnected_lock)
        mock_connect = AsyncMock()
        backoff_coordinator._connect_and_update_lock = mock_connect

        # Set backoff in the past
        backoff_coordinator._next_retry_time[entry_id] = dt.now().astimezone() - timedelta(
            seconds=1,
        )

        # Act
        await backoff_coordinator._update_lock_data(entry_id)

        # Assert — _connect_and_update_lock SHOULD have been called
        mock_connect.assert_called_once()

    async def test_resets_counters_on_success(self, backoff_coordinator, connected_lock):
        """Test failure and backoff counters reset after successful connection."""
        # Arrange
        entry_id = "test_entry"
        backoff_coordinator.kmlocks = {entry_id: connected_lock}
        backoff_coordinator.get_lock_by_config_entry_id = AsyncMock(return_value=connected_lock)
        backoff_coordinator._connect_and_update_lock = AsyncMock()
        backoff_coordinator._update_code_slots = AsyncMock()

        # Simulate prior failures whose backoff has already expired
        backoff_coordinator._consecutive_failures[entry_id] = 5
        backoff_coordinator._next_retry_time[entry_id] = dt.now().astimezone() - timedelta(
            seconds=1,
        )

        # Act
        await backoff_coordinator._update_lock_data(entry_id)

        # Assert — counters should be cleared
        assert entry_id not in backoff_coordinator._consecutive_failures
        assert entry_id not in backoff_coordinator._next_retry_time

    async def test_backoff_caps_at_max(self, backoff_coordinator, disconnected_lock):
        """Test backoff duration does not exceed BACKOFF_MAX_SECONDS."""
        # Arrange
        entry_id = "test_entry"
        backoff_coordinator.kmlocks = {entry_id: disconnected_lock}
        backoff_coordinator.get_lock_by_config_entry_id = AsyncMock(return_value=disconnected_lock)
        backoff_coordinator._connect_and_update_lock = AsyncMock()

        # Simulate many prior failures (well past where 2^n would exceed max)
        backoff_coordinator._consecutive_failures[entry_id] = 50

        # Act
        await backoff_coordinator._update_lock_data(entry_id)

        # Assert — backoff should be capped at BACKOFF_MAX_SECONDS
        expected_max = dt.now().astimezone() + timedelta(seconds=BACKOFF_MAX_SECONDS + 1)
        assert backoff_coordinator._next_retry_time[entry_id] < expected_max

    async def test_pings_node_on_first_failure(self, backoff_coordinator, disconnected_lock):
        """Test that the coordinator pings the node on the first connection failure."""
        entry_id = "test_entry"
        disconnected_lock.provider = AsyncMock()
        disconnected_lock.provider.async_ping_node = AsyncMock(return_value=False)
        backoff_coordinator.kmlocks = {entry_id: disconnected_lock}
        backoff_coordinator.get_lock_by_config_entry_id = AsyncMock(return_value=disconnected_lock)
        backoff_coordinator._connect_and_update_lock = AsyncMock()

        await backoff_coordinator._update_lock_data(entry_id)

        disconnected_lock.provider.async_ping_node.assert_called_once()

    async def test_does_not_ping_on_subsequent_failures(
        self, backoff_coordinator, disconnected_lock
    ):
        """Test that ping only fires on the first failure, not on later ones."""
        entry_id = "test_entry"
        disconnected_lock.provider = AsyncMock()
        disconnected_lock.provider.async_ping_node = AsyncMock(return_value=False)
        backoff_coordinator.kmlocks = {entry_id: disconnected_lock}
        backoff_coordinator.get_lock_by_config_entry_id = AsyncMock(return_value=disconnected_lock)
        backoff_coordinator._connect_and_update_lock = AsyncMock()

        # First failure — should ping
        await backoff_coordinator._update_lock_data(entry_id)
        # Second failure — should not ping again
        await backoff_coordinator._update_lock_data(entry_id)

        disconnected_lock.provider.async_ping_node.assert_called_once()

    async def test_skips_invalid_lock(self, backoff_coordinator):
        """Test _update_lock_data returns early if lock not found."""
        entry_id = "invalid_entry"
        # Mock get_lock_by_config_entry_id to return None
        backoff_coordinator.get_lock_by_config_entry_id = AsyncMock(return_value=None)
        mock_connect = AsyncMock()
        backoff_coordinator._connect_and_update_lock = mock_connect

        await backoff_coordinator._update_lock_data(entry_id)

        mock_connect.assert_not_called()

    async def test_aborts_if_no_provider_after_connect(self, backoff_coordinator, connected_lock):
        """Test _update_lock_data returns early if provider is missing after successful connection."""
        entry_id = "test_entry"
        # The lock connected but provider is None
        connected_lock.provider = None
        backoff_coordinator.kmlocks = {entry_id: connected_lock}
        backoff_coordinator.get_lock_by_config_entry_id = AsyncMock(return_value=connected_lock)
        backoff_coordinator._connect_and_update_lock = AsyncMock()
        backoff_coordinator._update_code_slots = AsyncMock()

        await backoff_coordinator._update_lock_data(entry_id)

        backoff_coordinator._update_code_slots.assert_not_called()


class TestResetCodeSlot:
    """Test cases for reset_code_slot method."""

    @pytest.fixture
    def coordinator_with_lock(self, mock_hass):
        """Create a coordinator with a real KeymasterLock containing a code slot."""
        with patch.object(KeymasterCoordinator, "__init__", return_value=None):
            coordinator = KeymasterCoordinator(mock_hass)
            coordinator.hass = mock_hass
            coordinator.kmlocks = {}
            coordinator.clear_pin_from_lock = AsyncMock()
            coordinator.async_refresh = AsyncMock()

            lock = KeymasterLock(
                lock_name="Front Door",
                lock_entity_id="lock.front_door",
                keymaster_config_entry_id="entry_1",
            )
            lock.code_slots = {
                1: KeymasterCodeSlot(number=1, enabled=True, pin="1234"),
            }
            coordinator.kmlocks["entry_1"] = lock
            return coordinator

    async def test_reset_code_slot_replaces_slot(self, coordinator_with_lock):
        """Test that reset_code_slot creates a fresh disabled slot."""
        await coordinator_with_lock.reset_code_slot(
            config_entry_id="entry_1",
            code_slot_num=1,
        )

        slot = coordinator_with_lock.kmlocks["entry_1"].code_slots[1]
        assert slot.number == 1
        assert slot.enabled is False
        assert slot.pin is None
        assert slot.accesslimit_day_of_week is not None
        coordinator_with_lock.clear_pin_from_lock.assert_called_once()
        coordinator_with_lock.async_refresh.assert_called_once()

    async def test_reset_code_slot_direct_refreshes_once(self, coordinator_with_lock):
        """Test standalone reset_code_slot keeps the existing single refresh behavior."""
        await coordinator_with_lock.reset_code_slot(
            config_entry_id="entry_1",
            code_slot_num=1,
        )

        coordinator_with_lock.async_refresh.assert_called_once()

    async def test_reset_code_slot_standalone_clear_has_no_verify_budget(
        self,
        coordinator_with_lock,
    ):
        """Test standalone reset_code_slot does not create a shared verify budget."""
        seen_budgets: list[object | None] = []

        async def clear_pin_from_lock(
            *,
            config_entry_id: str,
            code_slot_num: int,
            override: bool = False,
        ) -> bool:
            seen_budgets.append(_active_verify_budget())
            return True

        coordinator_with_lock.clear_pin_from_lock = AsyncMock(side_effect=clear_pin_from_lock)

        await coordinator_with_lock.reset_code_slot(
            config_entry_id="entry_1",
            code_slot_num=1,
        )

        assert seen_budgets == [None]

    async def test_reset_code_slot_lock_not_found(self, coordinator_with_lock):
        """Test reset_code_slot with non-existent lock."""
        await coordinator_with_lock.reset_code_slot(
            config_entry_id="nonexistent",
            code_slot_num=1,
        )
        coordinator_with_lock.clear_pin_from_lock.assert_not_called()

    async def test_reset_code_slot_fires_reset_event(self, hass: HomeAssistant):
        """Test that reset_code_slot fires a bus event for event entity reset."""
        with patch.object(KeymasterCoordinator, "__init__", return_value=None):
            coordinator = KeymasterCoordinator(hass)
            coordinator.hass = hass
            coordinator.kmlocks = {}
            coordinator.clear_pin_from_lock = AsyncMock()
            coordinator.async_refresh = AsyncMock()

            lock = KeymasterLock(
                lock_name="Front Door",
                lock_entity_id="lock.front_door",
                keymaster_config_entry_id="entry_1",
            )
            lock.code_slots = {
                1: KeymasterCodeSlot(number=1, enabled=True, pin="1234"),
            }
            coordinator.kmlocks["entry_1"] = lock

        fired_events: list = []
        hass.bus.async_listen(
            "keymaster_code_slot_reset",
            fired_events.append,
        )

        await coordinator.reset_code_slot(
            config_entry_id="entry_1",
            code_slot_num=1,
        )
        await hass.async_block_till_done()

        assert len(fired_events) == 1
        assert fired_events[0].data["code_slot_num"] == 1
        assert fired_events[0].data["entity_id"] == "lock.front_door"

    async def test_reset_code_slot_defer_refresh_replaces_slot_and_fires_event(
        self,
        hass: HomeAssistant,
    ):
        """Test deferred reset_code_slot still replaces the slot and fires the reset event."""
        with patch.object(KeymasterCoordinator, "__init__", return_value=None):
            coordinator = KeymasterCoordinator(hass)
            coordinator.hass = hass
            coordinator.kmlocks = {}
            coordinator.clear_pin_from_lock = AsyncMock()
            coordinator.async_refresh = AsyncMock()

            lock = KeymasterLock(
                lock_name="Front Door",
                lock_entity_id="lock.front_door",
                keymaster_config_entry_id="entry_1",
            )
            lock.code_slots = {
                1: KeymasterCodeSlot(number=1, enabled=True, pin="1234"),
            }
            coordinator.kmlocks["entry_1"] = lock

        fired_events: list[Event] = []
        hass.bus.async_listen(
            EVENT_KEYMASTER_CODE_SLOT_RESET,
            fired_events.append,
        )

        await coordinator.reset_code_slot(
            config_entry_id="entry_1",
            code_slot_num=1,
            defer_refresh=True,
        )
        await hass.async_block_till_done()

        code_slots = coordinator.kmlocks["entry_1"].code_slots
        assert code_slots is not None
        slot = code_slots[1]
        assert slot.number == 1
        assert slot.enabled is False
        assert slot.pin is None
        assert slot.accesslimit_day_of_week is not None
        assert len(fired_events) == 1
        assert fired_events[0].data["code_slot_num"] == 1
        assert fired_events[0].data["entity_id"] == "lock.front_door"
        coordinator.clear_pin_from_lock.assert_called_once()
        coordinator.async_refresh.assert_not_called()

    async def test_reset_code_slot_slot_not_found(self, coordinator_with_lock):
        """Test reset_code_slot with non-existent code slot."""
        await coordinator_with_lock.reset_code_slot(
            config_entry_id="entry_1",
            code_slot_num=99,
        )
        coordinator_with_lock.clear_pin_from_lock.assert_not_called()

    async def test_reset_lock_shares_verify_budget_across_slot_loop(
        self,
        coordinator_with_lock,
    ):
        """Test reset_lock shares one verify budget across all slot clears."""
        lock = coordinator_with_lock.kmlocks["entry_1"]
        lock.code_slots = {
            slot_num: KeymasterCodeSlot(number=slot_num, enabled=True, pin=f"123{slot_num}")
            for slot_num in range(1, 4)
        }
        seen_budgets: list[object | None] = []

        async def clear_pin_from_lock(
            *,
            config_entry_id: str,
            code_slot_num: int,
            override: bool = False,
        ) -> bool:
            seen_budgets.append(_active_verify_budget())
            return True

        coordinator_with_lock.clear_pin_from_lock = AsyncMock(side_effect=clear_pin_from_lock)

        await coordinator_with_lock.reset_lock(config_entry_id="entry_1")

        assert len(seen_budgets) == 3
        assert all(budget is not None for budget in seen_budgets)
        assert {id(budget) for budget in seen_budgets} == {id(seen_budgets[0])}
        assert _active_verify_budget() is None

    async def test_reset_lock_refreshes_once_for_multiple_slots(self, coordinator_with_lock):
        """Test reset_lock collapses per-slot refreshes into one refresh."""
        lock = coordinator_with_lock.kmlocks["entry_1"]
        lock.code_slots = {
            slot_num: KeymasterCodeSlot(number=slot_num, enabled=True, pin=f"123{slot_num}")
            for slot_num in range(1, 4)
        }

        await coordinator_with_lock.reset_lock(config_entry_id="entry_1")

        assert coordinator_with_lock.clear_pin_from_lock.await_count == 3
        coordinator_with_lock.async_refresh.assert_called_once()


class TestUpdateSlotActiveState:
    """Test cases for update_slot_active_state method."""

    @pytest.fixture
    def coordinator_with_slot(self, mock_hass):
        """Create a coordinator with a lock and code slot for active state tests."""
        with patch.object(KeymasterCoordinator, "__init__", return_value=None):
            coordinator = KeymasterCoordinator(mock_hass)
            coordinator.hass = mock_hass
            coordinator.kmlocks = {}
            coordinator._initial_setup_done_event = AsyncMock()
            coordinator._initial_setup_done_event.wait = AsyncMock()

            lock = KeymasterLock(
                lock_name="Front Door",
                lock_entity_id="lock.front_door",
                keymaster_config_entry_id="entry_1",
            )
            lock.code_slots = {
                1: KeymasterCodeSlot(number=1, enabled=True, pin="1234"),
            }
            coordinator.kmlocks["entry_1"] = lock
            return coordinator

    async def test_update_slot_active_state_success(self, coordinator_with_slot):
        """Test successful update of a slot's active state."""
        result = await coordinator_with_slot.update_slot_active_state(
            config_entry_id="entry_1",
            code_slot_num=1,
        )
        assert result is True

    async def test_update_slot_active_state_lock_not_found(self, coordinator_with_slot):
        """Test update_slot_active_state with non-existent lock."""
        result = await coordinator_with_slot.update_slot_active_state(
            config_entry_id="nonexistent",
            code_slot_num=1,
        )
        assert result is False

    async def test_update_slot_active_state_slot_not_found(self, coordinator_with_slot):
        """Test update_slot_active_state with non-existent code slot."""
        result = await coordinator_with_slot.update_slot_active_state(
            config_entry_id="entry_1",
            code_slot_num=99,
        )
        assert result is False


class TestUpdateChildCodeSlotsSync:
    """Test cases for _update_child_code_slots sync behavior."""

    @pytest.fixture
    def sync_coordinator(self, mock_hass):
        """Create a coordinator for child code slot sync tests."""
        with patch.object(KeymasterCoordinator, "__init__", return_value=None):
            coordinator = KeymasterCoordinator(mock_hass)
            coordinator.hass = mock_hass
            coordinator.kmlocks = {}
            coordinator._quick_refresh_entry_ids = set()
            coordinator.clear_pin_from_lock = AsyncMock()
            coordinator.set_pin_on_lock = AsyncMock()
            return coordinator

    async def test_update_child_code_slots_syncs_attributes(self, sync_coordinator):
        """Test that parent attributes are synced to child code slots."""
        parent_lock = KeymasterLock(
            lock_name="Parent",
            lock_entity_id="lock.parent",
            keymaster_config_entry_id="parent_entry",
        )
        parent_lock.code_slots = {
            1: KeymasterCodeSlot(number=1, enabled=True, pin="5678", name="Guest"),
        }

        child_lock = KeymasterLock(
            lock_name="Child",
            lock_entity_id="lock.child",
            keymaster_config_entry_id="child_entry",
        )
        child_lock.code_slots = {
            1: KeymasterCodeSlot(number=1, enabled=False, pin=None, name="Old Name"),
        }

        await sync_coordinator._update_child_code_slots(parent_lock, child_lock)

        assert child_lock.code_slots[1].enabled is True
        assert child_lock.code_slots[1].name == "Guest"

    async def test_update_child_code_slots_no_parent_slots(self, sync_coordinator):
        """Test early return when parent has no code slots."""
        parent_lock = KeymasterLock(
            lock_name="Parent",
            lock_entity_id="lock.parent",
            keymaster_config_entry_id="parent_entry",
        )
        parent_lock.code_slots = None

        child_lock = KeymasterLock(
            lock_name="Child",
            lock_entity_id="lock.child",
            keymaster_config_entry_id="child_entry",
        )
        child_lock.code_slots = {
            1: KeymasterCodeSlot(number=1, enabled=True),
        }

        await sync_coordinator._update_child_code_slots(parent_lock, child_lock)
        sync_coordinator.clear_pin_from_lock.assert_not_called()

    async def test_update_child_code_slots_respects_override(self, sync_coordinator):
        """Test that child slots with override_parent are not synced."""
        parent_lock = KeymasterLock(
            lock_name="Parent",
            lock_entity_id="lock.parent",
            keymaster_config_entry_id="parent_entry",
        )
        parent_lock.code_slots = {
            1: KeymasterCodeSlot(number=1, enabled=True, pin="5678"),
        }

        child_lock = KeymasterLock(
            lock_name="Child",
            lock_entity_id="lock.child",
            keymaster_config_entry_id="child_entry",
        )
        child_lock.code_slots = {
            1: KeymasterCodeSlot(
                number=1,
                enabled=False,
                pin=None,
                override_parent=True,
            ),
        }

        await sync_coordinator._update_child_code_slots(parent_lock, child_lock)

        assert child_lock.code_slots[1].enabled is False
        sync_coordinator.clear_pin_from_lock.assert_not_called()
        sync_coordinator.set_pin_on_lock.assert_not_called()


class TestSyncUsercodeRefreshMasked:
    """Test cases for _sync_usercode masked code refresh logic (issue #589)."""

    @pytest.fixture
    def sync_coordinator(self, mock_hass):
        """Create a coordinator wired for _sync_usercode tests."""
        with patch.object(KeymasterCoordinator, "__init__", return_value=None):
            coordinator = KeymasterCoordinator(mock_hass)
            coordinator.hass = mock_hass
            coordinator.kmlocks = {}
            coordinator.set_pin_on_lock = AsyncMock()
            coordinator.clear_pin_from_lock = AsyncMock()
            coordinator._quick_refresh_entry_ids = set()
            return coordinator

    @staticmethod
    def _make_lock(provider=None, code_slots=None):
        """Build a KeymasterLock with optional provider and code_slots."""
        lock = KeymasterLock(
            lock_name="Test Lock",
            lock_entity_id="lock.test",
            keymaster_config_entry_id="entry_1",
        )
        lock.provider = provider
        if code_slots is not None:
            lock.code_slots = code_slots
        return lock

    async def test_refresh_returns_real_code(self, sync_coordinator):
        """Refresh returns a real code → use the refreshed value."""
        provider = AsyncMock()
        provider.async_refresh_usercode.return_value = CodeSlot(
            slot_num=1, code="1234", in_use=True
        )
        km_slot = KeymasterCodeSlot(number=1, enabled=True, pin=None)
        lock = self._make_lock(provider=provider, code_slots={1: km_slot})
        # Incoming slot is masked
        usercode_slot = CodeSlot(slot_num=1, code="**********", in_use=True)

        await sync_coordinator._sync_usercode(lock, usercode_slot)

        provider.async_refresh_usercode.assert_awaited_once_with(1)
        # The real code should be imported into the slot
        assert km_slot.pin == "1234"

    async def test_refresh_still_masked_falls_back_to_local_pin(self, sync_coordinator):
        """Refresh still masked → fall back to the locally stored PIN."""
        provider = AsyncMock()
        provider.async_refresh_usercode.return_value = CodeSlot(
            slot_num=1, code="**********", in_use=True
        )
        km_slot = KeymasterCodeSlot(number=1, enabled=True, pin="5678")
        lock = self._make_lock(provider=provider, code_slots={1: km_slot})
        usercode_slot = CodeSlot(slot_num=1, code="**********", in_use=True)

        await sync_coordinator._sync_usercode(lock, usercode_slot)

        provider.async_refresh_usercode.assert_awaited_once_with(1)
        # Should keep local PIN, not replace with masked value
        assert km_slot.pin == "5678"

    async def test_refresh_still_masked_no_local_pin(self, sync_coordinator):
        """Refresh still masked, no local PIN → keep local PIN as None (masked/unknown)."""
        provider = AsyncMock()
        provider.async_refresh_usercode.return_value = CodeSlot(
            slot_num=1, code="**********", in_use=True
        )
        km_slot = KeymasterCodeSlot(number=1, enabled=True, pin=None)
        lock = self._make_lock(provider=provider, code_slots={1: km_slot})
        usercode_slot = CodeSlot(slot_num=1, code="**********", in_use=True)

        await sync_coordinator._sync_usercode(lock, usercode_slot)

        provider.async_refresh_usercode.assert_awaited_once_with(1)
        # No local PIN, so the original masked value persists; _sync_pin
        # sees a non-digit string and keeps local pin as None (synced).
        # The key assertion: pin is NOT set to the masked string.
        assert km_slot.pin is None

    async def test_refresh_returns_none_code_falls_back(self, sync_coordinator):
        """Refresh returns code=None → still masked, fall back to local PIN."""
        provider = AsyncMock()
        provider.async_refresh_usercode.return_value = CodeSlot(slot_num=1, code=None, in_use=True)
        km_slot = KeymasterCodeSlot(number=1, enabled=True, pin="9999")
        lock = self._make_lock(provider=provider, code_slots={1: km_slot})
        usercode_slot = CodeSlot(slot_num=1, code=None, in_use=True)

        await sync_coordinator._sync_usercode(lock, usercode_slot)

        provider.async_refresh_usercode.assert_awaited_once_with(1)
        assert km_slot.pin == "9999"

    async def test_no_provider_skips_refresh(self, sync_coordinator):
        """No provider available → skip refresh entirely."""
        km_slot = KeymasterCodeSlot(number=1, enabled=True, pin="5678")
        lock = self._make_lock(provider=None, code_slots={1: km_slot})
        usercode_slot = CodeSlot(slot_num=1, code="**********", in_use=True)

        await sync_coordinator._sync_usercode(lock, usercode_slot)

        # Without a provider, refresh should not be attempted.
        # The masked code goes through to _sync_pin which keeps local pin.
        assert km_slot.pin == "5678"

    async def test_refresh_returns_none_object(self, sync_coordinator):
        """Provider refresh returns None → use original values."""
        provider = AsyncMock()
        provider.async_refresh_usercode.return_value = None
        km_slot = KeymasterCodeSlot(number=1, enabled=True, pin="4321")
        lock = self._make_lock(provider=provider, code_slots={1: km_slot})
        usercode_slot = CodeSlot(slot_num=1, code="**********", in_use=True)

        await sync_coordinator._sync_usercode(lock, usercode_slot)

        provider.async_refresh_usercode.assert_awaited_once_with(1)
        # Refresh returned None, original masked code goes to _sync_pin
        # which treats the non-digit string as masked and keeps local pin.
        assert km_slot.pin == "4321"

    async def test_all_zeros_code_not_treated_as_masked(self, sync_coordinator):
        """All-zeros code is NOT treated as masked (could be a valid PIN)."""
        provider = AsyncMock()
        km_slot = KeymasterCodeSlot(number=1, enabled=True, pin="2468")
        lock = self._make_lock(provider=provider, code_slots={1: km_slot})
        usercode_slot = CodeSlot(slot_num=1, code="0000000000", in_use=True)

        await sync_coordinator._sync_usercode(lock, usercode_slot)

        # "0000000000" is not a mask pattern; refresh should NOT be called
        provider.async_refresh_usercode.assert_not_awaited()
        # Slot defaults to DISCONNECTED synced state, so the mismatch check
        # (which requires SYNCED) is skipped and the lock code is accepted.
        assert km_slot.pin == "0000000000"

    async def test_subsequent_poll_skips_refresh(self, sync_coordinator):
        """After masked result recorded, subsequent polls skip the Z-Wave refresh."""
        provider = AsyncMock()
        provider.async_refresh_usercode.return_value = CodeSlot(
            slot_num=1, code="**********", in_use=True
        )
        km_slot = KeymasterCodeSlot(number=1, enabled=True, pin="5678")
        lock = self._make_lock(provider=provider, code_slots={1: km_slot})
        usercode_slot = CodeSlot(slot_num=1, code="**********", in_use=True)

        # First call: triggers refresh, records slot as masked
        await sync_coordinator._sync_usercode(lock, usercode_slot)
        provider.async_refresh_usercode.assert_awaited_once_with(1)
        assert 1 in lock.masked_code_slots

        # Second call: should NOT call refresh again
        provider.async_refresh_usercode.reset_mock()
        await sync_coordinator._sync_usercode(lock, usercode_slot)
        provider.async_refresh_usercode.assert_not_awaited()
        # Local PIN should still be intact
        assert km_slot.pin == "5678"
        assert km_slot.lock_in_use is True
        assert km_slot.pin_unreadable is True

    async def test_masked_slot_clears_flags_when_slot_becomes_free(self, sync_coordinator):
        """When a masked slot transitions to in_use=False, flags and masked_code_slots clear."""
        provider = AsyncMock()
        provider.async_refresh_usercode.return_value = CodeSlot(slot_num=1, code=None, in_use=True)
        km_slot = KeymasterCodeSlot(number=1, enabled=True, pin=None)
        lock = self._make_lock(provider=provider, code_slots={1: km_slot})

        # Occupied with unreadable PIN
        await sync_coordinator._sync_usercode(lock, CodeSlot(slot_num=1, code=None, in_use=True))
        assert 1 in lock.masked_code_slots
        assert km_slot.lock_in_use is True
        assert km_slot.pin_unreadable is True

        # Later becomes free
        await sync_coordinator._sync_usercode(lock, CodeSlot(slot_num=1, code=None, in_use=False))
        assert 1 not in lock.masked_code_slots
        assert km_slot.lock_in_use is False
        assert km_slot.pin_unreadable is False

    async def test_refresh_revealing_readable_pin_clears_pin_unreadable(self, sync_coordinator):
        """When refresh returns a readable PIN, pin_unreadable is False and slot is unmasked."""
        provider = AsyncMock()
        provider.async_refresh_usercode.return_value = CodeSlot(
            slot_num=1, code="4321", in_use=True
        )
        km_slot = KeymasterCodeSlot(number=1, enabled=True, pin=None)
        lock = self._make_lock(provider=provider, code_slots={1: km_slot})

        await sync_coordinator._sync_usercode(lock, CodeSlot(slot_num=1, code="****", in_use=True))
        assert 1 not in lock.masked_code_slots
        assert km_slot.lock_in_use is True
        assert km_slot.pin_unreadable is False

    async def test_readable_slot_sets_lock_in_use_and_clears_masked(self, sync_coordinator):
        """Readable occupied slot sets lock_in_use=True, pin_unreadable=False."""
        provider = AsyncMock()
        km_slot = KeymasterCodeSlot(number=1, enabled=True, pin="1234")
        lock = self._make_lock(provider=provider, code_slots={1: km_slot})
        lock.masked_code_slots.add(1)

        await sync_coordinator._sync_usercode(lock, CodeSlot(slot_num=1, code="1234", in_use=True))
        assert 1 not in lock.masked_code_slots
        assert km_slot.lock_in_use is True
        assert km_slot.pin_unreadable is False

    async def test_clear_pin_from_lock_resets_occupancy_and_masked_state(self, hass: HomeAssistant):
        """Clearing a PIN resets lock_in_use, pin_unreadable, and masked_code_slots."""
        coordinator = KeymasterCoordinator(hass)
        coordinator._initial_setup_done_event.set()
        provider = AsyncMock()
        provider.async_clear_usercode.return_value = True
        km_slot = KeymasterCodeSlot(number=1, enabled=True, pin="1234")
        km_slot.lock_in_use = True
        km_slot.pin_unreadable = True
        lock = self._make_lock(provider=provider, code_slots={1: km_slot})
        lock.masked_code_slots.add(1)
        coordinator.kmlocks[lock.keymaster_config_entry_id] = lock

        result = await coordinator.clear_pin_from_lock(lock.keymaster_config_entry_id, 1)
        assert result is True
        assert 1 not in lock.masked_code_slots
        assert km_slot.lock_in_use is None
        assert km_slot.pin_unreadable is False

    async def test_valid_pin_1111_not_treated_as_masked(self, sync_coordinator):
        """A real PIN like '1111' is not mistaken for a masked code."""
        provider = AsyncMock()
        km_slot = KeymasterCodeSlot(number=1, enabled=True, pin="1111")
        lock = self._make_lock(provider=provider, code_slots={1: km_slot})
        usercode_slot = CodeSlot(slot_num=1, code="1111", in_use=True)

        await sync_coordinator._sync_usercode(lock, usercode_slot)

        # '1111' is not a mask pattern, so refresh should NOT be called
        provider.async_refresh_usercode.assert_not_awaited()
        assert km_slot.pin == "1111"

    async def test_valid_pin_0000_not_treated_as_masked(self, sync_coordinator):
        """A real PIN like '0000' is not mistaken for a masked code."""
        provider = AsyncMock()
        km_slot = KeymasterCodeSlot(number=1, enabled=True, pin="0000")
        lock = self._make_lock(provider=provider, code_slots={1: km_slot})
        usercode_slot = CodeSlot(slot_num=1, code="0000", in_use=True)

        await sync_coordinator._sync_usercode(lock, usercode_slot)

        # '0000' is not a mask pattern, so refresh should NOT be called
        provider.async_refresh_usercode.assert_not_awaited()
        assert km_slot.pin == "0000"

    async def test_refresh_reveals_slot_empty(self, sync_coordinator):
        """Refresh returns in_use=False → slot treated as empty, PIN re-pushed."""
        provider = AsyncMock()
        provider.async_refresh_usercode.return_value = CodeSlot(slot_num=1, code=None, in_use=False)
        km_slot = KeymasterCodeSlot(number=1, enabled=True, pin="5678")
        lock = self._make_lock(provider=provider, code_slots={1: km_slot})
        usercode_slot = CodeSlot(slot_num=1, code="**********", in_use=True)

        await sync_coordinator._sync_usercode(lock, usercode_slot)

        provider.async_refresh_usercode.assert_awaited_once_with(1)
        # Refresh says slot empty → local PIN fallback skipped → _sync_pin
        # sees empty code and re-pushes the local PIN to the lock.
        sync_coordinator.set_pin_on_lock.assert_awaited_once()
        assert km_slot.pin == "5678"

    async def test_skip_pin_reads_skips_provider_reads(self, sync_coordinator):
        """When skip_pin_reads is enabled, _update_lock_data and _sync_usercode skip provider."""
        provider = AsyncMock()
        provider.async_get_usercodes = AsyncMock()
        provider.async_refresh_usercode = AsyncMock()
        km_slot = KeymasterCodeSlot(number=1, enabled=True, pin="1234")
        disabled_slot = KeymasterCodeSlot(number=2, enabled=False, active=True, pin="5678")
        lock = self._make_lock(
            provider=provider,
            code_slots={1: km_slot, 2: disabled_slot},
        )
        lock.keymaster_config_entry_id = "entry_skip"
        lock.connected = True
        mock_entry = Mock()
        mock_entry.data = {"skip_pin_reads": True}
        sync_coordinator.hass.config_entries.async_get_entry = Mock(return_value=mock_entry)
        sync_coordinator.kmlocks = {"entry_skip": lock}
        sync_coordinator._next_retry_time = {}
        sync_coordinator._consecutive_failures = {}
        sync_coordinator.get_lock_by_config_entry_id = AsyncMock(return_value=lock)
        sync_coordinator._connect_and_update_lock = AsyncMock()
        sync_coordinator._update_code_slots = AsyncMock()

        await sync_coordinator._update_lock_data("entry_skip")
        provider.async_get_usercodes.assert_not_awaited()
        sync_coordinator._update_code_slots.assert_awaited_once()
        passed_usercodes = sync_coordinator._update_code_slots.call_args.kwargs["usercodes"]
        assert passed_usercodes == [
            CodeSlot(slot_num=1, code="1234", in_use=True),
            CodeSlot(slot_num=2, code=None, in_use=False),
        ]
        for _ in range(2):
            await sync_coordinator._sync_usercode(lock, passed_usercodes[1])
        sync_coordinator.clear_pin_from_lock.assert_not_awaited()

        await sync_coordinator._sync_usercode(
            lock, CodeSlot(slot_num=1, code="**********", in_use=True)
        )
        provider.async_refresh_usercode.assert_not_awaited()


async def test_async_shutdown(hass: HomeAssistant) -> None:
    """Test that async_shutdown cancels pending timers."""
    coordinator = KeymasterCoordinator(hass)

    mock_cancel_quick = Mock()
    mock_cancel_debounced = Mock()

    coordinator._cancel_quick_refresh = {"entry_1": mock_cancel_quick}
    coordinator._cancel_debounced_refresh = {"entry_1": mock_cancel_debounced}

    await coordinator.async_shutdown()

    mock_cancel_quick.assert_called_once()
    mock_cancel_debounced.assert_called_once()

    assert coordinator._cancel_quick_refresh == {}
    assert coordinator._cancel_debounced_refresh == {}


async def test_failed_refresh_deferred_notify_preserves_failure_state(
    hass: HomeAssistant,
) -> None:
    """Test failed refresh state survives deferred per-lock notifications."""
    coordinator = KeymasterCoordinator(hass)
    coordinator._initial_setup_done_event.set()
    coordinator.kmlocks["entry_1"] = KeymasterLock(
        lock_name="test",
        lock_entity_id="lock.test",
        keymaster_config_entry_id="entry_1",
    )
    lock_coordinator = coordinator.async_get_lock_coordinator("entry_1")
    refresh_error = RuntimeError("refresh failed")
    coordinator._async_update_data = AsyncMock(side_effect=refresh_error)
    listener_update_success: list[bool] = []

    def record_listener_state() -> None:
        listener_update_success.append(lock_coordinator.last_update_success)

    listener = Mock(side_effect=record_listener_state)
    lock_coordinator.async_add_listener(listener)
    entity = CoordinatorEntity(lock_coordinator)

    await coordinator.async_refresh()

    listener.assert_not_called()
    assert coordinator.last_update_success is False
    assert coordinator.last_exception is refresh_error

    coordinator.async_schedule_keymaster_notifications(["entry_1"])
    await hass.async_block_till_done()

    listener.assert_called_once()
    assert listener_update_success == [False]
    assert coordinator.last_update_success is False
    assert coordinator.last_exception is refresh_error
    assert entity.available is False

    listener.reset_mock()
    listener_update_success.clear()
    coordinator.kmlocks["entry_2"] = KeymasterLock(
        lock_name="test2",
        lock_entity_id="lock.test2",
        keymaster_config_entry_id="entry_2",
    )
    coordinator.async_schedule_all_lock_notifications()
    await hass.async_block_till_done()

    listener.assert_called_once()
    assert listener_update_success == [False]
    assert coordinator.last_update_success is False
    assert coordinator.last_exception is refresh_error
    assert entity.available is False

    listener.reset_mock()
    listener_update_success.clear()
    coordinator._async_update_data = AsyncMock(return_value=dict(coordinator.kmlocks))
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    listener.assert_called_once()
    assert listener_update_success == [True]
    assert coordinator.last_update_success is True
    assert entity.available is True

    await coordinator.async_shutdown()


async def test_cancel_pending_notifications_prevents_deferred_flush(
    hass: HomeAssistant,
) -> None:
    """Test unload cancellation clears pending all-lock notification fan-out."""
    coordinator = KeymasterCoordinator(hass)
    coordinator.kmlocks["entry_1"] = KeymasterLock(
        lock_name="test",
        lock_entity_id="lock.test",
        keymaster_config_entry_id="entry_1",
    )
    listener = Mock()
    coordinator.async_get_lock_coordinator("entry_1").async_add_listener(listener)

    coordinator.async_schedule_all_lock_notifications()
    pending_handle = coordinator._notify_handle

    assert pending_handle is not None
    assert not pending_handle.cancelled()
    assert coordinator._pending_notify_all_entry_ids

    coordinator.async_cancel_pending_notifications()

    assert pending_handle.cancelled()
    assert coordinator._notify_handle is None
    assert not coordinator._pending_notify_all_entry_ids
    assert not coordinator._pending_notify_entry_ids
    assert not coordinator._pending_failed_refresh

    await hass.async_block_till_done()

    listener.assert_not_called()
    await coordinator.async_shutdown()


async def test_schedule_all_lock_notification_noops_while_shutting_down(
    hass: HomeAssistant,
) -> None:
    """Test local notification scheduling is ignored during shutdown."""
    coordinator = KeymasterCoordinator(hass)
    coordinator._deferred_notifications_shutting_down = True

    coordinator.async_schedule_all_lock_notifications()

    assert coordinator._notify_handle is None
    assert not coordinator._pending_notify_all_entry_ids
    assert coordinator.data is None

    await coordinator.async_shutdown()


async def test_refresh_notification_noops_while_shutting_down(hass: HomeAssistant) -> None:
    """Test refresh-completion notification scheduling is ignored during shutdown."""
    coordinator = KeymasterCoordinator(hass)
    coordinator._defer_refresh_listener_updates = True
    coordinator._deferred_notifications_shutting_down = True

    coordinator.async_update_listeners()

    assert coordinator._notify_handle is None
    assert not coordinator._pending_notify_all_entry_ids

    await coordinator.async_shutdown()


async def test_schedule_pending_keymaster_notification_noops_during_refresh_deferral(
    hass: HomeAssistant,
) -> None:
    """Test pending flush scheduling waits until refresh deferral ends."""
    coordinator = KeymasterCoordinator(hass)
    coordinator._defer_refresh_listener_updates = True

    coordinator._schedule_pending_keymaster_notifications()

    assert coordinator._notify_handle is None

    await coordinator.async_shutdown()


async def test_schedule_pending_keymaster_notification_creates_handle_when_not_deferring(
    hass: HomeAssistant,
) -> None:
    """Test pending flush scheduling creates a handle outside refresh deferral."""
    coordinator = KeymasterCoordinator(hass)

    coordinator._schedule_pending_keymaster_notifications()

    assert coordinator._notify_handle is not None

    await coordinator.async_shutdown()


async def test_flush_pending_keymaster_notifications_noops_without_pending(
    hass: HomeAssistant,
) -> None:
    """Test deferred flush exits when no per-lock notification is pending."""
    coordinator = KeymasterCoordinator(hass)
    listener = Mock()
    coordinator.async_get_lock_coordinator("entry_1").async_add_listener(listener)

    coordinator._flush_pending_keymaster_notifications()

    listener.assert_not_called()
    assert coordinator._notify_handle is None

    await coordinator.async_shutdown()


async def test_flush_pending_keymaster_notifications_noops_while_shutting_down(
    hass: HomeAssistant,
) -> None:
    """Test deferred flush exits when shutdown starts before the callback runs."""
    coordinator = KeymasterCoordinator(hass)
    coordinator.kmlocks["entry_1"] = KeymasterLock(
        lock_name="test",
        lock_entity_id="lock.test",
        keymaster_config_entry_id="entry_1",
    )
    listener = Mock()
    coordinator.async_get_lock_coordinator("entry_1").async_add_listener(listener)
    coordinator._pending_notify_entry_ids = {"entry_1"}
    coordinator._deferred_notifications_shutting_down = True

    coordinator._flush_pending_keymaster_notifications()

    listener.assert_not_called()
    assert coordinator._pending_notify_entry_ids == {"entry_1"}
    assert coordinator._notify_handle is None

    await coordinator.async_shutdown()


async def test_flush_pending_keymaster_notifications_waits_during_refresh_deferral(
    hass: HomeAssistant,
) -> None:
    """Test deferred flush preserves pending state while refresh defers fan-out."""
    coordinator = KeymasterCoordinator(hass)
    coordinator.kmlocks["entry_1"] = KeymasterLock(
        lock_name="test",
        lock_entity_id="lock.test",
        keymaster_config_entry_id="entry_1",
    )
    listener = Mock()
    coordinator.async_get_lock_coordinator("entry_1").async_add_listener(listener)
    coordinator._pending_notify_entry_ids = {"entry_1"}
    coordinator._deferred_notifications_shutting_down = False
    coordinator._defer_refresh_listener_updates = True

    coordinator._flush_pending_keymaster_notifications()

    listener.assert_not_called()
    assert coordinator._pending_notify_entry_ids == {"entry_1"}
    assert coordinator._notify_handle is None

    coordinator._defer_refresh_listener_updates = False
    coordinator._flush_pending_keymaster_notifications()

    listener.assert_called_once()
    assert not coordinator._pending_notify_entry_ids

    await coordinator.async_shutdown()


async def test_refresh_finally_reschedules_pending_keymaster_notification(
    hass: HomeAssistant,
) -> None:
    """Test refresh finally schedules pending notification when no handle exists."""
    coordinator = KeymasterCoordinator(hass)
    coordinator._initial_setup_done_event.set()
    coordinator.always_update = False
    coordinator.data = {}
    coordinator._async_update_data = AsyncMock(return_value=coordinator.data)
    coordinator.kmlocks["entry_1"] = KeymasterLock(
        lock_name="test",
        lock_entity_id="lock.test",
        keymaster_config_entry_id="entry_1",
    )
    listener = Mock()
    coordinator.async_get_lock_coordinator("entry_1").async_add_listener(listener)
    coordinator._pending_notify_entry_ids = {"entry_1"}

    await coordinator.async_refresh()

    assert coordinator._notify_handle is not None
    listener.assert_not_called()

    await hass.async_block_till_done()

    listener.assert_called_once()
    assert not coordinator._pending_notify_entry_ids

    await coordinator.async_shutdown()


async def test_delete_lock_pending_delete(hass: HomeAssistant) -> None:
    """Test that delete_lock_by_config_entry_id returns early if already pending delete."""
    coordinator = KeymasterCoordinator(hass)
    lock = KeymasterLock(
        lock_name="test",
        lock_entity_id="lock.test",
        keymaster_config_entry_id="entry_1",
    )
    coordinator.kmlocks["entry_1"] = lock
    coordinator._initial_setup_done_event.set()

    with patch("custom_components.keymaster.coordinator.async_call_later") as mock_call_later:
        await coordinator.delete_lock_by_config_entry_id("entry_1")
        assert lock.pending_delete
        assert mock_call_later.call_count == 1

        # Second call should return early
        await coordinator.delete_lock_by_config_entry_id("entry_1")
        assert mock_call_later.call_count == 1


@pytest.mark.parametrize(
    "method_to_fail",
    [
        "_async_load_data",
        "_rebuild_lock_relationships",
        "_setup_timers",
    ],
)
async def test_async_setup_exception_sets_event(hass: HomeAssistant, method_to_fail: str) -> None:
    """Test that _async_setup sets the initial setup done event even if an error is encountered."""
    coordinator = KeymasterCoordinator(hass)
    lock = KeymasterLock(
        lock_name="test_lock",
        lock_entity_id="lock.test_lock",
        keymaster_config_entry_id="entry_1",
    )
    with (
        patch.object(coordinator, "_async_load_data", return_value={"entry_1": lock}),
        patch.object(coordinator, "_rebuild_lock_relationships", new_callable=AsyncMock),
        patch.object(coordinator, "_update_door_and_lock_state", new_callable=AsyncMock),
        patch.object(coordinator, "_setup_timers", new_callable=AsyncMock),
        patch.object(coordinator, "_update_listeners", new_callable=AsyncMock),
        patch.object(coordinator, "_verify_lock_configuration", new_callable=AsyncMock),
        patch.object(coordinator, method_to_fail, side_effect=RuntimeError("Test error")),
    ):
        with pytest.raises(RuntimeError):
            await coordinator._async_setup()
        assert coordinator._initial_setup_done_event.is_set()


async def test_async_setup_success(hass: HomeAssistant) -> None:
    """Test that _async_setup runs successfully and sets the event."""
    coordinator = KeymasterCoordinator(hass)
    lock = KeymasterLock(
        lock_name="test_lock",
        lock_entity_id="lock.test_lock",
        keymaster_config_entry_id="entry_1",
    )

    # Invariants verification: setup steps must run before the event is set;
    # verify_lock_configuration (post-setup) must run after the event is set.
    async def mock_rebuild_side_effect():
        assert not coordinator._initial_setup_done_event.is_set()

    async def mock_verify_side_effect():
        assert coordinator._initial_setup_done_event.is_set()

    with (
        patch.object(coordinator, "_async_load_data", return_value={"entry_1": lock}),
        patch.object(
            coordinator,
            "_rebuild_lock_relationships",
            new_callable=AsyncMock,
            side_effect=mock_rebuild_side_effect,
        ) as mock_rebuild,
        patch.object(
            coordinator, "_update_door_and_lock_state", new_callable=AsyncMock
        ) as mock_update_state,
        patch.object(coordinator, "_setup_timers", new_callable=AsyncMock) as mock_setup_timers,
        patch.object(
            coordinator, "_update_listeners", new_callable=AsyncMock
        ) as mock_update_listeners,
        patch.object(
            coordinator,
            "_verify_lock_configuration",
            new_callable=AsyncMock,
            side_effect=mock_verify_side_effect,
        ) as mock_verify_config,
    ):
        await coordinator._async_setup()

        mock_rebuild.assert_called_once()
        mock_update_state.assert_called_once()
        mock_setup_timers.assert_called_once()
        mock_update_listeners.assert_called_once_with(lock)
        mock_verify_config.assert_called_once()
        assert coordinator._initial_setup_done_event.is_set()


async def test_unsubscribe_listeners_edge_cases(hass: HomeAssistant) -> None:
    """Test edge cases in _unsubscribe_listeners."""
    # Case 1: listeners attribute is absent
    lock_no_attr = KeymasterLock(
        lock_name="test_lock",
        lock_entity_id="lock.test_lock",
        keymaster_config_entry_id="entry_1",
    )
    if hasattr(lock_no_attr, "listeners"):
        delattr(lock_no_attr, "listeners")

    await KeymasterCoordinator._unsubscribe_listeners(lock_no_attr)
    assert lock_no_attr.listeners == []

    # Case 2: listeners attribute is None
    lock_none_listeners = KeymasterLock(
        lock_name="test_lock",
        lock_entity_id="lock.test_lock",
        keymaster_config_entry_id="entry_1",
    )
    lock_none_listeners.listeners = None  # type: ignore[assignment]

    await KeymasterCoordinator._unsubscribe_listeners(lock_none_listeners)
    assert lock_none_listeners.listeners == []

    # Case 3: one listener raises an exception
    lock_with_exceptions = KeymasterLock(
        lock_name="test_lock",
        lock_entity_id="lock.test_lock",
        keymaster_config_entry_id="entry_1",
    )
    mock_unsub_success = Mock()
    mock_unsub_fail = Mock(side_effect=RuntimeError("Unsubscribe failed"))
    lock_with_exceptions.listeners = [mock_unsub_success, mock_unsub_fail]

    await KeymasterCoordinator._unsubscribe_listeners(lock_with_exceptions)
    mock_unsub_success.assert_called_once()
    mock_unsub_fail.assert_called_once()
    assert lock_with_exceptions.listeners == []


async def test_create_listeners_with_event(hass: HomeAssistant) -> None:
    """Test _create_listeners clears listeners list when called with an event."""
    coordinator = KeymasterCoordinator(hass)
    lock = KeymasterLock(
        lock_name="test_lock",
        lock_entity_id="lock.test_lock",
        keymaster_config_entry_id="entry_1",
    )
    mock_unsub = Mock()
    lock.listeners = [mock_unsub]

    # Call _create_listeners with a dummy event
    with (
        patch.object(coordinator, "_handle_door_state_change"),
        patch.object(coordinator, "_handle_lock_state_change"),
    ):
        await coordinator._create_listeners(lock, event=Event("homeassistant_started"))

    # The existing listeners in the list should be cleared out since event is not None
    assert mock_unsub not in lock.listeners


async def test_handle_lock_state_change_syncs_push_provider_lock_state(
    hass: HomeAssistant,
) -> None:
    """Test that _handle_lock_state_change syncs kmlock.lock_state for push providers."""
    coordinator = KeymasterCoordinator(hass)
    mock_provider = Mock()
    mock_provider.supports_push_updates = True

    kmlock = KeymasterLock(
        lock_name="Front Door",
        lock_entity_id="lock.front_door",
        keymaster_config_entry_id="entry_1",
        provider=mock_provider,
    )
    kmlock.lock_state = LockState.LOCKED
    coordinator.kmlocks["entry_1"] = kmlock

    event_data = {
        "entity_id": "lock.front_door",
        "old_state": Mock(state=LockState.LOCKED),
        "new_state": Mock(state=LockState.UNLOCKED),
    }
    event = Event("state_changed", data=event_data)

    await coordinator._handle_lock_state_change(kmlock, event)
    assert kmlock.lock_state == LockState.UNLOCKED
    assert coordinator._last_unlock_code_slot["entry_1"] == 0


@pytest.mark.parametrize(
    "provider_obj",
    [
        Mock(supports_push_updates=False),
        None,
    ],
)
async def test_handle_lock_state_change_non_push_provider_does_not_sync_state(
    hass: HomeAssistant, provider_obj: Any
) -> None:
    """Test that _handle_lock_state_change does not sync kmlock.lock_state for non-push providers."""
    coordinator = KeymasterCoordinator(hass)
    kmlock = KeymasterLock(
        lock_name="Front Door",
        lock_entity_id="lock.front_door",
        keymaster_config_entry_id="entry_1",
        provider=provider_obj,
    )
    kmlock.lock_state = LockState.LOCKED
    coordinator.kmlocks["entry_1"] = kmlock

    event_data = {
        "entity_id": "lock.front_door",
        "old_state": Mock(state=LockState.LOCKED),
        "new_state": Mock(state=LockState.UNLOCKED),
    }
    event = Event("state_changed", data=event_data)

    with patch.object(coordinator, "_lock_unlocked", new_callable=AsyncMock) as mock_unlocked:
        await coordinator._handle_lock_state_change(kmlock, event)
        mock_unlocked.assert_called_once_with(
            kmlock=kmlock,
            source="state_change",
            event_label="Manual Unlock",
        )
        # Lock state should remain LOCKED as it wasn't mutated by state_change for non-push provider
        assert kmlock.lock_state == LockState.LOCKED


async def test_state_change_before_provider_unlock_event_slot_0_fires_bus_and_notification(
    hass: HomeAssistant,
) -> None:
    """Test state change to UNLOCKED before provider slot 0 unlock event fires bus event & notification."""
    coordinator = KeymasterCoordinator(hass)
    mock_provider = Mock()
    mock_provider.supports_push_updates = True

    kmlock = KeymasterLock(
        lock_name="Front Door",
        lock_entity_id="lock.front_door",
        keymaster_config_entry_id="entry_1",
        notify_script_name="notify_front_door",
        lock_notifications=True,
        provider=mock_provider,
    )
    kmlock.lock_state = LockState.LOCKED
    coordinator.kmlocks["entry_1"] = kmlock
    hass.states.async_set("lock.front_door", LockState.LOCKED)

    bus_events: list[dict[str, Any]] = []

    @callback
    def _listen_bus(event: Event) -> None:
        bus_events.append(dict(event.data))

    hass.bus.async_listen(EVENT_KEYMASTER_LOCK_STATE_CHANGED, _listen_bus)

    # 1. State change event to UNLOCKED lands first
    hass.states.async_set("lock.front_door", LockState.UNLOCKED)
    event_data = {
        "entity_id": "lock.front_door",
        "old_state": Mock(state=LockState.LOCKED),
        "new_state": Mock(state=LockState.UNLOCKED),
    }
    await coordinator._handle_lock_state_change(kmlock, Event("state_changed", data=event_data))
    assert kmlock.lock_state == LockState.UNLOCKED

    # 2. Provider event with slot 0 arrives next
    with patch(
        "custom_components.keymaster.coordinator.send_manual_notification", new_callable=AsyncMock
    ) as mock_notify:
        await coordinator._handle_provider_lock_event(
            kmlock=kmlock,
            code_slot_num=0,
            event_label="Manual Unlock",
            action_code=2,
        )

        mock_notify.assert_called_once_with(
            hass=hass,
            script_name="notify_front_door",
            title="Front Door",
            message="Manual Unlock",
        )
        await hass.async_block_till_done()
        assert len(bus_events) == 1
        assert bus_events[0]["state"] == LockState.UNLOCKED
        assert bus_events[0]["action_code"] == 2
        assert bus_events[0]["action_text"] == "Manual Unlock"
        assert bus_events[0]["code_slot_num"] == 0


async def test_state_change_before_provider_unlock_event_slot_gt_0_decrements_access_limit(
    hass: HomeAssistant,
) -> None:
    """Test state change to UNLOCKED before provider slot > 0 unlock event decrements access limit count."""
    coordinator = KeymasterCoordinator(hass)
    mock_provider = Mock()
    mock_provider.supports_push_updates = True

    code_slot = KeymasterCodeSlot(number=3, name="Guest", pin="1234")
    code_slot.accesslimit_count_enabled = True
    code_slot.accesslimit_count = 5

    kmlock = KeymasterLock(
        lock_name="Front Door",
        lock_entity_id="lock.front_door",
        keymaster_config_entry_id="entry_1",
        notify_script_name="notify_front_door",
        code_slots={3: code_slot},
        provider=mock_provider,
    )
    kmlock.lock_state = LockState.LOCKED
    coordinator.kmlocks["entry_1"] = kmlock
    hass.states.async_set("lock.front_door", LockState.LOCKED)

    # 1. State change event to UNLOCKED lands first
    hass.states.async_set("lock.front_door", LockState.UNLOCKED)
    event_data = {
        "entity_id": "lock.front_door",
        "old_state": Mock(state=LockState.LOCKED),
        "new_state": Mock(state=LockState.UNLOCKED),
    }
    await coordinator._handle_lock_state_change(kmlock, Event("state_changed", data=event_data))

    # 2. Provider event with slot 3 arrives next
    await coordinator._handle_provider_lock_event(
        kmlock=kmlock,
        code_slot_num=3,
        event_label="Keypad Unlock",
        action_code=1,
    )

    assert code_slot.accesslimit_count == 4


async def test_state_change_before_provider_lock_event_fires_bus_notification_and_dismisses_autolock(
    hass: HomeAssistant,
) -> None:
    """Test state change to LOCKED before provider lock event fires bus event, notification, and dismisses persistent autolock notifications."""
    coordinator = KeymasterCoordinator(hass)
    mock_provider = Mock()
    mock_provider.supports_push_updates = True

    kmlock = KeymasterLock(
        lock_name="Front Door",
        lock_entity_id="lock.front_door",
        keymaster_config_entry_id="entry_1",
        notify_script_name="notify_front_door",
        lock_notifications=True,
        provider=mock_provider,
    )
    kmlock.lock_state = LockState.UNLOCKED
    coordinator.kmlocks["entry_1"] = kmlock
    hass.states.async_set("lock.front_door", LockState.UNLOCKED)

    bus_events: list[dict[str, Any]] = []

    @callback
    def _listen_bus(event: Event) -> None:
        bus_events.append(dict(event.data))

    hass.bus.async_listen(EVENT_KEYMASTER_LOCK_STATE_CHANGED, _listen_bus)

    # 1. State change event to LOCKED lands first
    hass.states.async_set("lock.front_door", LockState.LOCKED)
    event_data = {
        "entity_id": "lock.front_door",
        "old_state": Mock(state=LockState.UNLOCKED),
        "new_state": Mock(state=LockState.LOCKED),
    }
    await coordinator._handle_lock_state_change(kmlock, Event("state_changed", data=event_data))
    assert kmlock.lock_state == LockState.LOCKED

    # 2. Provider event with Keypad Lock arrives next
    with (
        patch(
            "custom_components.keymaster.coordinator.send_manual_notification",
            new_callable=AsyncMock,
        ) as mock_notify,
        patch(
            "custom_components.keymaster.coordinator.dismiss_persistent_notification",
            new_callable=AsyncMock,
        ) as mock_dismiss,
    ):
        await coordinator._handle_provider_lock_event(
            kmlock=kmlock,
            code_slot_num=0,
            event_label="Keypad Lock",
            action_code=6,
        )

        mock_notify.assert_called_once_with(
            hass=hass,
            script_name="notify_front_door",
            title="Front Door",
            message="Keypad Lock",
        )
        assert mock_dismiss.call_count == 3
        await hass.async_block_till_done()
        assert len(bus_events) == 1
        assert bus_events[0]["state"] == LockState.LOCKED
        assert bus_events[0]["action_code"] == 6
        assert bus_events[0]["action_text"] == "Keypad Lock"


async def test_provider_unlock_before_state_change_does_not_clobber_slot_or_duplicate(
    hass: HomeAssistant,
) -> None:
    """Test provider unlock event preceding state change preserves recorded slot and suppresses duplicates."""
    coordinator = KeymasterCoordinator(hass)
    mock_provider = Mock()
    mock_provider.supports_push_updates = True

    kmlock = KeymasterLock(
        lock_name="Front Door",
        lock_entity_id="lock.front_door",
        keymaster_config_entry_id="entry_1",
        provider=mock_provider,
    )
    kmlock.lock_state = LockState.LOCKED
    coordinator.kmlocks["entry_1"] = kmlock
    hass.states.async_set("lock.front_door", LockState.LOCKED)

    bus_events: list[dict[str, Any]] = []

    @callback
    def _listen_bus(event: Event) -> None:
        bus_events.append(dict(event.data))

    hass.bus.async_listen(EVENT_KEYMASTER_LOCK_STATE_CHANGED, _listen_bus)

    # 1. Provider unlock event for slot 3 arrives first
    hass.states.async_set("lock.front_door", LockState.UNLOCKED)
    await coordinator._handle_provider_lock_event(
        kmlock=kmlock,
        code_slot_num=3,
        event_label="Keypad Unlock",
        action_code=1,
    )
    assert coordinator._last_unlock_code_slot["entry_1"] == 3
    await hass.async_block_till_done()
    assert len(bus_events) == 1

    # 2. Entity state change event to UNLOCKED arrives second
    event_data = {
        "entity_id": "lock.front_door",
        "old_state": Mock(state=LockState.LOCKED),
        "new_state": Mock(state=LockState.UNLOCKED),
    }
    await coordinator._handle_lock_state_change(kmlock, Event("state_changed", data=event_data))
    # Recorded slot should still be 3, not clobbered to 0
    assert coordinator._last_unlock_code_slot["entry_1"] == 3

    # 3. Duplicate provider unlock event for slot 3 arrives
    await coordinator._handle_provider_lock_event(
        kmlock=kmlock,
        code_slot_num=3,
        event_label="Keypad Unlock",
        action_code=1,
    )
    await hass.async_block_till_done()
    # Duplicate event suppressed
    assert len(bus_events) == 1


async def test_duplicate_provider_lock_event_suppressed_after_state_change(
    hass: HomeAssistant,
) -> None:
    """Test duplicate provider lock events are suppressed once the token is consumed."""
    coordinator = KeymasterCoordinator(hass)
    mock_provider = Mock()
    mock_provider.supports_push_updates = True

    kmlock = KeymasterLock(
        lock_name="Front Door",
        lock_entity_id="lock.front_door",
        keymaster_config_entry_id="entry_1",
        notify_script_name="notify_front_door",
        lock_notifications=True,
        provider=mock_provider,
    )
    kmlock.lock_state = LockState.UNLOCKED
    coordinator.kmlocks["entry_1"] = kmlock
    hass.states.async_set("lock.front_door", LockState.UNLOCKED)

    bus_events: list[dict[str, Any]] = []

    @callback
    def _listen_bus(event: Event) -> None:
        bus_events.append(dict(event.data))

    hass.bus.async_listen(EVENT_KEYMASTER_LOCK_STATE_CHANGED, _listen_bus)

    # 1. State change event to LOCKED lands first (adds pending token)
    hass.states.async_set("lock.front_door", LockState.LOCKED)
    event_data = {
        "entity_id": "lock.front_door",
        "old_state": Mock(state=LockState.UNLOCKED),
        "new_state": Mock(state=LockState.LOCKED),
    }
    await coordinator._handle_lock_state_change(kmlock, Event("state_changed", data=event_data))
    assert "entry_1" in coordinator._pending_provider_lock_event

    # 2. First provider lock event consumes token
    with (
        patch(
            "custom_components.keymaster.coordinator.send_manual_notification",
            new_callable=AsyncMock,
        ) as mock_notify,
        patch(
            "custom_components.keymaster.coordinator.dismiss_persistent_notification",
            new_callable=AsyncMock,
        ),
    ):
        await coordinator._handle_provider_lock_event(
            kmlock=kmlock,
            code_slot_num=0,
            event_label="Keypad Lock",
            action_code=6,
        )
        await hass.async_block_till_done()
        assert mock_notify.call_count == 1
        assert len(bus_events) == 1
        assert "entry_1" not in coordinator._pending_provider_lock_event

    # 3. Duplicate provider lock event arrives (token is gone, so early return suppresses duplicate)
    with (
        patch(
            "custom_components.keymaster.coordinator.send_manual_notification",
            new_callable=AsyncMock,
        ) as mock_notify,
        patch(
            "custom_components.keymaster.coordinator.dismiss_persistent_notification",
            new_callable=AsyncMock,
        ),
        patch.object(coordinator._throttle, "is_allowed", return_value=True),
    ):
        await coordinator._handle_provider_lock_event(
            kmlock=kmlock,
            code_slot_num=0,
            event_label="Keypad Lock",
            action_code=6,
        )
        await hass.async_block_till_done()
        assert mock_notify.call_count == 0
        assert len(bus_events) == 1


async def test_delete_lock_clears_pending_provider_event_sets(
    hass: HomeAssistant,
) -> None:
    """Test that _delete_lock discards pending provider unlock and lock event entry IDs."""
    coordinator = KeymasterCoordinator(hass)
    kmlock = KeymasterLock(
        lock_name="Front Door",
        lock_entity_id="lock.front_door",
        keymaster_config_entry_id="entry_1",
        pending_delete=True,
    )
    coordinator.kmlocks["entry_1"] = kmlock
    coordinator._pending_provider_unlock_event.add("entry_1")
    coordinator._pending_provider_lock_event.add("entry_1")
    coordinator._initial_setup_done_event.set()

    with (
        patch.object(coordinator, "_async_save_data", new_callable=AsyncMock),
        patch.object(coordinator, "async_refresh", new_callable=AsyncMock),
        patch.object(coordinator, "_rebuild_lock_relationships", new_callable=AsyncMock),
        patch("custom_components.keymaster.coordinator.delete_lovelace", new_callable=Mock),
    ):
        await coordinator._delete_lock(kmlock, dt.now())

    assert "entry_1" not in coordinator._pending_provider_unlock_event
    assert "entry_1" not in coordinator._pending_provider_lock_event


async def test_duplicate_provider_unlock_event_suppressed_after_state_change(
    hass: HomeAssistant,
) -> None:
    """Test duplicate provider unlock events are suppressed once the unlock token is consumed."""
    coordinator = KeymasterCoordinator(hass)
    mock_provider = Mock()
    mock_provider.supports_push_updates = True

    kmlock = KeymasterLock(
        lock_name="Front Door",
        lock_entity_id="lock.front_door",
        keymaster_config_entry_id="entry_1",
        notify_script_name="notify_front_door",
        lock_notifications=True,
        provider=mock_provider,
    )
    kmlock.lock_state = LockState.LOCKED
    coordinator.kmlocks["entry_1"] = kmlock
    hass.states.async_set("lock.front_door", LockState.LOCKED)

    bus_events: list[dict[str, Any]] = []

    @callback
    def _listen_bus(event: Event) -> None:
        bus_events.append(dict(event.data))

    hass.bus.async_listen(EVENT_KEYMASTER_LOCK_STATE_CHANGED, _listen_bus)

    # 1. State change event to UNLOCKED lands first (adds pending token)
    hass.states.async_set("lock.front_door", LockState.UNLOCKED)
    event_data = {
        "entity_id": "lock.front_door",
        "old_state": Mock(state=LockState.LOCKED),
        "new_state": Mock(state=LockState.UNLOCKED),
    }
    await coordinator._handle_lock_state_change(kmlock, Event("state_changed", data=event_data))
    assert "entry_1" in coordinator._pending_provider_unlock_event

    # 2. First provider unlock event consumes token
    with patch(
        "custom_components.keymaster.coordinator.send_manual_notification",
        new_callable=AsyncMock,
    ) as mock_notify:
        await coordinator._handle_provider_lock_event(
            kmlock=kmlock,
            code_slot_num=0,
            event_label="Manual Unlock",
            action_code=2,
        )
        await hass.async_block_till_done()
        assert mock_notify.call_count == 1
        assert len(bus_events) == 1
        assert "entry_1" not in coordinator._pending_provider_unlock_event

    # 3. Duplicate provider unlock event arrives (token is gone, so early return suppresses duplicate)
    with (
        patch(
            "custom_components.keymaster.coordinator.send_manual_notification",
            new_callable=AsyncMock,
        ) as mock_notify,
        patch.object(coordinator._throttle, "is_allowed", return_value=True),
    ):
        await coordinator._handle_provider_lock_event(
            kmlock=kmlock,
            code_slot_num=0,
            event_label="Manual Unlock",
            action_code=2,
        )
        await hass.async_block_till_done()
        assert mock_notify.call_count == 0
        assert len(bus_events) == 1


class TestConnectAndUpdateLockStartup:
    """Test startup vs runtime connection behavior in KeymasterCoordinator."""

    async def test_connect_provider_fails_during_startup(self, mock_hass):
        """Test _connect_and_update_lock logs debug (not error) when provider fails during startup."""
        mock_hass.state = CoreState.starting
        with patch.object(KeymasterCoordinator, "__init__", return_value=None):
            coordinator = KeymasterCoordinator(mock_hass)
            coordinator.hass = mock_hass
            kmlock = KeymasterLock(
                lock_name="Front Door",
                lock_entity_id="lock.front_door",
                keymaster_config_entry_id="entry_1",
            )
            kmlock.provider = AsyncMock()
            kmlock.provider.async_connect = AsyncMock(return_value=False)

            with (
                patch("custom_components.keymaster.coordinator._LOGGER.error") as mock_error,
                patch("custom_components.keymaster.coordinator._LOGGER.debug") as mock_debug,
            ):
                result = await coordinator._connect_and_update_lock(kmlock)

            assert result is False
            assert kmlock.connected is False
            mock_error.assert_not_called()
            mock_debug.assert_any_call(
                "[Coordinator] %s: Provider not connected yet during startup",
                "Front Door",
            )

    async def test_connect_provider_fails_when_running(self, mock_hass):
        """Test _connect_and_update_lock logs error when provider fails after startup."""
        mock_hass.state = CoreState.running
        with patch.object(KeymasterCoordinator, "__init__", return_value=None):
            coordinator = KeymasterCoordinator(mock_hass)
            coordinator.hass = mock_hass
            kmlock = KeymasterLock(
                lock_name="Front Door",
                lock_entity_id="lock.front_door",
                keymaster_config_entry_id="entry_1",
            )
            kmlock.provider = AsyncMock()
            kmlock.provider.async_connect = AsyncMock(return_value=False)

            with patch("custom_components.keymaster.coordinator._LOGGER.error") as mock_error:
                result = await coordinator._connect_and_update_lock(kmlock)

            assert result is False
            assert kmlock.connected is False
            mock_error.assert_called_once_with(
                "[Coordinator] %s: Provider failed to connect",
                "Front Door",
            )

    async def test_update_lock_data_not_connected_during_startup(self, mock_hass):
        """Test _update_lock_data logs debug (not error) and does not backoff during startup."""
        mock_hass.state = CoreState.starting
        with patch.object(KeymasterCoordinator, "__init__", return_value=None):
            coordinator = KeymasterCoordinator(mock_hass)
            coordinator.hass = mock_hass
            coordinator._next_retry_time = {}
            coordinator._consecutive_failures = {}
            kmlock = KeymasterLock(
                lock_name="Front Door",
                lock_entity_id="lock.front_door",
                keymaster_config_entry_id="entry_1",
                connected=False,
            )
            coordinator.get_lock_by_config_entry_id = AsyncMock(return_value=kmlock)
            coordinator._connect_and_update_lock = AsyncMock(return_value=False)

            with (
                patch("custom_components.keymaster.coordinator._LOGGER.error") as mock_error,
                patch("custom_components.keymaster.coordinator._LOGGER.warning") as mock_warning,
                patch("custom_components.keymaster.coordinator._LOGGER.debug") as mock_debug,
            ):
                # Call multiple times during startup
                for _ in range(5):
                    await coordinator._update_lock_data("entry_1")

            mock_error.assert_not_called()
            mock_warning.assert_not_called()
            mock_debug.assert_any_call(
                "[Coordinator] %s: Not connected yet during startup",
                "Front Door",
            )
            assert "entry_1" not in coordinator._consecutive_failures
            assert "entry_1" not in coordinator._next_retry_time

    async def test_update_lock_data_not_connected_when_running(self, mock_hass):
        """Test _update_lock_data logs error and tracks failures when not connected after startup."""
        mock_hass.state = CoreState.running
        with patch.object(KeymasterCoordinator, "__init__", return_value=None):
            coordinator = KeymasterCoordinator(mock_hass)
            coordinator.hass = mock_hass
            coordinator._next_retry_time = {}
            coordinator._consecutive_failures = {}
            kmlock = KeymasterLock(
                lock_name="Front Door",
                lock_entity_id="lock.front_door",
                keymaster_config_entry_id="entry_1",
                connected=False,
            )
            coordinator.get_lock_by_config_entry_id = AsyncMock(return_value=kmlock)
            coordinator._connect_and_update_lock = AsyncMock(return_value=False)

            with patch("custom_components.keymaster.coordinator._LOGGER.error") as mock_error:
                await coordinator._update_lock_data("entry_1")

            mock_error.assert_any_call(
                "[Coordinator] %s: Not Connected",
                "Front Door",
            )
            assert coordinator._consecutive_failures["entry_1"] == 1
