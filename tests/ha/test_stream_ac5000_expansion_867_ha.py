"""HA sensor platform tests for STREAM 5000 expansion pack 2 & diagnostics (#867)."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ecoflow_energy.const import (
    AUTH_METHOD_APP,
    CONF_AUTH_METHOD,
    CONF_DEVICES,
    CONF_EMAIL,
    CONF_MODE,
    CONF_PASSWORD,
    CONF_USER_ID,
    DEVICE_TYPE_STREAM_AC5000,
    DOMAIN,
    MODE_ENHANCED,
)
from custom_components.ecoflow_energy.coordinator import EcoFlowDeviceCoordinator
from custom_components.ecoflow_energy.sensor import async_setup_entry as sensor_setup

from .conftest import add_entities_collector

ES21_DEVICE: dict[str, Any] = {
    "sn": "ES21TEST00000001",
    "name": "",
    "product_name": "",
    "device_type": DEVICE_TYPE_STREAM_AC5000,
    "online": 1,
}


def _entry() -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        title="EcoFlow Energy",
        data={
            CONF_AUTH_METHOD: AUTH_METHOD_APP,
            CONF_MODE: MODE_ENHANCED,
            CONF_EMAIL: "test@example.com",
            CONF_PASSWORD: "test_password",
            CONF_USER_ID: "user123",
            CONF_DEVICES: [ES21_DEVICE],
        },
        unique_id="test@example.com",
    )


async def _setup_sensors(
    hass: HomeAssistant, reported: dict[str, Any]
) -> tuple[EcoFlowDeviceCoordinator, list[Any]]:
    entry = _entry()
    entry.add_to_hass(hass)
    coordinator = EcoFlowDeviceCoordinator(hass, entry, ES21_DEVICE)
    coordinator.async_set_updated_data(dict(reported))
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {ES21_DEVICE["sn"]: coordinator}
    created: list[Any] = []
    await sensor_setup(hass, entry, add_entities_collector(created))
    return coordinator, created


async def test_single_pack_registers_disabled_packs_online_and_no_expansion_entities(
    hass: HomeAssistant,
) -> None:
    _, created = await _setup_sensors(hass, {"soc_pct": 55, "ems_bp_alive_num": 1})
    by_key = {
        entity._definition.key: entity
        for entity in created
        if hasattr(entity, "_definition")
    }
    assert "ems_bp_alive_num" in by_key
    assert by_key["ems_bp_alive_num"].entity_registry_enabled_default is False
    assert by_key["ems_bp_alive_num"].native_value == 1
    assert not any(key.startswith("expansion_batt_") for key in by_key)


async def test_two_packs_create_enabled_pack2_and_disabled_diagnostics_with_zero_cycles(
    hass: HomeAssistant,
) -> None:
    coordinator, created = await _setup_sensors(
        hass,
        {
            "soc_pct": 14,
            "ems_bp_alive_num": 3,
        },
    )
    # Push pack 2 SOC/Temp = 0 and pack 1 & 2 SOH=100, Cycles=0 after setup.
    coordinator.async_set_updated_data(
        {
            "soc_pct": 14,
            "ems_bp_alive_num": 3,
            "expansion_batt_1_soc_pct": 15,
            "expansion_batt_1_temp_c": 10,
            "expansion_batt_1_soh_pct": 100,
            "expansion_batt_1_cycles": 0,
            "expansion_batt_2_soc_pct": 0,
            "expansion_batt_2_temp_c": 0,
            "expansion_batt_2_soh_pct": 100,
            "expansion_batt_2_cycles": 0,
        }
    )
    by_key = {
        entity._definition.key: entity
        for entity in created
        if hasattr(entity, "_definition")
    }

    # Pack 2 SOC & Temp are created enabled by default and report 0 cleanly.
    for key in ("expansion_batt_2_soc_pct", "expansion_batt_2_temp_c"):
        assert key in by_key
        assert by_key[key].entity_registry_enabled_default is True
        assert by_key[key].native_value == 0

    # Pack 1 & 2 SOH/Cycles are created even when cycles == 0, disabled by default.
    for key, expected in (
        ("expansion_batt_1_soh_pct", 100),
        ("expansion_batt_1_cycles", 0),
        ("expansion_batt_2_soh_pct", 100),
        ("expansion_batt_2_cycles", 0),
    ):
        assert key in by_key
        assert by_key[key].entity_registry_enabled_default is False
        assert by_key[key].native_value == expected
