"""Entities for the Ocean 2's power saving settings (#771).

The three diagnostic sensors come from field 67, which not every model has
been seen to send, so they are created on the first report that carries them
and only in Enhanced Mode.
"""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ecoflow_energy.const import (
    AUTH_METHOD_APP,
    CONF_AUTH_METHOD,
    CONF_DEVICES,
    CONF_MODE,
    DEVICE_TYPE_OCEAN2,
    DOMAIN,
    MODE_ENHANCED,
    MODE_STANDARD,
)
from custom_components.ecoflow_energy.coordinator import EcoFlowDeviceCoordinator
from custom_components.ecoflow_energy.ecoflow.parsers.ocean2_proto import (
    OCEAN2_POWER_SAVING_MODES,
)
from custom_components.ecoflow_energy.sensor import async_setup_entry as sensor_setup

from .conftest import add_entities_collector

OCEAN2_DEVICE: dict[str, Any] = {
    "sn": "RE11",
    "name": "Ocean 2",
    "product_name": "Ocean 2",
    "device_type": DEVICE_TYPE_OCEAN2,
    "online": 1,
}

REPORT: dict[str, Any] = {
    "power_saving_mode": "deep",
    "power_saving_entry_w": 450.0,
    "power_saving_exit_w": 900.0,
}


async def _setup(
    hass: HomeAssistant, mode: str = MODE_ENHANCED, report: dict[str, Any] | None = None
) -> tuple[EcoFlowDeviceCoordinator, list[Any]]:
    data: dict[str, Any] = {CONF_MODE: mode, CONF_DEVICES: [OCEAN2_DEVICE]}
    if mode == MODE_ENHANCED:
        data[CONF_AUTH_METHOD] = AUTH_METHOD_APP
    else:
        data.update(access_key="test_access", secret_key="test_secret")
    entry = MockConfigEntry(domain=DOMAIN, data=data, unique_id="test_power_saving")
    entry.add_to_hass(hass)
    coordinator = EcoFlowDeviceCoordinator(hass, entry, OCEAN2_DEVICE)
    for key, value in (report or {}).items():
        coordinator.set_device_value(key, value)
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
        OCEAN2_DEVICE["sn"]: coordinator
    }
    created: list[Any] = []
    await sensor_setup(hass, entry, add_entities_collector(created))
    return coordinator, created


def _saving(entities: list[Any]) -> dict[str, Any]:
    return {
        entity._definition.key: entity
        for entity in entities
        if getattr(getattr(entity, "_definition", None), "key", "") in REPORT
    }


async def test_the_sensors_appear_on_the_first_report(hass: HomeAssistant) -> None:
    coordinator, created = await _setup(hass)
    assert not _saving(created)

    for key, value in REPORT.items():
        coordinator.set_device_value(key, value)
    coordinator.async_set_updated_data(dict(coordinator.device_data))
    await hass.async_block_till_done()

    sensors = _saving(created)
    assert set(sensors) == set(REPORT)
    for key, sensor in sensors.items():
        assert sensor.native_value == REPORT[key]
        assert sensor.entity_category is EntityCategory.DIAGNOSTIC
        assert sensor.state_class is None
    assert sensors["power_saving_mode"].options == list(
        OCEAN2_POWER_SAVING_MODES.values()
    )
    for key in ("power_saving_entry_w", "power_saving_exit_w"):
        assert sensors[key].native_unit_of_measurement == "W"
        assert sensors[key].device_class == "power"


async def test_standard_mode_creates_none_of_them(hass: HomeAssistant) -> None:
    _, created = await _setup(hass, MODE_STANDARD, REPORT)

    assert not _saving(created)
