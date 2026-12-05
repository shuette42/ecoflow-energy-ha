"""PowerHeat heat pump readings relayed by a PowerOcean Plus (#707).

The fixture `tests/fixtures/powerocean/r372_powerheat_707_20261117.json` holds
four frames from a reporter capture of 2026-11-17, serials redacted as `X`:

- `report_app_matched`: a `211/1` report at the moment the app showed outdoor
  3.0, return 34.6, flow 37.3, zone A 37.3, zone B 32.3, hot water 45.1 of a
  50 degC target.
- `power_1010w`: a `96/41` report carrying 1010 W.
- `get_all_bundle`: the get-all reply, `96/41` and `211/1` in one envelope.
- `report_ambient_absent`: a `211/1` whose outdoor temperature field is left
  out (the reading sat between 0.2 and 0.3 degC around it).

Every value is decoded from the frame's hex through the real runtime decode
path, never from a hand-built dict.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ecoflow_energy.ecoflow.const import DEVICE_TYPE_POWEROCEAN
from ecoflow_energy.ecoflow.parsers.powerocean_proto import (
    HEATPUMP_KEYS,
    HEATPUMP_POWER_KEY,
    HEATPUMP_TEMP_KEYS,
    remap_heatpump_keys,
    remap_heatpump_power,
)
from ecoflow_energy.ecoflow.proto import ecocharge_pb2 as pb2
from ecoflow_energy.ecoflow.proto.runtime import decode_proto_runtime_headers
from google.protobuf.json_format import MessageToDict

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "powerocean"
FIXTURE = FIXTURE_DIR / "r372_powerheat_707_20261117.json"

OUTDOOR = "heatpump_outdoor_temp_c"
RETURN = "heatpump_return_temp_c"
FLOW = "heatpump_flow_temp_c"
ZONE_A = "heatpump_zone_a_temp_c"
ZONE_B = "heatpump_zone_b_temp_c"
DHW_TARGET = "heatpump_hot_water_target_temp_c"
DHW = "heatpump_hot_water_temp_c"


def _frame(name: str) -> bytes:
    frames = json.loads(FIXTURE.read_text())["frames"]
    return bytes.fromhex(next(f for f in frames if f["name"] == name)["hex"])


def _raw(name: str, flag: str) -> list[dict[str, Any]]:
    """The decoded, flag-free dicts of every header in the frame carrying `flag`."""
    return [
        {k: v for k, v in d.mapped.items() if not k.startswith("_")}
        for d in decode_proto_runtime_headers(
            _frame(name), device_type=DEVICE_TYPE_POWEROCEAN
        )
        if d.mapped.get(flag)
    ]


def _report(name: str) -> dict[str, Any]:
    reports = _raw(name, "_is_heatpump_report")
    assert len(reports) == 1
    return remap_heatpump_keys(reports[0])


def _rounded(values: dict[str, Any]) -> dict[str, Any]:
    return {k: (round(v, 1) if isinstance(v, float) else v) for k, v in values.items()}


def test_the_app_matched_report_gives_the_seven_temperatures() -> None:
    result = _report("report_app_matched")

    assert _rounded(result) == {
        OUTDOOR: 3.0,
        RETURN: 34.6,
        FLOW: 37.3,
        ZONE_A: 37.3,
        ZONE_B: 32.3,
        DHW_TARGET: 50.0,
        DHW: 45.1,
    }
    assert set(result) == set(HEATPUMP_TEMP_KEYS)


def test_the_zone_set_points_and_the_serial_are_not_published() -> None:
    """Zone A and B carry 45.0 and 40.0 as field 2, which never matched the
    app; the report's own serial is not a reading."""
    result = _report("report_app_matched")

    assert 45.0 not in result.values()
    assert 40.0 not in result.values()
    assert not any(key.endswith("_sn") for key in result)


def test_the_power_report_gives_1010_watts() -> None:
    reports = _raw("power_1010w", "_is_heatpump_power")

    assert len(reports) == 1
    assert remap_heatpump_power(reports[0]) == {HEATPUMP_POWER_KEY: 1010.0}


def test_the_get_all_bundle_carries_both_reports() -> None:
    reports = _raw("get_all_bundle", "_is_heatpump_report")
    powers = _raw("get_all_bundle", "_is_heatpump_power")

    merged = remap_heatpump_keys(reports[0]) | remap_heatpump_power(powers[0])

    assert set(merged) == set(HEATPUMP_KEYS)
    assert merged[HEATPUMP_POWER_KEY] == 1010.0
    assert round(merged[OUTDOOR], 1) == 2.9


def test_an_outdoor_temperature_left_out_reads_zero() -> None:
    """The encoder omits a zero; without this the sensor would freeze at the
    last value above zero while the pump reads 0.0."""
    result = _report("report_ambient_absent")

    assert result[OUTDOOR] == 0.0
    assert round(result[FLOW], 1) == 37.1


def test_an_absent_sub_message_reads_none_for_its_keys() -> None:
    """A zone gone from a full report clears; the coordinator drops a None
    for a key that never held a value (review B and C)."""
    raw = _raw("report_app_matched", "_is_heatpump_report")[0]
    del raw["sector_b"]

    result = remap_heatpump_keys(raw)

    assert ZONE_B in result
    assert result[ZONE_B] is None
    assert result[ZONE_A] is not None


def test_an_implausible_zone_temperature_reads_none_for_that_zone_only() -> None:
    message = pb2.HPUIReport()
    message.hp_master.temp_ambient = 3.0
    message.hp_master.temp_inlet = 34.6
    message.hp_master.temp_outlet = 37.3
    message.sector_a.temp_curr = 37.3
    message.sector_b.temp_curr = -3270.0
    message.sector_dhw.temp_target = 50.0
    message.sector_dhw.temp_curr = 45.1
    raw = MessageToDict(message, preserving_proto_field_name=True)

    result = remap_heatpump_keys(raw)

    assert result[ZONE_B] is None
    assert round(result[ZONE_A], 1) == 37.3
    assert all(result[key] is not None for key in HEATPUMP_TEMP_KEYS if key != ZONE_B)


def _wire(message: pb2.HPUIReport) -> dict[str, Any]:
    """`message` through its wire bytes, decoded as the runtime does."""
    parsed = pb2.HPUIReport.FromString(message.SerializeToString())
    return MessageToDict(parsed, preserving_proto_field_name=True)


def test_a_status_only_report_publishes_no_temperature() -> None:
    """Rereview 2: a switch state without any temperature is not 0 degC."""
    message = pb2.HPUIReport(hp_sn="X")
    message.hp_master.switch_stat = 1
    message.sector_a.switch_stat = 1
    message.sector_dhw.switch_stat = 0

    assert remap_heatpump_keys(_wire(message)) == {}


def test_a_status_only_zone_in_a_valid_report_publishes_nothing_for_it() -> None:
    """The omitted-zero rule holds inside a sub-message that carries a
    temperature; a zone with only its switch state keeps its last value."""
    message = pb2.HPUIReport()
    message.hp_master.temp_inlet = 34.6
    message.hp_master.temp_outlet = 37.3
    message.sector_a.switch_stat = 1
    message.sector_b.temp_curr = 32.3

    result = remap_heatpump_keys(_wire(message))

    assert ZONE_A not in result
    assert result[OUTDOOR] == 0.0
    assert round(result[ZONE_B], 1) == 32.3
    assert result[DHW] is None


def test_a_power_report_without_the_power_field_reads_zero() -> None:
    assert remap_heatpump_power({"hp_energy": {}}) == {HEATPUMP_POWER_KEY: 0.0}
    assert remap_heatpump_power({}) == {}


def test_no_other_powerocean_fixture_carries_a_heat_pump_report() -> None:
    """Regression: the two new headers decode nothing out of any frame that
    was already in the fixture set."""
    checked = 0
    for path in sorted(FIXTURE_DIR.glob("*.json")):
        if path == FIXTURE:
            continue
        data = json.loads(path.read_text())
        frames = data.get("frames") if isinstance(data, dict) else None
        for frame in frames or []:
            if not isinstance(frame, dict) or "hex" not in frame:
                continue
            checked += 1
            for d in decode_proto_runtime_headers(
                bytes.fromhex(frame["hex"]), device_type=DEVICE_TYPE_POWEROCEAN
            ):
                assert not d.mapped.get("_is_heatpump_report"), path.name
                assert not d.mapped.get("_is_heatpump_power"), path.name
    assert checked > 0
