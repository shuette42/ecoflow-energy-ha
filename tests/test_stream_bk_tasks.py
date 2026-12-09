"""Stream work mode and task list, read only.

Fixtures are real status frames (cmd 254/21) from a Stream Ultra (BK11) and a
Stream AC Pro (BK31) of one linked system. They keep only field 393 (work
mode) and field 584 (task list); every serial is masked as 16 x "X" and the
MAC, region and firmware fields are dropped. The expected values were read off
the frames with a separate decoder and checked against the vendor app, they
are not produced by the parser under test.

App state for the 14 Nov 2026 frames: tasks 2 (22:00-06:00, grid, weekly
Monday to Friday and Sunday) and 3 (06:00-22:00, solar only, every day) charge,
task 1 (17:00-19:30, 300 W, Tuesday to Sunday) and task 5 (14:30-17:30, 790 W,
a once task that had run out) discharge, both discharge tasks off.

App state for the 16 Nov 2026 pair frames: task 5 (09:30-12:30, grid, daily,
on) charges to 95 % at 800 W on the Ultra and to 63 % at 1050 W on the AC Pro.

Each charge task carries one entry per unit, and only the entry with the
unit's own serial is read. The masked serials are identical, so a decode with
the masked serial matches both entries and reads neither. Where a test needs
the per-unit values it swaps the masks for dummy serials in memory, never in a
fixture file.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from ecoflow_energy.const import STREAM_SENSORS, filter_defs_for_serial
from ecoflow_energy.ecoflow.parsers.stream_proto import parse_stream_proto_message
from ecoflow_energy.ecoflow.proto_encoding import (
    encode_field_bytes,
    encode_field_varint,
)

FIXTURES = Path(__file__).parent / "fixtures" / "stream_bk"
MODE_KEY = "work_mode"
LIST_KEY = "scheduled_tasks"
MASK = b"X" * 16

# In-memory stand-ins for the masked serials, same length as the masks. In
# every recorded charge task the Ultra's entry comes first and the AC Pro's
# second, the order the app lists them in.
ULTRA_SN = "BK11TESTPAIR0001"
AC_PRO_SN = "BK31TESTPAIR0001"

# Dummy serials of the hand-built pair frame.
HAND_ULTRA_SN = "BK11TEST0001"
HAND_AC_PRO_SN = "BK31TEST0001"

ALL_DAYS = [
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
]

CHARGE_KEYS = {
    "slot",
    "kind",
    "enabled",
    "running",
    "start",
    "end",
    "repeat",
    "source",
    "power_w",
    "soc_target",
}
DISCHARGE_KEYS = {
    "slot",
    "kind",
    "enabled",
    "running",
    "start",
    "end",
    "repeat",
    "power_w",
}


def _fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


def _frames(prefix: str) -> dict[str, bytes]:
    data = _fixture(f"stream_{prefix.lower()}_tasks_masked.json")
    assert data["device_prefix"] == prefix
    return {f["role"]: bytes.fromhex(f["hex"]) for f in data["frames"]}


def _pair_frames() -> dict[str, bytes]:
    data = _fixture("stream_bk_pair_tasks_masked.json")
    return {f["role"]: bytes.fromhex(f["hex"]) for f in data["frames"]}


def _unmask(frame: bytes) -> bytes:
    """Give the per-unit entries the dummy serials, Ultra first, in memory."""
    parts = frame.split(MASK)
    serials = [ULTRA_SN.encode(), AC_PRO_SN.encode()]
    out = parts[0]
    for index, part in enumerate(parts[1:]):
        out += serials[index % 2] + part
    return out


def _parse(prefix: str, role: str, device_sn: str | None = ULTRA_SN) -> dict:
    result = parse_stream_proto_message(_unmask(_frames(prefix)[role]), device_sn)
    assert result is not None
    return result


def _status_frame(*fields: bytes) -> bytes:
    """A minimal 254/21 frame around the given encoded fields."""
    pdata = b"".join(fields)
    header = (
        encode_field_bytes(1, pdata)
        + encode_field_varint(8, 254)
        + encode_field_varint(9, 21)
    )
    return encode_field_bytes(1, header)


def _mode_field(sub_field: int, value: int = 1) -> bytes:
    return encode_field_bytes(393, encode_field_varint(sub_field, value))


def _list_frame(*tasks: bytes) -> bytes:
    return _status_frame(
        encode_field_bytes(584, b"".join(encode_field_bytes(1, t) for t in tasks))
    )


# 17:00-19:30 as the device packs it.
WINDOW_17_1930 = encode_field_bytes(10, bytes([0xFC, 0x87, 0xC8, 0x24]))


def _discharge_task(slot: int = 1, *extra: bytes) -> bytes:
    return (
        encode_field_varint(3, slot)
        + WINDOW_17_1930
        + encode_field_varint(12, 300)
        + b"".join(extra)
    )


def _unit_entry(serial: str, soc: int, power: int) -> bytes:
    return encode_field_bytes(
        3,
        encode_field_bytes(1, serial.encode())
        + encode_field_varint(2, soc)
        + encode_field_varint(3, power),
    )


def _hand_built_pair_frame() -> bytes:
    """One grid charge task with a per-unit entry for each dummy serial."""
    task = (
        encode_field_varint(3, 5)
        + encode_field_varint(4, 1)
        + encode_field_varint(8, 1)
        + WINDOW_17_1930
        + encode_field_bytes(
            11,
            encode_field_varint(1, 1)
            + _unit_entry(HAND_ULTRA_SN, 95, 800)
            + _unit_entry(HAND_AC_PRO_SN, 63, 1050),
        )
    )
    return _list_frame(task)


TASK_2_GRID = {
    "slot": 2,
    "kind": "charge",
    "enabled": False,
    "running": False,
    "start": "22:00",
    "end": "06:00",
    "repeat": "weekly",
    "weekdays": ["monday", "tuesday", "wednesday", "thursday", "friday", "sunday"],
    "source": "grid",
    "power_w": 1050,
    "soc_target": 95,
}
TASK_3_SOLAR = {
    "slot": 3,
    "kind": "charge",
    "enabled": True,
    "running": False,
    "start": "06:00",
    "end": "22:00",
    "repeat": "weekly",
    "weekdays": ALL_DAYS,
    "source": "solar_only",
    "power_w": None,
    "soc_target": 95,
}
TASK_1_DISCHARGE = {
    "slot": 1,
    "kind": "discharge",
    "enabled": False,
    "running": False,
    "start": "17:00",
    "end": "19:30",
    "repeat": "weekly",
    "weekdays": ALL_DAYS[1:],
    "power_w": 300,
}
TASK_5_DISCHARGE = {
    "slot": 5,
    "kind": "discharge",
    "enabled": False,
    "running": False,
    "start": "14:30",
    "end": "17:30",
    "repeat": None,
    "power_w": 790,
}

CUSTOM_LIST = [TASK_2_GRID, TASK_3_SOLAR, TASK_1_DISCHARGE, TASK_5_DISCHARGE]
TASK3_OFF_LIST = [
    TASK_2_GRID,
    {**TASK_3_SOLAR, "enabled": False},
    TASK_1_DISCHARGE,
    TASK_5_DISCHARGE,
]
TASK2_ON_LIST = [
    {**TASK_2_GRID, "enabled": True},
    {**TASK_3_SOLAR, "enabled": False},
    TASK_1_DISCHARGE,
    TASK_5_DISCHARGE,
]
ALL_OFF_LIST = TASK3_OFF_LIST


class TestWorkMode:
    @pytest.mark.parametrize(
        ("prefix", "role", "mode"),
        [
            ("BK11", "get_reply_custom_mode", "custom"),
            ("BK11", "get_reply_ai_mode", "ai_mode"),
            ("BK31", "get_reply_custom_mode", "custom"),
        ],
    )
    def test_mode_is_read_from_field_393(
        self, prefix: str, role: str, mode: str
    ) -> None:
        assert _parse(prefix, role)[MODE_KEY] == mode

    def test_sub_field_one_is_self_powered(self) -> None:
        result = parse_stream_proto_message(_status_frame(_mode_field(1)))
        assert result is not None
        assert result[MODE_KEY] == "self_powered"

    def test_an_unknown_sub_field_is_not_published_as_a_number(self) -> None:
        result = parse_stream_proto_message(_status_frame(_mode_field(8)))
        assert result is not None
        assert result[MODE_KEY] is None

    def test_two_flags_set_is_unknown(self) -> None:
        both = encode_field_bytes(
            393, encode_field_varint(1, 1) + encode_field_varint(4, 1)
        )
        result = parse_stream_proto_message(_status_frame(both))
        assert result is not None
        assert result[MODE_KEY] is None

    def test_a_frame_without_field_393_publishes_no_mode_key(self) -> None:
        """Absent, not None: a partial report must not wipe the last mode."""
        assert MODE_KEY not in _parse("BK11", "property_task3_switched_off")

    def test_a_broken_mode_container_does_not_drop_the_other_readings(self) -> None:
        broken = encode_field_bytes(393, b"\x08")
        result = parse_stream_proto_message(
            _status_frame(broken, encode_field_varint(262, 64))
        )
        assert result is not None
        assert result["soc_pct"] == 64
        assert result[MODE_KEY] is None

    def test_a_mode_container_cut_short_publishes_no_mode_key(self) -> None:
        """A cut container is no update: absent, not a mode read from half of it."""
        cut = encode_field_bytes(393, b"")[:-1] + bytes([9]) + b"\x08\x01"
        result = parse_stream_proto_message(
            _status_frame(encode_field_varint(262, 64), cut)
        )
        assert result is not None
        assert result["soc_pct"] == 64
        assert MODE_KEY not in result

    def test_a_cut_field_inside_the_mode_container_is_unknown(self) -> None:
        """The container is whole, its content is not: the flag found is no mode."""
        inner = encode_field_varint(1, 1) + bytes([(5 << 3) | 2, 9])
        result = parse_stream_proto_message(
            _status_frame(encode_field_bytes(393, inner))
        )
        assert result is not None
        assert result[MODE_KEY] is None


class TestTaskList:
    @pytest.mark.parametrize(
        ("prefix", "role", "expected"),
        [
            ("BK11", "get_reply_custom_mode", CUSTOM_LIST),
            ("BK11", "get_reply_ai_mode", CUSTOM_LIST),
            ("BK11", "property_task3_switched_off", TASK3_OFF_LIST),
            ("BK11", "property_task2_switched_on", TASK2_ON_LIST),
            ("BK31", "get_reply_custom_mode", CUSTOM_LIST),
            ("BK31", "property_tasks_off", ALL_OFF_LIST),
        ],
    )
    def test_list_matches_the_app(
        self, prefix: str, role: str, expected: list[dict]
    ) -> None:
        assert _parse(prefix, role)[LIST_KEY] == expected

    def test_entries_keep_the_report_order(self) -> None:
        tasks = _parse("BK11", "get_reply_custom_mode")[LIST_KEY]
        assert [(t["slot"], t["kind"]) for t in tasks] == [
            (2, "charge"),
            (3, "charge"),
            (1, "discharge"),
            (5, "discharge"),
        ]

    def test_only_charge_entries_carry_source_and_soc_target(self) -> None:
        for task in _parse("BK11", "get_reply_custom_mode")[LIST_KEY]:
            expected = CHARGE_KEYS if task["kind"] == "charge" else DISCHARGE_KEYS
            assert set(task) - {"weekdays"} == expected

    def test_source_uses_the_ac5000_words(self) -> None:
        one, two, *_ = _parse("BK11", "get_reply_custom_mode")[LIST_KEY]
        assert (one["slot"], one["source"]) == (2, "grid")
        assert (two["slot"], two["source"]) == (3, "solar_only")

    def test_a_solar_only_charge_task_carries_no_power(self) -> None:
        """The app hides that power, as on the AC 5000; the SoC target stays."""
        solar = _parse("BK11", "get_reply_custom_mode")[LIST_KEY][1]
        assert solar["source"] == "solar_only"
        assert solar["power_w"] is None
        assert solar["soc_target"] == 95

    def test_a_window_past_midnight_keeps_start_after_end(self) -> None:
        first = _parse("BK11", "get_reply_custom_mode")[LIST_KEY][0]
        assert (first["start"], first["end"]) == ("22:00", "06:00")

    def test_discharge_power_is_the_plain_value_of_field_12(self) -> None:
        tasks = _parse("BK11", "get_reply_custom_mode")[LIST_KEY]
        discharge = [t for t in tasks if t["kind"] == "discharge"]
        assert [t["power_w"] for t in discharge] == [300, 790]

    def test_bk11_and_bk31_decode_the_same_way(self) -> None:
        bk11 = _parse("BK11", "get_reply_custom_mode")[LIST_KEY]
        bk31 = _parse("BK31", "get_reply_custom_mode")[LIST_KEY]
        assert bk11 == bk31

    def test_switching_one_task_changes_only_that_entry(self) -> None:
        before = _parse("BK11", "get_reply_custom_mode")[LIST_KEY]
        after = _parse("BK11", "property_task3_switched_off")[LIST_KEY]
        changed = [b["slot"] for b, a in zip(before, after, strict=True) if b != a]
        assert changed == [3]

    def test_a_frame_without_field_584_publishes_no_list_key(self) -> None:
        result = parse_stream_proto_message(_status_frame(_mode_field(1)))
        assert result is not None
        assert LIST_KEY not in result

    def test_an_empty_list_container_publishes_an_empty_list(self) -> None:
        result = parse_stream_proto_message(_status_frame(encode_field_bytes(584, b"")))
        assert result is not None
        assert result[LIST_KEY] == []

    def test_a_list_cut_off_after_its_length_publishes_no_list_key(self) -> None:
        """The length says 40 bytes, none follow: no list, other readings kept."""
        cut = encode_field_bytes(584, b"")[:-1] + bytes([40])
        result = parse_stream_proto_message(
            _status_frame(encode_field_varint(262, 64), cut)
        )
        assert result is not None
        assert result["soc_pct"] == 64
        assert LIST_KEY not in result

    def test_an_entry_that_runs_past_its_list_is_unknown(self) -> None:
        """The entry says nine bytes, the list holds eight that read as a task."""
        entry = bytes.fromhex("0a091801520296016005")
        result = parse_stream_proto_message(
            _status_frame(encode_field_bytes(584, entry))
        )
        assert result is not None
        assert result[LIST_KEY] is None

    @pytest.mark.parametrize(
        "task",
        [
            pytest.param(
                "18012001520296015a1908011a150a0c"
                "424b31315445535430303031105f18a0062209",
                id="cut_in_the_unit_entry",
            ),
            pytest.param("180120015202960160055a090801", id="cut_in_the_task"),
            pytest.param("18012001520296015a0408011a09", id="cut_in_the_charge_part"),
        ],
    )
    def test_a_task_with_a_cut_part_is_unknown(self, task: str) -> None:
        """Each level of a task is checked, not only the list around it."""
        result = parse_stream_proto_message(
            _list_frame(bytes.fromhex(task)), "BK11TEST0001"
        )
        assert result is not None
        assert result[LIST_KEY] is None

    def test_a_task_with_two_separate_windows_is_unknown(self) -> None:
        """Field 10 twice, 01:00 last: neither window may win."""
        task = bytes.fromhex("180152011e52013c6005")
        result = parse_stream_proto_message(_list_frame(task))
        assert result is not None
        assert result[LIST_KEY] is None

    @pytest.mark.parametrize(
        "entries",
        [
            pytest.param(encode_field_varint(1, 5), id="only_a_varint"),
            pytest.param(
                encode_field_bytes(1, _discharge_task()) + encode_field_varint(1, 5),
                id="valid_task_then_a_varint",
            ),
            # Field 1 as a fixed 64 bit value whose eight bytes happen to read
            # as a task (slot 1, window 02:30-00:00, 5 W): only the wire type
            # check keeps it out of the list.
            pytest.param(
                bytes([(1 << 3) | 1]) + bytes.fromhex("1801520296016005"),
                id="fixed64_that_reads_as_a_task",
            ),
        ],
    )
    def test_a_task_entry_with_the_wrong_wire_type_is_unknown(
        self, entries: bytes
    ) -> None:
        result = parse_stream_proto_message(
            _status_frame(encode_field_bytes(584, entries))
        )
        assert result is not None
        assert result[LIST_KEY] is None

    def test_a_task_that_does_not_decode_publishes_none_not_a_partial_list(
        self,
    ) -> None:
        no_window = encode_field_varint(3, 9)
        result = parse_stream_proto_message(_list_frame(_discharge_task(), no_window))
        assert result is not None
        assert result[LIST_KEY] is None

    def test_a_task_with_neither_field_11_nor_field_12_does_not_decode(self) -> None:
        """No kind is guessed: the whole list carries no value."""
        no_kind = encode_field_varint(3, 2) + WINDOW_17_1930
        result = parse_stream_proto_message(_list_frame(_discharge_task(), no_kind))
        assert result is not None
        assert result[LIST_KEY] is None

    def test_a_window_that_is_not_on_a_slot_boundary_is_refused(self) -> None:
        off_grid = (
            encode_field_varint(3, 1)
            + encode_field_bytes(10, bytes([31]))
            + encode_field_varint(12, 300)
        )
        result = parse_stream_proto_message(_list_frame(off_grid))
        assert result is not None
        assert result[LIST_KEY] is None

    def test_a_window_longer_than_one_value_is_refused(self) -> None:
        long_window = (
            encode_field_varint(3, 1)
            + encode_field_bytes(10, bytes([0xFC, 0x87, 0xC8, 0x24, 0x00]))
            + encode_field_varint(12, 300)
        )
        result = parse_stream_proto_message(_list_frame(long_window))
        assert result is not None
        assert result[LIST_KEY] is None


class TestRepeatWeekdaysRunning:
    @pytest.mark.parametrize(
        ("code", "repeat"),
        [(1, "daily"), (2, "weekly"), (4, "once")],
    )
    def test_each_known_repeat_code(self, code: int, repeat: str) -> None:
        task = _discharge_task(1, encode_field_varint(8, code))
        result = parse_stream_proto_message(_list_frame(task))
        assert result is not None
        assert result[LIST_KEY][0]["repeat"] == repeat

    @pytest.mark.parametrize("code", [0, 3, 5])
    def test_any_other_repeat_code_has_no_repeat(self, code: int) -> None:
        """0 is a run-out once task, 3 (monthly?) is not seen in a frame yet."""
        task = _discharge_task(1, encode_field_varint(8, code))
        result = parse_stream_proto_message(_list_frame(task))
        assert result is not None
        assert result[LIST_KEY][0]["repeat"] is None

    def test_a_missing_repeat_has_no_repeat(self) -> None:
        result = parse_stream_proto_message(_list_frame(_discharge_task()))
        assert result is not None
        assert result[LIST_KEY][0]["repeat"] is None

    def test_weekdays_follow_the_mask_monday_first(self) -> None:
        """106 is Tuesday, Thursday, Saturday and Sunday, as recorded."""
        task = _discharge_task(
            1, encode_field_varint(8, 2), encode_field_varint(9, 106)
        )
        result = parse_stream_proto_message(_list_frame(task))
        assert result is not None
        assert result[LIST_KEY][0]["weekdays"] == [
            "tuesday",
            "thursday",
            "saturday",
            "sunday",
        ]

    @pytest.mark.parametrize("code", [1, 4])
    def test_only_a_weekly_task_carries_weekdays(self, code: int) -> None:
        task = _discharge_task(
            1, encode_field_varint(8, code), encode_field_varint(9, 1037680)
        )
        result = parse_stream_proto_message(_list_frame(task))
        assert result is not None
        assert "weekdays" not in result[LIST_KEY][0]

    def test_running_follows_field_5(self) -> None:
        task = _discharge_task(1, encode_field_varint(5, 1))
        result = parse_stream_proto_message(_list_frame(task))
        assert result is not None
        assert result[LIST_KEY][0]["running"] is True

    def test_a_missing_field_5_reads_not_running(self) -> None:
        result = parse_stream_proto_message(_list_frame(_discharge_task()))
        assert result is not None
        assert result[LIST_KEY][0]["running"] is False


class TestPerUnitTargets:
    """Charge target and power come from the unit's own entry, never by position."""

    @pytest.mark.parametrize(
        ("device_sn", "soc", "power"),
        [(HAND_ULTRA_SN, 95, 800), (HAND_AC_PRO_SN, 63, 1050)],
    )
    def test_each_unit_reads_its_own_entry(
        self, device_sn: str, soc: int, power: int
    ) -> None:
        result = parse_stream_proto_message(_hand_built_pair_frame(), device_sn)
        assert result is not None
        (task,) = result[LIST_KEY]
        assert (task["soc_target"], task["power_w"]) == (soc, power)

    @pytest.mark.parametrize("device_sn", ["BK21TEST0001", None, ""])
    def test_no_matching_serial_gives_no_target(self, device_sn: str | None) -> None:
        result = parse_stream_proto_message(_hand_built_pair_frame(), device_sn)
        assert result is not None
        (task,) = result[LIST_KEY]
        assert task["soc_target"] is None
        assert task["power_w"] is None
        # The rest of the task still decodes.
        assert (task["slot"], task["source"], task["enabled"]) == (5, "grid", True)

    @pytest.mark.parametrize(
        "role", ["bk11_property_pair_targets", "bk31_property_pair_targets"]
    )
    @pytest.mark.parametrize(
        ("device_sn", "soc", "power"),
        [(ULTRA_SN, 95, 800), (AC_PRO_SN, 63, 1050)],
    )
    def test_the_recorded_pair_frame_carries_the_values_of_each_unit(
        self, role: str, device_sn: str, soc: int, power: int
    ) -> None:
        """The values come through; the masks hide which entry is whose."""
        frame = _unmask(_pair_frames()[role])
        result = parse_stream_proto_message(frame, device_sn)
        assert result is not None
        task_5 = next(t for t in result[LIST_KEY] if t["slot"] == 5)
        assert (task_5["soc_target"], task_5["power_w"]) == (soc, power)
        assert (task_5["repeat"], task_5["enabled"]) == ("daily", True)

    def test_the_masked_serial_matches_both_entries_and_reads_neither(self) -> None:
        frame = _pair_frames()["bk11_property_pair_targets"]
        result = parse_stream_proto_message(frame, MASK.decode())
        assert result is not None
        charge = [t for t in result[LIST_KEY] if t["kind"] == "charge"]
        assert charge
        assert all(t["soc_target"] is None for t in charge)
        assert all(t["power_w"] is None for t in charge)


class TestOtherModels:
    """The scope: every Stream that reports the fields, except the Stream Micro."""

    def test_bk61_reports_mode_and_tasks(self) -> None:
        data = json.loads(
            (
                Path(__file__).parent / "fixtures/stream/bk61_outlet_toggle_753.json"
            ).read_text()
        )
        frame = next(
            f for f in data["frames"] if f["label"] == "kev_1120_readback_outlet_1_off"
        )
        result = parse_stream_proto_message(bytes.fromhex(frame["hex"]), "BK61TEST0001")
        assert result is not None
        assert result[MODE_KEY] == "custom"
        tasks = result[LIST_KEY]
        assert [t["slot"] for t in tasks] == [1, 2]
        assert all(t["kind"] == "charge" for t in tasks)
        assert all(t["enabled"] and t["repeat"] == "daily" for t in tasks)
        windows = {t["slot"]: (t["start"], t["end"], t["source"]) for t in tasks}
        assert windows == {
            1: ("06:00", "23:00", "solar_only"),
            2: ("23:00", "06:00", "grid"),
        }

    @pytest.mark.parametrize(
        ("serial", "created"),
        [
            ("BK11TEST0001", True),
            ("BK12TEST0001", True),
            ("BK31TEST0001", True),
            ("BK41TEST0001", True),
            ("BK51TEST0001", True),
            ("BK61TEST0001", True),
            ("BK01TEST0001", False),
            ("BK02TEST0001", False),
            ("N011TEST0001", False),
        ],
    )
    def test_only_the_stream_micro_is_excluded(
        self, serial: str, created: bool
    ) -> None:
        keys = {d.key for d in filter_defs_for_serial(STREAM_SENSORS, serial)}
        present = {MODE_KEY, LIST_KEY} & keys
        assert present == ({MODE_KEY, LIST_KEY} if created else set())


class TestFixturesAreMasked:
    @pytest.mark.parametrize(
        "name",
        [
            "stream_bk11_tasks_masked.json",
            "stream_bk31_tasks_masked.json",
            "stream_bk_pair_tasks_masked.json",
        ],
    )
    def test_no_real_identifier_is_left_in_the_fixture(self, name: str) -> None:
        text = (FIXTURES / name).read_text()
        assert not re.search(r"[0-9a-fA-F]{2}(:[0-9a-fA-F]{2}){5}", text)
        for frame in json.loads(text)["frames"]:
            raw = bytes.fromhex(frame["hex"])
            for run in re.findall(rb"[A-Za-z0-9]{8,}", raw):
                assert set(run) == {ord("X")}, run
            assert MASK in raw
