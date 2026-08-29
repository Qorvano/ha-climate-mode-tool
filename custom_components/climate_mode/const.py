"""Constants for the Climate Mode LLM Tool integration."""

DOMAIN = "climate_mode"

# Home Assistant requires LLM tool names to carry the offering integration's
# domain as a prefix (warning for custom integrations from 2026.9, error from
# 2027.3), so the name is derived from DOMAIN instead of being spelled out.
TOOL_NAME = f"{DOMAIN}__SetHvacMode"
