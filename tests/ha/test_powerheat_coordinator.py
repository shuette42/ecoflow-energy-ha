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

from custom_components.ecoflow_energy.const import DOMAIN, HEATPUMP_STALE_THRESHOLD_S
from custom_components.ecoflow_energy.coordinator import EcoFlowDeviceCoordinator
from custom_components.ecoflow_energy.ecoflow.parsers.powerocean_proto import (
    HEATPUMP_KEYS,
    HEATPUMP_POWER_KEY,
    HEATPUMP_TEMP_KEYS,
)
from custom_components.ecoflow_energy.ecoflow.proto import ecocharge_pb2 as pb2
from custom_components.ecoflow_energy.ecoflow.proto_encoding import (
    encode_field_bytes,
    encode_field_varint,
)
from custom_components.ecoflow_energy.sensor import async_setup_entry as sensor_setup
from tests.ha.conftest import add_entities_collector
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


PLUS_DEVICE: dict[str, Any] = {**POWEROCEAN_DEVICE, "sn": "R372TEST00000001"}


def _ocean(
    hass: HomeAssistant, device: dict[str, Any] = PLUS_DEVICE
) -> EcoFlowDeviceCoordinator:
    entry = _entry(hass, [device])
    ocean = EcoFlowDeviceCoordinator(hass, entry, device)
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


async def test_a_report_after_the_silence_does_not_keep_the_old_power(
    hass: HomeAssistant,
) -> None:
    """Review A: the first frame after the silence is the report itself."""
    ocean = _ocean(hass)
    _feed(ocean, "report_app_matched", 1000.0)
    _feed(ocean, "power_1010w", 1001.0)

    _feed(ocean, "report_app_matched", 1000.0 + HEATPUMP_STALE_THRESHOLD_S + 1)

    assert ocean._device_data[HEATPUMP_POWER_KEY] is None
    assert round(ocean._device_data["heatpump_flow_temp_c"], 1) == 37.3


async def test_the_periodic_check_expires_a_silent_heat_pump(
    hass: HomeAssistant,
) -> None:
    """Review A: no frame at all after the report, the timer clears it."""
    ocean = _ocean(hass)
    _feed(ocean, "report_app_matched", 1000.0)
    _feed(ocean, "power_1010w", 1001.0)
    ocean.data = dict(ocean._device_data)

    assert not ocean._expire_heatpump_on_timer(1000.0 + HEATPUMP_STALE_THRESHOLD_S)
    assert ocean._device_data[HEATPUMP_POWER_KEY] == 1010.0

    assert ocean._expire_heatpump_on_timer(1000.0 + HEATPUMP_STALE_THRESHOLD_S + 1)
    data = _heatpump_data(ocean)
    assert set(data) == set(HEATPUMP_KEYS)
    assert all(value is None for value in data.values())
    assert all(ocean.data[key] is None for key in HEATPUMP_KEYS)


async def test_a_zone_gone_from_a_later_report_reads_unknown(
    hass: HomeAssistant,
) -> None:
    """Review B: zone B reported, then a full report without it."""
    ocean = _ocean(hass)
    _feed(ocean, "report_app_matched", 1000.0)
    assert ocean._device_data["heatpump_zone_b_temp_c"] is not None

    parsed = ocean._parse_powerocean_proto_frame(_frame("report_app_matched"))
    assert parsed
    parsed["heatpump_zone_b_temp_c"] = None  # the remap's output without sector_b
    with patch(CLOCK, return_value=1001.0):
        ocean._apply_data(dict(parsed))

    assert ocean._device_data["heatpump_zone_b_temp_c"] is None


async def test_a_none_on_the_first_report_creates_no_key(hass: HomeAssistant) -> None:
    """Review C: a zone that never held a value gets no key, so no entity."""
    ocean = _ocean(hass)
    parsed = ocean._parse_powerocean_proto_frame(_frame("report_app_matched"))
    assert parsed
    parsed["heatpump_zone_b_temp_c"] = None

    with patch(CLOCK, return_value=1000.0):
        ocean._apply_data(dict(parsed))

    assert "heatpump_zone_b_temp_c" not in ocean._device_data
    assert ocean._device_data["heatpump_zone_a_temp_c"] is not None


async def test_a_powerocean_other_than_the_plus_decodes_no_heat_pump(
    hass: HomeAssistant,
) -> None:
    """Review D: the R372 layout is not read on an HJ31."""
    ocean = _ocean(hass, POWEROCEAN_DEVICE)

    for name in ("get_all_bundle", "report_app_matched", "power_1010w"):
        parsed = ocean._parse_powerocean_proto_frame(_frame(name)) or {}
        assert not parsed.keys() & (HEATPUMP_KEYS | {"heatpump_report_seen"})


async def test_an_empty_report_does_not_restart_the_clock(
    hass: HomeAssistant,
) -> None:
    """Review L: a 211/1 with no reading in it admits no power."""
    ocean = _ocean(hass)
    with patch(
        "custom_components.ecoflow_energy.coordinator.mqtt_ingest.remap_heatpump_keys",
        return_value={},
    ):
        parsed = ocean._parse_powerocean_proto_frame(_frame("report_app_matched"))
    assert "heatpump_report_seen" not in (parsed or {})


def _report_frame(report: pb2.HPUIReport) -> bytes:
    """A real 211/1 frame around `report`, as the MQTT client delivers it."""
    header = (
        encode_field_bytes(1, report.SerializeToString())
        + encode_field_varint(8, 211)
        + encode_field_varint(9, 1)
    )
    return encode_field_bytes(1, header)


def _apply_frame(ocean: EcoFlowDeviceCoordinator, frame: bytes, at: float) -> None:
    parsed = ocean._parse_powerocean_proto_frame(frame) or {}
    with patch(CLOCK, return_value=at):
        ocean._apply_data(dict(parsed))


async def test_a_metadata_only_report_does_not_renew_the_clock(
    hass: HomeAssistant,
) -> None:
    """Rereview: a 211/1 with a serial and no temperature keeps no power alive."""
    ocean = _ocean(hass)
    _feed(ocean, "report_app_matched", 1000.0)
    _feed(ocean, "power_1010w", 1001.0)

    metadata_only = pb2.HPUIReport(hp_sn="X", result=0)
    _apply_frame(ocean, _report_frame(metadata_only), 1000.0 + 100)
    assert round(ocean._device_data["heatpump_flow_temp_c"], 1) == 37.3

    _other_frame(ocean, 1000.0 + HEATPUMP_STALE_THRESHOLD_S + 1)
    assert ocean._device_data[HEATPUMP_POWER_KEY] is None
    assert ocean._device_data["heatpump_flow_temp_c"] is None


async def test_a_status_only_report_does_not_renew_the_clock(
    hass: HomeAssistant,
) -> None:
    """Rereview 2: sub-messages with a switch state and no temperature on the
    wire publish no 0 degC, keep the valid readings and renew no clock."""
    ocean = _ocean(hass)
    _feed(ocean, "report_app_matched", 1000.0)
    _feed(ocean, "power_1010w", 1001.0)

    status_only = pb2.HPUIReport(hp_sn="X")
    status_only.hp_master.switch_stat = 1
    status_only.sector_a.switch_stat = 1
    _apply_frame(ocean, _report_frame(status_only), 1000.0 + 100)
    assert round(ocean._device_data["heatpump_flow_temp_c"], 1) == 37.3
    assert round(ocean._device_data["heatpump_zone_a_temp_c"], 1) == 37.3

    _other_frame(ocean, 1000.0 + HEATPUMP_STALE_THRESHOLD_S + 1)
    assert ocean._device_data[HEATPUMP_POWER_KEY] is None
    assert ocean._device_data["heatpump_flow_temp_c"] is None


async def test_the_first_report_creates_the_sensors_without_the_unused_zone(
    hass: HomeAssistant,
) -> None:
    """Sensor platform: the first report creates the entities; zone B unused."""
    ocean = _ocean(hass)
    report = pb2.HPUIReport(hp_sn="X")
    report.hp_master.temp_ambient = 3.0
    report.hp_master.temp_inlet = 34.6
    report.hp_master.temp_outlet = 37.3
    report.sector_a.temp_curr = 37.3
    report.sector_dhw.temp_target = 50.0
    report.sector_dhw.temp_curr = 45.1
    _apply_frame(ocean, _report_frame(report), 1000.0)
    hass.data.setdefault(DOMAIN, {})[ocean.config_entry.entry_id] = {
        ocean.device_sn: ocean
    }

    created: list[Any] = []
    await sensor_setup(hass, ocean.config_entry, add_entities_collector(created))

    keys = {e._definition.key for e in created if hasattr(e, "_definition")}
    assert keys & HEATPUMP_KEYS == set(HEATPUMP_TEMP_KEYS) - {"heatpump_zone_b_temp_c"}


async def test_heat_pump_reports_do_not_feed_the_battery_average(
    hass: HomeAssistant,
) -> None:
    """Review G: only a frame carrying battery power adds a sample."""
    ocean = _ocean(hass)
    with patch(CLOCK, return_value=999.0):
        ocean._apply_data({"batt_w": 500.0})
    samples = len(ocean._batt_w_samples)

    for i in range(12):
        _feed(ocean, "report_app_matched", 1000.0 + i)

    assert len(ocean._batt_w_samples) == samples
