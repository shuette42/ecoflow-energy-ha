"""DELTA 3 Ultra (D511): routing, recorded frames and the read-only entity set.

The fixture holds one unit's frames from #791: AC passed through, discharge
under about 190 W, the minimum discharge level changed from 0 to 10 % in the
app and a 1934 W AC input reading. The readings check each other; none has been
compared with a value shown in the app.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from ecoflow_energy.const import (
    _SN_PREFIX_EXCLUDED_KEYS,
    DELTA3_BINARY_SENSORS,
    DELTA3_NUMBERS,
    DELTA3_PORT_PRIORITY_KEYS,
    DELTA3_POWER_TO_ENERGY,
    DELTA3_SELECTS,
    DELTA3_SENSORS,
    DELTA3_SWITCHES,
    DELTA3_ULTRA_SENSOR_KEYS,
    excluded_keys_for_serial,
    filter_defs_for_serial,
    readback_binary_defs_for_serial,
    supports_delta3_usb_switch,
)
from ecoflow_energy.ecoflow.const import (
    DEVICE_TYPE_DELTA3,
    get_device_name,
    get_device_type,
)
from ecoflow_energy.ecoflow.parsers.delta3_proto import (
    parse_delta3_bms_heartbeat,
    parse_delta3_cms_heartbeat,
    parse_delta3_display_property,
    parse_delta3_get_reply,
)
from ecoflow_energy.ecoflow.parsers.stream_proto import _iter_fields
from ecoflow_energy.ecoflow.proto.decoder import decode_header_message
from ecoflow_energy.ecoflow.proto.runtime import decode_proto_runtime_headers
from ecoflow_energy.ecoflow.proto_encoding import encode_field_varint

# Fictional serial - never a real device.
D511_SN = "D511TEST00000001"

_ROOT = Path(__file__).resolve().parents[1]
_FIXTURE_PATH = _ROOT / "tests" / "fixtures" / "delta3" / "d511_frames_issue791.json"
_FRAMES: list[dict[str, Any]] = json.loads(_FIXTURE_PATH.read_text())["frames"]

_ALLOWED = {
    "cms_batt_soc",
    "pow_in_sum_w",
    "pow_out_sum_w",
    "ac_in_w",
    "ac_in_energy_kwh",
    "out_energy_kwh",
    "max_charge_soc_pct",
    "min_discharge_soc_pct",
    "bms_soh_pct",
    "bms_cycles",
    "bms_accu_chg_energy_kwh",
    "bms_accu_dsg_energy_kwh",
    "bms_voltage_v",
    "bms_current_a",
    "bms_temp_c",
    "bms_max_cell_temp_c",
    "bms_min_cell_temp_c",
    "bms_max_mos_temp_c",
    "bms_min_mos_temp_c",
    "bms_max_cell_vol_mv",
    "bms_min_cell_vol_mv",
    "bms_cell_vol_diff_mv",
    "bms_remain_cap_mah",
    "bms_full_cap_mah",
    "bms_design_cap_mah",
    "bms_cell_count",
    "bms_real_soh_pct",
    "bms_calendar_soh_pct",
    "bms_cycle_soh_pct",
    "bms_error_code",
}
_DERIVED_ENERGY_KEYS = {"ac_in_energy_kwh", "out_energy_kwh"}


def _parse(frame: dict[str, Any]) -> dict[str, Any]:
    """Decode and parse one frame the way the Delta 3 ingest branch does."""
    parsed: dict[str, Any] = {}
    for result in decode_proto_runtime_headers(
        bytes.fromhex(frame["hex"]), device_type=DEVICE_TYPE_DELTA3
    ):
        fields = {k: v for k, v in result.mapped.items() if not k.startswith("_")}
        if result.mapped.get("_is_delta3_display"):
            parsed.update(parse_delta3_display_property(fields))
        elif result.mapped.get("_is_delta3_bms_heartbeat"):
            parsed.update(parse_delta3_bms_heartbeat(fields))
        elif result.mapped.get("_is_delta3_cms_heartbeat"):
            parsed.update(parse_delta3_cms_heartbeat(fields))
    return parsed


def _at(clock: str) -> dict[str, Any]:
    """Parse the one fixture frame recorded at ``clock`` (UTC, hh:mm:ss)."""
    matches = [f for f in _FRAMES if f["ts_iso"][11:19] == clock]
    assert len(matches) == 1, clock
    return _parse(matches[0])


def _route(frame: dict[str, Any]) -> dict[str, Any]:
    """Parse one frame by its recorded topic, as the Enhanced Mode ingest does."""
    if frame["topic"] == "get_reply":
        return parse_delta3_get_reply(bytes.fromhex(frame["hex"])) or {}
    return _parse(frame)


def _route_at(clock: str) -> dict[str, Any]:
    """Route the one fixture frame recorded at ``clock`` (UTC, hh:mm:ss)."""
    matches = [f for f in _FRAMES if f["ts_iso"][11:19] == clock]
    assert len(matches) == 1, clock
    return _route(matches[0])


def _payloads() -> list[bytes]:
    """Return every plaintext header payload of every fixture frame."""
    payloads: list[bytes] = []
    for frame in _FRAMES:
        for header in decode_header_message(bytes.fromhex(frame["hex"]))[0]:
            if not header.get("pdata"):
                continue
            key = header.get("seq", 0) & 0xFF if header.get("enc_type") == 1 else 0
            payloads.append(bytes(b ^ key for b in bytes.fromhex(header["pdata"])))
    return payloads


def _group_ids(payload: bytes) -> list[bytes]:
    """Raw values of field 984, the linked group id, in one payload."""
    return [raw for number, _wire, raw in _iter_fields(payload) if number == 984]


class TestRouting:
    def test_routes_to_delta3_with_its_name(self) -> None:
        assert get_device_type("", D511_SN) == DEVICE_TYPE_DELTA3
        assert get_device_name("", D511_SN) == "DELTA 3 Ultra (0001)"


class TestRecordedFrames:
    def test_every_allowed_reading_is_in_the_recording(self) -> None:
        seen = {k for f in _FRAMES for k, v in _parse(f).items() if v is not None}

        assert _ALLOWED - seen == _DERIVED_ENERGY_KEYS

    def test_derived_energy_keys_integrate_allowed_power_keys(self) -> None:
        sources = {
            energy: power
            for power, energy in DELTA3_POWER_TO_ENERGY.items()
            if energy in _DERIVED_ENERGY_KEYS
        }

        assert set(sources) == _DERIVED_ENERGY_KEYS
        assert set(sources.values()) <= _ALLOWED

    def test_soc_matches_the_pack_capacities(self) -> None:
        # The two 16:57:45 frames: the pack report, then the SoC report.
        pack = _parse(_FRAMES[0])
        soc = _parse(_FRAMES[1])["cms_batt_soc"]

        assert soc == 90
        assert pack["bms_remain_cap_mah"] == 53945
        assert pack["bms_full_cap_mah"] == 59960
        assert pack["bms_design_cap_mah"] == 60000
        assert pack["bms_cell_count"] == 16
        assert round(100 * 53945 / 59960) == soc

    def test_pack_under_load(self) -> None:
        pack = _at("17:00:29")

        assert pack["bms_voltage_v"] == pytest.approx(53.17, abs=0.01)
        assert pack["bms_current_a"] == pytest.approx(-4.1, abs=0.01)
        assert pack["bms_cycles"] == 5
        assert pack["bms_soh_pct"] == 100
        assert pack["bms_min_cell_vol_mv"] <= 53170 / 16 <= pack["bms_max_cell_vol_mv"]
        assert pack["bms_accu_chg_energy_kwh"] == pytest.approx(18.572)
        assert 15.507 <= pack["bms_accu_dsg_energy_kwh"] <= 15.516

    def test_ac_pass_through_reads_in_equal_to_out(self) -> None:
        report = _at("16:58:32")

        assert report["ac_in_w"] == 201
        assert report["pow_out_sum_w"] == 200

    def test_ac_charge_frames(self) -> None:
        assert _at("17:03:23")["ac_in_w"] == 310
        assert _at("17:03:27")["ac_in_w"] == 1934
        assert _at("17:03:27")["pow_in_sum_w"] == 1934

    def test_limits_arrive_in_bundled_replies(self) -> None:
        """The two limits fill only from the full-read answers, which are now read."""
        bundled = {"max_charge_soc_pct", "min_discharge_soc_pct"}
        by_topic = {
            topic: {
                k
                for f in _FRAMES
                if f["topic"] == topic
                for k, v in _route(f).items()
                if v is not None
            }
            for topic in ("property", "get_reply")
        }

        assert by_topic["get_reply"] >= bundled
        assert not by_topic["property"] & bundled
        assert bundled <= _ALLOWED
        assert _route_at("17:01:17")["min_discharge_soc_pct"] == 0
        latest = _route_at("17:02:26")
        assert latest["min_discharge_soc_pct"] == 10
        assert latest["max_charge_soc_pct"] == 90

    def test_bundled_replies_never_set_the_state_of_charge(self) -> None:
        replies = [f for f in _FRAMES if f["topic"] == "get_reply"]

        # Positive control: the bundles do carry a state of charge.
        assert any("cms_batt_soc" in _parse(f) for f in replies)
        assert all("cms_batt_soc" not in _route(f) for f in replies)

    def test_bundled_replies_never_set_the_discharge_time(self) -> None:
        """774 min stayed after 1934 W of charging began; nothing refreshes it."""
        replies = [f for f in _FRAMES if f["topic"] == "get_reply"]

        # Positive control: the recorded bundle does carry the 774 min estimate.
        assert _at("17:02:26")["dsg_remain_time_min"] == 774
        assert all("dsg_remain_time_min" not in _route(f) for f in replies)


class TestNoLinkedGroupId:
    def test_scan_finds_the_field_at_the_end_of_every_payload(self) -> None:
        """Positive control: the walk reaches the end of each payload."""
        payloads = _payloads()
        dummy = encode_field_varint(984, 987_654_321)

        assert len(payloads) >= len(_FRAMES)
        assert all(_group_ids(payload + dummy) for payload in payloads)

    def test_no_fixture_frame_carries_a_group_id(self) -> None:
        assert [ids for p in _payloads() if (ids := _group_ids(p))] == []


class TestReadOnlyEntitySet:
    def test_exactly_the_30_sensors(self) -> None:
        keys = [d.key for d in filter_defs_for_serial(DELTA3_SENSORS, D511_SN)]

        assert len(keys) == 30
        assert set(keys) == _ALLOWED
        assert DELTA3_ULTRA_SENSOR_KEYS == _ALLOWED

    @pytest.mark.parametrize(
        "definitions",
        [DELTA3_SWITCHES, DELTA3_NUMBERS, DELTA3_SELECTS, DELTA3_BINARY_SENSORS],
        ids=["switch", "number", "select", "binary_sensor"],
    )
    def test_no_control_and_no_binary_sensor(self, definitions: list[Any]) -> None:
        assert definitions
        assert filter_defs_for_serial(definitions, D511_SN) == []

    def test_no_read_back_binary_sensor(self) -> None:
        assert readback_binary_defs_for_serial(DELTA3_SWITCHES, D511_SN) == []

    def test_no_usb_switch(self) -> None:
        assert supports_delta3_usb_switch(D511_SN) is False

    def test_port_priority_state_keys_are_excluded(self) -> None:
        assert excluded_keys_for_serial(D511_SN) >= DELTA3_PORT_PRIORITY_KEYS

    def test_existing_owners_keep_their_entry(self) -> None:
        assert _SN_PREFIX_EXCLUDED_KEYS["P351"] == DELTA3_PORT_PRIORITY_KEYS
        assert excluded_keys_for_serial("D3M1TEST00000001") == frozenset()

    def test_documented_count_matches(self) -> None:
        count = len(filter_defs_for_serial(DELTA3_SENSORS, D511_SN))
        readme = (_ROOT / "README.md").read_text(encoding="utf-8")
        row = next(
            line
            for line in readme.splitlines()
            if line.startswith("| **Delta 3 Ultra** |")
        )
        reference = (_ROOT / "documentation" / "README.md").read_text(encoding="utf-8")
        page = (_ROOT / "documentation" / "entities" / "delta-3-max-plus.md").read_text(
            encoding="utf-8"
        )

        assert f"| `D511` | Enhanced only | {count} |" in row
        assert f"{count} sensors, read-only, Enhanced Mode (`D511`)" in reference
        assert f"DELTA 3 Ultra (`D511`) is read-only with {count} sensors" in page


@pytest.mark.parametrize("sn", ["D511TEST00000001", "d511test00000001"])
def test_enhanced_only_guard_ignores_serial_case(sn: str) -> None:
    """The classifier routes a lowercase serial, so the guard must catch it."""
    from ecoflow_energy.const import requires_enhanced_mode
    from ecoflow_energy.ecoflow.const import get_device_type

    assert requires_enhanced_mode(get_device_type("", sn), sn) is True
