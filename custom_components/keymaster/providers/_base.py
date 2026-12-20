"""Base class for lock providers."""

from __future__ import annotations

from abc import ABC, abstractmethod
import asyncio
from collections.abc import Callable, Coroutine, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import logging
import time
from typing import TYPE_CHECKING, Any

from custom_components.keymaster.const import (
    CONF_REDACT_PIN_CODES,
    CONF_REDACT_SLOT_NAMES,
    DEFAULT_REDACT_PIN_CODES,
    DEFAULT_REDACT_SLOT_NAMES,
)
from custom_components.keymaster.failure_history import (
    Detail,
    Operation,
    Phase,
    Reason,
    Step,
    active_attempt,
    current_attempt,
    get_history,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er

if TYPE_CHECKING:
    from custom_components.keymaster.lock import KeymasterLock

_LOGGER = logging.getLogger(__name__)


def _current_task() -> asyncio.Task[Any] | None:
    """Return the running asyncio task, or None outside an event loop."""
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None


@dataclass
class _VerifyBudget:
    """Wall-clock budget shared by in-line verification waits in one refresh pass."""

    remaining: float
    owner: asyncio.Task[Any] | None = field(default_factory=_current_task)
    closed: bool = False


_refresh_pass_verify_budget: ContextVar[_VerifyBudget | None] = ContextVar(
    "keymaster_refresh_pass_verify_budget", default=None
)


def _active_verify_budget() -> _VerifyBudget | None:
    """Return the budget of the refresh pass running in this task, if any.

    Tasks and callbacks created during a pass copy its context, including the
    budget. A copy only counts while the pass is still open and only in the
    task that opened it, so concurrent work started from inside a pass is not
    capped by, or charged to, that pass's budget.
    """
    budget = _refresh_pass_verify_budget.get()
    if budget is None or budget.closed or budget.owner is not _current_task():
        return None
    return budget


@contextmanager
def refresh_pass_verify_budget(seconds: float) -> Iterator[None]:
    """Share one in-line verification budget across a coordinator refresh pass.

    A refresh pass awaits every code slot of every lock in sequence, so a
    provider that waits in-line for the lock to confirm a write would
    otherwise cost ``slots x timeout`` when the lock is slow to report.
    Inside this block, ``verify_window()`` caps each wait by what is left of
    ``seconds``; once the budget is spent, verification checks once and
    fails fast, and the slot is picked up by the next refresh instead.

    If this task is already inside a pass (a pass nested inside another), the
    outer budget is kept rather than reset, so nesting cannot extend the
    outer cap.
    """
    if _active_verify_budget() is not None:
        yield
        return
    budget = _VerifyBudget(remaining=max(seconds, 0.0))
    token = _refresh_pass_verify_budget.set(budget)
    try:
        yield
    finally:
        # Close the budget so callbacks that captured this context (e.g. timers
        # scheduled during the pass) do not inherit an exhausted budget.
        budget.closed = True
        _refresh_pass_verify_budget.reset(token)


@contextmanager
def verify_window(timeout: float) -> Iterator[float]:
    """Yield a ``time.monotonic()`` deadline for an in-line verification wait.

    The deadline is ``timeout`` seconds from now, capped by whatever remains
    of the active refresh pass budget (see ``refresh_pass_verify_budget()``).
    Outside a refresh pass, e.g. for a user-initiated change or a task
    started from inside a pass, the full ``timeout`` applies. Time spent
    inside the block is charged to the budget.
    """
    started = time.monotonic()
    budget = _active_verify_budget()
    deadline = started + timeout
    if budget is not None:
        deadline = min(deadline, started + budget.remaining)
    try:
        yield deadline
    finally:
        if budget is not None:
            budget.remaining = max(budget.remaining - (time.monotonic() - started), 0.0)


@dataclass
class CodeSlot:
    """Platform-agnostic representation of a lock code slot."""

    slot_num: int
    code: str | None = None
    in_use: bool = False
    name: str | None = None
    # Diagnostic provenance; neither flag changes reconciliation.
    observed: bool = field(default=True, compare=False, repr=False)
    pin_readable: bool | None = field(default=None, compare=False, repr=False)


# Type alias for lock event callbacks (async)
# callback(code_slot_num: int, event_label: str, action_code: int | None)
LockEventCallback = Callable[[int, str, int | None], Coroutine[Any, Any, None]]

# Type alias for connection state callbacks
# callback(connected: bool)
ConnectionCallback = Callable[[bool], None]


@dataclass
class BaseLockProvider(ABC):
    """Abstract base class for lock provider implementations.

    Each lock platform (Z-Wave JS, ZHA, Zigbee2MQTT) should implement this interface
    to provide platform-specific lock code management functionality.
    """

    hass: HomeAssistant
    lock_entity_id: str
    keymaster_config_entry: ConfigEntry
    device_registry: dr.DeviceRegistry = field(repr=False)
    entity_registry: er.EntityRegistry = field(repr=False)

    # Set by provider during connection
    lock_config_entry_id: str | None = field(default=None, init=False)
    _connected: bool = field(default=False, init=False)
    _listeners: list[Callable[[], None]] = field(default_factory=list, init=False)

    def _record_failure(
        self,
        operation: Operation,
        reason: Reason,
        *,
        slot: int | None = None,
        phase: Phase = Phase.OPERATION,
        exception_type: type[BaseException] | None = None,
        fallback: bool = False,
        step: Step | None = None,
        detail: Detail | None = None,
    ) -> None:
        """Record a controlled failure without retaining provider data."""
        if history := get_history(self.hass, self.keymaster_config_entry.entry_id):
            active = active_attempt()
            if active is not None and active.history is not history:
                return
            attempt = current_attempt(history)
            if fallback and attempt is not None and attempt.recorded:
                return
            history.fail(
                operation,
                reason,
                slot=slot,
                phase=phase,
                exception_type=exception_type,
                step=step,
                detail=detail,
            )

    def _record_attempt_failure(
        self,
        reason: Reason,
        exception_type: type[BaseException] | None = None,
        *,
        step: Step | None = None,
    ) -> None:
        """Record a low-level failure using the current operation's ownership."""
        history = get_history(self.hass, self.keymaster_config_entry.entry_id)
        if history is not None and (attempt := current_attempt(history)) is not None:
            history.fail(
                attempt.operation,
                reason,
                slot=attempt.slot,
                exception_type=exception_type,
                step=step,
            )

    def _record_cached_read(self) -> None:
        """Mark that a read used cache only, rather than a successful retry."""
        history = get_history(self.hass, self.keymaster_config_entry.entry_id)
        attempt = active_attempt()
        if attempt is not None and attempt.history is history:
            attempt.cached_only = True

    def _record_cached_slots(self, slots: set[int]) -> None:
        """Mark slots returned from cache during a mixed read."""
        history = get_history(self.hass, self.keymaster_config_entry.entry_id)
        attempt = active_attempt()
        if attempt is not None and attempt.history is history:
            attempt.cached_slots.update(slots)

    @property
    @abstractmethod
    def domain(self) -> str:
        """Return the integration domain (e.g., 'zwave_js', 'zha')."""

    @abstractmethod
    async def async_connect(self) -> bool:
        """Connect to the lock and return success status.

        This method should:
        1. Verify the lock entity exists
        2. Get the lock's config entry
        3. Establish connection to the underlying integration
        4. Store any platform-specific data needed for operations

        Returns True if connection successful, False otherwise.
        """

    @abstractmethod
    async def async_is_connected(self) -> bool:
        """Check if lock connection is currently active."""

    @abstractmethod
    async def async_get_usercodes(self) -> list[CodeSlot]:
        """Get all user codes from the lock.

        Returns a list of CodeSlot objects representing the lock's code slots.
        Mark cached reads/slots with the recorder helpers, or set
        ``observed=False`` if a slot is inferred rather than read.

        Raises:
            UsercodeReadError: The code list could not be read completely.
                Slots reported ``in_use=False`` by an earlier read are then
                no longer trusted as vacant.

        """

    @abstractmethod
    async def async_set_usercode(self, slot_num: int, code: str, name: str | None = None) -> bool:
        """Set user code on a slot.

        Args:
            slot_num: The code slot number
            code: The PIN code to set
            name: Optional name for the code slot

        Returns True if successful, False otherwise.

        """

    @abstractmethod
    async def async_clear_usercode(self, slot_num: int) -> bool:
        """Clear user code from a slot.

        Args:
            slot_num: The code slot number to clear

        Returns True if successful, False otherwise.

        """

    @property
    def supports_push_updates(self) -> bool:
        """Whether provider supports real-time event updates.

        If True, the provider should call the registered event callback
        when lock events occur (lock/unlock with code).
        """
        return False

    @property
    def lock_event_label_is_authoritative(self) -> bool:
        """Whether provider event labels should take precedence over entity state.

        Providers that dispatch callbacks from an operation event payload can set
        this to True when the entity state may still contain the pre-operation
        value. The default preserves the existing behavior for providers whose
        labels may be derived from stale state or sensor data.
        """
        return False

    @property
    def supports_connection_status(self) -> bool:
        """Whether provider can report lock connection status.

        If True, enables the 'Lock Connected' binary sensor.
        """
        return False

    @property
    def connected(self) -> bool:
        """Return current connection status."""
        return self._connected

    def subscribe_lock_events(
        self, kmlock: KeymasterLock, callback: LockEventCallback
    ) -> Callable[[], None]:
        """Subscribe to lock/unlock events.

        Override this method to enable real-time push updates for lock events.
        When implemented, the provider should call the callback with event details
        whenever a lock/unlock event occurs. The provider is responsible for
        detecting events using whatever mechanism is appropriate for the platform
        (e.g., event bus listeners, state change tracking, webhooks).

        Args:
            kmlock: The KeymasterLock instance
            callback: Function to call when lock events occur

        Returns an unsubscribe function.

        """
        return lambda: None  # No-op by default

    def subscribe_connection_events(self, callback: ConnectionCallback) -> Callable[[], None]:
        """Subscribe to connection state changes.

        Args:
            callback: Function to call when connection state changes

        Returns an unsubscribe function.

        """
        return lambda: None  # No-op by default

    async def async_setup(self) -> None:
        """Provider-specific setup after connection.

        Override this to perform additional setup after async_connect().
        """

    async def async_unload(self) -> None:
        """Cleanup when provider is unloaded.

        Override this to cleanup resources when the lock is removed.
        """
        # Unsubscribe all listeners
        _LOGGER.debug(
            "[BaseProvider] async_unload: Unsubscribing %s listeners", len(self._listeners)
        )
        for i, unsub in enumerate(self._listeners):
            _LOGGER.debug(
                "[BaseProvider] async_unload: Calling unsub %s of type %s", i, type(unsub)
            )
            try:
                unsub()
            except Exception:
                _LOGGER.exception("[BaseProvider] async_unload: Error unsubscribing %s", i)
            _LOGGER.debug("[BaseProvider] async_unload: Finished unsub %s", i)
        self._listeners.clear()
        _LOGGER.debug("[BaseProvider] async_unload completed")

    async def async_get_usercode(self, slot_num: int) -> CodeSlot | None:
        """Get a specific user code from the lock.

        May return cached data if the integration has a caching mechanism.

        Args:
            slot_num: The code slot number

        Returns the CodeSlot if found, None otherwise.
        Override in subclass if supported.

        """
        return None

    async def async_refresh_usercode(self, slot_num: int) -> CodeSlot | None:
        """Bypass integration cache and query the device directly.

        Only needed for integrations with a caching mechanism (e.g., Z-Wave JS).
        Default implementation calls async_get_usercode since integrations
        without caching don't need special handling.

        Args:
            slot_num: The code slot number

        Returns the CodeSlot if found, None otherwise.

        """
        return await self.async_get_usercode(slot_num)

    async def async_ping_node(self) -> bool:
        """Ping the node to check if it is responsive.

        Useful for recovering nodes that the controller has marked as dead
        but may still be physically alive (e.g., due to RF interference
        or routing issues).

        Returns True if the node responded to the ping, False otherwise.
        Override in subclass if the platform supports node pinging.
        """
        return False

    def get_node_id(self) -> int | None:
        """Get the node ID for this lock (if applicable).

        Returns None if the platform doesn't use node IDs.
        """
        return None

    @property
    def node(self) -> Any:
        """Get the underlying node object (platform-specific).

        Returns None by default. Override in subclass if applicable.
        Used for backwards compatibility with zwave_js_lock_node.
        """
        return None

    @property
    def device(self) -> Any:
        """Get the underlying device object (platform-specific).

        Returns None by default. Override in subclass if applicable.
        Used for backwards compatibility with zwave_js_lock_device.
        """
        return None

    def get_device_entry(self) -> dr.DeviceEntry | None:
        """Get the device registry entry for this lock."""
        lock_entry = self.entity_registry.async_get(self.lock_entity_id)
        if lock_entry and lock_entry.device_id:
            return self.device_registry.async_get(lock_entry.device_id)
        return None

    def get_platform_data(self) -> dict[str, Any]:
        """Get platform-specific data for debugging/logging.

        Override to provide platform-specific diagnostic data.
        """
        return {
            "domain": self.domain,
            "lock_entity_id": self.lock_entity_id,
            "connected": self._connected,
        }

    @property
    def redact_slot_names(self) -> bool:
        """Return if slot names should be redacted."""
        return self.keymaster_config_entry.options.get(
            CONF_REDACT_SLOT_NAMES,
            self.keymaster_config_entry.data.get(CONF_REDACT_SLOT_NAMES, DEFAULT_REDACT_SLOT_NAMES),
        )

    @property
    def redact_pin_codes(self) -> bool:
        """Return if PINs should be redacted."""
        return self.keymaster_config_entry.options.get(
            CONF_REDACT_PIN_CODES,
            self.keymaster_config_entry.data.get(CONF_REDACT_PIN_CODES, DEFAULT_REDACT_PIN_CODES),
        )

    def redact_name(self, name: str | None) -> str | None:
        """Redact name if enabled."""
        if not name:
            return name
        return "[REDACTED]" if self.redact_slot_names else name

    def redact_pin_code(self, pin: str | None) -> str | None:
        """Redact pin if enabled."""
        if not pin:
            return pin
        return "[REDACTED]" if self.redact_pin_codes else pin
