# Climate Mode LLM Tool

A tiny Home Assistant integration that adds one tool to the Assist LLM API:
`climate_mode__SetHvacMode`. It lets an LLM based voice assistant switch an
exposed climate device between its operating modes (heat, cool, dry, ...) and
optionally set a target temperature in the same call.

## Why

The Assist LLM API can turn climate devices on and off and set a target
temperature, but it has no way to change the `hvac_mode`. `HassTurnOn` restarts
whatever mode was used last, so "I am cold" can end up starting the air
conditioner in cooling mode. The static device list and `GetLiveContext` also do
not tell the model which modes a device supports.

This integration closes exactly that gap and nothing else:

- one tool, resolved with the same matching Home Assistant uses for its own
  intents (name, area, exposure, and the area of the voice satellite as
  preference when neither name nor area is given)
- a short prompt fragment listing each exposed climate device with its
  supported modes, built from the entity registry so it stays stable while a
  device is temporarily unavailable
- an unsupported mode is answered with the device's supported modes instead
  of an exception, so the model can correct itself in the same turn

Requires Home Assistant 2026.8 or newer (LLM tool platform).

## Install

1. HACS, Integrations, three dots menu, Custom repositories: add
   `https://github.com/Qorvano/ha-climate-mode-tool` as category Integration.
2. Install "Climate Mode LLM Tool" and restart Home Assistant.
3. Settings, Devices and services, Add integration, "Climate Mode LLM Tool".
   There is nothing to configure; the entry only keeps the integration loaded.

The tool appears in every conversation agent that has the "Assist" LLM API
selected, for every climate entity exposed to Assist.

## Behaviour

- Heating with a target at or below the current temperature, or cooling with
  a target at or above it, is refused with a message asking the model to get
  a target temperature from the user. This is physics, not preference: the
  device would not run.
- Option "Minimum gap between target and current temperature" (Integration,
  Configure): below this gap the tool also asks for a target instead of only
  switching the mode. Default 0 keeps just the direction check.
- After the mode call the tool waits for the entity to report the new mode
  (bounded by Home Assistant's slow-update threshold) and reports what the
  entity actually says, so the model cannot claim success the device did not
  confirm.

## Prompt

Large models pick the tool up from its description. Small local models do
better with an explicit hint in the agent's system prompt, for example:

    The operating mode of a climate device is changed only with
    climate_mode__SetHvacMode. Call it without a temperature first; if it asks
    for a target temperature, ask the user and call it again with
    temperature. If it reports an unsupported mode, pick one from the list it
    returns. If it does not report success, say exactly what it returned.

Note for Home Assistant 2026.9 and later: core tool names get a domain prefix
(`GetLiveContext` becomes `homeassistant__GetLiveContext`, `HassTurnOn` becomes
`intent__HassTurnOn`). Prompts that name core tools need updating then; this
integration's tool name already follows that rule.

## What the tool returns

- Success: `{"success": true, "result": {"name", "hvac_mode", "temperature",
  "current_temperature"}}` read from the entity after it confirmed the mode.
- Unsupported mode: `{"success": false, "error": ..., "hvac_modes": [...]}`.
- Pointless target (see Behaviour): `{"success": false, "error": "... Ask for
  the desired temperature and pass it as temperature."}`.
- Not confirmed within the wait: `{"success": false, "error": "... still
  reports 'off'.", "result": {...}}`.
- Target temperature rejected or unsupported after the mode was set:
  `{"success": false, "error": "... was set to 'heat' but ...", "result": {...}}`.

Presets (boost, away, home) are out of scope; turning devices on and off and
setting a plain target temperature is already covered by Assist itself.

## Development

    python -m venv .venv
    .venv/bin/pip install -r requirements_test.txt
    .venv/bin/pytest -q

The test suite runs on every push through GitHub Actions.
