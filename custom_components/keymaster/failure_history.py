"""Volatile, structured lock failure history."""

from __future__ import annotations

import asyncio
from collections import deque
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from types import TracebackType
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.util.dt import utcnow

from .const import DOMAIN

HISTORY_KEY = "failure_history"
HISTORY_LIMIT = 50


class Operation(StrEnum):
    """Operations tracked by the recorder."""

    READ = "read"
    SET = "set"
    CLEAR = "clear"
    CONNECT = "connect"


class Reason(StrEnum):
    """Controlled failure reasons."""

    DISCONNECTED = "disconnected"
    INCOMPLETE_READ = "incomplete_read"
    MALFORMED_RESPONSE = "malformed_response"
    VALIDATION_FAILED = "validation_failed"
    SERVICE_FAILED = "service_failed"
    VERIFICATION_FAILED = "verification_failed"
    ROLLBACK_FAILED = "rollback_failed"
    ROLLBACK_UNAVAILABLE = "rollback_unavailable"
    OPERATION_FAILED = "operation_failed"


class Phase(StrEnum):
    """Controlled operation phases."""

    OPERATION = "operation"
    ROLLBACK = "rollback"


class Step(StrEnum):
    """Controlled steps within an operation."""

    READ_CODES = "read_codes"
    DELETE = "delete"
    ADD = "add"
    UPDATE = "update"
    RESTORE = "restore"


class Detail(StrEnum):
    """Controlled refinements of a failure reason."""

    DUPLICATE_NAME = "duplicate_name"
    DUPLICATE_PIN = "duplicate_pin"


@dataclass(slots=True)
class Failure:
    """A failure record containing no raw provider data or exception."""

    operation: Operation
    slot: int | None
    reason: Reason
    phase: Phase
    exception_class: str | None
    first_seen: datetime
    last_seen: datetime
    count: int = 1
    step: Step | None = None
    detail: Detail | None = None


class FailureHistory:
    """A bounded per-entry failure history."""

    def __init__(self) -> None:
        """Create an empty volatile history."""
        self.records: deque[Failure] = deque(maxlen=HISTORY_LIMIT)
        self._open = False

    def fail(
        self,
        operation: Operation,
        reason: Reason,
        *,
        slot: int | None = None,
        phase: Phase = Phase.OPERATION,
        exception_type: type[BaseException] | None = None,
        step: Step | None = None,
        detail: Detail | None = None,
    ) -> None:
        """Record a failure without retaining its exception or context."""
        if not isinstance(operation, Operation) or not isinstance(reason, Reason):
            raise TypeError("Failure operation and reason must be controlled values")
        if not isinstance(phase, Phase) or (slot is not None and type(slot) is not int):
            raise TypeError("Invalid failure phase or slot")
        if (step is not None and not isinstance(step, Step)) or (
            detail is not None and not isinstance(detail, Detail)
        ):
            raise TypeError("Invalid failure step or detail")
        name = exception_type.__name__ if exception_type is not None else None
        now = utcnow()
        last = self.records[-1] if self.records else None
        if (
            self._open
            and last is not None
            and (
                last.operation,
                last.slot,
                last.reason,
                last.phase,
                last.exception_class,
                last.step,
                last.detail,
            )
            == (operation, slot, reason, phase, name, step, detail)
        ):
            last.last_seen = now
            last.count += 1
        else:
            self.records.append(
                Failure(operation, slot, reason, phase, name, now, now, step=step, detail=detail)
            )
        self._open = True
        attempt = _active_attempt.get()
        if (
            attempt is not None
            and attempt.history is self
            and attempt.owner is asyncio.current_task()
            and attempt.operation == operation
            and (attempt.slot is None or attempt.slot == slot)
        ):
            attempt.recorded = True

    def success(self, operation: Operation, slot: int | None = None) -> None:
        """End the matching coalescing run without recording a success."""
        if self.records:
            last = self.records[-1]
            if last.operation == operation and (last.slot == slot or slot is None):
                self._open = False


@dataclass(slots=True)
class Attempt:
    """Attempt-local provider/coordinator correlation."""

    history: FailureHistory | None
    operation: Operation
    slot: int | None
    owner: asyncio.Task[Any] | None
    recorded: bool = False
    cached_only: bool = False
    cached_slots: set[int] = field(default_factory=set)


_active_attempt: ContextVar[Attempt | None] = ContextVar("keymaster_failure_attempt", default=None)


def active_attempt() -> Attempt | None:
    """Return the attempt owned by the current task, if any."""
    attempt = _active_attempt.get()
    if attempt is not None and attempt.owner is asyncio.current_task():
        return attempt
    return None


def current_attempt(history: FailureHistory) -> Attempt | None:
    """Return the matching attempt owned by the current task, if any."""
    attempt = active_attempt()
    return attempt if attempt is not None and attempt.history is history else None


class FailureAttempt:
    """Correlate a provider operation with its coordinator fallback."""

    def __init__(
        self, history: FailureHistory | None, operation: Operation, slot: int | None = None
    ) -> None:
        """Create an attempt scoped to the current operation."""
        self._history = history
        self._operation = operation
        self._slot = slot
        self._attempt: Attempt | None = None
        self._token: Token[Attempt | None] | None = None

    def __enter__(self) -> Attempt:
        """Start the attempt."""
        self._attempt = Attempt(self._history, self._operation, self._slot, asyncio.current_task())
        self._token = _active_attempt.set(self._attempt)
        return self._attempt

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Record otherwise-unreported exceptions without intercepting them."""
        assert self._token is not None and self._attempt is not None
        try:
            if (
                self._history is not None
                and exc_type is not None
                and issubclass(exc_type, Exception)
                and not self._attempt.recorded
            ):
                self._history.fail(
                    self._operation,
                    Reason.OPERATION_FAILED,
                    slot=self._slot,
                    exception_type=exc_type,
                )
        finally:
            _active_attempt.reset(self._token)


def get_history(hass: HomeAssistant, entry_id: str) -> FailureHistory | None:
    """Get an existing entry history without creating runtime state."""
    data = getattr(hass, "data", None)
    if not isinstance(data, dict):
        return None
    return data.get(DOMAIN, {}).get(HISTORY_KEY, {}).get(entry_id)


def start_history(hass: HomeAssistant, entry_id: str) -> None:
    """Start a fresh history for a loaded entry."""
    hass.data.setdefault(DOMAIN, {}).setdefault(HISTORY_KEY, {})[entry_id] = FailureHistory()


def clear_history(hass: HomeAssistant, entry_id: str) -> None:
    """Discard only one entry's history."""
    hass.data.get(DOMAIN, {}).get(HISTORY_KEY, {}).pop(entry_id, None)
