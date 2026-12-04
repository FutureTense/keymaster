"""Tests for virtual-slot occupancy through the coordinator refresh path."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.keymaster.const import CONF_AKUVOX_NON_PAGINATED_USER_LIST
from custom_components.keymaster.coordinator import KeymasterCoordinator
from custom_components.keymaster.lock import KeymasterCodeSlot, KeymasterLock
from custom_components.keymaster.providers.akuvox import AkuvoxLockProvider
from custom_components.keymaster.providers.schlage import SchlageLockProvider
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError


def _akuvox_user(
    device_id: str, name: str, private_pin: str | None, source_type: str
) -> dict[str, Any]:
    """Return a ``list_users`` row as ``local_akuvox`` serializes a ``User``."""
    return {
        "name": name,
        "user_id": f"uid_{device_id}",
        "schedule_relay": "1001-1",
        "id": device_id,
        "web_relay": None,
        "private_pin": private_pin,
        "card_code": None,
        "lift_floor_num": None,
        "user_type": "0",
        "source": None,
        "source_type": source_type,
    }


class _FakeAkuvox:
    """Akuvox ``local_akuvox`` services serving 10 users per page.

    Slot 1 is tagged and occupied; nine cloud users fill the first page so
    the paged walk must read page 2 to prove the list is complete.
    """

    entity_id = "lock.akuvox"
    provider_cls = AkuvoxLockProvider

    def __init__(self) -> None:
        """Start in a healthy state."""
        self.mode = "ok"
        self.users: list[dict[str, Any]] = [_akuvox_user("1", "[KM:1] Guest", "1234", "1")] + [
            _akuvox_user(str(i), f"Cloud {i}", None, "2") for i in range(20, 29)
        ]
        self.writes: list[str] = []

    async def call(self, domain, service, service_data=None, **kwargs):
        """Serve ``list_users`` according to the current mode; accept ``add_user``."""
        if service == "add_user":
            self.writes.append(service)
            data = service_data or {}
            self.users.append(_akuvox_user("99", data["name"], data["private_pin"], "1"))
            return None
        assert service == "list_users"
        page = (service_data or {}).get("page")
        if self.mode == "error" or (self.mode == "incomplete" and page == 2):
            raise HomeAssistantError("device unreachable")
        if self.mode == "invalid":
            return {self.entity_id: {}}
        if self.mode == "missing_pin":
            user = dict(self.users[0])
            del user["private_pin"]
            return {self.entity_id: {"users": [user]}}
        index = (page or 1) - 1
        return {self.entity_id: {"users": self.users[index * 10 : (index + 1) * 10]}}


class _FakeSchlage:
    """Schlage ``schlage`` services with a tagged occupied slot 1."""

    entity_id = "lock.schlage"
    provider_cls = SchlageLockProvider

    def __init__(self) -> None:
        """Start in a healthy state."""
        self.mode = "ok"
        self.codes = {"a": {"name": "[KM:1] Guest", "code": "1234"}}
        self.writes: list[str] = []

    async def call(self, domain, service, service_data=None, **kwargs):
        """Serve ``get_codes``; tagging writes fail in ``tag_failure`` mode."""
        if service == "add_code" and self.mode == "ok":
            self.writes.append(service)
            data = service_data or {}
            self.codes["b"] = {"name": data["name"], "code": data["code"]}
            return None
        if service != "get_codes":
            raise HomeAssistantError("write failed")
        if self.mode == "error":
            raise HomeAssistantError("cloud unreachable")
        if self.mode == "invalid":
            return None
        if self.mode == "missing_code":
            return {self.entity_id: {"a": {"name": "[KM:1] Guest"}}}
        codes = dict(self.codes)
        if self.mode == "tag_failure":
            codes["b"] = {"name": "Untagged", "code": "5678"}
        return {self.entity_id: codes}


def _provider(fake: Any) -> Any:
    """Build a real provider whose service calls hit *fake*."""
    provider_hass = MagicMock()
    provider_hass.services.async_call = AsyncMock(side_effect=fake.call)
    entry = MagicMock()
    entry.data = {"start_from": 1, "slots": 2}
    if isinstance(fake, _FakeAkuvox):
        entry.data[CONF_AKUVOX_NON_PAGINATED_USER_LIST] = False
    entry.options = {}
    return fake.provider_cls(
        hass=provider_hass,
        lock_entity_id=fake.entity_id,
        keymaster_config_entry=entry,
        device_registry=MagicMock(),
        entity_registry=MagicMock(),
    )


def _lock(entry_id: str, provider: Any) -> KeymasterLock:
    """Create a connected lock with two managed slots."""
    lock = KeymasterLock(
        lock_name=entry_id,
        lock_entity_id=f"lock.{entry_id}",
        keymaster_config_entry_id=entry_id,
    )
    lock.code_slots = {1: KeymasterCodeSlot(number=1), 2: KeymasterCodeSlot(number=2)}
    lock.provider = provider
    lock.connected = True
    return lock


def _occupancy(lock: KeymasterLock) -> dict[int, bool | None]:
    """Return each slot's lock-reported occupancy."""
    return {num: slot.lock_in_use for num, slot in (lock.code_slots or {}).items()}


def _coordinator(hass: HomeAssistant) -> KeymasterCoordinator:
    """Return a coordinator that refreshes connected locks without storage."""
    coordinator = KeymasterCoordinator(hass)
    coordinator._initial_setup_done_event.set()
    coordinator._async_save_data = AsyncMock()
    coordinator._schedule_quick_refresh_if_needed = AsyncMock()
    coordinator._update_door_and_lock_state = AsyncMock()

    async def stay_connected(kmlock: KeymasterLock) -> bool:
        return True

    coordinator._connect_and_update_lock = stay_connected
    return coordinator


@pytest.mark.parametrize(
    ("fake_cls", "failure", "observed_during_failure"),
    [
        (_FakeAkuvox, "error", None),
        (_FakeAkuvox, "invalid", None),
        (_FakeAkuvox, "incomplete", True),
        (_FakeAkuvox, "missing_pin", None),
        (_FakeSchlage, "error", None),
        (_FakeSchlage, "invalid", None),
        (_FakeSchlage, "missing_code", None),
        (_FakeSchlage, "tag_failure", True),
    ],
)
async def test_failed_read_revokes_confirmed_vacancy(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    fake_cls: type,
    failure: str,
    observed_during_failure: bool | None,
) -> None:
    """Test a failed read unpublishes a confirmed vacancy until a good read."""
    coordinator = _coordinator(hass)
    failing_fake, healthy_fake = fake_cls(), fake_cls()
    failing = _lock("failing", _provider(failing_fake))
    healthy = _lock("healthy", _provider(healthy_fake))
    coordinator.kmlocks = {"failing": failing, "healthy": healthy}
    listeners = {}
    for entry_id in coordinator.kmlocks:
        listeners[entry_id] = MagicMock()
        coordinator.async_get_lock_coordinator(entry_id).async_add_listener(listeners[entry_id])

    async def refresh() -> None:
        for listener in listeners.values():
            listener.reset_mock()
        await coordinator._async_refresh()
        await asyncio.sleep(0)

    await refresh()
    assert _occupancy(failing) == {1: True, 2: False}
    assert _occupancy(healthy) == {1: True, 2: False}
    listeners["failing"].assert_called()

    failing_fake.mode = failure
    await refresh()
    assert _occupancy(failing) == {1: observed_during_failure, 2: None}
    listeners["failing"].assert_called()
    assert _occupancy(healthy) == {1: True, 2: False}
    listeners["healthy"].assert_not_called()
    assert coordinator.last_update_success is True

    # A repeated failure keeps the slots unconfirmed and warns only once.
    await refresh()
    assert _occupancy(failing) == {1: observed_during_failure, 2: None}
    assert caplog.text.count("slot occupancy is unconfirmed") == 1

    failing_fake.mode = "ok"
    await refresh()
    assert _occupancy(failing) == {1: True, 2: False}
    listeners["failing"].assert_called()
    assert "failing: User code read recovered" in caplog.text
    await coordinator.async_shutdown()


@pytest.mark.parametrize("fake_cls", [_FakeAkuvox, _FakeSchlage])
async def test_readd_after_confirmed_vacancy_is_unconfirmed(
    hass: HomeAssistant, fake_cls: type
) -> None:
    """Test re-adding a PIN to a vacant slot publishes unconfirmed until read back."""
    coordinator = _coordinator(hass)
    fake = fake_cls()
    lock = _lock("lock", _provider(fake))
    coordinator.kmlocks = {"lock": lock}
    published: list[bool | None] = []
    listener = MagicMock(side_effect=lambda: published.append(_occupancy(lock)[2]))
    coordinator.async_get_lock_coordinator("lock").async_add_listener(listener)

    async def refresh() -> None:
        published.clear()
        await coordinator._async_refresh()
        await asyncio.sleep(0)

    await refresh()
    assert _occupancy(lock) == {1: True, 2: False}
    assert published[-1] is False

    assert lock.code_slots is not None
    slot = lock.code_slots[2]
    slot.enabled = True
    slot.active = True
    slot.pin = "4321"
    await refresh()
    assert len(fake.writes) == 1
    assert _occupancy(lock) == {1: True, 2: None}
    assert published
    assert all(value is None for value in published)

    await refresh()
    assert _occupancy(lock) == {1: True, 2: True}
    assert published[-1] is True
    assert len(fake.writes) == 1
    assert slot.pin == "4321"
    await coordinator.async_shutdown()
