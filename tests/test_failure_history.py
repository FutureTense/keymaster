"""Tests for volatile diagnostics failure history."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.keymaster.coordinator import KeymasterCoordinator
from custom_components.keymaster.exceptions import UsercodeReadError
from custom_components.keymaster.failure_history import (
    HISTORY_LIMIT,
    Detail,
    FailureAttempt,
    FailureHistory,
    Operation,
    Reason,
    Step,
    clear_history,
    get_history,
    start_history,
)
from custom_components.keymaster.lock import KeymasterCodeSlot, KeymasterLock
from custom_components.keymaster.providers._base import CodeSlot
from homeassistant.core import HomeAssistant
from homeassistant.util.dt import utcnow


async def test_coalescing_and_success_boundaries() -> None:
    """Only matching consecutive failures coalesce, until the matching success."""
    history = FailureHistory()
    first = utcnow()
    second = first.replace(year=first.year + 1)
    with patch("custom_components.keymaster.failure_history.utcnow", side_effect=[first, second]):
        history.fail(Operation.SET, Reason.SERVICE_FAILED, slot=2)
        history.fail(Operation.SET, Reason.SERVICE_FAILED, slot=2)
    record = history.records[0]
    assert (record.first_seen, record.last_seen, record.count) == (first, second, 2)
    history.success(Operation.CLEAR, 2)
    history.fail(Operation.SET, Reason.SERVICE_FAILED, slot=2)
    assert history.records[0].count == 3
    history.success(Operation.SET, 2)
    history.fail(Operation.SET, Reason.SERVICE_FAILED, slot=2)
    assert len(history.records) == 2
    history.fail(Operation.SET, Reason.SERVICE_FAILED, slot=3)
    history.fail(Operation.SET, Reason.VALIDATION_FAILED, slot=3)
    assert len(history.records) == 4


async def test_eviction_and_isolation(hass: HomeAssistant) -> None:
    """Evict the oldest event and clear only the requested entry."""
    start_history(hass, "one")
    start_history(hass, "two")
    first = get_history(hass, "one")
    second = get_history(hass, "two")
    assert first is not None and second is not None
    for slot in range(HISTORY_LIMIT + 1):
        first.fail(Operation.SET, Reason.OPERATION_FAILED, slot=slot)
    second.fail(Operation.READ, Reason.INCOMPLETE_READ)
    assert len(first.records) == HISTORY_LIMIT
    assert first.records[0].slot == 1
    clear_history(hass, "one")
    assert get_history(hass, "one") is None
    assert get_history(hass, "two") is second
    start_history(hass, "one")
    restarted = get_history(hass, "one")
    assert restarted is not None
    assert not restarted.records


async def test_failure_coalescing_includes_step_and_detail() -> None:
    """The same reason can represent distinct failing steps or details."""
    history = FailureHistory()
    for step, detail in (
        (Step.ADD, Detail.DUPLICATE_NAME),
        (Step.ADD, Detail.DUPLICATE_NAME),
        (Step.ADD, Detail.DUPLICATE_PIN),
        (Step.ADD, None),
        (Step.UPDATE, None),
    ):
        history.fail(Operation.SET, Reason.VALIDATION_FAILED, slot=1, step=step, detail=detail)
    assert [(r.step, r.detail, r.count) for r in history.records] == [
        (Step.ADD, Detail.DUPLICATE_NAME, 2),
        (Step.ADD, Detail.DUPLICATE_PIN, 1),
        (Step.ADD, None, 1),
        (Step.UPDATE, None, 1),
    ]


async def test_concurrent_attempts_do_not_consume_each_others_failure() -> None:
    """Concurrent failures remain associated with their originating attempt."""
    history = FailureHistory()
    ready = asyncio.Event()
    proceed = asyncio.Event()

    async def first() -> bool:
        with FailureAttempt(history, Operation.SET, 1) as attempt:
            ready.set()
            await proceed.wait()
            assert attempt is not None
            return attempt.recorded

    async def second() -> bool:
        await ready.wait()
        with FailureAttempt(history, Operation.SET, 2) as attempt:
            history.fail(Operation.SET, Reason.SERVICE_FAILED, slot=2)
            proceed.set()
            assert attempt is not None
            return attempt.recorded

    results = await asyncio.gather(first(), second())
    assert not results[0] and results[1]


async def test_records_never_retain_exception_instances() -> None:
    """Only a class name is retained, not an exception or its secret message."""
    history = FailureHistory()
    error = ValueError("secret-pin-and-name")
    history.fail(Operation.SET, Reason.VALIDATION_FAILED, slot=1, exception_type=type(error))
    assert history.records[0].exception_class == "ValueError"
    assert "secret-pin-and-name" not in repr(history.records)


async def test_history_rejects_uncontrolled_fields() -> None:
    """Free-form failure reasons and non-integer slots are rejected."""
    history = FailureHistory()
    with pytest.raises(TypeError):
        history.fail(Operation.READ, "SECRET_REASON")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        history.fail(Operation.READ, Reason.INCOMPLETE_READ, slot="SECRET_SLOT")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        history.fail(Operation.READ, Reason.INCOMPLETE_READ, step="SECRET_STEP")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        history.fail(Operation.READ, Reason.INCOMPLETE_READ, detail="SECRET_DETAIL")  # type: ignore[arg-type]
    assert not history.records


async def test_attempt_records_raised_exception_without_changing_propagation() -> None:
    """An unreported error is recorded, then propagates unchanged."""
    history = FailureHistory()
    error = TimeoutError("SECRET_CONTEXT")
    with pytest.raises(TimeoutError) as raised, FailureAttempt(history, Operation.SET, 1):
        raise error
    assert raised.value is error
    assert history.records[0].reason == Reason.OPERATION_FAILED
    assert history.records[0].exception_class == "TimeoutError"
    assert "SECRET_CONTEXT" not in repr(history.records)


async def test_reload_discards_inflight_provider_failure(
    hass: HomeAssistant, mock_provider
) -> None:
    """An operation from the old lifetime cannot contaminate the new history."""
    entry_id = mock_provider.keymaster_config_entry.entry_id
    start_history(hass, entry_id)
    old_history = get_history(hass, entry_id)
    assert old_history is not None
    with FailureAttempt(old_history, Operation.SET, 1):
        clear_history(hass, entry_id)
        start_history(hass, entry_id)
        mock_provider._record_failure(Operation.SET, Reason.SERVICE_FAILED, slot=1)
    new_history = get_history(hass, entry_id)
    assert new_history is not None
    assert not new_history.records


async def test_coordinator_uses_specific_failure_without_duplicate(
    hass: HomeAssistant, mock_provider
) -> None:
    """A provider-specific failure replaces the generic coordinator fallback."""
    entry_id = mock_provider.keymaster_config_entry.entry_id
    start_history(hass, entry_id)
    history = get_history(hass, entry_id)
    assert history is not None
    coordinator = KeymasterCoordinator(hass)
    coordinator.async_schedule_keymaster_notifications = MagicMock()
    lock = KeymasterLock(
        lock_name="name",
        lock_entity_id="lock.test_lock",
        keymaster_config_entry_id=entry_id,
        code_slots={1: KeymasterCodeSlot(number=1)},
    )
    lock.provider = mock_provider

    async def specific_failure(*args, **kwargs):
        history.fail(Operation.SET, Reason.VALIDATION_FAILED, slot=1)
        return False

    mock_provider.async_set_usercode = AsyncMock(side_effect=specific_failure)
    assert not await coordinator._set_pin_on_provider(lock, 1, "1234")
    assert [record.reason for record in history.records] == [Reason.VALIDATION_FAILED]
    mock_provider.async_set_usercode = AsyncMock(return_value=True)
    assert await coordinator._set_pin_on_provider(lock, 1, "1234")
    mock_provider.async_set_usercode = AsyncMock(return_value=False)
    assert not await coordinator._set_pin_on_provider(lock, 1, "1234")
    assert [record.reason for record in history.records] == [
        Reason.VALIDATION_FAILED,
        Reason.OPERATION_FAILED,
    ]


async def test_coordinator_records_connection_exception(hass: HomeAssistant) -> None:
    """A connection error is recorded for its lock without swallowing it."""
    entry_id = "entry"
    start_history(hass, entry_id)
    history = get_history(hass, entry_id)
    assert history is not None
    coordinator = KeymasterCoordinator(hass)
    coordinator._initial_setup_done_event.set()
    coordinator.kmlocks[entry_id] = KeymasterLock(
        lock_name="name", lock_entity_id="lock.test", keymaster_config_entry_id=entry_id
    )
    with (
        patch.object(
            coordinator,
            "_connect_and_update_lock",
            AsyncMock(side_effect=TimeoutError("SECRET")),
        ),
        pytest.raises(TimeoutError),
    ):
        await coordinator._update_lock_data(entry_id)
    assert history.records[0].operation == Operation.CONNECT
    assert history.records[0].exception_class == "TimeoutError"
    assert "SECRET" not in repr(history.records)


async def test_coordinator_records_generic_clear_and_read_failures(
    hass: HomeAssistant, mock_provider
) -> None:
    """Failures without provider-specific details receive controlled fallback records."""
    entry_id = mock_provider.keymaster_config_entry.entry_id
    start_history(hass, entry_id)
    history = get_history(hass, entry_id)
    assert history is not None
    coordinator = KeymasterCoordinator(hass)
    coordinator._initial_setup_done_event.set()
    lock = KeymasterLock(
        lock_name="name",
        lock_entity_id="lock.test_lock",
        keymaster_config_entry_id=entry_id,
        code_slots={1: KeymasterCodeSlot(number=1)},
        connected=True,
    )
    lock.provider = mock_provider
    coordinator.kmlocks[entry_id] = lock
    mock_provider.async_clear_usercode = AsyncMock(return_value=False)
    assert not await coordinator.clear_pin_from_lock(entry_id, 1)
    mock_provider.async_get_usercodes = AsyncMock(side_effect=UsercodeReadError("SECRET"))
    with (
        patch.object(coordinator, "_connect_and_update_lock", AsyncMock(return_value=True)),
        patch.object(coordinator, "_update_code_slots", AsyncMock()),
    ):
        await coordinator._update_lock_data(entry_id)
    assert [record.reason for record in history.records] == [
        Reason.OPERATION_FAILED,
        Reason.INCOMPLETE_READ,
    ]
    assert "SECRET" not in repr(history.records)


async def test_forced_slot_read_failure_coalesces_until_real_recovery(
    hass: HomeAssistant, mock_provider
) -> None:
    """A successful bulk read cannot hide failures from subsequent forced reads."""
    entry_id = mock_provider.keymaster_config_entry.entry_id
    start_history(hass, entry_id)
    history = get_history(hass, entry_id)
    assert history is not None
    coordinator = KeymasterCoordinator(hass)
    coordinator._initial_setup_done_event.set()
    lock = KeymasterLock(
        lock_name="name",
        lock_entity_id="lock.test_lock",
        keymaster_config_entry_id=entry_id,
        code_slots={1: KeymasterCodeSlot(number=1)},
        connected=True,
    )
    lock.provider = mock_provider
    coordinator.kmlocks[entry_id] = lock
    mock_provider.async_get_usercodes = AsyncMock(return_value=[CodeSlot(1, None, True)])

    async def failed_refresh(slot: int) -> None:
        mock_provider._record_failure(Operation.READ, Reason.SERVICE_FAILED, slot=slot)

    mock_provider.async_refresh_usercode = AsyncMock(side_effect=failed_refresh)
    with (
        patch.object(coordinator, "_connect_and_update_lock", AsyncMock(return_value=True)),
        patch.object(coordinator, "_update_slot", AsyncMock()),
        patch.object(coordinator, "_sync_pin", AsyncMock()),
    ):
        await coordinator._update_lock_data(entry_id)
        await coordinator._update_lock_data(entry_id)
        assert len(history.records) == 1
        assert (history.records[0].slot, history.records[0].count) == (1, 2)
        mock_provider.async_refresh_usercode = AsyncMock(return_value=CodeSlot(1, "1234", True))
        await coordinator._update_lock_data(entry_id)
        mock_provider.async_refresh_usercode = AsyncMock(side_effect=failed_refresh)
        await coordinator._update_lock_data(entry_id)
    assert len(history.records) == 2
    assert history.records[1].reason == Reason.SERVICE_FAILED


async def test_forced_slot_read_from_old_lifetime_does_not_pollute_reload(
    hass: HomeAssistant, mock_provider
) -> None:
    """A forced read keeps its original history identity across reload."""
    entry_id = mock_provider.keymaster_config_entry.entry_id
    start_history(hass, entry_id)
    coordinator = KeymasterCoordinator(hass)
    coordinator._initial_setup_done_event.set()
    lock = KeymasterLock(
        lock_name="name",
        lock_entity_id="lock.test_lock",
        keymaster_config_entry_id=entry_id,
        code_slots={1: KeymasterCodeSlot(number=1)},
        connected=True,
    )
    lock.provider = mock_provider
    coordinator.kmlocks[entry_id] = lock
    mock_provider.async_get_usercodes = AsyncMock(return_value=[CodeSlot(1, None, True)])
    started = asyncio.Event()
    resume = asyncio.Event()

    async def failed_refresh(slot: int) -> None:
        started.set()
        await resume.wait()
        mock_provider._record_failure(Operation.READ, Reason.SERVICE_FAILED, slot=slot)

    mock_provider.async_refresh_usercode = AsyncMock(side_effect=failed_refresh)
    with (
        patch.object(coordinator, "_connect_and_update_lock", AsyncMock(return_value=True)),
        patch.object(coordinator, "_update_slot", AsyncMock()),
        patch.object(coordinator, "_sync_pin", AsyncMock()),
    ):
        task = asyncio.create_task(coordinator._update_lock_data(entry_id))
        await started.wait()
        start_history(hass, entry_id)
        resume.set()
        await task
    history = get_history(hass, entry_id)
    assert history is not None
    assert not history.records


async def test_cached_forced_read_does_not_close_bulk_read_failure(
    hass: HomeAssistant, mock_provider
) -> None:
    """A partial real read plus a cached forced read does not prove recovery."""
    entry_id = mock_provider.keymaster_config_entry.entry_id
    start_history(hass, entry_id)
    history = get_history(hass, entry_id)
    assert history is not None
    history.fail(Operation.READ, Reason.DISCONNECTED, slot=1)
    coordinator = KeymasterCoordinator(hass)
    coordinator._initial_setup_done_event.set()
    lock = KeymasterLock(
        lock_name="name",
        lock_entity_id="lock.test_lock",
        keymaster_config_entry_id=entry_id,
        code_slots={1: KeymasterCodeSlot(number=1)},
        connected=True,
    )
    lock.provider = mock_provider
    coordinator.kmlocks[entry_id] = lock
    mock_provider.async_get_usercodes = AsyncMock(return_value=[CodeSlot(1, None, True)])

    async def cached_refresh(slot: int) -> CodeSlot:
        mock_provider._record_cached_read()
        return CodeSlot(slot, None, True)

    mock_provider.async_refresh_usercode = AsyncMock(side_effect=cached_refresh)
    with (
        patch.object(coordinator, "_connect_and_update_lock", AsyncMock(return_value=True)),
        patch.object(coordinator, "_update_slot", AsyncMock()),
        patch.object(coordinator, "_sync_pin", AsyncMock()),
    ):
        await coordinator._update_lock_data(entry_id)
    history.fail(Operation.READ, Reason.DISCONNECTED, slot=1)
    assert len(history.records) == 1
    assert history.records[0].count == 2


@pytest.mark.parametrize(
    ("failed_slot", "should_coalesce"), [(1, True), (2, False), (3, True), (None, True)]
)
async def test_mixed_read_only_recovers_queried_failure(
    hass: HomeAssistant, mock_provider, failed_slot: int | None, should_coalesce: bool
) -> None:
    """A mixed read only recovers a failed slot when that slot was actually queried."""
    entry_id = mock_provider.keymaster_config_entry.entry_id
    start_history(hass, entry_id)
    history = get_history(hass, entry_id)
    assert history is not None
    history.fail(Operation.READ, Reason.DISCONNECTED, slot=failed_slot)
    coordinator = KeymasterCoordinator(hass)
    coordinator._initial_setup_done_event.set()
    lock = KeymasterLock(
        lock_name="name",
        lock_entity_id="lock.test_lock",
        keymaster_config_entry_id=entry_id,
        code_slots={1: KeymasterCodeSlot(number=1), 2: KeymasterCodeSlot(number=2)},
        connected=True,
    )
    lock.provider = mock_provider
    coordinator.kmlocks[entry_id] = lock

    async def mixed_read() -> list[CodeSlot]:
        mock_provider._record_cached_slots({1})
        return [CodeSlot(1, "1234", True), CodeSlot(2, "5678", True)]

    mock_provider.async_get_usercodes = AsyncMock(side_effect=mixed_read)
    with (
        patch.object(coordinator, "_connect_and_update_lock", AsyncMock(return_value=True)),
        patch.object(coordinator, "_update_slot", AsyncMock()),
        patch.object(coordinator, "_sync_pin", AsyncMock()),
    ):
        await coordinator._update_lock_data(entry_id)
    history.fail(Operation.READ, Reason.DISCONNECTED, slot=failed_slot)
    assert len(history.records) == (1 if should_coalesce else 2)
    assert history.records[0].count == (2 if should_coalesce else 1)


@pytest.mark.parametrize(("returned_slots", "recovered"), [([], False), ([2], False), ([1], True)])
async def test_only_matching_device_read_ends_slot_failure_run(
    hass: HomeAssistant, mock_provider, returned_slots: list[int], recovered: bool
) -> None:
    """Empty and unrelated reads do not mark a failed slot as recovered."""
    entry_id = mock_provider.keymaster_config_entry.entry_id
    start_history(hass, entry_id)
    history = get_history(hass, entry_id)
    assert history is not None
    history.fail(Operation.READ, Reason.SERVICE_FAILED, slot=1)
    coordinator = KeymasterCoordinator(hass)
    coordinator._initial_setup_done_event.set()
    lock = KeymasterLock(
        lock_name="name",
        lock_entity_id="lock.test_lock",
        keymaster_config_entry_id=entry_id,
        code_slots={1: KeymasterCodeSlot(number=1), 2: KeymasterCodeSlot(number=2)},
        connected=True,
    )
    lock.provider = mock_provider
    coordinator.kmlocks[entry_id] = lock
    mock_provider.async_get_usercodes = AsyncMock(
        return_value=[CodeSlot(slot, "1234", True) for slot in returned_slots]
    )
    with (
        patch.object(coordinator, "_connect_and_update_lock", AsyncMock(return_value=True)),
        patch.object(coordinator, "_update_slot", AsyncMock()),
        patch.object(coordinator, "_sync_pin", AsyncMock()),
    ):
        await coordinator._update_lock_data(entry_id)
    history.fail(Operation.READ, Reason.SERVICE_FAILED, slot=1)
    assert len(history.records) == (2 if recovered else 1)
    assert history.records[0].count == (1 if recovered else 2)


@pytest.mark.parametrize("concurrent_slot", [1, 2])
async def test_new_failure_during_slot_sync_is_not_closed_by_old_read(
    hass: HomeAssistant, mock_provider, concurrent_slot: int
) -> None:
    """A concurrent failure, including a coalesced one, survives an earlier read."""
    entry_id = mock_provider.keymaster_config_entry.entry_id
    start_history(hass, entry_id)
    history = get_history(hass, entry_id)
    assert history is not None
    history.fail(Operation.READ, Reason.SERVICE_FAILED, slot=1)
    coordinator = KeymasterCoordinator(hass)
    coordinator._initial_setup_done_event.set()
    lock = KeymasterLock(
        lock_name="name",
        lock_entity_id="lock.test_lock",
        keymaster_config_entry_id=entry_id,
        code_slots={1: KeymasterCodeSlot(number=1)},
        connected=True,
    )
    lock.provider = mock_provider
    coordinator.kmlocks[entry_id] = lock
    mock_provider.async_get_usercodes = AsyncMock(return_value=[CodeSlot(1, "1234", True)])
    started = asyncio.Event()
    resume = asyncio.Event()

    async def synchronize(**kwargs):
        started.set()
        await resume.wait()

    with (
        patch.object(coordinator, "_connect_and_update_lock", AsyncMock(return_value=True)),
        patch.object(coordinator, "_update_code_slots", AsyncMock(side_effect=synchronize)),
    ):
        task = asyncio.create_task(coordinator._update_lock_data(entry_id))
        await started.wait()
        history.fail(Operation.READ, Reason.SERVICE_FAILED, slot=concurrent_slot)
        resume.set()
        await task
    history.fail(Operation.READ, Reason.SERVICE_FAILED, slot=concurrent_slot)
    assert history.records[-1].count == (3 if concurrent_slot == 1 else 2)


@pytest.mark.parametrize("initially_loaded", [True, False])
async def test_old_connection_result_cannot_enter_new_history(
    hass: HomeAssistant, initially_loaded: bool
) -> None:
    """A connection started before reload does not enter the new lifetime's history."""
    entry_id = "entry"
    if initially_loaded:
        start_history(hass, entry_id)
    coordinator = KeymasterCoordinator(hass)
    coordinator._initial_setup_done_event.set()
    coordinator.kmlocks[entry_id] = KeymasterLock(
        lock_name="name", lock_entity_id="lock.test", keymaster_config_entry_id=entry_id
    )
    started = asyncio.Event()
    resume = asyncio.Event()

    async def connect(**kwargs):
        started.set()
        await resume.wait()
        return False

    with patch.object(coordinator, "_connect_and_update_lock", AsyncMock(side_effect=connect)):
        task = asyncio.create_task(coordinator._update_lock_data(entry_id))
        await started.wait()
        clear_history(hass, entry_id)
        start_history(hass, entry_id)
        resume.set()
        await task
    history = get_history(hass, entry_id)
    assert history is not None
    assert not history.records
