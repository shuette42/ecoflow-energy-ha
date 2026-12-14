"""Home Assistant serves the integration's `icons.json` as entity icon translations."""

from __future__ import annotations

import json
from pathlib import Path

from homeassistant.core import HomeAssistant
from homeassistant.helpers.icon import async_get_icons

ICONS_PATH = Path("custom_components/ecoflow_energy/icons.json")


async def test_home_assistant_returns_the_icons_file(hass: HomeAssistant) -> None:
    """`async_get_icons` hands out the file content for the entity category."""
    expected = json.loads(ICONS_PATH.read_text(encoding="utf-8"))["entity"]
    icons = await async_get_icons(hass, "entity", ["ecoflow_energy"])
    assert icons["ecoflow_energy"] == expected
    # The comparison above cannot pass on two empty values.
    assert icons["ecoflow_energy"]["switch"]["ac_switch"]["state"]["off"] == (
        "mdi:power-plug-off"
    )
