"""Exceptions for keymaster."""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.exceptions import HomeAssistantError

if TYPE_CHECKING:
    from .providers._base import CodeSlot


class ProviderNotConfiguredError(HomeAssistantError):
    """Raised when no lock provider is configured."""

    def __str__(self) -> str:
        """Error string to show when no provider is configured."""
        return "No lock provider has been configured for this lock"


class NoNodeSpecifiedError(HomeAssistantError):
    """Raised when a node was not specified as an input parameter."""


class NotFoundError(HomeAssistantError):
    """Raised when an item is not found."""


class NotSupportedError(HomeAssistantError):
    """Raised when action is not supported."""


class LockDisconnected(HomeAssistantError):
    """Raised when the lock is disconnected or unavailable."""


class LockOperationFailed(HomeAssistantError):
    """Raised when a lock operation fails."""


class UsercodeReadError(HomeAssistantError):
    """Raised when a provider cannot read a complete, trustworthy code list.

    ``observed`` holds the slots that were positively read before the
    failure; the occupancy of every other slot is unknown.
    """

    def __init__(self, message: str, observed: list[CodeSlot] | None = None) -> None:
        """Initialize with a message and any slots that were read."""
        super().__init__(message)
        self.observed: list[CodeSlot] = list(observed or [])
