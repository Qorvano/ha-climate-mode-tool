"""Tests for the climate_mode LLM tools platform."""

from __future__ import annotations

from homeassistant.components import llm as llm_component
from homeassistant.components.climate.const import DOMAIN as CLIMATE_DOMAIN, HVACMode
from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
from homeassistant.core import Context, HomeAssistant, ServiceCall
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import (
    area_registry as ar,
    device_registry as dr,
    entity_registry as er,
    llm,
)
from homeassistant.setup import async_setup_component
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_mock_service,
)

from custom_components.climate_mode import llm as climate_mode_llm
from custom_components.climate_mode.const import (
    CONF_MIN_SETPOINT_GAP,
    DOMAIN,
    TOOL_NAME,
)

OFFICE_AC = "climate.office_ac"
KITCHEN_AC = "climate.kitchen_ac"
HIDDEN_AC = "climate.hidden_ac"

# ClimateEntityFeature.TARGET_TEMPERATURE as the raw attribute value
TARGET_TEMPERATURE_FEATURE = 1


@pytest.fixture(autouse=True)
async def setup_integrations(hass: HomeAssistant) -> None:
    """Set up core pieces, the custom integration and three climate entities."""
    assert await async_setup_component(hass, "homeassistant", {})
    assert await async_setup_component(hass, "intent", {})
    assert await async_setup_component(hass, "climate", {})
    assert await async_setup_component(hass, "llm", {})
    entry = MockConfigEntry(domain=DOMAIN, title="Climate Mode LLM Tool")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)

    hass.states.async_set(
        OFFICE_AC,
        "off",
        {
            "friendly_name": "Office AC",
            "hvac_modes": ["off", "heat", "cool"],
            "supported_features": TARGET_TEMPERATURE_FEATURE,
        },
    )
    hass.states.async_set(
        KITCHEN_AC,
        "off",
        {"friendly_name": "Kitchen AC", "hvac_modes": ["off", "cool", "dry"]},
    )
    hass.states.async_set(
        HIDDEN_AC,
        "off",
        {"friendly_name": "Hidden AC", "hvac_modes": ["off", "heat"]},
    )
    async_expose_entity(hass, "conversation", OFFICE_AC, True)
    async_expose_entity(hass, "conversation", KITCHEN_AC, True)
    async_expose_entity(hass, "conversation", HIDDEN_AC, False)
    await hass.async_block_till_done()


def _llm_context(device_id: str | None = None) -> llm.LLMContext:
    """Return an LLM context for the conversation assistant."""
    return llm.LLMContext(
        platform="test_platform",
        context=Context(),
        language="*",
        assistant="conversation",
        device_id=device_id,
    )


def _register_confirming_mode_service(hass: HomeAssistant) -> list[ServiceCall]:
    """Register climate.set_hvac_mode so it records calls and updates the state.

    Mirrors a device that confirms the new mode; tests for unconfirmed modes
    use async_mock_service instead, which leaves the state untouched.
    """
    calls: list[ServiceCall] = []

    async def set_hvac_mode(call: ServiceCall) -> None:
        calls.append(call)
        entity_id = call.data["entity_id"]
        state = hass.states.get(entity_id)
        assert state is not None
        hass.states.async_set(entity_id, call.data["hvac_mode"], dict(state.attributes))

    hass.services.async_register(CLIMATE_DOMAIN, "set_hvac_mode", set_hvac_mode)
    return calls


async def _assist_tools(hass: HomeAssistant, llm_context: llm.LLMContext):
    """Return the tools and prompt the Assist API assembles from all platforms."""
    return await llm_component.async_get_tools(hass, llm_context, "assist")


async def _tool(hass: HomeAssistant, llm_context: llm.LLMContext) -> llm.Tool:
    """Return the climate_mode tool from the assembled Assist API."""
    result = await _assist_tools(hass, llm_context)
    tool = next((tool for tool in result.tools if tool.name == TOOL_NAME), None)
    assert tool is not None
    return tool


async def test_tool_offered_when_climate_exposed(hass: HomeAssistant) -> None:
    """The tool is offered and its enum is the union of all exposed modes."""
    tool = await _tool(hass, _llm_context())
    assert tool.parameters.schema["hvac_mode"].container == [
        "cool",
        "dry",
        "heat",
        "off",
    ]


async def test_tool_name_is_domain_prefixed() -> None:
    """Tool names must carry the integration domain (HA rule from 2026.9)."""
    assert TOOL_NAME.startswith(f"{DOMAIN}__")


async def test_no_tool_when_nothing_exposed(hass: HomeAssistant) -> None:
    """No exposed climate entity means no tool and no prompt fragment."""
    async_expose_entity(hass, "conversation", OFFICE_AC, False)
    async_expose_entity(hass, "conversation", KITCHEN_AC, False)
    result = await _assist_tools(hass, _llm_context())
    assert TOOL_NAME not in {tool.name for tool in result.tools}
    assert climate_mode_llm.async_get_tools(hass, _llm_context(), "assist") is None


async def test_no_tools_for_other_api(hass: HomeAssistant) -> None:
    """The platform only contributes to the Assist API."""
    assert climate_mode_llm.async_get_tools(hass, _llm_context(), "other") is None


async def test_prompt_lists_devices_and_modes(hass: HomeAssistant) -> None:
    """The prompt fragment names the tool and each exposed device with its modes."""
    result = await _assist_tools(hass, _llm_context())
    assert result.prompt is not None
    assert TOOL_NAME in result.prompt
    assert "Office AC: cool, heat, off" in result.prompt
    assert "Kitchen AC: cool, dry, off" in result.prompt
    assert "Hidden AC" not in result.prompt


async def test_sets_hvac_mode(hass: HomeAssistant) -> None:
    """A supported mode results in exactly one set_hvac_mode call."""
    llm_context = _llm_context()
    tool = await _tool(hass, llm_context)
    calls = _register_confirming_mode_service(hass)

    result = await tool.async_call(
        hass,
        llm.ToolInput(TOOL_NAME, {"hvac_mode": "heat", "name": "Office AC"}),
        llm_context,
    )

    assert len(calls) == 1
    assert calls[0].data == {"entity_id": OFFICE_AC, "hvac_mode": "heat"}
    assert result["success"] is True
    assert result["result"]["name"] == "Office AC"
    assert result["result"]["hvac_mode"] == "heat"


async def test_unconfirmed_mode_is_reported(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A device that keeps its old mode after the call is not reported as done."""
    monkeypatch.setattr(climate_mode_llm, "CONFIRMATION_TIMEOUT", 0)
    llm_context = _llm_context()
    tool = await _tool(hass, llm_context)
    calls = async_mock_service(hass, CLIMATE_DOMAIN, "set_hvac_mode")

    result = await tool.async_call(
        hass,
        llm.ToolInput(TOOL_NAME, {"hvac_mode": "heat", "name": "Office AC"}),
        llm_context,
    )

    assert len(calls) == 1
    assert result["success"] is False
    assert "still reports 'off'" in result["error"]
    assert result["result"]["hvac_mode"] == "off"


async def test_delayed_confirmation_is_awaited(hass: HomeAssistant) -> None:
    """A device that confirms the mode a moment later counts as success."""
    calls: list[ServiceCall] = []

    async def set_hvac_mode(call: ServiceCall) -> None:
        calls.append(call)
        state = hass.states.get(OFFICE_AC)
        assert state is not None
        # Confirm on the next loop iterations, like a polled integration.
        hass.loop.call_later(
            0.05,
            hass.states.async_set,
            OFFICE_AC,
            call.data["hvac_mode"],
            dict(state.attributes),
        )

    hass.services.async_register(CLIMATE_DOMAIN, "set_hvac_mode", set_hvac_mode)

    llm_context = _llm_context()
    tool = await _tool(hass, llm_context)
    result = await tool.async_call(
        hass,
        llm.ToolInput(TOOL_NAME, {"hvac_mode": "heat", "name": "Office AC"}),
        llm_context,
    )

    assert len(calls) == 1
    assert result["success"] is True
    assert result["result"]["hvac_mode"] == "heat"


async def test_invalid_hvac_mode_returns_supported_modes(hass: HomeAssistant) -> None:
    """A mode from the enum the target does not support is rejected with its list."""
    llm_context = _llm_context()
    tool = await _tool(hass, llm_context)
    calls = async_mock_service(hass, CLIMATE_DOMAIN, "set_hvac_mode")

    result = await tool.async_call(
        hass,
        llm.ToolInput(TOOL_NAME, {"hvac_mode": "dry", "name": "Office AC"}),
        llm_context,
    )

    assert len(calls) == 0
    assert result["success"] is False
    assert result["hvac_modes"] == ["cool", "heat", "off"]
    assert "Office AC" in result["error"]


async def test_ignores_unexposed_entity(hass: HomeAssistant) -> None:
    """An entity not exposed to the assistant cannot be targeted by name."""
    llm_context = _llm_context()
    tool = await _tool(hass, llm_context)
    calls = async_mock_service(hass, CLIMATE_DOMAIN, "set_hvac_mode")

    result = await tool.async_call(
        hass,
        llm.ToolInput(TOOL_NAME, {"hvac_mode": "heat", "name": "Hidden AC"}),
        llm_context,
    )

    assert len(calls) == 0
    assert result["success"] is False


async def test_multiple_targets_without_satellite_area(hass: HomeAssistant) -> None:
    """Without name, area or satellite area the candidates are listed."""
    llm_context = _llm_context()
    tool = await _tool(hass, llm_context)
    calls = async_mock_service(hass, CLIMATE_DOMAIN, "set_hvac_mode")

    result = await tool.async_call(
        hass, llm.ToolInput(TOOL_NAME, {"hvac_mode": "off"}), llm_context
    )

    assert len(calls) == 0
    assert result["success"] is False
    assert "Office AC" in result["error"]
    assert "Kitchen AC" in result["error"]


async def _two_acs_named_alike(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
    area_registry: ar.AreaRegistry,
) -> tuple[er.RegistryEntry, er.RegistryEntry, dr.DeviceEntry]:
    """Two exposed climate entities both named "AC" in Office and Kitchen.

    Returns the office entity, the kitchen entity and a satellite device
    located in the office.
    """
    entry = MockConfigEntry(title=None)
    entry.add_to_hass(hass)
    area_registry.async_create("Office")
    area_registry.async_create("Kitchen")
    office_device = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        connections={("test", "office-1")},
        suggested_area="Office",
    )
    kitchen_device = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        connections={("test", "kitchen-1")},
        suggested_area="Kitchen",
    )
    satellite = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        connections={("test", "satellite-1")},
        suggested_area="Office",
    )
    office_ac = entity_registry.async_get_or_create(
        "climate",
        "test",
        "office_ac_reg",
        original_name="AC",
        device_id=office_device.id,
        suggested_object_id="office_ac_reg",
    )
    kitchen_ac = entity_registry.async_get_or_create(
        "climate",
        "test",
        "kitchen_ac_reg",
        original_name="AC",
        device_id=kitchen_device.id,
        suggested_object_id="kitchen_ac_reg",
    )
    for entity_id in (office_ac.entity_id, kitchen_ac.entity_id):
        hass.states.async_set(
            entity_id,
            "off",
            {"friendly_name": "AC", "hvac_modes": ["off", "heat", "cool"]},
        )
        async_expose_entity(hass, "conversation", entity_id, True)
    await hass.async_block_till_done()
    return office_ac, kitchen_ac, satellite


async def test_satellite_area_disambiguates(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
    area_registry: ar.AreaRegistry,
) -> None:
    """Two devices named alike: the satellite's area picks the target."""
    async_expose_entity(hass, "conversation", OFFICE_AC, False)
    async_expose_entity(hass, "conversation", KITCHEN_AC, False)

    office_ac, kitchen_ac, satellite = await _two_acs_named_alike(
        hass, device_registry, entity_registry, area_registry
    )

    llm_context = _llm_context(device_id=satellite.id)
    tool = await _tool(hass, llm_context)
    calls = _register_confirming_mode_service(hass)

    # Neither name nor area: the device in the satellite's area wins.
    result = await tool.async_call(
        hass, llm.ToolInput(TOOL_NAME, {"hvac_mode": "heat"}), llm_context
    )
    assert result["success"] is True
    assert len(calls) == 1
    assert calls[0].data["entity_id"] == office_ac.entity_id

    # Duplicate name: still the satellite's area.
    result = await tool.async_call(
        hass,
        llm.ToolInput(TOOL_NAME, {"hvac_mode": "cool", "name": "AC"}),
        llm_context,
    )
    assert result["success"] is True
    assert len(calls) == 2
    assert calls[1].data["entity_id"] == office_ac.entity_id

    # The prompt fragment shows the areas.
    prompt = (await _assist_tools(hass, llm_context)).prompt
    assert "AC (Office): cool, heat, off" in prompt
    assert "AC (Kitchen): cool, heat, off" in prompt


async def test_optional_temperature(hass: HomeAssistant) -> None:
    """A temperature triggers set_temperature only when the device supports it."""
    llm_context = _llm_context()
    tool = await _tool(hass, llm_context)
    mode_calls = _register_confirming_mode_service(hass)
    temp_calls = async_mock_service(hass, CLIMATE_DOMAIN, "set_temperature")

    result = await tool.async_call(
        hass,
        llm.ToolInput(
            TOOL_NAME, {"hvac_mode": "heat", "name": "Office AC", "temperature": 21}
        ),
        llm_context,
    )
    assert result["success"] is True
    assert len(mode_calls) == 1
    assert len(temp_calls) == 1
    assert temp_calls[0].data == {"entity_id": OFFICE_AC, "temperature": 21.0}

    result = await tool.async_call(
        hass,
        llm.ToolInput(
            TOOL_NAME, {"hvac_mode": "cool", "name": "Kitchen AC", "temperature": 21}
        ),
        llm_context,
    )
    assert result["success"] is False
    assert "target temperature" in result["error"]
    assert len(mode_calls) == 2
    assert len(temp_calls) == 1


async def test_unavailable_device_uses_registry_modes(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    """An unavailable device keeps its registry modes in prompt and enum."""
    async_expose_entity(hass, "conversation", OFFICE_AC, False)
    async_expose_entity(hass, "conversation", KITCHEN_AC, False)
    tado = entity_registry.async_get_or_create(
        "climate",
        "test",
        "tado",
        original_name="Tado",
        capabilities={"hvac_modes": ["off", "auto", "heat"]},
        suggested_object_id="tado",
    )
    hass.states.async_set(tado.entity_id, "unavailable", {"friendly_name": "Tado"})
    async_expose_entity(hass, "conversation", tado.entity_id, True)
    await hass.async_block_till_done()

    llm_context = _llm_context()
    result = await _assist_tools(hass, llm_context)
    assert "Tado: auto, heat, off" in result.prompt
    tool = await _tool(hass, llm_context)
    assert tool.parameters.schema["hvac_mode"].container == ["auto", "heat", "off"]

    calls = async_mock_service(hass, CLIMATE_DOMAIN, "set_hvac_mode")
    result = await tool.async_call(
        hass,
        llm.ToolInput(TOOL_NAME, {"hvac_mode": "heat", "name": "Tado"}),
        llm_context,
    )
    assert len(calls) == 0
    assert result["success"] is False
    assert "unavailable" in result["error"]


async def test_enum_falls_back_to_core_modes(hass: HomeAssistant) -> None:
    """No device reports modes at all: the schema offers the core HVACMode enum."""
    async_expose_entity(hass, "conversation", OFFICE_AC, False)
    async_expose_entity(hass, "conversation", KITCHEN_AC, False)
    hass.states.async_set("climate.ghost", "unavailable", {"friendly_name": "Ghost"})
    async_expose_entity(hass, "conversation", "climate.ghost", True)
    await hass.async_block_till_done()

    tool = await _tool(hass, _llm_context())
    assert tool.parameters.schema["hvac_mode"].container == [
        mode.value for mode in HVACMode
    ]


async def test_duplicate_name_without_satellite_area(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
    area_registry: ar.AreaRegistry,
) -> None:
    """A duplicate name without any area preference lists the candidates."""
    async_expose_entity(hass, "conversation", OFFICE_AC, False)
    async_expose_entity(hass, "conversation", KITCHEN_AC, False)
    await _two_acs_named_alike(hass, device_registry, entity_registry, area_registry)

    llm_context = _llm_context()
    tool = await _tool(hass, llm_context)
    calls = async_mock_service(hass, CLIMATE_DOMAIN, "set_hvac_mode")

    result = await tool.async_call(
        hass,
        llm.ToolInput(TOOL_NAME, {"hvac_mode": "heat", "name": "AC"}),
        llm_context,
    )

    assert len(calls) == 0
    assert result["success"] is False
    assert "'AC'" in result["error"]
    assert "Office" in result["error"]
    assert "Kitchen" in result["error"]


async def test_invalid_area_error(hass: HomeAssistant) -> None:
    """An unknown area is reported by name."""
    llm_context = _llm_context()
    tool = await _tool(hass, llm_context)
    calls = async_mock_service(hass, CLIMATE_DOMAIN, "set_hvac_mode")

    result = await tool.async_call(
        hass,
        llm.ToolInput(TOOL_NAME, {"hvac_mode": "heat", "area": "Nonexistent"}),
        llm_context,
    )

    assert len(calls) == 0
    assert result == {
        "success": False,
        "error": "Area 'Nonexistent' does not exist",
    }


async def test_entity_area_overrides_device_area(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
    area_registry: ar.AreaRegistry,
) -> None:
    """An area set on the entity wins over the area of its device."""
    async_expose_entity(hass, "conversation", OFFICE_AC, False)
    async_expose_entity(hass, "conversation", KITCHEN_AC, False)
    office_ac, _, _ = await _two_acs_named_alike(
        hass, device_registry, entity_registry, area_registry
    )
    study = area_registry.async_create("Study")
    entity_registry.async_update_entity(office_ac.entity_id, area_id=study.id)
    await hass.async_block_till_done()

    prompt = (await _assist_tools(hass, _llm_context())).prompt
    assert "AC (Study): cool, heat, off" in prompt
    assert "(Office)" not in prompt


async def test_enum_capabilities_are_stringified(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    """HVACMode enum members in registry capabilities become plain strings."""
    async_expose_entity(hass, "conversation", OFFICE_AC, False)
    async_expose_entity(hass, "conversation", KITCHEN_AC, False)
    unit = entity_registry.async_get_or_create(
        "climate",
        "test",
        "enum_unit",
        original_name="Enum Unit",
        capabilities={"hvac_modes": [HVACMode.OFF, HVACMode.HEAT]},
        suggested_object_id="enum_unit",
    )
    # State without attributes: the registry capabilities are the fallback.
    hass.states.async_set(unit.entity_id, "off", {"friendly_name": "Enum Unit"})
    async_expose_entity(hass, "conversation", unit.entity_id, True)
    await hass.async_block_till_done()

    llm_context = _llm_context()
    result = await _assist_tools(hass, llm_context)
    assert "Enum Unit: heat, off" in result.prompt
    tool = await _tool(hass, llm_context)
    assert tool.parameters.schema["hvac_mode"].container == ["heat", "off"]

    calls = _register_confirming_mode_service(hass)
    result = await tool.async_call(
        hass,
        llm.ToolInput(TOOL_NAME, {"hvac_mode": "heat", "name": "Enum Unit"}),
        llm_context,
    )
    assert result["success"] is True
    assert calls[0].data == {"entity_id": unit.entity_id, "hvac_mode": "heat"}


async def test_state_modes_win_over_registry(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    """Modes reported in the state take precedence over stale registry data."""
    async_expose_entity(hass, "conversation", OFFICE_AC, False)
    async_expose_entity(hass, "conversation", KITCHEN_AC, False)
    unit = entity_registry.async_get_or_create(
        "climate",
        "test",
        "stale_unit",
        original_name="Stale Unit",
        capabilities={"hvac_modes": ["off", "heat"]},
        suggested_object_id="stale_unit",
    )
    hass.states.async_set(
        unit.entity_id,
        "off",
        {"friendly_name": "Stale Unit", "hvac_modes": ["off", "heat", "dry"]},
    )
    async_expose_entity(hass, "conversation", unit.entity_id, True)
    await hass.async_block_till_done()

    result = await _assist_tools(hass, _llm_context())
    assert "Stale Unit: dry, heat, off" in result.prompt


async def test_temperature_range_only_device(hass: HomeAssistant) -> None:
    """A range-only device gets its mode set and a hint about the range."""
    hass.states.async_set(
        KITCHEN_AC,
        "off",
        {
            "friendly_name": "Kitchen AC",
            "hvac_modes": ["off", "cool", "dry"],
            "supported_features": 2,  # ClimateEntityFeature.TARGET_TEMPERATURE_RANGE
        },
    )
    llm_context = _llm_context()
    tool = await _tool(hass, llm_context)
    mode_calls = _register_confirming_mode_service(hass)
    temp_calls = async_mock_service(hass, CLIMATE_DOMAIN, "set_temperature")

    result = await tool.async_call(
        hass,
        llm.ToolInput(
            TOOL_NAME, {"hvac_mode": "cool", "name": "Kitchen AC", "temperature": 22}
        ),
        llm_context,
    )
    assert result["success"] is False
    assert "range" in result["error"]
    assert len(mode_calls) == 1
    assert len(temp_calls) == 0


async def test_features_read_after_mode_change(hass: HomeAssistant) -> None:
    """Supported features are re-read after the mode change (mode-dependent)."""
    hass.states.async_set(
        KITCHEN_AC,
        "off",
        {"friendly_name": "Kitchen AC", "hvac_modes": ["off", "cool", "dry"]},
    )

    async def set_hvac_mode(call: ServiceCall) -> None:
        # The device only offers a target temperature once it runs.
        hass.states.async_set(
            KITCHEN_AC,
            call.data["hvac_mode"],
            {
                "friendly_name": "Kitchen AC",
                "hvac_modes": ["off", "cool", "dry"],
                "supported_features": TARGET_TEMPERATURE_FEATURE,
            },
        )

    hass.services.async_register(CLIMATE_DOMAIN, "set_hvac_mode", set_hvac_mode)
    temp_calls = async_mock_service(hass, CLIMATE_DOMAIN, "set_temperature")

    llm_context = _llm_context()
    tool = await _tool(hass, llm_context)
    result = await tool.async_call(
        hass,
        llm.ToolInput(
            TOOL_NAME, {"hvac_mode": "cool", "name": "Kitchen AC", "temperature": 22}
        ),
        llm_context,
    )
    assert result["success"] is True
    assert result["result"]["hvac_mode"] == "cool"
    assert len(temp_calls) == 1


async def test_rejected_temperature_is_partial_success(hass: HomeAssistant) -> None:
    """A rejected temperature still reports that the mode was set."""

    async def set_temperature(call: ServiceCall) -> None:
        raise ServiceValidationError("out of range")

    mode_calls = _register_confirming_mode_service(hass)
    hass.services.async_register(CLIMATE_DOMAIN, "set_temperature", set_temperature)

    llm_context = _llm_context()
    tool = await _tool(hass, llm_context)
    result = await tool.async_call(
        hass,
        llm.ToolInput(
            TOOL_NAME, {"hvac_mode": "heat", "name": "Office AC", "temperature": 99}
        ),
        llm_context,
    )
    assert len(mode_calls) == 1
    assert result["success"] is False
    assert "was set to 'heat'" in result["error"]
    assert "out of range" in result["error"]
    assert result["result"]["name"] == "Office AC"


async def test_tool_gone_after_entry_unload(hass: HomeAssistant) -> None:
    """Unloading the config entry hides the tool without a restart."""
    assert TOOL_NAME in {
        tool.name for tool in (await _assist_tools(hass, _llm_context())).tools
    }
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert climate_mode_llm.async_get_tools(hass, _llm_context(), "assist") is None
    assert TOOL_NAME not in {
        tool.name for tool in (await _assist_tools(hass, _llm_context())).tools
    }


async def test_temperature_unit_in_schema_description(hass: HomeAssistant) -> None:
    """The temperature parameter names the system's temperature unit."""
    tool = await _tool(hass, _llm_context())
    marker = next(
        key for key in tool.parameters.schema if str(key) == "temperature"
    )
    assert hass.config.units.temperature_unit in marker.description


async def test_heating_below_current_is_refused(hass: HomeAssistant) -> None:
    """Heating with a target at or below the current temperature does nothing."""
    hass.states.async_set(
        OFFICE_AC,
        "off",
        {
            "friendly_name": "Office AC",
            "hvac_modes": ["off", "heat", "cool"],
            "supported_features": TARGET_TEMPERATURE_FEATURE,
            "current_temperature": 28.0,
            "temperature": 24.0,
        },
    )
    llm_context = _llm_context()
    tool = await _tool(hass, llm_context)
    mode_calls = _register_confirming_mode_service(hass)
    temp_calls = async_mock_service(hass, CLIMATE_DOMAIN, "set_temperature")

    # Existing setpoint below current: refused, nothing is called.
    result = await tool.async_call(
        hass,
        llm.ToolInput(TOOL_NAME, {"hvac_mode": "heat", "name": "Office AC"}),
        llm_context,
    )
    assert result["success"] is False
    assert "would not heat" in result["error"]
    assert "28.0" in result["error"]
    assert len(mode_calls) == 0

    # Requested temperature below current: refused as well.
    result = await tool.async_call(
        hass,
        llm.ToolInput(
            TOOL_NAME, {"hvac_mode": "heat", "name": "Office AC", "temperature": 24}
        ),
        llm_context,
    )
    assert result["success"] is False
    assert len(mode_calls) == 0

    # A target above the current temperature goes through.
    result = await tool.async_call(
        hass,
        llm.ToolInput(
            TOOL_NAME, {"hvac_mode": "heat", "name": "Office AC", "temperature": 30}
        ),
        llm_context,
    )
    assert result["success"] is True
    assert len(mode_calls) == 1
    assert temp_calls[0].data["temperature"] == 30.0


async def test_cooling_above_current_is_refused(hass: HomeAssistant) -> None:
    """Cooling with a target at or above the current temperature does nothing."""
    hass.states.async_set(
        KITCHEN_AC,
        "off",
        {
            "friendly_name": "Kitchen AC",
            "hvac_modes": ["off", "cool", "dry"],
            "current_temperature": 20.0,
            "temperature": 24.0,
        },
    )
    llm_context = _llm_context()
    tool = await _tool(hass, llm_context)
    mode_calls = _register_confirming_mode_service(hass)

    result = await tool.async_call(
        hass,
        llm.ToolInput(TOOL_NAME, {"hvac_mode": "cool", "name": "Kitchen AC"}),
        llm_context,
    )
    assert result["success"] is False
    assert "would not cool" in result["error"]
    assert len(mode_calls) == 0

    # Other modes are not judged by temperature.
    result = await tool.async_call(
        hass,
        llm.ToolInput(TOOL_NAME, {"hvac_mode": "dry", "name": "Kitchen AC"}),
        llm_context,
    )
    assert result["success"] is True
    assert len(mode_calls) == 1


async def test_minimum_gap_option(hass: HomeAssistant) -> None:
    """Below the configured gap the tool asks for a target, above it switches."""
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    hass.config_entries.async_update_entry(entry, options={CONF_MIN_SETPOINT_GAP: 2})
    hass.states.async_set(
        OFFICE_AC,
        "off",
        {
            "friendly_name": "Office AC",
            "hvac_modes": ["off", "heat", "cool"],
            "supported_features": TARGET_TEMPERATURE_FEATURE,
            "current_temperature": 27.0,
            "temperature": 25.5,
        },
    )
    llm_context = _llm_context()
    tool = await _tool(hass, llm_context)
    mode_calls = _register_confirming_mode_service(hass)
    async_mock_service(hass, CLIMATE_DOMAIN, "set_temperature")

    # 1.5 below current: less than the 2 degree gap, ask.
    result = await tool.async_call(
        hass,
        llm.ToolInput(TOOL_NAME, {"hvac_mode": "cool", "name": "Office AC"}),
        llm_context,
    )
    assert result["success"] is False
    assert "would barely cool" in result["error"]
    assert "1.5" in result["error"]
    assert len(mode_calls) == 0

    # Exactly the gap: switch without asking.
    result = await tool.async_call(
        hass,
        llm.ToolInput(
            TOOL_NAME, {"hvac_mode": "cool", "name": "Office AC", "temperature": 25}
        ),
        llm_context,
    )
    assert result["success"] is True
    assert len(mode_calls) == 1


async def test_options_flow_stores_gap(hass: HomeAssistant) -> None:
    """The options flow stores the minimum gap on the entry."""
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    assert flow["type"] == "form"
    assert flow["step_id"] == "init"

    result = await hass.config_entries.options.async_configure(
        flow["flow_id"], user_input={CONF_MIN_SETPOINT_GAP: 2.5}
    )
    assert result["type"] == "create_entry"
    assert entry.options[CONF_MIN_SETPOINT_GAP] == 2.5
