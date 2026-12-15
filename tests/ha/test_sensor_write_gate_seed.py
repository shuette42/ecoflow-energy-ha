"""The sensor write gate records the value Home Assistant wrote on add.

Same gap the binary sensors had: the gate compared the first coordinator tick
against an unseeded or restored sentinel instead of the state on the machine.
Both tests read the result through ``hass.states``.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

from homeassistant.components.sensor import SensorExtraStoredData
from homeassistant.const import STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    MockEntityPlatform,
)

from custom_components.ecoflow_energy.const import DOMAIN
from custom_components.ecoflow_energy.coordinator import EcoFlowDeviceCoordinator
from custom_components.ecoflow_energy.sensor import EcoFlowSensor
from custom_components.ecoflow_energy.sensor import async_setup_entry as sensor_setup

from .conftest import MOCK_STREAM_DEVICE, add_entities_collector

KEY = "soc_pct"


async def _added_sensor(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    first: dict[str, Any],
    restored: SensorExtraStoredData | None,
) -> tuple[EcoFlowDeviceCoordinator, EcoFlowSensor, MockEntityPlatform]:
    entry.add_to_hass(hass)
    coordinator = EcoFlowDeviceCoordinator(hass, entry, MOCK_STREAM_DEVICE)
    coordinator._device_data = dict(first)
    coordinator.async_set_updated_data(dict(first))
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
        MOCK_STREAM_DEVICE["sn"]: coordinator
    }
    created: list[Any] = []
    await sensor_setup(hass, entry, add_entities_collector(created))
    entity = next(
        e
        for e in created
        if getattr(e, "_definition", None) and e._definition.key == KEY
    )
    platform = MockEntityPlatform(hass, domain="sensor", platform_name=DOMAIN)
    platform.config_entry = entry
    with patch.object(
        EcoFlowSensor,
        "async_get_last_sensor_data",
        new_callable=AsyncMock,
        return_value=restored,
    ):
        await platform.async_add_entities([entity])
    return coordinator, entity, platform


def _state(hass: HomeAssistant, entity: EcoFlowSensor) -> str:
    state = hass.states.get(entity.entity_id)
    assert state is not None
    return state.state


def _tick(coordinator: EcoFlowDeviceCoordinator, values: dict[str, Any]) -> None:
    coordinator._device_data = dict(values)
    coordinator.async_set_updated_data(dict(values))


async def test_a_first_change_to_unknown_reaches_home_assistant(
    hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
) -> None:
    coordinator, entity, platform = await _added_sensor(
        hass, enhanced_config_entry, {KEY: 80}, None
    )
    assert _state(hass, entity) == "80"

    _tick(coordinator, {KEY: None})
    await hass.async_block_till_done()

    assert _state(hass, entity) == STATE_UNKNOWN
    await platform.async_reset()


async def test_the_gate_holds_the_value_written_on_add_not_the_restored_one(
    hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
) -> None:
    coordinator, entity, platform = await _added_sensor(
        hass, enhanced_config_entry, {KEY: 80}, SensorExtraStoredData(50, "%")
    )
    assert _state(hass, entity) == "80"

    # 50 equals the restored value, not the state on the machine (80).
    _tick(coordinator, {KEY: 50})
    await hass.async_block_till_done()

    assert _state(hass, entity) == "50"
    await platform.async_reset()
