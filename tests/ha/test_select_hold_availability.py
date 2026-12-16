"""The hold after a select write keeps its option, never its availability.

For five seconds after a change a select ignores reports, so the old option
does not flash back. A Stream unit that loses the main role in that time must
still show as unavailable at once, and come back with the held option once the
role returns. A report that changes nothing about availability writes nothing.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

from homeassistant.core import HomeAssistant

from .test_stream_work_mode_select_738 import ROLE, _apply, _mode, _platform


def _state(hass: HomeAssistant, entity: Any) -> str:
    state = hass.states.get(entity.entity_id)
    assert state is not None
    return state.state


async def test_a_held_select_that_loses_the_main_role_shows_unavailable_at_once(
    hass: HomeAssistant,
) -> None:
    coordinator, created = await _platform(hass)
    select = _mode(created)
    assert select is not None
    await select.async_select_option("custom")
    await hass.async_block_till_done()
    assert _state(hass, select) == "custom"

    with patch.object(
        select, "async_write_ha_state", wraps=select.async_write_ha_state
    ) as write:
        _apply(coordinator, {ROLE: "secondary"})
        await hass.async_block_till_done()
        assert write.call_count == 1
        assert _state(hass, select) == "unavailable"

        # Nothing about availability changed: the hold stays silent.
        _apply(coordinator, {"work_mode": "ai_mode"})
        await hass.async_block_till_done()
        assert write.call_count == 1

        # The role returns inside the hold: shown again, with the held option.
        _apply(coordinator, {ROLE: "main"})
        await hass.async_block_till_done()
        assert write.call_count == 2
        assert _state(hass, select) == "custom"


async def test_a_held_select_with_unchanged_availability_writes_no_state(
    hass: HomeAssistant,
) -> None:
    coordinator, created = await _platform(hass)
    select = _mode(created)
    assert select is not None
    await select.async_select_option("custom")
    await hass.async_block_till_done()

    with patch.object(
        select, "async_write_ha_state", wraps=select.async_write_ha_state
    ) as write:
        _apply(coordinator, {"work_mode": "ai_mode"})
        await hass.async_block_till_done()

    assert write.call_count == 0
    assert _state(hass, select) == "custom"
