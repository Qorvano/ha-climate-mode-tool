"""Constants for the Climate Mode LLM Tool integration."""

DOMAIN = "climate_mode"

# Home Assistant requires LLM tool names to carry the offering integration's
# domain as a prefix (warning for custom integrations from 2026.9, error from
# 2027.3), so the name is derived from DOMAIN instead of being spelled out.
TOOL_NAME = f"{DOMAIN}__SetHvacMode"

# Option: minimum gap between target and current temperature (in the system
# temperature unit) below which the tool asks for a target instead of only
# switching the mode. 0 keeps just the direction check (heating needs a
# target above the current temperature, cooling one below).
CONF_MIN_SETPOINT_GAP = "min_setpoint_gap"
DEFAULT_MIN_SETPOINT_GAP = 0.0
