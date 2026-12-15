"""DELTA 3 Ultra Plus (D511): routing, recorded frames and the read-only entity set.

The first fixture holds one unit's frames from #791: AC passed through,
discharge under about 190 W, the minimum discharge level changed from 0 to 10 %
in the app and a 1934 W AC input reading. The second fixture holds frames of
the same unit recorded next to two app screenshots: AC 2 output and the port
priority state were compared with the app on that one unit.

The third fixture holds full-read answers with the AC charging speed switch on
Fast and on Adjust, and one regular report that carries neither value.

The fourth fixture (one frame of 2026-12-06, the rest of 2026-12-09) holds the
USB and Type-C ports loaded one at a time, a push with the discharge time and a
charging push followed by a full read: the readings of the six sensors added
for the USB ports, the charge state and the discharge time.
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
    DELTA3_ULTRA_ONLY_KEYS,
    DELTA3_ULTRA_PORT_PRIORITY_READ_KEYS,
    DELTA3_ULTRA_SENSOR_KEYS,
    excluded_keys_for_serial,
    filter_defs_for_serial,
    readback_binary_defs_for_serial,
    readback_sensor_defs_for_serial,
    supports_delta3_usb_switch,
)
from ecoflow_energy.ecoflow.const import (
    _SN_PREFIX_MAP,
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
_APP_FIXTURE_PATH = (
    _ROOT / "tests" / "fixtures" / "delta3" / "d511_frames_issue791_app.json"
)
_APP_FRAMES: list[dict[str, Any]] = json.loads(_APP_FIXTURE_PATH.read_text())["frames"]

_SPEED_FIXTURE_PATH = (
    _ROOT / "tests" / "fixtures" / "delta3" / "d511_frames_issue791_speed.json"
)
_SPEED_FRAMES: list[dict[str, Any]] = json.loads(_SPEED_FIXTURE_PATH.read_text())[
    "frames"
]
_SPEED_KEYS = {"ac_charge_speed_switch", "ac_charge_adjust_power_w"}

_USB_FIXTURE_PATH = (
    _ROOT / "tests" / "fixtures" / "delta3" / "d511_frames_issue791_usb.json"
)
_USB_FRAMES: list[dict[str, Any]] = json.loads(_USB_FIXTURE_PATH.read_text())["frames"]

# Compared with the app on one unit; AC 2 cutoff stays off (the app hides it
# while AC 2 is essential).
_PORT_PRIORITY_READ = {
    "port_priority_active",
    "port_priority_ac1_limited",
    "port_priority_ac1_cutoff_soc",
    "port_priority_dc_limited",
    "port_priority_dc_cutoff_soc",
    "port_priority_ac2_limited",
}
_LIMITED_READBACK = {
    "port_priority_ac1_limited",
    "port_priority_dc_limited",
    "port_priority_ac2_limited",
}
_CUTOFF_READBACK = {"port_priority_ac1_cutoff_soc", "port_priority_dc_cutoff_soc"}
_CONTROL_KEYS = {
    "port_priority_ac1_switch",
    "port_priority_ac2_switch",
    "port_priority_dc_switch",
    "port_priority_ac1_soc",
    "port_priority_ac2_soc",
    "port_priority_dc_soc",
}

_ALLOWED = {
    "ac_charge_speed_switch",
    "ac_charge_adjust_power_w",
    "chg_remain_time_min",
    "dsg_remain_time_min",
    "chg_dsg_state",
    "usb_qc1_w",
    "typec1_w",
    "typec2_w",
    "typec3_w",
    "ac2_out_w",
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
_USB_PORT_KEYS = {"usb_qc1_w", "typec1_w", "typec2_w", "typec3_w"}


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
    for frame in [*_FRAMES, *_USB_FRAMES]:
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
        assert get_device_name("", D511_SN) == "DELTA 3 Ultra Plus (0001)"


class TestRecordedFrames:
    def test_every_allowed_reading_is_in_the_recording(self) -> None:
        frames = [*_FRAMES, *_SPEED_FRAMES, *_USB_FRAMES]
        seen = {k for f in frames for k, v in _route(f).items() if v is not None}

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

    def test_port_priority_active_clears_by_regular_report(self) -> None:
        """The in-effect state is a state, not a setting: it must not stick to
        a full-read answer. The 17:03:23 report, when AC came back, clears it."""
        report = _route_at("17:03:23")

        assert (
            _FRAMES[[f["ts_iso"][11:19] for f in _FRAMES].index("17:03:23")]["topic"]
            == "property"
        )
        assert report["port_priority_active"] is False
        assert report["ac_in_w"] == 310


def _sensor_readback() -> list[Any]:
    """Sensors the D511 gets from the numbers it may not write."""
    return readback_sensor_defs_for_serial(DELTA3_NUMBERS, DELTA3_SENSORS, D511_SN)


def _app_route(clock: str) -> dict[str, Any]:
    """Route every app-fixture frame recorded at ``clock``, merged in order."""
    merged: dict[str, Any] = {}
    frames = [f for f in _APP_FRAMES if f["ts_iso"][11:19] == clock]
    assert frames, clock
    for frame in frames:
        merged.update(_route(frame))
    return merged


class TestComparedWithTheApp:
    """Frames recorded next to two app screenshots of the same unit."""

    def test_port_priority_matches_the_app_screen(self) -> None:
        reply = _app_route("21:30:45")

        assert {k: reply[k] for k in sorted(_PORT_PRIORITY_READ)} == {
            "port_priority_active": True,
            "port_priority_ac1_cutoff_soc": 15,
            "port_priority_ac1_limited": True,
            "port_priority_ac2_limited": False,
            "port_priority_dc_cutoff_soc": 15,
            "port_priority_dc_limited": True,
        }

    def test_ac2_output_matches_the_app(self) -> None:
        """App: AC 2 at 149 W during an 11 s load swing, AC 1 shown as '-'."""
        report = _app_route("21:33:57")

        assert abs(report["ac2_out_w"] - 149) <= 30
        assert report["ac1_out_w"] == 0

    def test_ac_input_matches_the_app(self) -> None:
        assert abs(_app_route("21:43:01")["ac_in_w"] - 1870) <= 30

    def test_which_frame_kind_fills_each_new_key(self) -> None:
        """Settings fill from the full-read answer; the state and AC 2 power
        also from the regular reports (G1, first fixture at 17:03:23)."""
        kinds: dict[str, set[str]] = {}
        for frame in [*_FRAMES, *_APP_FRAMES]:
            for key in _route(frame):
                if key in _PORT_PRIORITY_READ | {"ac2_out_w"}:
                    kinds.setdefault(key, set()).add(frame["topic"])

        assert kinds["port_priority_active"] == {"get_reply", "property"}
        assert "property" in kinds["ac2_out_w"]
        for key in _PORT_PRIORITY_READ - {"port_priority_active"}:
            assert kinds[key] == {"get_reply"}, key


class TestNoLinkedGroupId:
    def test_scan_finds_the_field_at_the_end_of_every_payload(self) -> None:
        """Positive control: the walk reaches the end of each payload."""
        payloads = _payloads()
        dummy = encode_field_varint(984, 987_654_321)

        assert len(payloads) >= len(_FRAMES) + len(_USB_FRAMES)
        assert all(_group_ids(payload + dummy) for payload in payloads)

    def test_no_fixture_frame_carries_a_group_id(self) -> None:
        assert [ids for p in _payloads() if (ids := _group_ids(p))] == []


def _usb_at(clock: str) -> dict[str, Any]:
    """Route the one USB-fixture frame recorded at ``clock`` (UTC, hh:mm:ss)."""
    matches = [f for f in _USB_FRAMES if f["ts_iso"][11:19] == clock]
    assert len(matches) == 1, clock
    return _route(matches[0])


class TestUsbPortsAndDischargeTime:
    """USB and Type-C power, charge state and discharge time (#791)."""

    @pytest.mark.parametrize(
        ("clock", "port", "watts"),
        [
            ("07:57:33", "typec1_w", 10),
            ("07:58:30", "typec2_w", 7),
            ("07:59:07", "typec3_w", 6),
            ("07:59:58", "usb_qc1_w", 8),
        ],
    )
    def test_each_usb_port_closes_on_the_output_total(
        self, clock: str, port: str, watts: int
    ) -> None:
        """One port loaded at a time: output total minus AC 2 is that port."""
        reading = _usb_at(clock)

        assert reading[port] == watts
        assert reading["pow_out_sum_w"] - reading["ac2_out_w"] == watts

    def test_ports_read_zero_in_the_full_read_between_loads(self) -> None:
        full = _usb_at("07:58:35")

        assert {full[k] for k in _USB_PORT_KEYS} == {0}
        assert full["pow_out_sum_w"] == full["ac2_out_w"]

    def test_discharge_time_matches_the_app(self) -> None:
        """855 min is 14 h 15 min, what the app showed at that moment."""
        push = _usb_at("10:56:41")

        assert push["dsg_remain_time_min"] == 855
        assert push["chg_dsg_state"] == "discharging"
        assert push["chg_remain_time_min"] is None

    def test_charging_push_carries_the_parked_discharge_value(self) -> None:
        """While charging the unit parks the discharge time; the parser drops it."""
        push = _usb_at("08:20:46")

        assert push["chg_dsg_state"] == "charging"
        assert push["dsg_remain_time_min"] is None

    def test_full_read_while_charging_has_no_discharge_key(self) -> None:
        """A full read drops the discharge time: the coordinator must clear it."""
        full = _usb_at("08:21:23")

        assert full["chg_dsg_state"] == "charging"
        assert "dsg_remain_time_min" not in full

    def test_second_usb_a_port_stays_off(self) -> None:
        """The unit has one USB-A port and the field reads 0 in every full read."""
        keys = {d.key for d in filter_defs_for_serial(DELTA3_SENSORS, D511_SN)}

        assert "usb_qc2_w" not in keys
        assert "usb_qc2_w" in excluded_keys_for_serial(D511_SN)
        assert keys >= _USB_PORT_KEYS

    def test_state_and_discharge_time_sensors_are_created(self) -> None:
        keys = {d.key for d in filter_defs_for_serial(DELTA3_SENSORS, D511_SN)}

        assert {"dsg_remain_time_min", "chg_dsg_state"} <= keys


class TestReadOnlyEntitySet:
    def test_exactly_the_40_sensors(self) -> None:
        keys = [d.key for d in filter_defs_for_serial(DELTA3_SENSORS, D511_SN)]

        assert len(keys) == 40
        assert set(keys) == _ALLOWED
        assert DELTA3_ULTRA_SENSOR_KEYS == _ALLOWED
        assert DELTA3_ULTRA_PORT_PRIORITY_READ_KEYS == _PORT_PRIORITY_READ

    def test_created_sensors(self) -> None:
        """40 readings plus the two cutoffs read back from their numbers."""
        created = [d.key for d in filter_defs_for_serial(DELTA3_SENSORS, D511_SN)] + [
            d.key for d in _sensor_readback()
        ]

        assert len(created) == len(set(created)) == 42
        assert set(created) == _ALLOWED | _CUTOFF_READBACK

    def test_cutoff_readbacks_are_read_only_settings(self) -> None:
        by_key = {d.key: d for d in _sensor_readback()}

        assert set(by_key) == _CUTOFF_READBACK
        for definition in by_key.values():
            assert definition.unit == "%"
            assert definition.state_class is None
            assert definition.enhanced_only is True

    @pytest.mark.parametrize(
        "definitions",
        [DELTA3_SWITCHES, DELTA3_NUMBERS, DELTA3_SELECTS],
        ids=["switch", "number", "select"],
    )
    def test_no_control(self, definitions: list[Any]) -> None:
        assert definitions
        assert filter_defs_for_serial(definitions, D511_SN) == []

    def test_only_the_active_binary_sensor(self) -> None:
        keys = [d.key for d in filter_defs_for_serial(DELTA3_BINARY_SENSORS, D511_SN)]

        assert keys == ["port_priority_active"]

    def test_read_back_binary_sensors_are_the_three_limited(self) -> None:
        keys = [
            d.key for d in readback_binary_defs_for_serial(DELTA3_SWITCHES, D511_SN)
        ]

        assert len(keys) == 3
        assert set(keys) == _LIMITED_READBACK

    def test_no_usb_switch(self) -> None:
        assert supports_delta3_usb_switch(D511_SN) is False

    def test_port_priority_controls_stay_excluded(self) -> None:
        excluded = excluded_keys_for_serial(D511_SN)

        assert excluded >= _CONTROL_KEYS | {"port_priority_ac2_cutoff_soc"}
        assert not excluded & _PORT_PRIORITY_READ
        assert DELTA3_PORT_PRIORITY_KEYS >= _CONTROL_KEYS | _PORT_PRIORITY_READ

    def test_existing_owners_keep_their_entry(self) -> None:
        assert _SN_PREFIX_EXCLUDED_KEYS["P351"] == DELTA3_PORT_PRIORITY_KEYS
        assert excluded_keys_for_serial("D3M1TEST00000001") == frozenset()

    def test_documented_count_matches(self) -> None:
        count = len(filter_defs_for_serial(DELTA3_SENSORS, D511_SN)) + len(
            _sensor_readback()
        )
        binaries = len(filter_defs_for_serial(DELTA3_BINARY_SENSORS, D511_SN)) + len(
            readback_binary_defs_for_serial(DELTA3_SWITCHES, D511_SN)
        )
        assert (count, binaries) == (42, 4)
        readme = (_ROOT / "documentation" / "supported-devices.md").read_text(
            encoding="utf-8"
        )
        row = next(
            line
            for line in readme.splitlines()
            if line.startswith("| **Delta 3 Ultra Plus** |")
        )
        reference = (_ROOT / "documentation" / "README.md").read_text(encoding="utf-8")
        page = (_ROOT / "documentation" / "entities" / "delta-3-max-plus.md").read_text(
            encoding="utf-8"
        )

        assert f"| `D511` | Enhanced only | {count} + {binaries} binary |" in row
        assert (
            f"{count} sensors and {binaries} binary sensors, read-only, "
            "Enhanced Mode (`D511`)"
        ) in reference
        assert (
            f"DELTA 3 Ultra Plus (`D511`) is read-only with {count} sensors, "
            f"{binaries} binary sensors and no controls"
        ) in page


class TestSensorReadbackHelper:
    def test_no_twin_of_an_allowed_sensor(self) -> None:
        """`max_charge_soc_pct` is a number state key and a D511 sensor."""
        excluded = excluded_keys_for_serial(D511_SN)
        twin_source = [
            n
            for n in DELTA3_NUMBERS
            if n.key in excluded and n.state_key == "max_charge_soc_pct"
        ]

        # Positive control: an excluded number does read the sensor's key.
        assert twin_source
        assert "max_charge_soc_pct" not in {d.key for d in _sensor_readback()}

    def test_excluded_state_key_gives_no_sensor(self) -> None:
        assert "port_priority_ac2_cutoff_soc" in excluded_keys_for_serial(D511_SN)
        assert "port_priority_ac2_cutoff_soc" not in {d.key for d in _sensor_readback()}


_LANGUAGES = ("en", "de", "fr", "it", "nl", "pl")


@pytest.mark.parametrize("language", [*_LANGUAGES, "strings"])
def test_new_entities_are_translated(language: str) -> None:
    base = _ROOT / "custom_components" / "ecoflow_energy"
    path = (
        base / "strings.json"
        if language == "strings"
        else base / "translations" / f"{language}.json"
    )
    entity = json.loads(path.read_text(encoding="utf-8"))["entity"]

    for key in _LIMITED_READBACK | {"port_priority_active"}:
        assert entity["binary_sensor"][key]["name"], key
    for key in _CUTOFF_READBACK | _SPEED_KEYS | {"ac2_out_w"}:
        assert entity["sensor"][key]["name"], key
    # The states are the labels printed on the unit's switch, in every language.
    assert entity["sensor"]["ac_charge_speed_switch"]["state"] == {
        "fast": "Fast",
        "adjust": "Adjust",
    }


@pytest.mark.parametrize("sn", ["D511TEST00000001", "d511test00000001"])
def test_enhanced_only_guard_ignores_serial_case(sn: str) -> None:
    """The classifier routes a lowercase serial, so the guard must catch it."""
    from ecoflow_energy.const import requires_enhanced_mode
    from ecoflow_energy.ecoflow.const import get_device_type

    assert requires_enhanced_mode(get_device_type("", sn), sn) is True


def _speed_at(clock: str) -> dict[str, Any]:
    """Route the one speed fixture frame recorded at ``clock`` (UTC)."""
    matches = [f for f in _SPEED_FRAMES if f["ts_iso"][11:19] == clock]
    assert len(matches) == 1, clock
    return _route(matches[0])


class TestChargingSpeed:
    """The switch on the unit and the slider value that binds on Adjust."""

    def test_fast_while_charging_above_the_slider(self) -> None:
        reply = _speed_at("08:21:25")

        assert reply["ac_charge_speed_switch"] == "fast"
        assert reply["ac_charge_adjust_power_w"] == 200
        assert reply["ac_charge_power_limit_w"] == 200
        assert reply["ac_in_w"] == 1905
        assert reply["chg_remain_time_min"] == 13

    @pytest.mark.parametrize(("clock", "watts"), [("13:27:53", 200), ("13:37:57", 500)])
    def test_adjust_follows_the_slider(self, clock: str, watts: int) -> None:
        reply = _speed_at(clock)

        assert reply["ac_charge_speed_switch"] == "adjust"
        assert reply["ac_charge_adjust_power_w"] == watts

    def test_adjust_binds_input_minus_output(self) -> None:
        reply = _speed_at("13:37:57")

        assert abs(reply["ac_in_w"] - reply["pow_out_sum_w"] - 500) <= 4
        assert reply["chg_remain_time_min"] == 153

    def test_charge_time_clears_on_a_full_read_off_charge(self) -> None:
        reply = _speed_at("13:27:53")

        assert reply["chg_remain_time_min"] is None

    def test_regular_report_carries_neither_value(self) -> None:
        report = _speed_at("13:37:05")

        assert report
        assert not set(report) & _SPEED_KEYS

    def test_slider_value_without_the_switch_is_not_an_adjust_setting(self) -> None:
        parsed = parse_delta3_display_property({"ac_in_chg_pow_max": 500})

        assert parsed["ac_charge_power_limit_w"] == 500
        assert not set(parsed) & _SPEED_KEYS

    def test_unlisted_switch_position_clears_both(self) -> None:
        parsed = parse_delta3_display_property(
            {"fast_charge_switch": 2, "ac_in_chg_pow_max": 500}
        )

        assert parsed["ac_charge_power_limit_w"] == 500
        assert {k: parsed[k] for k in _SPEED_KEYS} == dict.fromkeys(_SPEED_KEYS)

    def test_switch_alone_gives_no_slider_value(self) -> None:
        parsed = parse_delta3_display_property({"fast_charge_switch": 0})

        assert parsed["ac_charge_speed_switch"] == "fast"
        assert parsed["ac_charge_adjust_power_w"] is None

    def test_only_the_ultra_plus_gets_the_two_entities(self) -> None:
        """Pin: a new Delta 3 prefix must decide about both keys."""
        prefixes = {
            p for p, kind in _SN_PREFIX_MAP.items() if kind == DEVICE_TYPE_DELTA3
        }

        assert {"D511", "D3M1", "P351", "R655"} <= prefixes
        assert DELTA3_ULTRA_ONLY_KEYS == _SPEED_KEYS
        for prefix in sorted(prefixes):
            sn = f"{prefix}TEST00000001"
            kept = {d.key for d in filter_defs_for_serial(DELTA3_SENSORS, sn)}
            expected = _SPEED_KEYS if prefix == "D511" else set()
            assert kept & _SPEED_KEYS == expected, prefix

    @pytest.mark.parametrize("sn", ["ZZZZTEST00000001", ""])
    def test_a_product_name_fallback_gets_neither_entity(self, sn: str) -> None:
        """An unlisted prefix is a Delta 3 by its product name only."""
        kept = {d.key for d in filter_defs_for_serial(DELTA3_SENSORS, sn)}

        assert "ac_charge_power_limit_w" in kept
        assert not kept & _SPEED_KEYS

    def test_definitions(self) -> None:
        by_key = {d.key: d for d in filter_defs_for_serial(DELTA3_SENSORS, D511_SN)}
        switch = by_key["ac_charge_speed_switch"]
        power = by_key["ac_charge_adjust_power_w"]

        assert (switch.device_class, switch.state_class) == ("enum", None)
        assert switch.options == ["fast", "adjust"]
        assert switch.entity_category is None
        assert (power.unit, power.device_class, power.state_class) == (
            "W",
            "power",
            None,
        )
        assert power.entity_category == "diagnostic"
        assert switch.enhanced_only and power.enhanced_only
        assert "ac_charge_power_limit_w" not in by_key
