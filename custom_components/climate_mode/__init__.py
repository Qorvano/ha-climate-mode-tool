"""Climate Mode LLM Tool: lets the Assist LLM API set a climate hvac_mode.

The integration has no entities and no options. It only needs to be loaded:
the ``llm`` integration discovers ``llm.py`` in this package and adds the
tool to the Assist LLM API on every request.
"""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Nothing to set up; loading the integration exposes the llm platform."""
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Nothing to unload."""
    return True
