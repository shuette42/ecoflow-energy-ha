"""Stream Ultra (BK11) schedule task on/off write, frame side (#738).

The fixture holds nine app toggles recorded on a BK11 that reported itself as
main: daily, weekly and once tasks, charge and discharge, on and off. Each
case carries the task as the unit last reported it before the toggle, the app
write, the device acknowledgement under the write's sequence and, where the
download kept it, the next report of the task with the new state. The builder
gets the reported entry and must give the app's frame byte for byte.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from ecoflow_energy.const import (
    STREAM_TASK_CONTROL_PREFIXES,
    supports_stream_task_controls,
)
from ecoflow_energy.ecoflow.energy_stream import (
    build_delta3_config_write_payload,
    build_stream_task_enabled_payload,
)
from ecoflow_energy.ecoflow.parsers.stream_proto import (
    STREAM_TASK_ECHO_KEY,
    parse_stream_proto_message,
)
from ecoflow_energy.ecoflow.proto.decoder import decode_header_message
from ecoflow_energy.ecoflow.proto_encoding import (
    encode_field_bytes,
    encode_field_varint,
)

FIXTURE = Path(__file__).parent / "fixtures" / "stream" / "bk11_task_toggle_738.json"
TASK_FIXTURES = Path(__file__).parent / "fixtures" / "stream_bk"
MASKED_SN = "X" * 16


def _cases() -> list[dict[str, Any]]:
    return json.loads(FIXTURE.read_text())["cases"]


def _fields(data: bytes) -> list[tuple[int, int, Any]]:
    """Minimal protobuf walk: (field, wire type, int or bytes)."""
    out: list[tuple[int, int, Any]] = []
    i = 0

    def varint() -> int:
        nonlocal i
        value = shift = 0
        while True:
            byte = data[i]
            i += 1
            value |= (byte & 0x7F) << shift
            if not byte & 0x80:
                return value
            shift += 7

    while i < len(data):
        tag = varint()
        number, wire = tag >> 3, tag & 7
        if wire == 0:
            out.append((number, wire, varint()))
        elif wire == 2:
            length = varint()
            out.append((number, wire, data[i : i + length]))
            i += length
        else:
            raise AssertionError(f"wire type {wire}")
    return out


def _header(frame: bytes) -> dict[str, Any]:
    headers, _ = decode_header_message(frame)
    return headers[0]


def _entry_of(frame: bytes) -> list[tuple[int, int, Any]]:
    """The one field 595 entry of a task write, as fields."""
    pdata = bytes.fromhex(_header(frame)["pdata"])
    (container,) = [value for number, _w, value in _fields(pdata) if number == 595]
    (entry,) = [value for number, _w, value in _fields(container) if number == 1]
    return _fields(entry)


def _build(case: dict[str, Any], **overrides: Any) -> bytes:
    args: dict[str, Any] = {
        "reported_entry": bytes.fromhex(case["reported_entry"]),
        "slot": case["slot"],
        "kind": case["kind"],
        "enabled": case["enabled"],
        "device_sn": MASKED_SN,
        "seq": case["seq"],
        "timestamp": case["timestamp"],
    }
    args.update(overrides)
    return build_stream_task_enabled_payload(**args)


def _discharge(*fields: bytes, slot: int = 1, repeat: int = 1) -> bytes:
    """A reported discharge task: 17:00-19:30, 300 W."""
    return (
        encode_field_varint(2, 2)
        + encode_field_varint(3, slot)
        + encode_field_varint(5, 0)
        + encode_field_varint(8, repeat)
        + encode_field_varint(9, 0)
        + encode_field_bytes(10, bytes([0xFC, 0x87, 0xC8, 0x24]))
        + encode_field_varint(12, 300)
        + b"".join(fields)
    )


class TestRecordedToggles:
    @pytest.mark.parametrize("case", _cases(), ids=lambda c: c["written_at"][:19])
    def test_the_frame_is_the_app_frame_byte_for_byte(
        self, case: dict[str, Any]
    ) -> None:
        assert _build(case).hex() == case["write"]

    def test_the_cases_cover_every_allowed_repeat_kind_and_state(self) -> None:
        cases = _cases()
        assert {c["repeat"] for c in cases} == {"daily", "weekly", "once"}
        assert {c["kind"] for c in cases} == {"charge", "discharge"}
        assert {c["enabled"] for c in cases} == {True, False}

    @pytest.mark.parametrize("case", _cases(), ids=lambda c: c["written_at"][:19])
    def test_each_write_was_acknowledged_under_its_sequence(
        self, case: dict[str, Any]
    ) -> None:
        ack = _header(bytes.fromhex(case["ack"]["hex"]))
        assert (ack["cmd_func"], ack["cmd_id"]) == (254, 18)
        assert ack["seq"] == case["seq"]
        assert case["ack"]["at"] > case["written_at"]

    def test_most_writes_are_followed_by_a_report_with_the_new_state(self) -> None:
        followed = [c for c in _cases() if c["readback"] is not None]
        assert len(followed) >= 5
        for case in followed:
            entry = {
                n: v for n, _w, v in _fields(bytes.fromhex(case["readback"]["entry"]))
            }
            assert entry[3] == case["slot"]
            assert (entry.get(4) == 1) is case["enabled"]


class TestFrameShape:
    def test_pdata_is_the_timestamp_and_the_one_task_entry(self) -> None:
        case = _cases()[0]
        pdata = bytes.fromhex(_header(_build(case))["pdata"])
        assert [(n, w) for n, w, _v in _fields(pdata)] == [(6, 0), (595, 2)]
        assert _fields(pdata)[0][2] == case["timestamp"]

    def test_the_header_is_the_ios_config_write(self) -> None:
        header = _header(_build(_cases()[0]))
        assert (header["cmd_func"], header["cmd_id"]) == (254, 17)
        assert header["src"] == 32
        assert header["dest"] == 2

    @pytest.mark.parametrize("reported_op", [1, 2, 3])
    def test_the_operation_is_always_update(self, reported_op: int) -> None:
        reported = _discharge().replace(
            encode_field_varint(2, 2), encode_field_varint(2, reported_op), 1
        )
        frame = build_stream_task_enabled_payload(
            reported, 1, "discharge", True, MASKED_SN, timestamp=1
        )
        assert {n: v for n, _w, v in _entry_of(frame)}[2] == 2

    @pytest.mark.parametrize("enabled", [True, False])
    def test_on_writes_field_4_and_off_leaves_it_out(self, enabled: bool) -> None:
        reported = _discharge(encode_field_varint(4, 1))
        frame = build_stream_task_enabled_payload(
            reported, 1, "discharge", enabled, MASKED_SN, timestamp=1
        )
        entry = {n: v for n, _w, v in _entry_of(frame)}
        assert entry.get(4) == (1 if enabled else None)

    def test_running_repeat_days_window_go_back_as_reported(self) -> None:
        reported = _discharge(slot=7).replace(
            encode_field_varint(5, 0), encode_field_varint(5, 1), 1
        )
        frame = build_stream_task_enabled_payload(
            reported, 7, "discharge", True, MASKED_SN, timestamp=1
        )
        entry = {n: v for n, _w, v in _entry_of(frame)}
        assert entry[5] == 1
        assert entry[8] == 1
        assert entry[9] == 0
        assert entry[10] == bytes([0xFC, 0x87, 0xC8, 0x24])
        assert entry[12] == 300

    def test_a_charge_task_writes_power_0_and_its_unit_entries_whole(self) -> None:
        charge = next(c for c in _cases() if c["kind"] == "charge")
        reported = {
            n: v for n, _w, v in _fields(bytes.fromhex(charge["reported_entry"]))
        }
        assert 12 not in reported
        entry = {n: v for n, _w, v in _entry_of(_build(charge))}
        assert entry[12] == 0
        assert entry[11] == reported[11]

    def test_fields_come_in_ascending_order(self) -> None:
        for case in _cases():
            numbers = [n for n, _w, _v in _entry_of(_build(case))]
            assert numbers == sorted(numbers)


class TestRefusals:
    @pytest.mark.parametrize(
        ("reported", "slot", "kind", "match"),
        [
            (_discharge(repeat=0), 1, "discharge", "repeat 0"),
            (_discharge(repeat=3), 1, "discharge", "repeat 3"),
            (_discharge(repeat=8), 1, "discharge", "repeat 8"),
            (_discharge(), 2, "discharge", "not task 2"),
            (_discharge(), 1, "charge", "not a charge task"),
            (_discharge(encode_field_varint(7, 1)), 1, "discharge", "unknown"),
            (_discharge(encode_field_varint(3, 1)), 1, "discharge", "repeats"),
            (
                _discharge().replace(encode_field_varint(12, 300), b"", 1),
                1,
                "discharge",
                "no power",
            ),
            (_discharge(), 1, "both", "unknown task kind"),
        ],
    )
    def test_a_task_the_recordings_do_not_cover_is_refused(
        self, reported: bytes, slot: int, kind: str, match: str
    ) -> None:
        with pytest.raises(ValueError, match=match):
            build_stream_task_enabled_payload(
                reported, slot, kind, True, MASKED_SN, timestamp=1
            )

    @pytest.mark.parametrize(
        ("field", "encoded"),
        [
            (8, encode_field_bytes(8, b"\x01")),
            (10, encode_field_varint(10, 5)),
            (12, encode_field_bytes(12, b"\x01")),
        ],
    )
    def test_a_field_with_an_unexpected_wire_type_is_refused(
        self, field: int, encoded: bytes
    ) -> None:
        reported = (
            encode_field_varint(3, 1)
            + encode_field_varint(8, 1)
            + encode_field_bytes(10, bytes([0xFC, 0x87, 0xC8, 0x24]))
            + encode_field_varint(12, 300)
        )
        fields = {
            8: encode_field_varint(8, 1),
            10: encode_field_bytes(10, bytes([0xFC, 0x87, 0xC8, 0x24])),
            12: encode_field_varint(12, 300),
        }
        reported = reported.replace(fields[field], encoded, 1)
        with pytest.raises(ValueError, match="wire type"):
            build_stream_task_enabled_payload(
                reported, 1, "discharge", True, MASKED_SN, timestamp=1
            )

    def test_a_fixed32_field_is_refused(self) -> None:
        reported = _discharge() + bytes([(7 << 3) | 5, 0, 0, 0, 0])
        with pytest.raises(ValueError, match="wire type"):
            build_stream_task_enabled_payload(
                reported, 1, "discharge", True, MASKED_SN, timestamp=1
            )

    def test_a_task_without_a_window_is_refused(self) -> None:
        reported = _discharge().replace(
            encode_field_bytes(10, bytes([0xFC, 0x87, 0xC8, 0x24])), b"", 1
        )
        with pytest.raises(ValueError, match="no window"):
            build_stream_task_enabled_payload(
                reported, 1, "discharge", True, MASKED_SN, timestamp=1
            )

    def test_a_charge_entry_sent_as_discharge_is_refused(self) -> None:
        charge = next(c for c in _cases() if c["kind"] == "charge")
        with pytest.raises(ValueError, match="not a discharge task"):
            _build(charge, kind="discharge")

    def test_a_trailing_group_tag_is_refused(self) -> None:
        reported = _discharge() + bytes([(15 << 3) | 3])
        with pytest.raises(ValueError, match="wire type"):
            build_stream_task_enabled_payload(
                reported, 1, "discharge", True, MASKED_SN, timestamp=1
            )

    def test_a_reported_task_without_repeat_is_refused(self) -> None:
        reported = _discharge().replace(encode_field_varint(8, 1), b"", 1)
        with pytest.raises(ValueError, match="repeat 0"):
            build_stream_task_enabled_payload(
                reported, 1, "discharge", True, MASKED_SN, timestamp=1
            )

    def test_a_truncated_entry_is_refused(self) -> None:
        with pytest.raises(ValueError):
            build_stream_task_enabled_payload(
                _discharge()[:-1], 1, "discharge", True, MASKED_SN, timestamp=1
            )

    def test_a_timestamp_outside_uint32_is_refused(self) -> None:
        with pytest.raises(ValueError, match="uint32"):
            build_stream_task_enabled_payload(
                _discharge(), 1, "discharge", True, MASKED_SN, timestamp=1 << 32
            )


class TestSubmessageCompanions:
    def test_companions_go_around_the_submessage_in_field_order(self) -> None:
        frame = build_delta3_config_write_payload(
            config_field=106,
            value=0,
            device_sn=MASKED_SN,
            seq=1,
            companions=((200, 3), (6, 5)),
            submessage=encode_field_varint(1, 1),
        )
        pdata = bytes.fromhex(_header(frame)["pdata"])
        assert [n for n, _w, _v in _fields(pdata)] == [6, 106, 200]

    def test_a_submessage_without_companions_is_unchanged(self) -> None:
        frame = build_delta3_config_write_payload(
            config_field=376,
            value=0,
            device_sn=MASKED_SN,
            seq=1,
            submessage=encode_field_varint(1, 1),
        )
        pdata = bytes.fromhex(_header(frame)["pdata"])
        assert pdata == encode_field_bytes(376, encode_field_varint(1, 1))


class TestParserEcho:
    @staticmethod
    def _frames() -> list[bytes]:
        data = json.loads((TASK_FIXTURES / "stream_bk11_tasks_masked.json").read_text())
        return [bytes.fromhex(frame["hex"]) for frame in data["frames"]]

    def test_each_listed_task_has_its_reported_entry(self) -> None:
        for frame in self._frames():
            result = parse_stream_proto_message(frame, MASKED_SN)
            assert result is not None
            tasks = result["scheduled_tasks"]
            echo = result[STREAM_TASK_ECHO_KEY]
            assert set(echo) == {task["slot"] for task in tasks}
            for slot, raw in echo.items():
                entry = {n: v for n, _w, v in _fields(bytes.fromhex(raw))}
                assert entry[3] == slot
            # The echo is the raw entry, found as such in the frame.
            for raw in echo.values():
                assert bytes.fromhex(raw) in frame

    def test_the_echo_of_a_listed_task_builds_a_write(self) -> None:
        frame = self._frames()[0]
        result = parse_stream_proto_message(frame, MASKED_SN)
        assert result is not None
        for task in result["scheduled_tasks"]:
            if task["repeat"] is None:
                continue
            build_stream_task_enabled_payload(
                bytes.fromhex(result[STREAM_TASK_ECHO_KEY][task["slot"]]),
                task["slot"],
                task["kind"],
                not task["enabled"],
                MASKED_SN,
                timestamp=1,
            )

    def test_a_list_that_does_not_decode_has_no_echo(self) -> None:
        bad_task = encode_field_varint(3, 1)  # no window, no kind
        pdata = encode_field_bytes(584, encode_field_bytes(1, bad_task))
        header = (
            encode_field_bytes(1, pdata)
            + encode_field_varint(8, 254)
            + encode_field_varint(9, 21)
        )
        result = parse_stream_proto_message(encode_field_bytes(1, header), MASKED_SN)
        assert result is not None
        assert result["scheduled_tasks"] is None
        assert result[STREAM_TASK_ECHO_KEY] is None

    def test_a_frame_without_a_list_publishes_no_echo(self) -> None:
        pdata = encode_field_bytes(393, encode_field_varint(2, 1))
        header = (
            encode_field_bytes(1, pdata)
            + encode_field_varint(8, 254)
            + encode_field_varint(9, 21)
        )
        result = parse_stream_proto_message(encode_field_bytes(1, header), MASKED_SN)
        assert result is not None
        assert STREAM_TASK_ECHO_KEY not in result


class TestPrefixes:
    def test_only_the_bk11_has_the_task_switches(self) -> None:
        assert frozenset({"BK11"}) == STREAM_TASK_CONTROL_PREFIXES

    @pytest.mark.parametrize(
        ("sn", "expected"),
        [
            ("BK11XXXXXXXXXXXX", True),
            ("bk11xxxxxxxxxxxx", True),
            ("BK31XXXXXXXXXXXX", False),
            ("BK61XXXXXXXXXXXX", False),
            ("", False),
        ],
    )
    def test_the_prefix_decides(self, sn: str, expected: bool) -> None:
        assert supports_stream_task_controls(sn) is expected


def _once_cases() -> list[dict[str, Any]]:
    return [c for c in _cases() if c["repeat"] == "once"]


def _decoded_entry(entry: bytes) -> dict[str, Any]:
    """Run one reported entry through the parser inside a task list frame."""
    pdata = encode_field_bytes(584, encode_field_bytes(1, entry))
    header = (
        encode_field_bytes(1, pdata)
        + encode_field_varint(8, 254)
        + encode_field_varint(9, 21)
    )
    result = parse_stream_proto_message(encode_field_bytes(1, header), MASKED_SN)
    assert result is not None
    (task,) = result["scheduled_tasks"]
    return task


def _with_fields(entry: bytes, **replace: int | None) -> bytes:
    """The reported entry with field ``f<N>`` replaced (an int) or dropped (None)."""
    changes = {int(name[1:]): value for name, value in replace.items()}
    out = b""
    for number, wire, value in _fields(entry):
        if number in changes:
            continue
        out += (
            encode_field_varint(number, value)
            if wire == 0
            else encode_field_bytes(number, value)
        )
    for number, value in changes.items():
        if value is not None:
            out += encode_field_varint(number, value)
    return out


def _packed(year: int, month: int, day: int) -> int:
    return (year << 9) | (month << 5) | day


class TestOnceTaskDate:
    """Field 9 of a once task is the day it was made (#738)."""

    @pytest.mark.parametrize(
        "case", _once_cases(), ids=lambda c: f"{c['slot']}-{c['kind']}"
    )
    def test_each_recorded_once_entry_carries_the_day_it_was_made(
        self, case: dict[str, Any]
    ) -> None:
        task = _decoded_entry(bytes.fromhex(case["reported_entry"]))
        assert task["repeat"] == "once"
        assert task["date"] == "2026-11-13"

    def test_the_recorded_once_entries_are_the_three_of_13_november(self) -> None:
        assert [(c["slot"], c["kind"]) for c in _once_cases()] == [
            (5, "discharge"),
            (2, "charge"),
            (5, "discharge"),
        ]

    @pytest.mark.parametrize(
        "case",
        [c for c in _cases() if c["repeat"] != "once"],
        ids=lambda c: f"{c['repeat']}-{c['slot']}-{c['kind']}",
    )
    def test_a_daily_or_weekly_entry_has_no_date(self, case: dict[str, Any]) -> None:
        assert "date" not in _decoded_entry(bytes.fromhex(case["reported_entry"]))

    def test_the_date_is_unpacked_from_year_month_day_bits(self) -> None:
        entry = bytes.fromhex(_once_cases()[0]["reported_entry"])
        task = _decoded_entry(_with_fields(entry, f9=_packed(2027, 1, 31)))
        assert task["date"] == "2027-01-31"

    @pytest.mark.parametrize(
        "field_9",
        [
            None,
            0,
            _packed(2026, 13, 13),
            _packed(2026, 0, 13),
            _packed(2026, 11, 0),
            _packed(2026, 2, 30),
            _packed(1, 11, 13),
            _packed(1999, 11, 13),
            _packed(2100, 11, 13),
        ],
        ids=[
            "absent",
            "zero",
            "month-13",
            "month-0",
            "day-0",
            "feb-30",
            "year-1",
            "year-1999",
            "year-2100",
        ],
    )
    def test_a_value_that_is_no_date_leaves_the_key_out(
        self, field_9: int | None
    ) -> None:
        entry = bytes.fromhex(_once_cases()[0]["reported_entry"])
        task = _decoded_entry(_with_fields(entry, f9=field_9))
        assert task["repeat"] == "once"
        assert "date" not in task

    @pytest.mark.parametrize("repeat_code", [0, 1])
    def test_a_run_out_or_daily_entry_never_gets_the_key(
        self, repeat_code: int
    ) -> None:
        """Field 9 holds the same date bits here; only a once task reads it."""
        entry = bytes.fromhex(_once_cases()[0]["reported_entry"])
        task = _decoded_entry(
            _with_fields(entry, f8=repeat_code, f9=_packed(2026, 11, 13))
        )
        assert task["repeat"] == (None if repeat_code == 0 else "daily")
        assert "date" not in task
