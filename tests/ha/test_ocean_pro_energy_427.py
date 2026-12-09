"""OCEAN Pro (`HR51`): Solar Energy and Home Energy integrated from power (#427).

The unit sends no solar or home counter, so the coordinator integrates the
two power readings it does send (`pv_power_w`, `load_power_w`). Grid Power is
signed and not yet checked against the app, so no grid counter is built from
it. The HR61 panel keeps no integrated counter, so a home with both units gets
one counter per flow. The serials are fictional.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest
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
    DEVICE_TYPE_OCEAN_PRO,
    DEVICE_TYPE_SMART_PANEL_40,
    DOMAIN,
    MODE_ENHANCED,
)
from custom_components.ecoflow_energy.coordinator import EcoFlowDeviceCoordinator

_CLOCK = "custom_components.ecoflow_energy.coordinator.time.monotonic"

OCEAN_PRO_DEVICE: dict[str, Any] = {
    "sn": "HR51TESTDUMMYAAA",
    "name": "OCEAN Pro",
    "product_name": "",
    "device_type": DEVICE_TYPE_OCEAN_PRO,
    "online": 1,
}
PANEL_DEVICE: dict[str, Any] = {
    "sn": "HR61TESTDUMMYAAA",
    "name": "Smart Panel 40",
    "product_name": "",
    "device_type": DEVICE_TYPE_SMART_PANEL_40,
    "online": 1,
}

_GRID_COUNTERS = ("grid_import_energy_kwh", "grid_export_energy_kwh")


def _coordinator(
    hass: HomeAssistant, device: dict[str, Any]
) -> EcoFlowDeviceCoordinator:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="EcoFlow Energy",
        data={
            CONF_AUTH_METHOD: AUTH_METHOD_APP,
            CONF_MODE: MODE_ENHANCED,
            CONF_EMAIL: "test@example.com",
            CONF_PASSWORD: "test_password",
            CONF_USER_ID: "user123",
            CONF_DEVICES: [device],
        },
        unique_id="test@example.com",
    )
    entry.add_to_hass(hass)
    return EcoFlowDeviceCoordinator(hass, entry, device)


def _apply_at(
    coordinator: EcoFlowDeviceCoordinator, t: float, frame: dict[str, Any]
) -> None:
    with patch(_CLOCK, return_value=t):
        coordinator._apply_data(dict(frame))


async def test_ocean_pro_selects_solar_and_home_and_the_panel_selects_nothing(
    hass: HomeAssistant,
) -> None:
    ocean_pro = _coordinator(hass, OCEAN_PRO_DEVICE)
    assert ocean_pro._power_to_energy == {
        "pv_power_w": "solar_energy_kwh",
        "load_power_w": "home_energy_kwh",
    }
    assert ocean_pro._energy_from_api == []

    panel = _coordinator(hass, PANEL_DEVICE)
    assert panel._power_to_energy == {}
    assert panel._energy_from_api == []


async def test_solar_and_home_power_integrate_into_their_own_counters(
    hass: HomeAssistant,
) -> None:
    coordinator = _coordinator(hass, OCEAN_PRO_DEVICE)
    frame = {"pv_power_w": 3000.0, "load_power_w": 1000.0}

    _apply_at(coordinator, 1000.0, frame)
    # The first reading only seeds the integrator.
    assert "solar_energy_kwh" not in coordinator._device_data
    assert "home_energy_kwh" not in coordinator._device_data

    _apply_at(coordinator, 1060.0, frame)
    # 60 s at 3000 W = 0.05 kWh, 60 s at 1000 W = 0.0167 kWh. Different
    # powers, so a swapped map shows as swapped totals.
    assert coordinator._device_data["solar_energy_kwh"] == pytest.approx(0.05)
    assert coordinator._device_data["home_energy_kwh"] == pytest.approx(0.02)


async def test_a_frame_without_solar_or_home_power_leaves_both_totals(
    hass: HomeAssistant,
) -> None:
    coordinator = _coordinator(hass, OCEAN_PRO_DEVICE)
    frame = {"pv_power_w": 3000.0, "load_power_w": 1000.0}
    _apply_at(coordinator, 1000.0, frame)
    _apply_at(coordinator, 1060.0, frame)
    before = (
        coordinator._device_data["solar_energy_kwh"],
        coordinator._device_data["home_energy_kwh"],
    )

    # Incremental frame: 517/516 are only re-sent when they change.
    _apply_at(coordinator, 1120.0, {"battery_soc_pct": 55.0})

    after = (
        coordinator._device_data["solar_energy_kwh"],
        coordinator._device_data["home_energy_kwh"],
    )
    assert after == before


async def test_grid_power_builds_no_grid_counter(hass: HomeAssistant) -> None:
    coordinator = _coordinator(hass, OCEAN_PRO_DEVICE)
    assert not any("grid" in key for key in coordinator._power_to_energy)
    assert not any("grid" in value for value in coordinator._power_to_energy.values())

    # Import, then export: neither direction may become a counter.
    _apply_at(coordinator, 1000.0, {"grid_power_w": 2000.0, "pv_power_w": 0.0})
    _apply_at(coordinator, 1060.0, {"grid_power_w": -1500.0, "pv_power_w": 0.0})
    _apply_at(coordinator, 1120.0, {"grid_power_w": 2000.0, "pv_power_w": 0.0})

    for key in _GRID_COUNTERS:
        assert key not in coordinator._device_data, key
