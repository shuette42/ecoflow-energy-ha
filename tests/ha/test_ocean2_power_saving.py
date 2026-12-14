"""Entities for the Ocean 2's power saving settings (#771).

The three diagnostic sensors come from field 67, which not every model has
been seen to send, so they are created on the first report that carries them
and only in Enhanced Mode. The setting is read only: the select and numbers
of the 1.30.0 pre-releases are removed from the registry.
"""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import EntityCategory
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ecoflow_energy import _async_remove_retired_platform_entities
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
from custom_components.ecoflow_energy.number import async_setup_entry as number_setup
from custom_components.ecoflow_energy.select import async_setup_entry as select_setup
from custom_components.ecoflow_energy.sensor import async_setup_entry as sensor_setup
from custom_components.ecoflow_energy.switch import async_setup_entry as switch_setup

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


def _entry(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_MODE: MODE_ENHANCED,
            CONF_AUTH_METHOD: AUTH_METHOD_APP,
            CONF_DEVICES: [OCEAN2_DEVICE],
        },
        unique_id="test_power_saving",
    )
    entry.add_to_hass(hass)
    return entry


async def test_a_full_report_creates_the_sensors_and_no_power_saving_control(
    hass: HomeAssistant,
) -> None:
    """The setting is read only; the other two Ocean 2 controls stay."""
    entry = _entry(hass)
    coordinator = EcoFlowDeviceCoordinator(hass, entry, OCEAN2_DEVICE)
    report = {
        **REPORT,
        "backup_reserve_pct": 29,
        "edev_soc_ratio_pct": 80,
        "storm_guard_enabled": False,
    }
    for key, value in report.items():
        coordinator.set_device_value(key, value)
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
        OCEAN2_DEVICE["sn"]: coordinator
    }

    created: dict[str, set[str]] = {}
    for platform, setup in (
        ("sensor", sensor_setup),
        ("select", select_setup),
        ("number", number_setup),
        ("switch", switch_setup),
    ):
        entities: list[Any] = []
        await setup(hass, entry, add_entities_collector(entities))
        created[platform] = {
            entity._definition.key
            for entity in entities
            if hasattr(entity, "_definition")
        }

    assert set(REPORT) <= created["sensor"]
    assert not set(REPORT) & (created["select"] | created["number"])
    assert "backup_reserve" in created["number"]
    assert "storm_guard" in created["switch"]


async def test_setup_removes_the_beta_controls_and_keeps_the_sensors(
    hass: HomeAssistant,
) -> None:
    """Controls and sensors share their unique ids; only the domain differs."""
    entry = _entry(hass)
    registry = er.async_get(hass)

    def _seed(domain: str, key: str) -> str:
        return registry.async_get_or_create(
            domain, DOMAIN, f"{OCEAN2_DEVICE['sn']}_{key}", config_entry=entry
        ).entity_id

    controls = [
        _seed("select", "power_saving_mode"),
        _seed("number", "power_saving_entry_w"),
        _seed("number", "power_saving_exit_w"),
    ]
    kept = [_seed("sensor", key) for key in REPORT]
    kept.append(_seed("number", "backup_reserve"))

    _async_remove_retired_platform_entities(hass, entry)

    for entity_id in controls:
        assert registry.async_get(entity_id) is None, entity_id
    for entity_id in kept:
        assert registry.async_get(entity_id) is not None, entity_id
