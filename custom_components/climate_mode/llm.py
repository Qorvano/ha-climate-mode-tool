"""LLM tool that sets the operating mode of an exposed climate entity.

The Assist LLM API offers no way to change a climate entity's hvac_mode
(HassTurnOn restarts the last mode, HassClimateSetTemperature only sets the
target temperature), and neither the static context nor GetLiveContext list
the modes a device supports. This platform closes exactly that gap: one tool
plus a short prompt fragment naming each exposed climate device and its modes.
"""

from __future__ import annotations

import asyncio
from typing import Any, override

import voluptuous as vol

from homeassistant.components.climate.const import (
    ATTR_CURRENT_TEMPERATURE,
    ATTR_HVAC_MODE,
    ATTR_HVAC_MODES,
    DOMAIN as CLIMATE_DOMAIN,
    SERVICE_SET_HVAC_MODE,
    SERVICE_SET_TEMPERATURE,
    ClimateEntityFeature,
    HVACMode,
)
from homeassistant.components.homeassistant import async_should_expose
from homeassistant.components.llm import LLMTools
from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_SUPPORTED_FEATURES,
    ATTR_TEMPERATURE,
    STATE_UNAVAILABLE,
)
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, State, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import (
    area_registry as ar,
    config_validation as cv,
    device_registry as dr,
    entity_registry as er,
    floor_registry as fr,
    intent,
)
from homeassistant.helpers.entity import SLOW_UPDATE_WARNING
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.llm import LLM_API_ASSIST, LLMContext, Tool, ToolInput
from homeassistant.util.json import JsonObjectType

from .const import CONF_MIN_SETPOINT_GAP, DEFAULT_MIN_SETPOINT_GAP, DOMAIN, TOOL_NAME

# How long to wait for the entity to report the new mode. Integrations that
# poll or confirm asynchronously update the state a moment after the service
# returns; HA's own threshold for a slow entity update bounds the wait.
CONFIRMATION_TIMEOUT = SLOW_UPDATE_WARNING

TOOL_PROMPT = (
    f"Use {TOOL_NAME} to change the operating mode (hvac_mode) of a climate"
    " device; it is the only way to switch a climate device between heating,"
    " cooling and its other modes, and it can set a target temperature in the"
    " same call. If it reports an unsupported mode, choose one of the"
    " hvac_modes it returns and call it again."
    " Operating modes of the exposed climate devices:"
)


@callback
def _supported_modes(hass: HomeAssistant, state: State) -> list[str]:
    """Return the modes a climate entity supports, sorted.

    The state attributes carry hvac_modes even while the device is
    unavailable (capability attributes are written regardless of
    availability). The entity registry capabilities only fill in when no
    entity instance has written a state at all, e.g. a restored entity of an
    integration that is not loaded.
    """
    modes: Any = state.attributes.get(ATTR_HVAC_MODES)
    if not modes:
        entity_entry = er.async_get(hass).async_get(state.entity_id)
        if entity_entry is not None and entity_entry.capabilities:
            modes = entity_entry.capabilities.get(ATTR_HVAC_MODES)
    return sorted(str(mode) for mode in modes) if modes else []


@callback
def _area_name(hass: HomeAssistant, state: State) -> str | None:
    """Return the area of an entity, falling back to its device's area."""
    entity_entry = er.async_get(hass).async_get(state.entity_id)
    if entity_entry is None:
        return None
    area_id = entity_entry.area_id
    if area_id is None and entity_entry.device_id is not None:
        device_entry = dr.async_get(hass).async_get(entity_entry.device_id)
        if device_entry is not None:
            area_id = device_entry.area_id
    if area_id is None:
        return None
    area_entry = ar.async_get(hass).async_get_area(area_id)
    return area_entry.name if area_entry is not None else None


@callback
def _device_line(hass: HomeAssistant, state: State) -> str:
    """Return one prompt line: names (area): modes."""
    entity_entry = er.async_get(hass).async_get(state.entity_id)
    names = ", ".join(intent.async_get_entity_aliases(hass, entity_entry, state=state))
    area_name = _area_name(hass, state)
    location = f" ({area_name})" if area_name else ""
    modes = _supported_modes(hass, state)
    return f"{names}{location}: {', '.join(modes) if modes else 'unknown'}"


@callback
def _async_satellite_preferences(
    hass: HomeAssistant, llm_context: LLMContext
) -> intent.MatchTargetsPreferences:
    """Prefer the area and floor of the device that made the request.

    Same resolution as IntentTool in homeassistant.helpers.llm, so a voice
    satellite in an area targets that area's device when the request names
    neither a device nor an area.
    """
    area: ar.AreaEntry | None = None
    floor: fr.FloorEntry | None = None
    if llm_context.device_id and (
        device := dr.async_get(hass).async_get(llm_context.device_id)
    ):
        if device.area_id and (
            area := ar.async_get(hass).async_get_area(device.area_id)
        ):
            if area.floor_id:
                floor = fr.async_get(hass).async_get_floor(area.floor_id)
    return intent.MatchTargetsPreferences(
        area_id=area.id if area else None,
        floor_id=floor.floor_id if floor else None,
    )


def _candidates(hass: HomeAssistant, states: list[State]) -> str:
    """List candidate devices with their areas for an error message."""
    return ", ".join(
        f"{state.name} ({_area_name(hass, state) or 'no area'})" for state in states
    )


def _match_error(
    hass: HomeAssistant,
    match_result: intent.MatchTargetsResult,
    name: str | None,
    area: str | None,
    llm_context: LLMContext,
) -> str:
    """Build an actionable error message for a failed target match."""
    reason = match_result.no_match_reason
    if reason is intent.MatchFailedReason.INVALID_AREA:
        return f"Area '{match_result.no_match_name}' does not exist"
    if reason is intent.MatchFailedReason.NAME:
        return f"No exposed climate device matched name '{name}'"
    if reason is intent.MatchFailedReason.AREA:
        return f"No exposed climate device found in area '{area}'"
    if reason is intent.MatchFailedReason.MULTIPLE_TARGETS:
        return (
            "Several climate devices match, specify name or area:"
            f" {_candidates(hass, match_result.states)}"
        )
    if reason is intent.MatchFailedReason.DUPLICATE_NAME:
        # Core returns no states for duplicates; list them the way
        # GetLiveContext does, with duplicates allowed.
        duplicates = intent.async_match_targets(
            hass,
            intent.MatchTargetsConstraints(
                name=match_result.no_match_name,
                area_name=area,
                domains=[CLIMATE_DOMAIN],
                assistant=llm_context.assistant,
                allow_duplicate_names=True,
            ),
        )
        return (
            f"Several climate devices are named '{match_result.no_match_name}',"
            f" specify the area: {_candidates(hass, duplicates.states)}"
        )
    return "No exposed climate device matched the request"


async def _async_wait_for_mode(
    hass: HomeAssistant, entity_id: str, hvac_mode: str
) -> State | None:
    """Return the entity state once it reports hvac_mode, or after the timeout."""
    confirmed = asyncio.Event()

    @callback
    def _state_changed(event: Event[EventStateChangedData]) -> None:
        new_state = event.data["new_state"]
        if new_state is not None and new_state.state == hvac_mode:
            confirmed.set()

    unsub = async_track_state_change_event(hass, [entity_id], _state_changed)
    try:
        # Check after subscribing so a change in between is not missed.
        state = hass.states.get(entity_id)
        if state is not None and state.state == hvac_mode:
            return state
        async with asyncio.timeout(CONFIRMATION_TIMEOUT):
            await confirmed.wait()
    except TimeoutError:
        pass
    finally:
        unsub()
    return hass.states.get(entity_id)


def _state_result(state: State) -> dict[str, Any]:
    """Return the fields of a climate state the model needs to confirm."""
    return {
        "name": state.name,
        ATTR_HVAC_MODE: state.state,
        ATTR_TEMPERATURE: state.attributes.get(ATTR_TEMPERATURE),
        ATTR_CURRENT_TEMPERATURE: state.attributes.get(ATTR_CURRENT_TEMPERATURE),
    }


class SetHvacModeTool(Tool):
    """LLM tool setting the hvac_mode (and optionally the target temperature)."""

    name = TOOL_NAME
    description = (
        "Set the operating mode (hvac_mode) of a heating or cooling (climate)"
        " device, optionally together with a target temperature. The mode must"
        " be one the device supports; otherwise the supported modes are"
        " returned. Without name and area, the climate device in the area of"
        " the voice satellite is used."
    )

    def __init__(
        self, hvac_modes: list[str], temperature_unit: str, min_setpoint_gap: float
    ) -> None:
        """Build the schema with the modes of the exposed climate devices."""
        self._temperature_unit = temperature_unit
        self._min_setpoint_gap = min_setpoint_gap
        self.parameters = vol.Schema(
            {
                vol.Required(
                    ATTR_HVAC_MODE,
                    description="Operating mode to set.",
                ): vol.In(hvac_modes),
                vol.Optional(
                    "name",
                    description=(
                        "Name or alias of the climate device (case-insensitive)."
                        " Omit to use the device in the area of the voice"
                        " satellite."
                    ),
                ): cv.string,
                vol.Optional(
                    "area",
                    description="Area name of the climate device.",
                ): cv.string,
                vol.Optional(
                    ATTR_TEMPERATURE,
                    description=(
                        f"Target temperature in {temperature_unit} to set in the"
                        " same call."
                    ),
                ): vol.Coerce(float),
            }
        )

    def _pointless_target(
        self, state: State, hvac_mode: str, temperature: float | None
    ) -> str | None:
        """Explain why heating or cooling would do nothing with this target.

        Heating needs a target above the current temperature, cooling one
        below it, each by at least the configured minimum gap. The target is
        the requested temperature or, without one, the device's current
        setpoint. Unknown values skip the check.
        """
        current = state.attributes.get(ATTR_CURRENT_TEMPERATURE)
        target = (
            temperature
            if temperature is not None
            else state.attributes.get(ATTR_TEMPERATURE)
        )
        if not isinstance(current, (int, float)) or not isinstance(
            target, (int, float)
        ):
            return None
        if hvac_mode == HVACMode.HEAT:
            gap, verb, direction = target - current, "heat", "above"
        elif hvac_mode == HVACMode.COOL:
            gap, verb, direction = current - target, "cool", "below"
        else:
            return None
        unit = self._temperature_unit
        ask = " Ask for the desired temperature and pass it as temperature."
        if gap <= 0:
            return (
                f"{state.name} would not {verb}: the target {target} {unit} is"
                f" not {direction} the current {current} {unit}.{ask}"
            )
        if gap < self._min_setpoint_gap:
            return (
                f"{state.name} would barely {verb}: the target {target} {unit}"
                f" is only {gap:g} {unit} {direction} the current {current}"
                f" {unit}, less than the configured minimum of"
                f" {self._min_setpoint_gap:g} {unit}.{ask}"
            )
        return None

    @override
    async def async_call(
        self, hass: HomeAssistant, tool_input: ToolInput, llm_context: LLMContext
    ) -> JsonObjectType:
        """Resolve the target like the climate intents do, then call the services."""
        args = self.parameters(tool_input.tool_args)
        hvac_mode: str = args[ATTR_HVAC_MODE]
        name: str | None = args.get("name")
        area: str | None = args.get("area")

        match_result = intent.async_match_targets(
            hass,
            intent.MatchTargetsConstraints(
                name=name,
                area_name=area,
                domains=[CLIMATE_DOMAIN],
                assistant=llm_context.assistant,
                single_target=True,
            ),
            _async_satellite_preferences(hass, llm_context),
        )
        if not match_result.is_match:
            return {
                "success": False,
                "error": _match_error(hass, match_result, name, area, llm_context),
            }

        state = match_result.states[0]
        if state.state == STATE_UNAVAILABLE:
            return {"success": False, "error": f"{state.name} is unavailable"}

        # Validate here instead of letting the service raise: the model can
        # only correct itself when it gets the supported modes back.
        supported = _supported_modes(hass, state)
        if hvac_mode not in supported:
            return {
                "success": False,
                "error": f"{state.name} does not support hvac_mode '{hvac_mode}'",
                ATTR_HVAC_MODES: supported,
            }

        temperature: float | None = args.get(ATTR_TEMPERATURE)
        if pointless := self._pointless_target(state, hvac_mode, temperature):
            return {"success": False, "error": pointless}

        await hass.services.async_call(
            CLIMATE_DOMAIN,
            SERVICE_SET_HVAC_MODE,
            {ATTR_ENTITY_ID: state.entity_id, ATTR_HVAC_MODE: hvac_mode},
            context=llm_context.context,
            blocking=True,
        )
        # The reported state is the only proof the command arrived
        # (integrations may log a failed send instead of raising), and some
        # entities confirm a moment later or change their supported features
        # with the mode. Never report success the entity does not confirm.
        state = await _async_wait_for_mode(hass, state.entity_id, hvac_mode) or state
        if state.state != hvac_mode:
            return {
                "success": False,
                "error": (
                    f"{state.name} has not confirmed hvac_mode '{hvac_mode}'"
                    f" within {CONFIRMATION_TIMEOUT} seconds, it still reports"
                    f" '{state.state}'."
                ),
                "result": _state_result(state),
            }

        if temperature is not None:
            features = state.attributes.get(ATTR_SUPPORTED_FEATURES, 0)
            if not features & ClimateEntityFeature.TARGET_TEMPERATURE:
                if features & ClimateEntityFeature.TARGET_TEMPERATURE_RANGE:
                    detail = "takes a temperature range (low/high), not a single value"
                else:
                    detail = "does not support a target temperature"
                return {
                    "success": False,
                    "error": f"{state.name} was set to '{hvac_mode}' but {detail}",
                    "result": _state_result(state),
                }
            try:
                await hass.services.async_call(
                    CLIMATE_DOMAIN,
                    SERVICE_SET_TEMPERATURE,
                    {ATTR_ENTITY_ID: state.entity_id, ATTR_TEMPERATURE: temperature},
                    context=llm_context.context,
                    blocking=True,
                )
            except HomeAssistantError as err:
                state = hass.states.get(state.entity_id) or state
                return {
                    "success": False,
                    "error": (
                        f"{state.name} was set to '{hvac_mode}', but the target"
                        f" temperature was rejected: {err}"
                    ),
                    "result": _state_result(state),
                }
            state = hass.states.get(state.entity_id) or state

        return {"success": True, "result": _state_result(state)}


@callback
def _min_setpoint_gap(hass: HomeAssistant) -> float:
    """Return the configured minimum setpoint gap (read live, no reload needed)."""
    entries = hass.config_entries.async_loaded_entries(DOMAIN)
    if not entries:
        return DEFAULT_MIN_SETPOINT_GAP
    return float(entries[0].options.get(CONF_MIN_SETPOINT_GAP, DEFAULT_MIN_SETPOINT_GAP))


@callback
def async_get_tools(
    hass: HomeAssistant, llm_context: LLMContext, api_id: str
) -> LLMTools | None:
    """Return the tool and prompt fragment when a climate entity is exposed."""
    if api_id != LLM_API_ASSIST:
        return None

    # The platform stays discoverable after the entry is removed (the domain
    # is never dropped from hass.config.components), so gate on the entry.
    if not hass.config_entries.async_loaded_entries(DOMAIN):
        return None

    if not llm_context.assistant:
        return None

    exposed = [
        state
        for state in sorted(
            hass.states.async_all(CLIMATE_DOMAIN),
            key=lambda state: (state.name, state.entity_id),
        )
        if async_should_expose(hass, llm_context.assistant, state.entity_id)
    ]
    if not exposed:
        return None

    modes: set[str] = set()
    for state in exposed:
        modes.update(_supported_modes(hass, state))
    # No device reports its modes (all unavailable without registry data):
    # fall back to the core enum rather than hiding the tool.
    hvac_modes = sorted(modes) if modes else [mode.value for mode in HVACMode]

    prompt = "\n".join([TOOL_PROMPT, *(_device_line(hass, state) for state in exposed)])
    return LLMTools(
        tools=[
            SetHvacModeTool(
                hvac_modes,
                hass.config.units.temperature_unit,
                _min_setpoint_gap(hass),
            )
        ],
        prompt=prompt,
    )
