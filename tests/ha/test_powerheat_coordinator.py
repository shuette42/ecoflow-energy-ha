"""The coordinator side of the PowerHeat readings on a PowerOcean Plus (#707).

Frames come from `tests/fixtures/powerocean/r372_powerheat_707_20261117.json`
and go through the real path: `_parse_powerocean_proto_frame` on the bytes,
then `_apply_data`. The heat pump clock runs on `time.monotonic` inside
`_apply_data`, which the tests patch.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

from homeassistant.core import HomeAssistant

from custom_components.ecoflow_energy.const import HEATPUMP_STALE_THRESHOLD_S
from custom_components.ecoflow_energy.coordinator import EcoFlowDeviceCoordinator
from custom_components.ecoflow_energy.ecoflow.parsers.powerocean_proto import (
    HEATPUMP_KEYS,
    HEATPUMP_POWER_KEY,
    HEATPUMP_TEMP_KEYS,
)
from tests.ha.test_powerpulse2_charge_action import (
    POWEROCEAN_DEVICE,
    _connected_mqtt,
    _entry,
)

FIXTURE = (
    Path(__file__).parent.parent
    / "fixtures"
    / "powerocean"
    / "r372_powerheat_707_20261117.json"
)
CLOCK = "custom_components.ecoflow_energy.coordinator.state_apply.time.monotonic"


def _frame(name: str) -> bytes:
    frames = json.loads(FIXTURE.read_text())["frames"]
    return bytes.fromhex(next(f for f in frames if f["name"] == name)["hex"])


def _ocean(hass: HomeAssistant) -> EcoFlowDeviceCoordinator:
    entry = _entry(hass, [POWEROCEAN_DEVICE])
    ocean = EcoFlowDeviceCoordinator(hass, entry, POWEROCEAN_DEVICE)
    ocean._mqtt_client = _connected_mqtt()
    return ocean


def _feed(ocean: EcoFlowDeviceCoordinator, name: str, at: float) -> None:
    parsed = ocean._parse_powerocean_proto_frame(_frame(name))
    assert parsed
    with patch(CLOCK, return_value=at):
        ocean._apply_data(dict(parsed))


def _other_frame(ocean: EcoFlowDeviceCoordinator, at: float) -> None:
    """Any other PowerOcean reading arriving on its own."""
    with patch(CLOCK, return_value=at):
        ocean._apply_data({"solar_w": 100.0})


def _heatpump_data(ocean: EcoFlowDeviceCoordinator) -> dict[str, Any]:
    return {k: v for k, v in ocean._device_data.items() if k.startswith("heatpump")}


async def test_no_heat_pump_report_means_no_heat_pump_key(hass: HomeAssistant) -> None:
    ocean = _ocean(hass)

    _other_frame(ocean, 1000.0)

    assert _heatpump_data(ocean) == {}


async def test_the_report_brings_seven_keys_and_the_power_report_the_eighth(
    hass: HomeAssistant,
) -> None:
    ocean = _ocean(hass)

    _feed(ocean, "report_app_matched", 1000.0)
    assert set(_heatpump_data(ocean)) == set(HEATPUMP_TEMP_KEYS)

    _feed(ocean, "power_1010w", 1001.0)
    assert set(_heatpump_data(ocean)) == set(HEATPUMP_KEYS)
    assert ocean._device_data[HEATPUMP_POWER_KEY] == 1010.0
    assert "heatpump_report_seen" not in ocean._device_data


async def test_power_before_any_report_is_not_published(hass: HomeAssistant) -> None:
    ocean = _ocean(hass)

    _feed(ocean, "power_1010w", 1000.0)

    assert HEATPUMP_POWER_KEY not in ocean._device_data


async def test_the_get_all_bundle_keeps_its_power_on_the_first_reading(
    hass: HomeAssistant,
) -> None:
    ocean = _ocean(hass)

    _feed(ocean, "get_all_bundle", 1000.0)

    assert set(_heatpump_data(ocean)) == set(HEATPUMP_KEYS)


async def test_two_minutes_without_a_report_turn_every_reading_unknown(
    hass: HomeAssistant,
) -> None:
    ocean = _ocean(hass)
    _feed(ocean, "report_app_matched", 1000.0)
    _feed(ocean, "power_1010w", 1001.0)

    _other_frame(ocean, 1000.0 + HEATPUMP_STALE_THRESHOLD_S - 1)
    assert ocean._device_data[HEATPUMP_POWER_KEY] == 1010.0

    _other_frame(ocean, 1000.0 + HEATPUMP_STALE_THRESHOLD_S + 1)
    data = _heatpump_data(ocean)
    assert set(data) == set(HEATPUMP_KEYS)
    assert all(value is None for value in data.values())
    assert ocean._device_available is True

    # A power report now has no heat pump report behind it.
    _feed(ocean, "power_1010w", 1000.0 + HEATPUMP_STALE_THRESHOLD_S + 2)
    assert ocean._device_data[HEATPUMP_POWER_KEY] is None

    # The next report brings the readings back, and the power with it.
    _feed(ocean, "report_app_matched", 1000.0 + HEATPUMP_STALE_THRESHOLD_S + 3)
    _feed(ocean, "power_1010w", 1000.0 + HEATPUMP_STALE_THRESHOLD_S + 4)
    assert round(ocean._device_data["heatpump_flow_temp_c"], 1) == 37.3
    assert ocean._device_data[HEATPUMP_POWER_KEY] == 1010.0
