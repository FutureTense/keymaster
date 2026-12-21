"""Tests for the Local Akuvox lock provider."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest

from custom_components.keymaster.const import CONF_AKUVOX_NON_PAGINATED_USER_LIST
from custom_components.keymaster.exceptions import UsercodeReadError
from custom_components.keymaster.failure_history import (
    FailureAttempt,
    Operation,
    Reason,
    Step,
    get_history,
    start_history,
)
from custom_components.keymaster.providers._base import CodeSlot
from custom_components.keymaster.providers.akuvox import (
    AKUVOX_DOMAIN,
    AKUVOX_WEBHOOK_EVENT,
    AkuvoxLockProvider,
    _is_local_user,
    _make_tagged_name,
    _parse_tag,
    _user_key,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def mock_hass():
    """Create a mock Home Assistant instance."""
    hass = MagicMock(spec=HomeAssistant)
    hass.config_entries = MagicMock()
    hass.services = MagicMock()
    hass.services.async_call = AsyncMock()
    hass.bus = MagicMock()
    hass.bus.async_listen = MagicMock(return_value=MagicMock())
    hass.async_create_task = MagicMock()
    return hass


@pytest.fixture
def mock_entity_registry():
    """Create a mock entity registry."""
    return MagicMock()


@pytest.fixture
def mock_device_registry():
    """Create a mock device registry."""
    return MagicMock()


@pytest.fixture
def mock_config_entry():
    """Create a mock keymaster config entry."""
    entry = MagicMock()
    entry.entry_id = "keymaster_test_entry"
    entry.data = {"start_from": 1, "slots": 6, CONF_AKUVOX_NON_PAGINATED_USER_LIST: False}
    return entry


@pytest.fixture
def provider(mock_hass, mock_entity_registry, mock_device_registry, mock_config_entry):
    """Create an AkuvoxLockProvider instance."""
    return AkuvoxLockProvider(
        hass=mock_hass,
        lock_entity_id="lock.akuvox_relay_a",
        keymaster_config_entry=mock_config_entry,
        device_registry=mock_device_registry,
        entity_registry=mock_entity_registry,
    )


async def test_failure_history_for_incomplete_pagination(provider, mock_hass):
    """A failed later page records incomplete read without retaining its payload."""
    mock_hass.data = {}
    start_history(mock_hass, provider.keymaster_config_entry.entry_id)
    user = _make_user("1", "[KM:1] SECRET_NAME", "SECRET_PIN")
    mock_hass.services.async_call.side_effect = [
        {"users": [user]},
        HomeAssistantError("SECRET_CREDENTIAL"),
    ]
    with pytest.raises(UsercodeReadError):
        await provider.async_get_usercodes()
    history = get_history(mock_hass, provider.keymaster_config_entry.entry_id)
    assert history is not None
    assert history.records[-1].reason == Reason.INCOMPLETE_READ
    assert "SECRET" not in repr(history.records)


async def test_failed_page_records_one_specific_failure_per_attempt(provider, mock_hass):
    """A later page error coalesces instead of adding an incomplete-read duplicate."""
    mock_hass.data = {}
    start_history(mock_hass, provider.keymaster_config_entry.entry_id)
    history = get_history(mock_hass, provider.keymaster_config_entry.entry_id)
    assert history is not None
    user = _make_user("1", "[KM:1] SECRET_NAME", "SECRET_PIN")
    mock_hass.services.async_call.side_effect = [
        {"users": [user]},
        HomeAssistantError("SECRET"),
        {"users": [user]},
        HomeAssistantError("SECRET"),
    ]
    for _ in range(2):
        with FailureAttempt(history, Operation.READ), pytest.raises(UsercodeReadError):
            await provider.async_get_usercodes()
    assert len(history.records) == 1
    assert history.records[0].reason == Reason.SERVICE_FAILED
    assert history.records[0].count == 2
    assert "SECRET" not in repr(history.records)


@pytest.mark.parametrize(
    ("operation", "has_user", "list_failed", "expected_service", "step"),
    [
        (Operation.SET, False, True, "list_users", Step.READ_CODES),
        (Operation.CLEAR, False, True, "list_users", Step.READ_CODES),
        (Operation.SET, False, False, "add_user", Step.ADD),
        (Operation.SET, True, False, "modify_user", Step.UPDATE),
        (Operation.CLEAR, True, False, "delete_user", Step.DELETE),
    ],
)
async def test_write_service_failure_step(
    provider, mock_hass, *, operation, has_user, list_failed, expected_service, step
):
    """Keep the same reason while identifying which service failed."""
    mock_hass.data = {}
    entry = provider.keymaster_config_entry
    entry.data[CONF_AKUVOX_NON_PAGINATED_USER_LIST] = True
    start_history(mock_hass, entry.entry_id)
    history = get_history(mock_hass, entry.entry_id)
    assert history is not None
    error = HomeAssistantError("SECRET_RAW_SERVICE_DATA")
    users = [_make_user("SECRET_ID", "[KM:1] SECRET_NAME", "SECRET_PIN")] if has_user else []
    mock_hass.services.async_call.side_effect = (
        [error] if list_failed else [{"users": users}, error]
    )
    with FailureAttempt(history, operation, 1):
        if operation is Operation.SET:
            assert not await provider.async_set_usercode(1, "NEW_SECRET_PIN")
        else:
            assert not await provider.async_clear_usercode(1)
    assert mock_hass.services.async_call.call_args.args == (AKUVOX_DOMAIN, expected_service)
    assert [(r.operation, r.reason, r.step, r.exception_class) for r in history.records] == [
        (operation, Reason.SERVICE_FAILED, step, "HomeAssistantError")
    ]
    assert "SECRET" not in repr(history.records)


def _make_user(
    device_id: str,
    name: str,
    private_pin: str = "",
    source_type: str | None = "1",
    user_type: str = "0",
) -> dict:
    """Create a user dict matching list_users response format."""
    return {
        "id": device_id,
        "name": name,
        "private_pin": private_pin,
        "source_type": source_type,
        "user_type": user_type,
        "user_id": f"uid_{device_id}",
        "card_code": "",
        "schedule_relay": "1001-1",
        "lift_floor_num": "1",
        "web_relay": "",
    }


def _device(list_response: dict, *write_results: object):
    """Return an ``async_call`` side effect for a paginating Akuvox device.

    ``list_users`` serves the users in *list_response* in pages of 10; the
    parameterless call returns the first page.  Other services return or
    raise *write_results* in order.
    """
    users = list_response["lock.akuvox_relay_a"]["users"]
    pending = list(write_results)

    async def _call(domain, service, service_data=None, **kwargs):
        if service == "list_users":
            page = (service_data or {}).get("page") or 1
            return {"lock.akuvox_relay_a": {"users": users[(page - 1) * 10 : page * 10]}}
        result = pending.pop(0)
        if isinstance(result, BaseException):
            raise result
        return result

    return _call


def _write_calls(provider) -> list:
    """Return service calls other than ``list_users``."""
    return [
        c for c in provider.hass.services.async_call.call_args_list if c.args[1] != "list_users"
    ]


def _occupied(result: list[CodeSlot]) -> list[CodeSlot]:
    """Return reported slots, excluding confirmed vacancies."""
    return [r for r in result if r != CodeSlot(slot_num=r.slot_num)]


def _vacant(result: list[CodeSlot]) -> list[int]:
    """Return slot numbers reported as confirmed vacant."""
    return [r.slot_num for r in result if r == CodeSlot(slot_num=r.slot_num)]


# ---------------------------------------------------------------------------
# Helper function tests
# ---------------------------------------------------------------------------


class TestHelperFunctions:
    """Tests for module-level helpers."""

    def test_user_key_prefers_id_then_user_id(self):
        """Test users are keyed by id, falling back to user_id."""
        assert _user_key({"id": 7, "user_id": "u"}) == ("id", "7")
        assert _user_key({"id": None, "user_id": "u"}) == ("user_id", "u")

    def test_make_tagged_name_with_name(self):
        """Test tagged name with friendly name."""
        assert _make_tagged_name(1, "Guest") == "[KM:1] Guest"

    def test_make_tagged_name_without_name(self):
        """Test tagged name defaults to 'Code Slot N'."""
        assert _make_tagged_name(5) == "[KM:5] Code Slot 5"

    def test_make_tagged_name_none_name(self):
        """Test tagged name with explicit None."""
        assert _make_tagged_name(3, None) == "[KM:3] Code Slot 3"

    def test_parse_tag_valid(self):
        """Test parsing a valid tag."""
        assert _parse_tag("[KM:1] Guest") == (1, "Guest")

    def test_parse_tag_large_slot(self):
        """Test parsing a large slot number."""
        assert _parse_tag("[KM:99] Family") == (99, "Family")

    def test_parse_tag_no_tag(self):
        """Test parsing name without a tag."""
        assert _parse_tag("Guest Code") == (None, "Guest Code")

    def test_parse_tag_empty_string(self):
        """Test parsing an empty string."""
        assert _parse_tag("") == (None, "")

    # -- _is_local_user -------------------------------------------------------

    def test_is_local_user_tagged_always_passes(self):
        """Tagged [KM:XX] users are always considered local."""
        assert _is_local_user({"name": "[KM:1] Test", "source_type": "2", "user_type": "0"}) is True

    def test_is_local_user_tagged_no_source_type(self):
        """Tagged user with no source_type still passes."""
        assert _is_local_user({"name": "[KM:5] Foo", "user_type": "0"}) is True

    def test_is_local_user_source_type_1(self):
        """A08S/E18C pattern: source_type '1' is local."""
        assert _is_local_user({"source_type": "1", "user_type": "0"}) is True

    def test_is_local_user_source_type_local(self):
        """E18C alternate firmware: source_type 'local' is local."""
        assert _is_local_user({"source_type": "local", "user_type": "0"}) is True

    def test_is_local_user_source_type_2(self):
        """A08S/E18C pattern: source_type '2' is cloud (numeric variant)."""
        assert _is_local_user({"source_type": "2", "user_type": "0"}) is False

    def test_is_local_user_source_type_cloud_lowercase(self):
        """E18C pattern: source_type 'cloud' is cloud."""
        assert _is_local_user({"source_type": "cloud", "user_type": "0"}) is False

    def test_is_local_user_source_type_cloud_capitalized(self):
        """E18C pattern: source_type 'Cloud' is cloud (case-insensitive)."""
        assert _is_local_user({"source_type": "Cloud", "user_type": "0"}) is False

    def test_is_local_user_source_type_local_capitalized(self):
        """E18C pattern: source_type 'Local' is local (case-insensitive)."""
        assert _is_local_user({"source_type": "Local", "user_type": "0"}) is True

    def test_is_local_user_none_source_local_user_type(self):
        """X916 pattern: source_type None, user_type '-1' is local."""
        assert _is_local_user({"source_type": None, "user_type": "-1"}) is True

    def test_is_local_user_none_source_cloud_user_type(self):
        """X916 pattern: source_type None, user_type '0' is cloud."""
        assert _is_local_user({"source_type": None, "user_type": "0"}) is False

    def test_is_local_user_missing_source_type(self):
        """Missing source_type key falls back to user_type."""
        assert _is_local_user({"user_type": "-1"}) is True

    def test_is_local_user_missing_both(self):
        """Missing both fields is not local."""
        assert _is_local_user({}) is False


# ---------------------------------------------------------------------------
# Properties
# ---------------------------------------------------------------------------


class TestProperties:
    """Tests for provider properties."""

    def test_domain(self, provider):
        """Test domain property."""
        assert provider.domain == "local_akuvox"

    def test_supports_connection_status(self, provider):
        """Test supports_connection_status property."""
        assert provider.supports_connection_status is True

    def test_supports_push_updates(self, provider):
        """Test supports_push_updates property."""
        assert provider.supports_push_updates is True

    def test_lock_event_label_is_authoritative(self, provider):
        """Test lock_event_label_is_authoritative property."""
        assert provider.lock_event_label_is_authoritative is True


# ---------------------------------------------------------------------------
# async_connect
# ---------------------------------------------------------------------------


class TestAsyncConnect:
    """Tests for async_connect."""

    async def test_connect_success(self, provider):
        """Test successful connection to lock."""
        lock_entry = MagicMock()
        lock_entry.config_entry_id = "akuvox_entry_1"
        lock_entry.device_id = "device_1"
        provider.entity_registry.async_get.return_value = lock_entry

        akuvox_entry = MagicMock()
        provider.hass.config_entries.async_get_entry.return_value = akuvox_entry

        provider.hass.data = {AKUVOX_DOMAIN: {"akuvox_entry_1": MagicMock()}}

        device_entry = MagicMock()
        device_entry.identifiers = {(AKUVOX_DOMAIN, "aabbccddee")}
        provider.device_registry.async_get.return_value = device_entry

        result = await provider.async_connect()
        assert result is True
        assert provider._connected is True
        assert provider._akuvox_device_id == "aabbccddee"
        assert provider.lock_config_entry_id == "akuvox_entry_1"

    async def test_connect_lock_not_in_entity_registry(self, provider):
        """Test connect fails when lock entity not found."""
        provider.entity_registry.async_get.return_value = None

        result = await provider.async_connect()
        assert result is False
        assert provider._connected is False

    async def test_connect_lock_no_config_entry(self, provider):
        """Test connect fails when lock has no config entry."""
        lock_entry = MagicMock()
        lock_entry.config_entry_id = None
        provider.entity_registry.async_get.return_value = lock_entry

        result = await provider.async_connect()
        assert result is False

    async def test_connect_akuvox_config_entry_not_found(self, provider):
        """Test connect fails when akuvox config entry doesn't exist."""
        lock_entry = MagicMock()
        lock_entry.config_entry_id = "akuvox_entry_1"
        provider.entity_registry.async_get.return_value = lock_entry
        provider.hass.config_entries.async_get_entry.return_value = None

        result = await provider.async_connect()
        assert result is False

    async def test_connect_runtime_data_missing(self, provider):
        """Test connect fails when coordinator not in hass.data."""
        lock_entry = MagicMock()
        lock_entry.config_entry_id = "akuvox_entry_1"
        provider.entity_registry.async_get.return_value = lock_entry

        akuvox_entry = MagicMock()
        provider.hass.config_entries.async_get_entry.return_value = akuvox_entry

        provider.hass.data = {}

        result = await provider.async_connect()
        assert result is False

    async def test_connect_no_device_entry(self, provider):
        """Test connect fails when device not in registry."""
        lock_entry = MagicMock()
        lock_entry.config_entry_id = "akuvox_entry_1"
        lock_entry.device_id = "device_1"
        provider.entity_registry.async_get.return_value = lock_entry

        akuvox_entry = MagicMock()
        provider.hass.config_entries.async_get_entry.return_value = akuvox_entry

        provider.hass.data = {AKUVOX_DOMAIN: {"akuvox_entry_1": MagicMock()}}
        provider.device_registry.async_get.return_value = None

        result = await provider.async_connect()
        assert result is False

    async def test_connect_no_device_id_on_lock(self, provider):
        """Test connect fails when lock entity has no device_id."""
        lock_entry = MagicMock()
        lock_entry.config_entry_id = "akuvox_entry_1"
        lock_entry.device_id = None
        provider.entity_registry.async_get.return_value = lock_entry

        akuvox_entry = MagicMock()
        provider.hass.config_entries.async_get_entry.return_value = akuvox_entry

        provider.hass.data = {AKUVOX_DOMAIN: {"akuvox_entry_1": MagicMock()}}

        result = await provider.async_connect()
        assert result is False

    async def test_connect_no_akuvox_identifier(self, provider):
        """Test connect fails when device has no local_akuvox identifier."""
        lock_entry = MagicMock()
        lock_entry.config_entry_id = "akuvox_entry_1"
        lock_entry.device_id = "device_1"
        provider.entity_registry.async_get.return_value = lock_entry

        akuvox_entry = MagicMock()
        provider.hass.config_entries.async_get_entry.return_value = akuvox_entry

        provider.hass.data = {AKUVOX_DOMAIN: {"akuvox_entry_1": MagicMock()}}

        device_entry = MagicMock()
        device_entry.identifiers = {("other_domain", "some_id")}
        provider.device_registry.async_get.return_value = device_entry

        result = await provider.async_connect()
        assert result is False


# ---------------------------------------------------------------------------
# async_is_connected
# ---------------------------------------------------------------------------


class TestAsyncIsConnected:
    """Tests for async_is_connected."""

    async def test_connected_when_all_checks_pass(self, provider):
        """Test is_connected returns True when everything is valid."""
        provider._akuvox_device_id = "aabbccddee"
        provider.lock_config_entry_id = "akuvox_entry_1"

        lock_entry = MagicMock()
        lock_entry.config_entry_id = "akuvox_entry_1"
        provider.entity_registry.async_get.return_value = lock_entry

        provider.hass.config_entries.async_get_entry.return_value = MagicMock()
        provider.hass.data = {AKUVOX_DOMAIN: {"akuvox_entry_1": MagicMock()}}

        result = await provider.async_is_connected()
        assert result is True
        assert provider._connected is True

    async def test_not_connected_no_device_id(self, provider):
        """Test is_connected returns False when no akuvox_device_id."""
        provider._akuvox_device_id = None

        result = await provider.async_is_connected()
        assert result is False

    async def test_not_connected_no_lock_entry(self, provider):
        """Test is_connected returns False when lock not in registry."""
        provider._akuvox_device_id = "aabbccddee"
        provider.entity_registry.async_get.return_value = None

        result = await provider.async_is_connected()
        assert result is False

    async def test_not_connected_no_config_entry(self, provider):
        """Test is_connected returns False when config entry missing."""
        provider._akuvox_device_id = "aabbccddee"

        lock_entry = MagicMock()
        lock_entry.config_entry_id = "akuvox_entry_1"
        provider.entity_registry.async_get.return_value = lock_entry

        provider.hass.config_entries.async_get_entry.return_value = None

        result = await provider.async_is_connected()
        assert result is False

    async def test_not_connected_coordinator_missing(self, provider):
        """Test is_connected returns False when coordinator not in hass.data."""
        provider._akuvox_device_id = "aabbccddee"

        lock_entry = MagicMock()
        lock_entry.config_entry_id = "akuvox_entry_1"
        provider.entity_registry.async_get.return_value = lock_entry

        provider.hass.config_entries.async_get_entry.return_value = MagicMock()
        provider.hass.data = {}

        result = await provider.async_is_connected()
        assert result is False

    async def test_syncs_stale_config_entry_id(self, provider):
        """Test is_connected syncs lock_config_entry_id from entity registry."""
        provider._akuvox_device_id = "aabbccddee"
        provider.lock_config_entry_id = "old_entry_id"

        lock_entry = MagicMock()
        lock_entry.config_entry_id = "new_entry_id"
        provider.entity_registry.async_get.return_value = lock_entry

        provider.hass.config_entries.async_get_entry.return_value = MagicMock()
        provider.hass.data = {AKUVOX_DOMAIN: {"new_entry_id": MagicMock()}}

        result = await provider.async_is_connected()
        assert result is True
        assert provider.lock_config_entry_id == "new_entry_id"


# ---------------------------------------------------------------------------
# async_get_usercodes
# ---------------------------------------------------------------------------


class TestAsyncGetUsercodes:
    """Tests for async_get_usercodes."""

    async def test_returns_tagged_codes(self, provider):
        """Test tagged users are returned with correct slot numbers."""
        provider.hass.services.async_call.side_effect = _device(
            {
                "lock.akuvox_relay_a": {
                    "users": [
                        _make_user("10", "[KM:1] Guest", "1234"),
                        _make_user("11", "[KM:2] Family", "5678"),
                    ]
                }
            }
        )

        result = _occupied(await provider.async_get_usercodes())
        assert len(result) == 2
        assert result[0].slot_num == 1
        assert result[0].code == "1234"
        assert result[0].name == "Guest"
        assert result[1].slot_num == 2
        assert result[1].code == "5678"
        assert result[1].name == "Family"

    async def test_empty_users(self, provider):
        """Test a successful empty user list reports every managed slot vacant."""
        provider.hass.services.async_call.side_effect = _device(
            {"lock.akuvox_relay_a": {"users": []}}
        )
        result = await provider.async_get_usercodes()
        assert result == [CodeSlot(slot_num=n, code=None, in_use=False) for n in range(1, 7)]
        assert provider.hass.services.async_call.call_count == 1

    async def test_service_error_raises(self, provider):
        """Test a service error raises instead of reporting an empty lock."""
        provider.hass.services.async_call.side_effect = HomeAssistantError("boom")
        with pytest.raises(UsercodeReadError) as err:
            await provider.async_get_usercodes()
        assert err.value.observed == []

    async def test_non_dict_response(self, provider):
        """Test a non-dict response raises."""
        provider.hass.services.async_call.return_value = None
        with pytest.raises(UsercodeReadError):
            await provider.async_get_usercodes()

    async def test_non_dict_entity_response(self, provider):
        """Test a non-dict per-entity response raises."""
        provider.hass.services.async_call.return_value = {
            "lock.akuvox_relay_a": "unexpected_string"
        }
        with pytest.raises(UsercodeReadError):
            await provider.async_get_usercodes()

    @pytest.mark.parametrize(
        "field",
        [
            ("name", None),
            ("user_id", None),
            ("id", 10),
            ("private_pin", 1234),
            ("private_pin", ...),
        ],
        ids=["null_name", "null_user_id", "non_str_id", "non_str_pin", "missing_pin"],
    )
    async def test_malformed_user_raises(self, provider, field):
        """Test a user row missing required fields is invalid, not vacant."""
        key, value = field
        user = _make_user("10", "[KM:1] Guest", "1234")
        if value is ...:
            del user[key]
        else:
            user[key] = value
        provider.hass.services.async_call.return_value = {"lock.akuvox_relay_a": {"users": [user]}}
        with pytest.raises(UsercodeReadError) as err:
            await provider.async_get_usercodes()
        assert err.value.observed == []

    @pytest.mark.parametrize("user", [{}, {"name": "[KM:1] Guest", "private_pin": "1234"}])
    async def test_incomplete_user_row_raises(self, provider, user):
        """Test rows lacking the serialized ``User`` fields are invalid."""
        provider.hass.services.async_call.return_value = {"lock.akuvox_relay_a": {"users": [user]}}
        with pytest.raises(UsercodeReadError):
            await provider.async_get_usercodes()

    async def test_nullable_user_fields_are_valid(self, provider):
        """Test ``None`` id and PIN, which ``User`` allows, still read successfully."""
        no_pin = _make_user("11", "[KM:2] Card Only")
        no_pin["private_pin"] = None
        no_id = _make_user("12", "[KM:3] Guest", "5678")
        no_id["id"] = None
        provider.hass.services.async_call.side_effect = _device(
            {"lock.akuvox_relay_a": {"users": [no_pin, no_id]}}
        )

        result = await provider.async_get_usercodes()

        assert _occupied(result) == [
            CodeSlot(slot_num=2, code=None, in_use=False, name="Card Only"),
            CodeSlot(slot_num=3, code="5678", in_use=True, name="Guest"),
        ]
        assert _vacant(result) == [1, 4, 5, 6]

    async def test_tags_untagged_users_via_modify(self, provider):
        """Test untagged users with PINs get tagged via modify_user."""
        provider.hass.services.async_call.side_effect = _device(
            # list_users response
            {
                "lock.akuvox_relay_a": {
                    "users": [
                        _make_user("10", "Front Door Guest", "1234"),
                    ]
                }
            },
            # modify_user call (tagging)
            None,
        )

        result = _occupied(await provider.async_get_usercodes())
        assert len(result) == 1
        assert result[0].slot_num == 1
        assert result[0].code == "1234"
        assert result[0].name == "Front Door Guest"

        # Verify modify_user was called with the tagged name
        modify_call = _write_calls(provider)[0]
        assert modify_call == call(
            AKUVOX_DOMAIN,
            "modify_user",
            service_data={"id": "10", "name": "[KM:1] Front Door Guest"},
            target={"entity_id": "lock.akuvox_relay_a"},
            blocking=True,
        )

    async def test_untagged_users_without_pin_ignored(self, provider):
        """Test untagged users without a PIN are not assigned slots."""
        provider.hass.services.async_call.side_effect = _device(
            {
                "lock.akuvox_relay_a": {
                    "users": [
                        _make_user("10", "No PIN User", ""),
                    ]
                }
            }
        )

        result = _occupied(await provider.async_get_usercodes())
        assert result == []

    async def test_cloud_users_filtered_out(self, provider):
        """Test cloud-provisioned users are excluded."""
        provider.hass.services.async_call.side_effect = _device(
            {
                "lock.akuvox_relay_a": {
                    "users": [
                        _make_user("10", "[KM:1] Local", "1234", source_type="1"),
                        _make_user("20", "Cloud User", "5678", source_type="2"),
                    ]
                }
            }
        )

        result = _occupied(await provider.async_get_usercodes())
        assert len(result) == 1
        assert result[0].slot_num == 1
        assert result[0].name == "Local"

    async def test_x916_local_users_accepted(self, provider):
        """X916 pattern: source_type None, user_type '-1' accepted as local."""
        provider.hass.services.async_call.side_effect = _device(
            {
                "lock.akuvox_relay_a": {
                    "users": [
                        _make_user(
                            "10",
                            "[KM:1] Local",
                            "1234",
                            source_type=None,
                            user_type="-1",
                        ),
                        _make_user(
                            "20",
                            "Cloud User",
                            "5678",
                            source_type=None,
                            user_type="0",
                        ),
                    ]
                }
            }
        )

        result = _occupied(await provider.async_get_usercodes())
        assert len(result) == 1
        assert result[0].slot_num == 1
        assert result[0].name == "Local"

    async def test_tagged_outside_managed_range_ignored(self, provider):
        """Test tagged users outside managed range are excluded."""
        provider.hass.services.async_call.side_effect = _device(
            {
                "lock.akuvox_relay_a": {
                    "users": [
                        _make_user("10", "[KM:1] InRange", "1234"),
                        _make_user("11", "[KM:99] OutOfRange", "5678"),
                    ]
                }
            }
        )

        result = _occupied(await provider.async_get_usercodes())
        assert len(result) == 1
        assert result[0].slot_num == 1

    async def test_untagged_no_available_slot(self, provider):
        """Test untagged users are skipped when no slots available."""
        # Config: slots 1-6, fill all 6 tagged
        provider.hass.services.async_call.side_effect = _device(
            {
                "lock.akuvox_relay_a": {
                    "users": [
                        _make_user(str(i), f"[KM:{i}] User{i}", f"{1000 + i}") for i in range(1, 7)
                    ]
                    + [_make_user("99", "Overflow", "9999")]
                }
            }
        )

        result = _occupied(await provider.async_get_usercodes())
        assert len(result) == 6

    async def test_tagging_failure_still_returns_code(self, provider):
        """Test that tagging failure doesn't prevent code from being returned."""
        provider.hass.services.async_call.side_effect = _device(
            # list_users
            {"lock.akuvox_relay_a": {"users": [_make_user("10", "FailTag", "1234")]}},
            # modify_user raises
            HomeAssistantError("modify failed"),
        )

        result = _occupied(await provider.async_get_usercodes())
        assert len(result) == 1
        assert result[0].slot_num == 1
        assert result[0].code == "1234"

    async def test_mixed_tagged_and_untagged(self, provider):
        """Test mixed tagged/untagged users are handled correctly."""
        provider.hass.services.async_call.side_effect = _device(
            # list_users
            {
                "lock.akuvox_relay_a": {
                    "users": [
                        _make_user("10", "[KM:2] Existing", "1111"),
                        _make_user("11", "New User", "2222"),
                    ]
                }
            },
            # modify_user for tagging (slot 1, since 2 is taken)
            None,
        )

        result = _occupied(await provider.async_get_usercodes())
        assert len(result) == 2
        slots = {r.slot_num for r in result}
        assert slots == {1, 2}

    async def test_response_unwrap_without_entity_key(self, provider):
        """Test response handling when not wrapped in entity key."""
        users = [_make_user("10", "[KM:1] Direct", "1234")]

        async def _call(domain, service, service_data=None, **kwargs):
            page = (service_data or {}).get("page") or 1
            return {"users": users if page == 1 else []}

        provider.hass.services.async_call.side_effect = _call

        result = _occupied(await provider.async_get_usercodes())
        assert len(result) == 1
        assert result[0].name == "Direct"


class TestAkuvoxVacancyReporting:
    """Tests for confirmed vacancy reporting on virtual slots."""

    @pytest.mark.parametrize("setting", [None, True], ids=["existing-entry", "explicit"])
    async def test_full_list_allows_vacancy_add_and_modify(self, provider, setting):
        """A validated 18-user full list is complete without any page requests."""
        if setting is None:
            del provider.keymaster_config_entry.data[CONF_AKUVOX_NON_PAGINATED_USER_LIST]
        else:
            provider.keymaster_config_entry.data[CONF_AKUVOX_NON_PAGINATED_USER_LIST] = setting
        provider.keymaster_config_entry.data.update({"start_from": 40, "slots": 5})
        users = [_make_user(str(i), f"Cloud {i}", "", source_type="2") for i in range(16)]
        users.extend(
            [
                _make_user("20", "[KM:40] Existing", "1234"),
                _make_user("21", "[KM:41] Other", "5678"),
            ]
        )
        listing = {"lock.akuvox_relay_a": {"users": users}}

        async def _call(domain, service, **kwargs):
            return listing if service == "list_users" else None

        provider.hass.services.async_call.side_effect = _call
        assert await provider._async_list_users() == (users, True)
        result = await provider.async_get_usercodes()
        assert _vacant(result) == [42, 43, 44]
        assert [slot.slot_num for slot in _occupied(result)] == [40, 41]
        assert await provider.async_set_usercode(43, "9999", "New")
        assert await provider.async_set_usercode(40, "4321")
        writes = _write_calls(provider)
        assert [c.args[1] for c in writes] == ["add_user", "modify_user"]
        assert writes[0].kwargs["service_data"]["name"] == "[KM:43] New"
        assert writes[1].kwargs["service_data"]["id"] == "20"
        reads = [
            c for c in provider.hass.services.async_call.call_args_list if c.args[1] == "list_users"
        ]
        assert len(reads) == 4
        assert all("service_data" not in c.kwargs for c in reads)

    async def test_partially_occupied_range(self, provider):
        """Test unoccupied managed slots are reported vacant."""
        provider.hass.services.async_call.side_effect = _device(
            {
                "lock.akuvox_relay_a": {
                    "users": [
                        _make_user("10", "[KM:2] Guest", "1234"),
                        _make_user("11", "[KM:5] Family", "5678"),
                        _make_user("12", "[KM:9] Outside", "9999"),
                        _make_user("13", "Cloud User", "4321", source_type="2"),
                    ]
                }
            }
        )

        result = await provider.async_get_usercodes()

        assert [(r.slot_num, r.in_use) for r in _occupied(result)] == [(2, True), (5, True)]
        assert _vacant(result) == [1, 3, 4, 6]

    async def test_users_on_later_pages_are_not_vacant(self, provider):
        """Test users beyond the first page occupy their slots."""
        users = [_make_user(str(i), f"Cloud {i}", "", source_type="2") for i in range(20, 30)]
        users.append(_make_user("40", "[KM:3] Late", "1234"))
        provider.hass.services.async_call.side_effect = _device(
            {"lock.akuvox_relay_a": {"users": users}}
        )

        result = await provider.async_get_usercodes()

        assert [r.slot_num for r in _occupied(result)] == [3]
        assert _vacant(result) == [1, 2, 4, 5, 6]
        pages = [
            (c.kwargs.get("service_data") or {}).get("page")
            for c in provider.hass.services.async_call.call_args_list
        ]
        assert pages == [None, 1, 2, 3]

    async def test_cleared_slot_is_vacant_on_next_snapshot(self, provider):
        """Test a deleted virtual user is reported vacant on the next read."""
        users = [_make_user("10", "[KM:1] Guest", "1234")]

        async def _call(domain, service, service_data=None, **kwargs):
            if service == "list_users":
                page = (service_data or {}).get("page") or 1
                return {"lock.akuvox_relay_a": {"users": list(users) if page == 1 else []}}
            if service == "delete_user":
                users[:] = [u for u in users if u["id"] != service_data["id"]]
            return None

        provider.hass.services.async_call.side_effect = _call

        before = await provider.async_get_usercodes()
        assert 1 not in _vacant(before)
        assert await provider.async_clear_usercode(1) is True
        after = await provider.async_get_usercodes()
        assert _vacant(after) == [1, 2, 3, 4, 5, 6]

    async def test_tagging_failure_slot_not_vacant(self, provider):
        """Test a slot assigned during a failed tag write is not reported vacant."""
        provider.hass.services.async_call.side_effect = _device(
            {"lock.akuvox_relay_a": {"users": [_make_user("10", "FailTag", "1234")]}},
            HomeAssistantError("modify failed"),
        )

        result = await provider.async_get_usercodes()

        assert [r.slot_num for r in _occupied(result)] == [1]
        assert _vacant(result) == [2, 3, 4, 5, 6]

    @pytest.mark.parametrize(
        "bad_page",
        [
            HomeAssistantError("page failed"),
            None,
            {"lock.akuvox_relay_a": {}},
            {"lock.akuvox_relay_a": {"users": "bad"}},
            {"lock.akuvox_relay_a": {"users": ["bad"]}},
        ],
    )
    async def test_incomplete_page_walk_raises_with_observed(self, provider, bad_page):
        """Test a failed or invalid page raises and does not tag from the partial list."""
        baseline = {
            "lock.akuvox_relay_a": {
                "users": [
                    _make_user("10", "[KM:1] Guest", "1234"),
                    _make_user("11", "Untagged", "5678"),
                ]
            }
        }
        provider.hass.services.async_call.side_effect = [baseline, baseline, bad_page]

        with pytest.raises(UsercodeReadError) as err:
            await provider.async_get_usercodes()

        assert err.value.observed == [CodeSlot(slot_num=1, code="1234", in_use=True, name="Guest")]
        assert _write_calls(provider) == []

    async def test_ignored_page_short_list_is_complete(self, provider):
        """Test a device that ignores ``page`` and repeats a short full list."""
        provider.hass.services.async_call.return_value = {
            "lock.akuvox_relay_a": {"users": [_make_user("10", "[KM:1] Guest", "1234")]}
        }

        result = await provider.async_get_usercodes()

        assert [r.slot_num for r in _occupied(result)] == [1]
        assert _vacant(result) == [2, 3, 4, 5, 6]
        assert provider.hass.services.async_call.call_count == 3

    async def test_ignored_page_full_page_is_incomplete(self, provider):
        """Test a repeated full page may be truncated and confirms no vacancy."""
        users = [_make_user(str(i), f"Cloud {i}", "", source_type="2") for i in range(20, 29)]
        users.append(_make_user("40", "[KM:3] Guest", "1234"))
        provider.hass.services.async_call.return_value = {"lock.akuvox_relay_a": {"users": users}}

        with pytest.raises(UsercodeReadError) as err:
            await provider.async_get_usercodes()

        assert [r.slot_num for r in err.value.observed] == [3]
        assert await provider.async_set_usercode(4, "9999") is False
        assert _write_calls(provider) == []

    async def test_page_limit_reports_no_vacancy(self, provider):
        """Test the page walk limit keeps unreported slots unconfirmed."""
        users = [_make_user(str(i), f"[KM:{i}] User", "1234") for i in range(1, 3)]

        async def _call(domain, service, service_data=None, **kwargs):
            page = (service_data or {}).get("page")
            if page is None:
                return {"lock.akuvox_relay_a": {"users": users}}
            return {"lock.akuvox_relay_a": {"users": [_make_user(f"p{page}", "Cloud", "", "2")]}}

        provider.hass.services.async_call.side_effect = _call
        with (
            patch("custom_components.keymaster.providers.akuvox._MAX_USER_PAGES", 3),
            pytest.raises(UsercodeReadError) as err,
        ):
            await provider.async_get_usercodes()

        assert [r.slot_num for r in err.value.observed] == [1, 2]
        assert provider.hass.services.async_call.call_count == 4

    @pytest.mark.parametrize(
        "bad_response",
        [
            HomeAssistantError("boom"),
            None,
            {"lock.akuvox_relay_a": {}},
            {"lock.akuvox_relay_a": {"users": None}},
            {"lock.akuvox_relay_a": {"users": [None]}},
        ],
    )
    @pytest.mark.parametrize("non_paginated", [True, False])
    async def test_failed_read_is_not_empty(self, provider, bad_response, non_paginated):
        """Test failed reads report nothing and block set, clear and get."""
        provider.keymaster_config_entry.data[CONF_AKUVOX_NON_PAGINATED_USER_LIST] = non_paginated
        if isinstance(bad_response, Exception):
            provider.hass.services.async_call.side_effect = bad_response
        else:
            provider.hass.services.async_call.return_value = bad_response

        with pytest.raises(UsercodeReadError):
            await provider.async_get_usercodes()
        assert await provider.async_get_usercode(1) is None
        assert await provider.async_set_usercode(1, "1234") is False
        assert await provider.async_clear_usercode(1) is False
        assert _write_calls(provider) == []

    async def test_clear_unconfirmed_when_list_incomplete(self, provider):
        """Test clear does not report success for a user it could not rule out."""
        baseline = {"lock.akuvox_relay_a": {"users": [_make_user("10", "[KM:2] Other", "1")]}}
        provider.hass.services.async_call.side_effect = [
            baseline,
            baseline,
            HomeAssistantError("page failed"),
        ]

        assert await provider.async_clear_usercode(1) is False
        assert _write_calls(provider) == []

    async def test_set_refuses_add_when_list_incomplete(self, provider):
        """Test set does not add a user when the slot's user may be on a missed page."""
        page1 = [_make_user(str(i), f"Cloud {i}", "", source_type="2") for i in range(20, 30)]
        baseline = {"lock.akuvox_relay_a": {"users": page1}}
        # The slot's tagged user lives on page 2, which fails to load.
        provider.hass.services.async_call.side_effect = [
            baseline,
            baseline,
            HomeAssistantError("page failed"),
        ]

        assert await provider.async_set_usercode(3, "9999", "Guest") is False
        assert _write_calls(provider) == []

    async def test_set_modifies_user_found_on_incomplete_list(self, provider):
        """Test set still updates a slot user that was positively found."""
        baseline = {"lock.akuvox_relay_a": {"users": [_make_user("10", "[KM:3] Guest", "1")]}}
        provider.hass.services.async_call.side_effect = [
            baseline,
            baseline,
            HomeAssistantError("page failed"),
            None,
        ]

        assert await provider.async_set_usercode(3, "9999") is True
        assert [c.args[1] for c in _write_calls(provider)] == ["modify_user"]

    async def test_ignored_page_short_list_allows_set_and_clear(self, provider):
        """Test writes to absent slots work on a device that ignores ``page``."""
        listing = {"lock.akuvox_relay_a": {"users": [_make_user("10", "[KM:1] Guest", "1")]}}

        async def _call(domain, service, service_data=None, **kwargs):
            return listing if service == "list_users" else None

        provider.hass.services.async_call.side_effect = _call

        assert await provider.async_clear_usercode(2) is True
        assert _write_calls(provider) == []
        assert await provider.async_set_usercode(2, "9999", "New") is True
        assert [c.args[1] for c in _write_calls(provider)] == ["add_user"]

    async def test_clear_finds_user_on_later_page(self, provider):
        """Test clear deletes a tagged user found beyond the first page."""
        users = [_make_user(str(i), f"Cloud {i}", "", source_type="2") for i in range(20, 30)]
        users.append(_make_user("40", "[KM:3] Late", "1234"))
        provider.hass.services.async_call.side_effect = _device(
            {"lock.akuvox_relay_a": {"users": users}}, None
        )

        assert await provider.async_clear_usercode(3) is True
        assert _write_calls(provider)[0].kwargs["service_data"] == {"id": "40"}


# ---------------------------------------------------------------------------
# async_get_usercode
# ---------------------------------------------------------------------------


class TestAsyncGetUsercode:
    """Tests for async_get_usercode."""

    async def test_get_existing_code(self, provider):
        """Test getting an existing tagged code."""
        provider.hass.services.async_call.return_value = {
            "lock.akuvox_relay_a": {
                "users": [
                    _make_user("10", "[KM:3] Guest", "1234"),
                ]
            }
        }

        result = await provider.async_get_usercode(3)
        assert result is not None
        assert result.slot_num == 3
        assert result.code == "1234"
        assert result.name == "Guest"
        assert result.in_use is True

    async def test_get_nonexistent_code(self, provider):
        """Test getting a code for an unused slot."""
        provider.hass.services.async_call.return_value = {"lock.akuvox_relay_a": {"users": []}}

        result = await provider.async_get_usercode(5)
        assert result is None

    async def test_get_code_skips_cloud_users(self, provider):
        """Test that cloud users are skipped when looking up a code."""
        provider.hass.services.async_call.return_value = {
            "lock.akuvox_relay_a": {
                "users": [
                    _make_user("10", "Cloud User", "1234", source_type="2"),
                ]
            }
        }

        result = await provider.async_get_usercode(1)
        assert result is None

    async def test_get_code_skips_x916_cloud_users(self, provider):
        """X916 pattern: cloud users (source_type=None, user_type='0') skipped."""
        provider.hass.services.async_call.return_value = {
            "lock.akuvox_relay_a": {
                "users": [
                    _make_user("10", "Cloud User", "1234", source_type=None, user_type="0"),
                ]
            }
        }

        result = await provider.async_get_usercode(1)
        assert result is None

    async def test_get_code_empty_pin(self, provider):
        """Test getting a code with no PIN set."""
        provider.hass.services.async_call.return_value = {
            "lock.akuvox_relay_a": {
                "users": [
                    _make_user("10", "[KM:1] NoPIN", ""),
                ]
            }
        }

        result = await provider.async_get_usercode(1)
        assert result is not None
        assert result.code is None
        assert result.in_use is False


# ---------------------------------------------------------------------------
# async_set_usercode
# ---------------------------------------------------------------------------


class TestAsyncSetUsercode:
    """Tests for async_set_usercode."""

    async def test_set_new_code(self, provider):
        """Test setting a code on an empty slot creates a new user."""
        provider.hass.services.async_call.side_effect = _device(
            # list_users: no existing user for slot 1
            {"lock.akuvox_relay_a": {"users": []}},
            # add_user
            None,
        )

        result = await provider.async_set_usercode(1, "1234", "Guest")
        assert result is True

        add_call = _write_calls(provider)[0]
        assert add_call == call(
            AKUVOX_DOMAIN,
            "add_user",
            service_data={
                "name": "[KM:1] Guest",
                "private_pin": "1234",
                "schedules": "1001",
                "lift_floor_num": "1",
            },
            target={"entity_id": "lock.akuvox_relay_a"},
            blocking=True,
        )

    async def test_update_existing_code(self, provider):
        """Test updating an existing user's code."""
        provider.hass.services.async_call.side_effect = _device(
            # list_users: existing user for slot 1
            {"lock.akuvox_relay_a": {"users": [_make_user("10", "[KM:1] Guest", "1234")]}},
            # modify_user
            None,
        )

        result = await provider.async_set_usercode(1, "5678")
        assert result is True

        modify_call = _write_calls(provider)[0]
        assert modify_call == call(
            AKUVOX_DOMAIN,
            "modify_user",
            service_data={
                "id": "10",
                "name": "[KM:1] Guest",
                "private_pin": "5678",
            },
            target={"entity_id": "lock.akuvox_relay_a"},
            blocking=True,
        )

    async def test_update_existing_with_new_name(self, provider):
        """Test updating both name and code on existing user."""
        provider.hass.services.async_call.side_effect = _device(
            {"lock.akuvox_relay_a": {"users": [_make_user("10", "[KM:1] OldName", "1234")]}},
            None,
        )

        result = await provider.async_set_usercode(1, "5678", "NewName")
        assert result is True

        modify_call = _write_calls(provider)[0]
        assert modify_call[1]["service_data"]["name"] == "[KM:1] NewName"

    async def test_set_code_service_error(self, provider):
        """Test set_usercode returns False on service error."""
        provider.hass.services.async_call.side_effect = _device(
            {"lock.akuvox_relay_a": {"users": []}},
            HomeAssistantError("add failed"),
        )

        result = await provider.async_set_usercode(1, "1234")
        assert result is False

    async def test_set_code_skips_cloud_users(self, provider):
        """Test set_usercode ignores cloud users when searching."""
        provider.hass.services.async_call.side_effect = _device(
            {
                "lock.akuvox_relay_a": {
                    "users": [
                        _make_user("10", "Cloud User", "1234", source_type="2"),
                    ]
                }
            },
            # add_user (creates new since cloud user was skipped)
            None,
        )

        result = await provider.async_set_usercode(1, "5678", "Local")
        assert result is True

        add_call = _write_calls(provider)[0]
        assert add_call[0][1] == "add_user"

    async def test_set_code_skips_x916_cloud_users(self, provider):
        """X916 pattern: cloud users skipped, triggers add_user."""
        provider.hass.services.async_call.side_effect = _device(
            {
                "lock.akuvox_relay_a": {
                    "users": [
                        _make_user(
                            "10",
                            "Cloud User",
                            "1234",
                            source_type=None,
                            user_type="0",
                        ),
                    ]
                }
            },
            None,
        )

        result = await provider.async_set_usercode(1, "5678", "Local")
        assert result is True

        add_call = _write_calls(provider)[0]
        assert add_call[0][1] == "add_user"


# ---------------------------------------------------------------------------


class TestAsyncClearUsercode:
    """Tests for async_clear_usercode."""

    async def test_clear_existing_code(self, provider):
        """Test clearing an existing user code deletes the user."""
        provider.hass.services.async_call.side_effect = _device(
            {"lock.akuvox_relay_a": {"users": [_make_user("10", "[KM:1] Guest", "1234")]}},
            # delete_user
            None,
        )

        result = await provider.async_clear_usercode(1)
        assert result is True

        delete_call = _write_calls(provider)[0]
        assert delete_call == call(
            AKUVOX_DOMAIN,
            "delete_user",
            service_data={"id": "10"},
            target={"entity_id": "lock.akuvox_relay_a"},
            blocking=True,
        )

    async def test_clear_nonexistent_code(self, provider):
        """Test clearing a code that doesn't exist returns True."""
        provider.hass.services.async_call.side_effect = _device(
            {"lock.akuvox_relay_a": {"users": []}}
        )

        result = await provider.async_clear_usercode(5)
        assert result is True

    async def test_clear_code_service_error(self, provider):
        """Test clear_usercode returns False on service error."""
        provider.hass.services.async_call.side_effect = _device(
            {"lock.akuvox_relay_a": {"users": [_make_user("10", "[KM:1] Guest", "1234")]}},
            HomeAssistantError("delete failed"),
        )

        result = await provider.async_clear_usercode(1)
        assert result is False

    async def test_clear_skips_cloud_users(self, provider):
        """Test clear_usercode ignores cloud users."""
        provider.hass.services.async_call.side_effect = _device(
            {
                "lock.akuvox_relay_a": {
                    "users": [
                        _make_user("10", "Cloud User", "1234", source_type="2"),
                    ]
                }
            }
        )

        result = await provider.async_clear_usercode(1)
        assert result is True
        # Only list_users was called, no delete_user
        assert _write_calls(provider) == []

    async def test_clear_skips_x916_cloud_users(self, provider):
        """X916 pattern: cloud users (source_type=None, user_type='0') skipped."""
        provider.hass.services.async_call.side_effect = _device(
            {
                "lock.akuvox_relay_a": {
                    "users": [
                        _make_user(
                            "10",
                            "Cloud User",
                            "1234",
                            source_type=None,
                            user_type="0",
                        ),
                    ]
                }
            }
        )

        result = await provider.async_clear_usercode(1)
        assert result is True
        assert _write_calls(provider) == []


# ---------------------------------------------------------------------------
# subscribe_lock_events
# ---------------------------------------------------------------------------


class TestSubscribeLockEvents:
    """Tests for subscribe_lock_events."""

    def test_subscribe_registers_listener(self, provider):
        """Test that subscribing registers an event bus listener."""
        provider.lock_config_entry_id = "akuvox_entry_1"
        kmlock = MagicMock()
        callback = AsyncMock()

        unsub = provider.subscribe_lock_events(kmlock, callback)

        provider.hass.bus.async_listen.assert_called_once()
        listen_args = provider.hass.bus.async_listen.call_args
        assert listen_args[0][0] == AKUVOX_WEBHOOK_EVENT
        assert callable(unsub)

    def test_unsubscribe_calls_unsub(self, provider):
        """Test that unsubscribe function calls the bus unsub."""
        provider.lock_config_entry_id = "akuvox_entry_1"
        unsub_mock = MagicMock()
        provider.hass.bus.async_listen.return_value = unsub_mock

        kmlock = MagicMock()
        callback = AsyncMock()

        unsub = provider.subscribe_lock_events(kmlock, callback)
        unsub()

        unsub_mock.assert_called_once()

    async def test_valid_code_entered_with_tagged_user(self, provider):
        """Test valid_code_entered resolves slot from tagged username."""
        provider.lock_config_entry_id = "akuvox_entry_1"
        callback = AsyncMock()
        kmlock = MagicMock()

        provider.subscribe_lock_events(kmlock, callback)

        # Get the handler that was registered
        handler = provider.hass.bus.async_listen.call_args[0][1]

        event = MagicMock()
        event.data = {
            "config_entry_id": "akuvox_entry_1",
            "event_type": "valid_code_entered",
            "payload": {"username": "[KM:3] Guest"},
        }

        await handler(event)

        # async_create_task is called with the callback coroutine
        provider.hass.async_create_task.assert_called_once()
        callback.assert_called_once_with(3, "Unlocked via Keypad", 1)

    async def test_valid_code_entered_untagged_user(self, provider):
        """Test valid_code_entered with untagged user has slot 0."""
        provider.lock_config_entry_id = "akuvox_entry_1"
        callback = AsyncMock()
        kmlock = MagicMock()

        provider.subscribe_lock_events(kmlock, callback)
        handler = provider.hass.bus.async_listen.call_args[0][1]

        event = MagicMock()
        event.data = {
            "config_entry_id": "akuvox_entry_1",
            "event_type": "valid_code_entered",
            "payload": {"username": "Untagged User"},
        }

        await handler(event)
        callback.assert_called_once_with(0, "Unlocked via Keypad", 1)

    async def test_invalid_code_entered(self, provider):
        """Test invalid_code_entered event."""
        provider.lock_config_entry_id = "akuvox_entry_1"
        callback = AsyncMock()
        kmlock = MagicMock()

        provider.subscribe_lock_events(kmlock, callback)
        handler = provider.hass.bus.async_listen.call_args[0][1]

        event = MagicMock()
        event.data = {
            "config_entry_id": "akuvox_entry_1",
            "event_type": "invalid_code_entered",
            "payload": {},
        }

        await handler(event)
        callback.assert_called_once_with(0, "Invalid Code Entered", 2)

    async def test_relay_triggered(self, provider):
        """Test relay_a_triggered event."""
        provider.lock_config_entry_id = "akuvox_entry_1"
        callback = AsyncMock()
        kmlock = MagicMock()

        provider.subscribe_lock_events(kmlock, callback)
        handler = provider.hass.bus.async_listen.call_args[0][1]

        event = MagicMock()
        event.data = {
            "config_entry_id": "akuvox_entry_1",
            "event_type": "relay_a_triggered",
            "payload": {},
        }

        await handler(event)
        callback.assert_called_once_with(0, "Unlocked", 3)

    async def test_relay_closed(self, provider):
        """Test relay_b_closed event."""
        provider.lock_config_entry_id = "akuvox_entry_1"
        callback = AsyncMock()
        kmlock = MagicMock()

        provider.subscribe_lock_events(kmlock, callback)
        handler = provider.hass.bus.async_listen.call_args[0][1]

        event = MagicMock()
        event.data = {
            "config_entry_id": "akuvox_entry_1",
            "event_type": "relay_b_closed",
            "payload": {},
        }

        await handler(event)
        callback.assert_called_once_with(0, "Locked", 4)

    async def test_input_triggered(self, provider):
        """Test input_a_triggered event."""
        provider.lock_config_entry_id = "akuvox_entry_1"
        callback = AsyncMock()
        kmlock = MagicMock()

        provider.subscribe_lock_events(kmlock, callback)
        handler = provider.hass.bus.async_listen.call_args[0][1]

        event = MagicMock()
        event.data = {
            "config_entry_id": "akuvox_entry_1",
            "event_type": "input_a_triggered",
            "payload": {},
        }

        await handler(event)
        callback.assert_called_once_with(0, "Input Triggered", 5)

    async def test_input_closed(self, provider):
        """Test input_b_closed event."""
        provider.lock_config_entry_id = "akuvox_entry_1"
        callback = AsyncMock()
        kmlock = MagicMock()

        provider.subscribe_lock_events(kmlock, callback)
        handler = provider.hass.bus.async_listen.call_args[0][1]

        event = MagicMock()
        event.data = {
            "config_entry_id": "akuvox_entry_1",
            "event_type": "input_b_closed",
            "payload": {},
        }

        await handler(event)
        callback.assert_called_once_with(0, "Input Closed", 6)

    async def test_unknown_event_type(self, provider):
        """Test unknown event type is labeled correctly."""
        provider.lock_config_entry_id = "akuvox_entry_1"
        callback = AsyncMock()
        kmlock = MagicMock()

        provider.subscribe_lock_events(kmlock, callback)
        handler = provider.hass.bus.async_listen.call_args[0][1]

        event = MagicMock()
        event.data = {
            "config_entry_id": "akuvox_entry_1",
            "event_type": "some_new_event",
            "payload": {},
        }

        await handler(event)
        callback.assert_called_once_with(0, "Unknown: some_new_event", None)

    async def test_event_ignored_for_different_config_entry(self, provider):
        """Test events for a different config entry are ignored."""
        provider.lock_config_entry_id = "akuvox_entry_1"
        callback = AsyncMock()
        kmlock = MagicMock()

        provider.subscribe_lock_events(kmlock, callback)
        handler = provider.hass.bus.async_listen.call_args[0][1]

        event = MagicMock()
        event.data = {
            "config_entry_id": "some_other_entry",
            "event_type": "valid_code_entered",
            "payload": {"username": "[KM:1] Guest"},
        }

        await handler(event)
        provider.hass.async_create_task.assert_not_called()

    async def test_valid_code_no_username(self, provider):
        """Test valid_code_entered with no username in payload."""
        provider.lock_config_entry_id = "akuvox_entry_1"
        callback = AsyncMock()
        kmlock = MagicMock()

        provider.subscribe_lock_events(kmlock, callback)
        handler = provider.hass.bus.async_listen.call_args[0][1]

        event = MagicMock()
        event.data = {
            "config_entry_id": "akuvox_entry_1",
            "event_type": "valid_code_entered",
            "payload": {},
        }

        await handler(event)
        callback.assert_called_once_with(0, "Unlocked via Keypad", 1)

    async def test_non_dict_payload_handled_gracefully(self, provider):
        """Test event with non-dict payload doesn't raise."""
        provider.lock_config_entry_id = "akuvox_entry_1"
        callback = AsyncMock()
        kmlock = MagicMock()

        provider.subscribe_lock_events(kmlock, callback)
        handler = provider.hass.bus.async_listen.call_args[0][1]

        event = MagicMock()
        event.data = {
            "config_entry_id": "akuvox_entry_1",
            "event_type": "valid_code_entered",
            "payload": None,
        }

        await handler(event)
        callback.assert_called_once_with(0, "Unlocked via Keypad", 1)


# ---------------------------------------------------------------------------


class TestGetPlatformData:
    """Tests for get_platform_data."""

    def test_platform_data_includes_akuvox_fields(self, provider):
        """Test platform data includes akuvox-specific fields."""
        provider._akuvox_device_id = "aabbccddee"
        provider.lock_config_entry_id = "akuvox_entry_1"

        data = provider.get_platform_data()
        assert data["akuvox_device_id"] == "aabbccddee"
        assert data["lock_config_entry_id"] == "akuvox_entry_1"
        assert data["domain"] == "local_akuvox"
        assert data["lock_entity_id"] == "lock.akuvox_relay_a"

    def test_platform_data_none_values(self, provider):
        """Test platform data with None device_id."""
        data = provider.get_platform_data()
        assert data["akuvox_device_id"] is None
        assert data["lock_config_entry_id"] is None
