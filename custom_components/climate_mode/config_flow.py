"""Config flow: a single confirmation step, plus one option for the setpoint gap."""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
)

from .const import CONF_MIN_SETPOINT_GAP, DEFAULT_MIN_SETPOINT_GAP, DOMAIN


class ClimateModeConfigFlow(ConfigFlow, domain=DOMAIN):
    """Create the one config entry ("single_config_entry" in the manifest)."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> ClimateModeOptionsFlow:
        """Return the options flow."""
        return ClimateModeOptionsFlow()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm and create the entry."""
        if user_input is not None:
            return self.async_create_entry(title="Climate Mode LLM Tool", data={})
        return self.async_show_form(step_id="user")


class ClimateModeOptionsFlow(OptionsFlow):
    """Edit the minimum setpoint gap."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show and store the options."""
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        schema = vol.Schema(
            {
                vol.Optional(
                    CONF_MIN_SETPOINT_GAP, default=DEFAULT_MIN_SETPOINT_GAP
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=0,
                        step=0.5,
                        mode=NumberSelectorMode.BOX,
                        unit_of_measurement=self.hass.config.units.temperature_unit,
                    )
                )
            }
        )
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                schema, self.config_entry.options
            ),
        )
