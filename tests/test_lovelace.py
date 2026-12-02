"""Tests for keymaster lovelace module.

This module tests both:
- generate_view_config(): Core view generation logic
- async_generate_lovelace(): File writing wrapper
"""

import logging
from pathlib import Path
from unittest.mock import MagicMock, patch

from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.keymaster.const import (
    CONF_ADVANCED_DATE_RANGE,
    CONF_ADVANCED_DAY_OF_WEEK,
    CONF_DOOR_SENSOR_ENTITY_ID,
    CONF_HIDE_PINS,
    CONF_LOCK_ENTITY_ID,
    CONF_PARENT_ENTRY_ID,
    CONF_SLOTS,
    CONF_START,
)
from custom_components.keymaster.lovelace import (
    KeymasterLovelaceSpec,
    _find_battery_entity,
    async_generate_lovelace,
    delete_lovelace,
    generate_view_config,
)
from custom_components.keymaster.lovelace_code_slots import (
    _generate_child_code_slot_dict,
    _generate_code_slot_dict,
    _generate_date_range_entities,
)
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er

_LOGGER = logging.getLogger(__name__)


def _create_mock_registry():
    """Create a mock entity registry that returns predictable entity IDs.

    Only returns entity IDs for Keymaster entities. Returns None for external
    entities like lock.frontdoor or binary_sensor.frontdoor (door sensor).
    """
    # Known keymaster entity name patterns (after the domain prefix in unique_id)
    # Keymaster entities: sensor_lock_name, binary_sensor_connected, switch_code_slots_1_enabled
    # External entities: lock_frontdoor, binary_sensor_frontdoor
    keymaster_patterns = (
        "_lock_name",
        "_parent_name",
        "_connected",
        "_lock_notifications",
        "_door_notifications",
        "_autolock",
        "_retry_lock",
        "_code_slots",
        "_accesslimit",
    )

    def mock_lookup(domain: str, platform: str, unique_id: str) -> str | None:
        # lock domain is never keymaster - locks are external
        if domain == "lock":
            return None
        # Check if unique_id contains a keymaster pattern
        if not any(pattern in unique_id for pattern in keymaster_patterns):
            return None
        return f"{domain}.{unique_id}"

    mock_registry = MagicMock()
    mock_registry.async_get_entity_id.side_effect = mock_lookup
    return mock_registry


def _extract_entity_refs(entities: list) -> list:
    """Recursively extract all entity references from entities list."""
    refs = []
    for e in entities:
        if isinstance(e, dict):
            if "entity" in e:
                refs.append(e["entity"])
            if "row" in e and isinstance(e["row"], dict) and "entity" in e["row"]:
                refs.append(e["row"]["entity"])
            if "conditions" in e:
                refs.extend(cond["entity"] for cond in e["conditions"] if "entity" in cond)
    return refs


def test_lovelace_spec_from_config_entry_preserves_config_values():
    """Test Lovelace spec construction from config entry data."""
    config_entry = MockConfigEntry(
        domain="keymaster",
        data={
            CONF_START: 3,
            CONF_SLOTS: 4,
            CONF_LOCK_ENTITY_ID: "lock.frontdoor",
            CONF_ADVANCED_DATE_RANGE: True,
            CONF_ADVANCED_DAY_OF_WEEK: False,
            CONF_DOOR_SENSOR_ENTITY_ID: "binary_sensor.frontdoor",
            CONF_PARENT_ENTRY_ID: "parent_entry_id",
            CONF_HIDE_PINS: True,
        },
    )

    spec = KeymasterLovelaceSpec.from_config_entry(config_entry)

    assert spec == KeymasterLovelaceSpec(
        keymaster_config_entry_id=config_entry.entry_id,
        code_slot_start=3,
        code_slots=4,
        lock_entity="lock.frontdoor",
        advanced_date_range=True,
        advanced_day_of_week=False,
        door_sensor="binary_sensor.frontdoor",
        parent_config_entry_id="parent_entry_id",
        hide_pins=True,
    )


# =============================================================================
# generate_view_config() tests - Core view generation logic
# =============================================================================


async def test_generate_view_config_basic(hass: HomeAssistant):
    """Test generating basic view configuration."""
    mock_registry = _create_mock_registry()

    with patch(
        "custom_components.keymaster.lovelace.er.async_get",
        return_value=mock_registry,
    ):
        view = generate_view_config(
            hass=hass,
            kmlock_name="frontdoor",
            spec=KeymasterLovelaceSpec(
                keymaster_config_entry_id="test_entry_id",
                code_slot_start=1,
                code_slots=2,
                lock_entity="lock.frontdoor",
                advanced_date_range=False,
                advanced_day_of_week=False,
                door_sensor="binary_sensor.frontdoor",
            ),
        )

    # Check view structure
    assert view["type"] == "sections"
    assert view["max_columns"] == 4
    assert view["title"] == "frontdoor"
    assert view["path"] == "keymaster_frontdoor"

    # Check badges exist
    badges = view["badges"]
    assert isinstance(badges, list)
    assert len(badges) > 0

    # Check lock and door sensor are in badges
    assert any(b.get("entity") == "lock.frontdoor" for b in badges)
    assert any(b.get("entity") == "binary_sensor.frontdoor" for b in badges)

    # Check sections (code slots)
    sections = view["sections"]
    assert len(sections) == 2  # 2 code slots


async def test_generate_view_config_sections_structure(hass: HomeAssistant):
    """Test code slot section structure."""
    mock_registry = _create_mock_registry()

    with patch(
        "custom_components.keymaster.lovelace.er.async_get",
        return_value=mock_registry,
    ):
        view = generate_view_config(
            hass=hass,
            kmlock_name="frontdoor",
            spec=KeymasterLovelaceSpec(
                keymaster_config_entry_id="test_entry_id",
                code_slot_start=1,
                code_slots=1,
                lock_entity="lock.frontdoor",
                advanced_date_range=False,
                advanced_day_of_week=False,
            ),
        )

    section = view["sections"][0]
    assert section["type"] == "grid"

    cards = section["cards"]
    assert len(cards) >= 2

    # First card is heading
    heading_card = cards[0]
    assert heading_card["type"] == "heading"
    assert heading_card["heading"] == "Code Slot 1"
    assert heading_card["heading_style"] == "title"

    # Second card is conditional containing entities
    conditional_card = cards[1]
    assert conditional_card["type"] == "conditional"
    assert conditional_card["conditions"] == []  # Empty conditions for regular slots

    entities_card = conditional_card["card"]
    assert entities_card["type"] == "entities"
    assert entities_card["show_header_toggle"] is False
    assert entities_card["state_color"] is True


async def test_generate_view_config_slot_entities(hass: HomeAssistant):
    """Test code slot contains expected entities."""
    mock_registry = _create_mock_registry()

    with patch(
        "custom_components.keymaster.lovelace.er.async_get",
        return_value=mock_registry,
    ):
        view = generate_view_config(
            hass=hass,
            kmlock_name="frontdoor",
            spec=KeymasterLovelaceSpec(
                keymaster_config_entry_id="test_entry_id",
                code_slot_start=1,
                code_slots=1,
                lock_entity="lock.frontdoor",
                advanced_date_range=False,
                advanced_day_of_week=False,
            ),
        )

    entities = view["sections"][0]["cards"][1]["card"]["entities"]
    all_entity_refs = _extract_entity_refs(entities)

    # Check for expected entities - the mock returns "{domain}.{unique_id}"
    # and unique_id is "{config_entry_id}_{slugify(prop)}"
    expected_patterns = [
        "code_slots_1_name",  # slugified
        "code_slots_1_pin",
        "code_slots_1_enabled",
        "code_slots_1_active",
        "code_slots_1_last_used",
        "code_slots_1_synced",
        "code_slots_1_notifications",
        "accesslimit_count_enabled",
    ]

    for pattern in expected_patterns:
        assert any(pattern in str(e) for e in all_entity_refs), f"Missing entity: {pattern}"


async def test_generate_view_config_custom_slot_start(hass: HomeAssistant):
    """Test code slots with custom start number."""
    mock_registry = _create_mock_registry()

    with patch(
        "custom_components.keymaster.lovelace.er.async_get",
        return_value=mock_registry,
    ):
        view = generate_view_config(
            hass=hass,
            kmlock_name="frontdoor",
            spec=KeymasterLovelaceSpec(
                keymaster_config_entry_id="test_entry_id",
                code_slot_start=10,
                code_slots=2,
                lock_entity="lock.frontdoor",
                advanced_date_range=False,
                advanced_day_of_week=False,
            ),
        )

    sections = view["sections"]
    assert len(sections) == 2

    # Check slot numbers in headings
    assert sections[0]["cards"][0]["heading"] == "Code Slot 10"
    assert sections[1]["cards"][0]["heading"] == "Code Slot 11"


async def test_generate_view_config_badges_no_door(hass: HomeAssistant):
    """Test badges when no door sensor is configured."""
    mock_registry = _create_mock_registry()

    with patch(
        "custom_components.keymaster.lovelace.er.async_get",
        return_value=mock_registry,
    ):
        view = generate_view_config(
            hass=hass,
            kmlock_name="frontdoor",
            spec=KeymasterLovelaceSpec(
                keymaster_config_entry_id="test_entry_id",
                code_slot_start=1,
                code_slots=1,
                lock_entity="lock.frontdoor",
                advanced_date_range=False,
                advanced_day_of_week=False,
                door_sensor=None,
            ),
        )

    badges = view["badges"]

    # Lock should be present
    assert any(b.get("entity") == "lock.frontdoor" for b in badges)

    # Door badge should NOT be present
    assert not any(b.get("name") == "Door" and b.get("entity") is not None for b in badges)

    # Door notifications should NOT be present
    assert not any(b.get("name") == "Door Notifications" for b in badges)

    # Battery badge should NOT be present (no battery entity on mock device)
    assert not any(b.get("name") == "Battery" for b in badges)


async def test_generate_view_config_badges_with_battery(hass: HomeAssistant):
    """Test badges when lock device has a battery sensor."""
    mock_registry = _create_mock_registry()

    with (
        patch(
            "custom_components.keymaster.lovelace.er.async_get",
            return_value=mock_registry,
        ),
        patch(
            "custom_components.keymaster.lovelace._find_battery_entity",
            return_value="sensor.frontdoor_battery",
        ),
    ):
        view = generate_view_config(
            hass=hass,
            kmlock_name="frontdoor",
            spec=KeymasterLovelaceSpec(
                keymaster_config_entry_id="test_entry_id",
                code_slot_start=1,
                code_slots=1,
                lock_entity="lock.frontdoor",
                advanced_date_range=False,
                advanced_day_of_week=False,
            ),
        )

    badges = view["badges"]

    # Battery badge should be present
    assert any(
        b.get("entity") == "sensor.frontdoor_battery" and b.get("name") == "Battery" for b in badges
    )


async def test_generate_view_config_badges_without_battery(hass: HomeAssistant):
    """Test badges when lock device has no battery sensor."""
    mock_registry = _create_mock_registry()

    with (
        patch(
            "custom_components.keymaster.lovelace.er.async_get",
            return_value=mock_registry,
        ),
        patch(
            "custom_components.keymaster.lovelace._find_battery_entity",
            return_value=None,
        ),
    ):
        view = generate_view_config(
            hass=hass,
            kmlock_name="frontdoor",
            spec=KeymasterLovelaceSpec(
                keymaster_config_entry_id="test_entry_id",
                code_slot_start=1,
                code_slots=1,
                lock_entity="lock.frontdoor",
                advanced_date_range=False,
                advanced_day_of_week=False,
            ),
        )

    badges = view["badges"]

    # Battery badge should NOT be present
    assert not any(b.get("name") == "Battery" for b in badges)


# ---------------------------------------------------------------------------
# _find_battery_entity direct tests (real registry lookups)
# ---------------------------------------------------------------------------


async def test_find_battery_entity_returns_battery_sensor(hass: HomeAssistant):
    """Test that _find_battery_entity finds a battery sensor on the same device."""
    entity_registry = er.async_get(hass)
    device_registry = dr.async_get(hass)

    config_entry = MockConfigEntry(domain="zwave_js", data={})
    config_entry.add_to_hass(hass)

    device = device_registry.async_get_or_create(
        config_entry_id=config_entry.entry_id,
        identifiers={("zwave_js", "lock_device")},
        name="Front Door Lock",
    )

    entity_registry.async_get_or_create(
        "lock",
        "zwave_js",
        "lock_front_door",
        config_entry=config_entry,
        device_id=device.id,
        suggested_object_id="front_door",
    )

    entity_registry.async_get_or_create(
        "sensor",
        "zwave_js",
        "battery_front_door",
        config_entry=config_entry,
        device_id=device.id,
        original_device_class=SensorDeviceClass.BATTERY,
        suggested_object_id="front_door_battery",
    )

    result = _find_battery_entity(hass, "lock.front_door")
    assert result == "sensor.front_door_battery"


async def test_find_battery_entity_user_overridden_device_class(hass: HomeAssistant):
    """Test that _find_battery_entity finds sensor with user-overridden device_class."""
    entity_registry = er.async_get(hass)
    device_registry = dr.async_get(hass)

    config_entry = MockConfigEntry(domain="zwave_js", data={})
    config_entry.add_to_hass(hass)

    device = device_registry.async_get_or_create(
        config_entry_id=config_entry.entry_id,
        identifiers={("zwave_js", "lock_device_override")},
        name="Front Door Lock Override",
    )

    entity_registry.async_get_or_create(
        "lock",
        "zwave_js",
        "lock_front_door_override",
        config_entry=config_entry,
        device_id=device.id,
        suggested_object_id="front_door_override",
    )

    battery_entry = entity_registry.async_get_or_create(
        "sensor",
        "zwave_js",
        "battery_front_door_override",
        config_entry=config_entry,
        device_id=device.id,
        suggested_object_id="front_door_override_battery",
    )

    entity_registry.async_update_entity(
        battery_entry.entity_id,
        device_class=SensorDeviceClass.BATTERY,
    )

    result = _find_battery_entity(hass, "lock.front_door_override")
    assert result == "sensor.front_door_override_battery"


async def test_find_battery_entity_no_battery_sensor(hass: HomeAssistant):
    """Test that _find_battery_entity returns None when no battery sensor exists."""
    entity_registry = er.async_get(hass)
    device_registry = dr.async_get(hass)

    config_entry = MockConfigEntry(domain="zwave_js", data={})
    config_entry.add_to_hass(hass)

    device = device_registry.async_get_or_create(
        config_entry_id=config_entry.entry_id,
        identifiers={("zwave_js", "lock_device_no_bat")},
        name="Back Door Lock",
    )

    entity_registry.async_get_or_create(
        "lock",
        "zwave_js",
        "lock_back_door",
        config_entry=config_entry,
        device_id=device.id,
        suggested_object_id="back_door",
    )

    result = _find_battery_entity(hass, "lock.back_door")
    assert result is None


async def test_find_battery_entity_skips_disabled_sensor(hass: HomeAssistant):
    """Test that _find_battery_entity ignores disabled battery sensors."""
    entity_registry = er.async_get(hass)
    device_registry = dr.async_get(hass)

    config_entry = MockConfigEntry(domain="zwave_js", data={})
    config_entry.add_to_hass(hass)

    device = device_registry.async_get_or_create(
        config_entry_id=config_entry.entry_id,
        identifiers={("zwave_js", "lock_device_disabled")},
        name="Garage Lock",
    )

    entity_registry.async_get_or_create(
        "lock",
        "zwave_js",
        "lock_garage",
        config_entry=config_entry,
        device_id=device.id,
        suggested_object_id="garage",
    )

    battery_entry = entity_registry.async_get_or_create(
        "sensor",
        "zwave_js",
        "battery_garage",
        config_entry=config_entry,
        device_id=device.id,
        original_device_class=SensorDeviceClass.BATTERY,
        suggested_object_id="garage_battery",
    )

    entity_registry.async_update_entity(
        battery_entry.entity_id,
        disabled_by=er.RegistryEntryDisabler.USER,
    )

    result = _find_battery_entity(hass, "lock.garage")
    assert result is None


async def test_find_battery_entity_lock_not_in_registry(hass: HomeAssistant):
    """Test that _find_battery_entity returns None for unknown lock entity."""
    result = _find_battery_entity(hass, "lock.nonexistent")
    assert result is None


async def test_find_battery_entity_lock_no_device(hass: HomeAssistant):
    """Test that _find_battery_entity returns None when lock has no device."""
    entity_registry = er.async_get(hass)

    config_entry = MockConfigEntry(domain="zwave_js", data={})
    config_entry.add_to_hass(hass)

    entity_registry.async_get_or_create(
        "lock",
        "zwave_js",
        "lock_orphan",
        config_entry=config_entry,
        suggested_object_id="orphan",
    )

    result = _find_battery_entity(hass, "lock.orphan")
    assert result is None


async def test_find_battery_entity_ignores_non_battery_sensors(hass: HomeAssistant):
    """Test that _find_battery_entity ignores sensors that aren't battery class."""
    entity_registry = er.async_get(hass)
    device_registry = dr.async_get(hass)

    config_entry = MockConfigEntry(domain="zwave_js", data={})
    config_entry.add_to_hass(hass)

    device = device_registry.async_get_or_create(
        config_entry_id=config_entry.entry_id,
        identifiers={("zwave_js", "lock_device_temp")},
        name="Side Door Lock",
    )

    entity_registry.async_get_or_create(
        "lock",
        "zwave_js",
        "lock_side_door",
        config_entry=config_entry,
        device_id=device.id,
        suggested_object_id="side_door",
    )

    entity_registry.async_get_or_create(
        "sensor",
        "zwave_js",
        "temperature_side_door",
        config_entry=config_entry,
        device_id=device.id,
        original_device_class=SensorDeviceClass.TEMPERATURE,
        suggested_object_id="side_door_temperature",
    )

    result = _find_battery_entity(hass, "lock.side_door")
    assert result is None


async def test_generate_view_config_badges_with_door(hass: HomeAssistant):
    """Test badges when door sensor is configured."""
    mock_registry = _create_mock_registry()

    with patch(
        "custom_components.keymaster.lovelace.er.async_get",
        return_value=mock_registry,
    ):
        view = generate_view_config(
            hass=hass,
            kmlock_name="frontdoor",
            spec=KeymasterLovelaceSpec(
                keymaster_config_entry_id="test_entry_id",
                code_slot_start=1,
                code_slots=1,
                lock_entity="lock.frontdoor",
                advanced_date_range=False,
                advanced_day_of_week=False,
                door_sensor="binary_sensor.frontdoor",
            ),
        )

    badges = view["badges"]

    # Door badge should be present with entity
    assert any(b.get("entity") == "binary_sensor.frontdoor" for b in badges)

    # Door notifications should be present
    assert any(b.get("name") == "Door Notifications" for b in badges)

    # Retry lock badge should be present (door-only feature)
    assert any(b.get("name") == "Retry Lock" for b in badges)


async def test_generate_view_config_advanced_date_range(hass: HomeAssistant):
    """Test view configuration with advanced date range enabled."""
    mock_registry = _create_mock_registry()

    with patch(
        "custom_components.keymaster.lovelace.er.async_get",
        return_value=mock_registry,
    ):
        view = generate_view_config(
            hass=hass,
            kmlock_name="frontdoor",
            spec=KeymasterLovelaceSpec(
                keymaster_config_entry_id="test_entry_id",
                code_slot_start=1,
                code_slots=1,
                lock_entity="lock.frontdoor",
                advanced_date_range=True,
                advanced_day_of_week=False,
            ),
        )

    entities = view["sections"][0]["cards"][1]["card"]["entities"]

    # Flatten to find all entity references
    all_entity_refs = _extract_entity_refs(entities)

    # Should have date range entities
    assert any("accesslimit_date_range_enabled" in str(e) for e in all_entity_refs)
    assert any("accesslimit_date_range_start" in str(e) for e in all_entity_refs)
    assert any("accesslimit_date_range_end" in str(e) for e in all_entity_refs)


async def test_generate_view_config_advanced_day_of_week(hass: HomeAssistant):
    """Test view configuration with advanced day of week enabled."""
    mock_registry = _create_mock_registry()

    with patch(
        "custom_components.keymaster.lovelace.er.async_get",
        return_value=mock_registry,
    ):
        view = generate_view_config(
            hass=hass,
            kmlock_name="frontdoor",
            spec=KeymasterLovelaceSpec(
                keymaster_config_entry_id="test_entry_id",
                code_slot_start=1,
                code_slots=1,
                lock_entity="lock.frontdoor",
                advanced_date_range=False,
                advanced_day_of_week=True,
            ),
        )

    entities = view["sections"][0]["cards"][1]["card"]["entities"]
    all_entity_refs = _extract_entity_refs(entities)

    # Should have day of week entities
    assert any("accesslimit_day_of_week_enabled" in str(e) for e in all_entity_refs)
    assert any("dow_enabled" in str(e) for e in all_entity_refs)
    assert any("limit_by_time" in str(e) for e in all_entity_refs)
    assert any("time_start" in str(e) for e in all_entity_refs)
    assert any("time_end" in str(e) for e in all_entity_refs)


async def test_generate_view_config_child_lock(hass: HomeAssistant):
    """Test view configuration for a child lock."""
    mock_registry = _create_mock_registry()

    with patch(
        "custom_components.keymaster.lovelace.er.async_get",
        return_value=mock_registry,
    ):
        view = generate_view_config(
            hass=hass,
            kmlock_name="backdoor",
            spec=KeymasterLovelaceSpec(
                keymaster_config_entry_id="child_entry_id",
                code_slot_start=1,
                code_slots=1,
                lock_entity="lock.backdoor",
                advanced_date_range=False,
                advanced_day_of_week=False,
                parent_config_entry_id="parent_entry_id",
            ),
        )

    # Check badges for Parent Lock badge
    badges = view["badges"]
    assert any(b.get("name") == "Parent Lock" for b in badges)

    # Child lock has 3 cards: heading + parent view + override view
    slot_cards = view["sections"][0]["cards"]
    assert len(slot_cards) == 3

    # Second card: parent values (when override is OFF)
    parent_card = slot_cards[1]
    assert parent_card["type"] == "conditional"
    assert parent_card["conditions"][0]["state"] == "off"
    assert "override_parent" in str(parent_card["conditions"][0]["entity"])

    # Third card: own values (when override is ON)
    override_card = slot_cards[2]
    assert override_card["type"] == "conditional"
    assert override_card["conditions"][0]["state"] == "on"


async def test_generate_view_config_child_lock_parent_entities(hass: HomeAssistant):
    """Test child lock view includes parent entities with simple-entity type."""
    mock_registry = _create_mock_registry()

    with patch(
        "custom_components.keymaster.lovelace.er.async_get",
        return_value=mock_registry,
    ):
        view = generate_view_config(
            hass=hass,
            kmlock_name="backdoor",
            spec=KeymasterLovelaceSpec(
                keymaster_config_entry_id="child_entry_id",
                code_slot_start=1,
                code_slots=1,
                lock_entity="lock.backdoor",
                advanced_date_range=False,
                advanced_day_of_week=False,
                parent_config_entry_id="parent_entry_id",
            ),
        )

    # Get parent view entities
    parent_card = view["sections"][0]["cards"][1]
    parent_entities = parent_card["card"]["entities"]

    # Check for simple-entity type on parent entities
    simple_entities = [e for e in parent_entities if e.get("type") == "simple-entity"]
    assert len(simple_entities) > 0

    # Parent Name, PIN, Enabled should be simple-entity
    names = [e.get("name") for e in simple_entities]
    assert "Name" in names
    assert "PIN" in names
    assert "Enabled" in names


async def test_generate_view_config_child_lock_hide_pins(hass: HomeAssistant):
    """Test child lock parent-view replaces PIN with markdown card when hide_pins is True."""
    mock_registry = _create_mock_registry()

    with patch(
        "custom_components.keymaster.lovelace.er.async_get",
        return_value=mock_registry,
    ):
        view = generate_view_config(
            hass=hass,
            kmlock_name="backdoor",
            spec=KeymasterLovelaceSpec(
                keymaster_config_entry_id="child_entry_id",
                code_slot_start=1,
                code_slots=1,
                lock_entity="lock.backdoor",
                advanced_date_range=False,
                advanced_day_of_week=False,
                parent_config_entry_id="parent_entry_id",
                hide_pins=True,
            ),
        )

    # Get parent view conditional card (second card in the grid, after heading)
    parent_card = view["sections"][0]["cards"][1]

    # When hide_pins=True, the conditional wraps a vertical-stack
    inner = parent_card["card"]
    assert inner["type"] == "vertical-stack"

    # First card in the stack is the entities card (without PIN row)
    entities_card = inner["cards"][0]
    assert entities_card["type"] == "entities"
    simple_entity_names = [
        e.get("name") for e in entities_card["entities"] if e.get("type") == "simple-entity"
    ]
    assert "PIN" not in simple_entity_names

    # Second card in the stack is the markdown card
    markdown_card = inner["cards"][1]
    assert markdown_card["type"] == "markdown"
    assert "Slot occupied" in markdown_card["content"]
    assert "Empty" in markdown_card["content"]


async def test_generate_view_config_child_lock_no_hide_pins(hass: HomeAssistant):
    """Test child lock parent-view keeps simple-entity PIN when hide_pins is False."""
    mock_registry = _create_mock_registry()

    with patch(
        "custom_components.keymaster.lovelace.er.async_get",
        return_value=mock_registry,
    ):
        view = generate_view_config(
            hass=hass,
            kmlock_name="backdoor",
            spec=KeymasterLovelaceSpec(
                keymaster_config_entry_id="child_entry_id",
                code_slot_start=1,
                code_slots=1,
                lock_entity="lock.backdoor",
                advanced_date_range=False,
                advanced_day_of_week=False,
                parent_config_entry_id="parent_entry_id",
                hide_pins=False,
            ),
        )

    # Get parent view card
    parent_card = view["sections"][0]["cards"][1]
    parent_entities = parent_card["card"]["entities"]

    # PIN should still be a simple-entity
    simple_entity_names = [
        e.get("name") for e in parent_entities if e.get("type") == "simple-entity"
    ]
    assert "PIN" in simple_entity_names

    # No markdown cards
    markdown_cards = [e for e in parent_entities if e.get("type") == "markdown"]
    assert len(markdown_cards) == 0


async def test_generate_view_config_child_lock_override_parent(hass: HomeAssistant):
    """Test child lock has override parent switch somewhere in the view."""
    mock_registry = _create_mock_registry()

    with patch(
        "custom_components.keymaster.lovelace.er.async_get",
        return_value=mock_registry,
    ):
        view = generate_view_config(
            hass=hass,
            kmlock_name="backdoor",
            spec=KeymasterLovelaceSpec(
                keymaster_config_entry_id="child_entry_id",
                code_slot_start=1,
                code_slots=1,
                lock_entity="lock.backdoor",
                advanced_date_range=False,
                advanced_day_of_week=False,
                parent_config_entry_id="parent_entry_id",
            ),
        )

    # Verify the view contains override_parent entity somewhere in its structure
    # Convert the whole view to string and search for the pattern
    view_str = str(view)
    assert "override_parent" in view_str


async def test_generate_view_config_slugified_path(hass: HomeAssistant):
    """Test path is properly slugified."""
    mock_registry = _create_mock_registry()

    with patch(
        "custom_components.keymaster.lovelace.er.async_get",
        return_value=mock_registry,
    ):
        view = generate_view_config(
            hass=hass,
            kmlock_name="Front Door Lock",
            spec=KeymasterLovelaceSpec(
                keymaster_config_entry_id="test_entry_id",
                code_slot_start=1,
                code_slots=1,
                lock_entity="lock.frontdoor",
                advanced_date_range=False,
                advanced_day_of_week=False,
            ),
        )

    # Path should be slugified
    assert view["path"] == "keymaster_front_door_lock"


# =============================================================================
# async_generate_lovelace() tests - File writing behavior
# =============================================================================


async def test_async_generate_lovelace_creates_folder(hass: HomeAssistant):
    """Test that async_generate_lovelace creates the folder."""
    mock_registry = _create_mock_registry()

    with (
        patch(
            "custom_components.keymaster.lovelace.er.async_get",
            return_value=mock_registry,
        ),
        patch("custom_components.keymaster.lovelace._create_lovelace_folder") as mock_create_folder,
        patch("custom_components.keymaster.lovelace._write_lovelace_yaml"),
    ):
        await async_generate_lovelace(
            hass=hass,
            kmlock_name="frontdoor",
            spec=KeymasterLovelaceSpec(
                keymaster_config_entry_id="test_entry_id",
                code_slot_start=1,
                code_slots=1,
                lock_entity="lock.frontdoor",
                advanced_date_range=False,
                advanced_day_of_week=False,
            ),
        )

        mock_create_folder.assert_called_once()
        folder_path = mock_create_folder.call_args[0][0]
        assert "lovelace" in folder_path


async def test_async_generate_lovelace_writes_yaml(hass: HomeAssistant):
    """Test that async_generate_lovelace writes YAML file."""
    mock_registry = _create_mock_registry()

    with (
        patch(
            "custom_components.keymaster.lovelace.er.async_get",
            return_value=mock_registry,
        ),
        patch("custom_components.keymaster.lovelace._create_lovelace_folder"),
        patch("custom_components.keymaster.lovelace._write_lovelace_yaml") as mock_write_yaml,
    ):
        await async_generate_lovelace(
            hass=hass,
            kmlock_name="frontdoor",
            spec=KeymasterLovelaceSpec(
                keymaster_config_entry_id="test_entry_id",
                code_slot_start=1,
                code_slots=1,
                lock_entity="lock.frontdoor",
                advanced_date_range=False,
                advanced_day_of_week=False,
            ),
        )

        mock_write_yaml.assert_called_once()
        args = mock_write_yaml.call_args[0]
        filename = args[1]
        lovelace_data = args[2]

        assert filename == "frontdoor.yaml"
        # Data should be wrapped in a list (for YAML output format)
        assert isinstance(lovelace_data, list)
        assert len(lovelace_data) == 1


async def test_async_generate_lovelace_filename_matches_lock_name(hass: HomeAssistant):
    """Test that filename matches lock name."""
    mock_registry = _create_mock_registry()

    with (
        patch(
            "custom_components.keymaster.lovelace.er.async_get",
            return_value=mock_registry,
        ),
        patch("custom_components.keymaster.lovelace._create_lovelace_folder"),
        patch("custom_components.keymaster.lovelace._write_lovelace_yaml") as mock_write_yaml,
    ):
        await async_generate_lovelace(
            hass=hass,
            kmlock_name="my_special_lock",
            spec=KeymasterLovelaceSpec(
                keymaster_config_entry_id="test_entry_id",
                code_slot_start=1,
                code_slots=1,
                lock_entity="lock.special",
                advanced_date_range=False,
                advanced_day_of_week=False,
            ),
        )

        filename = mock_write_yaml.call_args[0][1]
        assert filename == "my_special_lock.yaml"


async def test_async_generate_lovelace_delegates_to_view_config(hass: HomeAssistant):
    """Test that async_generate_lovelace delegates to generate_view_config."""
    mock_registry = _create_mock_registry()

    with (
        patch(
            "custom_components.keymaster.lovelace.er.async_get",
            return_value=mock_registry,
        ),
        patch("custom_components.keymaster.lovelace._create_lovelace_folder"),
        patch("custom_components.keymaster.lovelace._write_lovelace_yaml") as mock_write,
        patch("custom_components.keymaster.lovelace.generate_view_config") as mock_view_config,
    ):
        mock_view_config.return_value = {"type": "sections", "title": "test"}

        await async_generate_lovelace(
            hass=hass,
            kmlock_name="frontdoor",
            spec=KeymasterLovelaceSpec(
                keymaster_config_entry_id="test_entry_id",
                code_slot_start=1,
                code_slots=2,
                lock_entity="lock.frontdoor",
                advanced_date_range=True,
                advanced_day_of_week=True,
                door_sensor="binary_sensor.door",
                parent_config_entry_id="parent_id",
            ),
        )

        # Verify generate_view_config was called with correct params
        mock_view_config.assert_called_once_with(
            hass=hass,
            kmlock_name="frontdoor",
            spec=KeymasterLovelaceSpec(
                keymaster_config_entry_id="test_entry_id",
                code_slot_start=1,
                code_slots=2,
                lock_entity="lock.frontdoor",
                advanced_date_range=True,
                advanced_day_of_week=True,
                door_sensor="binary_sensor.door",
                parent_config_entry_id="parent_id",
                hide_pins=False,
            ),
        )

        # Verify written data contains the view config
        written_data = mock_write.call_args[0][2]
        assert written_data == [{"type": "sections", "title": "test"}]


# =============================================================================
# delete_lovelace() tests
# =============================================================================


def test_delete_lovelace_removes_file(hass: HomeAssistant, tmp_path: Path):
    """Test that delete_lovelace removes the YAML file."""
    # Create a test file
    lovelace_dir = tmp_path / "custom_components" / "keymaster" / "lovelace"
    lovelace_dir.mkdir(parents=True)
    test_file = lovelace_dir / "testlock.yaml"
    test_file.write_text("test content")

    assert test_file.exists()

    with patch.object(hass.config, "path", return_value=str(lovelace_dir)):
        delete_lovelace(hass, "testlock")

    assert not test_file.exists()


def test_delete_lovelace_handles_missing_file(hass: HomeAssistant, tmp_path: Path):
    """Test that delete_lovelace handles missing file gracefully."""
    lovelace_dir = tmp_path / "custom_components" / "keymaster" / "lovelace"
    lovelace_dir.mkdir(parents=True)

    # File doesn't exist, should not raise
    with patch.object(hass.config, "path", return_value=str(lovelace_dir)):
        delete_lovelace(hass, "nonexistent")


def test_delete_lovelace_handles_permission_error(hass: HomeAssistant, tmp_path: Path, caplog):
    """Test that delete_lovelace handles permission errors gracefully."""
    lovelace_dir = tmp_path / "custom_components" / "keymaster" / "lovelace"
    lovelace_dir.mkdir(parents=True)

    with (
        caplog.at_level(logging.DEBUG),
        patch.object(hass.config, "path", return_value=str(lovelace_dir)),
        patch("pathlib.Path.unlink", side_effect=PermissionError("Access denied")),
    ):
        # Should not raise
        delete_lovelace(hass, "testlock")

    # Should log the error
    assert "Unable to delete lovelace YAML" in caplog.text


async def test_generate_view_config_badges_autolock_timer(hass: HomeAssistant):
    """Test that auto-lock timer badge is generated with correct visibility conditions."""
    mock_registry = _create_mock_registry()

    with patch(
        "custom_components.keymaster.lovelace.er.async_get",
        return_value=mock_registry,
    ):
        view = generate_view_config(
            hass=hass,
            kmlock_name="frontdoor",
            spec=KeymasterLovelaceSpec(
                keymaster_config_entry_id="test_entry_id",
                code_slot_start=1,
                code_slots=1,
                lock_entity="lock.frontdoor",
                advanced_date_range=False,
                advanced_day_of_week=False,
                door_sensor="binary_sensor.frontdoor",
            ),
        )

    badges = view["badges"]

    # Find the autolock timer badge
    timer_badges = [b for b in badges if "autolock_timer" in str(b.get("entity", ""))]
    assert len(timer_badges) == 1
    timer_badge = timer_badges[0]

    # Should have name shown
    assert timer_badge.get("show_name") is True
    assert timer_badge.get("name") == "Auto Lock Timer"

    # Should have visibility conditions: not unknown and not unavailable
    visibility = timer_badge.get("visibility", [])
    assert len(visibility) == 2
    assert any(
        v.get("condition") == "state" and v.get("state_not") == "unknown" for v in visibility
    )
    assert any(
        v.get("condition") == "state" and v.get("state_not") == "unavailable" for v in visibility
    )


def test_generate_date_range_entities_non_parent_uses_simple_entity():
    """Test non-parent datetime rows use simple-entity with more-info tap action."""
    entities = _generate_date_range_entities(code_slot_num=1, parent=False)

    # First entity is the divider, second is the switch, then two datetime conditionals
    assert entities[0] == {"type": "divider"}
    assert len(entities) == 4  # divider + switch + 2 datetime conditionals

    # Switch row should NOT have type set (not simple-entity)
    switch_row = entities[1]
    assert "type" not in switch_row

    # Datetime conditional rows should use simple-entity with more-info
    assert entities[2]["type"] == "conditional"
    assert entities[2]["row"]["type"] == "simple-entity"
    assert entities[2]["row"]["tap_action"] == {"action": "more-info"}
    assert entities[2]["row"]["entity"] == "datetime.code_slots:1.accesslimit_date_range_start"
    assert entities[2]["row"]["icon"] == "mdi:pencil"

    assert entities[3]["type"] == "conditional"
    assert entities[3]["row"]["type"] == "simple-entity"
    assert entities[3]["row"]["tap_action"] == {"action": "more-info"}
    assert entities[3]["row"]["entity"] == "datetime.code_slots:1.accesslimit_date_range_end"
    assert entities[3]["row"]["icon"] == "mdi:pencil"


def test_generate_date_range_entities_parent_uses_simple_entity_no_tap():
    """Test parent datetime rows use simple-entity with tap_action none."""
    entities = _generate_date_range_entities(code_slot_num=1, parent=True)

    # No divider for parent
    assert len(entities) == 3  # switch + 2 datetime conditionals (no divider)

    # First is switch (simple-entity, tap none)
    switch_row = entities[0]
    assert switch_row["type"] == "simple-entity"
    assert switch_row["tap_action"] == {"action": "none"}

    # Datetime conditional rows should use simple-entity with tap none
    assert entities[1]["type"] == "conditional"
    assert entities[1]["row"]["type"] == "simple-entity"
    assert entities[1]["row"]["tap_action"] == {"action": "none"}
    assert (
        entities[1]["row"]["entity"] == "parent.datetime.code_slots:1.accesslimit_date_range_start"
    )
    assert "icon" not in entities[1]["row"]

    assert entities[2]["type"] == "conditional"
    assert entities[2]["row"]["type"] == "simple-entity"
    assert entities[2]["row"]["tap_action"] == {"action": "none"}
    assert entities[2]["row"]["entity"] == "parent.datetime.code_slots:1.accesslimit_date_range_end"
    assert "icon" not in entities[2]["row"]


def test_code_slot_pin_row_uses_custom_row_when_hide_pins_enabled():
    """Test PIN row uses custom:keymaster-pin-row only when hide_pins is True."""
    hidden = _generate_code_slot_dict(1, False, False, hide_pins=True)
    hidden_pin_row = hidden["cards"][1]["card"]["entities"][1]
    assert hidden_pin_row["entity"] == "text.code_slots:1.pin"
    assert hidden_pin_row["type"] == "custom:keymaster-pin-row"

    visible = _generate_code_slot_dict(1, False, False, hide_pins=False)
    visible_pin_row = visible["cards"][1]["card"]["entities"][1]
    assert visible_pin_row["entity"] == "text.code_slots:1.pin"
    assert "type" not in visible_pin_row


def test_child_code_slot_override_pin_row_uses_custom_row_when_hide_pins_enabled():
    """Test child lock override PIN row uses custom:keymaster-pin-row when hide_pins is True."""
    child = _generate_child_code_slot_dict(1, False, False, hide_pins=True)
    override_pin_row = child["cards"][2]["card"]["card"]["entities"][1]
    assert override_pin_row["entity"] == "text.code_slots:1.pin"
    assert override_pin_row["type"] == "custom:keymaster-pin-row"
