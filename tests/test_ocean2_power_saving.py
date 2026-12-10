"""The Ocean 2's power saving settings (field 67 of 254/39, #771).

Three values are read: the mode (67.1) and the entry and exit thresholds
(67.2, 67.3). The recorded frames are the full snapshots of an RE11
(`fixtures/ocean2/storm_guard_frames.json`) and of an RE41
(`fixtures/ocean2/re41_control_frames.json`).
"""

from __future__ import annotations

import json
import struct
from pathlib import Path
from typing import Any

import pytest
from ecoflow_energy.ecoflow.ocean2_commands import (
    ACTION_POWER_SAVING,
    build_ocean2_power_saving_payload,
)
from ecoflow_energy.ecoflow.parsers.ocean2_proto import parse_ocean2_proto_message
from ecoflow_energy.ecoflow.proto.decoder import decode_header_message
from ecoflow_energy.ecoflow.proto_encoding import (
    encode_field_bytes,
    encode_field_fixed32,
    encode_field_varint,
)

KEYS = {"power_saving_mode", "power_saving_entry_w", "power_saving_exit_w"}


def _recorded(name: str, field: str, value: str) -> list[bytes]:
    """The recorded frames of one fixture whose `field` equals `value`."""
    path = Path(__file__).parent / "fixtures" / "ocean2" / f"{name}.json"
    frames = json.loads(path.read_text())["frames"]
    found = [bytes.fromhex(f["hex"]) for f in frames if f.get(field) == value]
    assert found, (name, value)
    return found


def _frame(pdata: bytes) -> bytes:
    """A `254/39` telemetry frame around `pdata`."""
    header = (
        encode_field_bytes(1, pdata)
        + encode_field_varint(8, 254)
        + encode_field_varint(9, 39)
    )
    return encode_field_bytes(1, header)


def _parsed(frame: bytes) -> dict[str, Any]:
    parsed = parse_ocean2_proto_message(frame)
    assert parsed is not None
    return parsed


def test_the_recorded_re11_snapshots_report_mode_and_thresholds() -> None:
    for frame in _recorded("storm_guard_frames", "role", "get_reply"):
        parsed = _parsed(frame)
        assert parsed["power_saving_mode"] == "standard"
        assert parsed["power_saving_entry_w"] == pytest.approx(450.0)
        assert parsed["power_saving_exit_w"] == pytest.approx(900.0)


def test_an_explicit_zero_mode_in_the_recorded_re41_snapshot_is_deep() -> None:
    (frame,) = _recorded("re41_control_frames", "kind", "f21_080010001800")

    parsed = _parsed(frame)

    assert parsed["power_saving_mode"] == "deep"
    assert parsed["power_saving_entry_w"] == pytest.approx(450.0)
    assert parsed["power_saving_exit_w"] == pytest.approx(900.0)


def test_a_report_without_field_67_leaves_the_keys_absent() -> None:
    # Field 10 (backup reserve) alone: absent means "no update".
    parsed = _parsed(_frame(encode_field_varint(10, 29)))

    assert parsed["backup_reserve_pct"] == 29
    assert not KEYS & parsed.keys()


def test_an_unnamed_mode_value_reads_unknown_and_the_thresholds_stay() -> None:
    """A reported mode this table does not name clears the previous mode."""
    record = (
        encode_field_varint(1, 1)
        + b"\x15"
        + struct.pack("<f", 450.0)
        + b"\x1d"
        + struct.pack("<f", 900.0)
    )

    parsed = _parsed(_frame(encode_field_bytes(67, record)))

    assert parsed["power_saving_mode"] is None
    assert parsed["power_saving_entry_w"] == pytest.approx(450.0)
    assert parsed["power_saving_exit_w"] == pytest.approx(900.0)


# A write re-sends the whole record: the mode on 67.1 and six thresholds on
# 67.2 to 67.7. The parser offers it as one block, or not at all.
BLOCK_KEY = "_power_saving_set"
THRESHOLDS: list[float | None] = [450.0, 900.0, 1.0, 2.0, 3.0, 4.0]


def _record(mode: int | None, floats: list[float | None]) -> bytes:
    """A field 67 record; `None` leaves that field out."""
    record = b"" if mode is None else encode_field_varint(1, mode)
    for number, value in enumerate(floats, start=2):
        if value is not None:
            record += encode_field_fixed32(number, value)
    return encode_field_bytes(67, record)


def test_the_recorded_re11_block_rebuilds_the_recorded_field_67() -> None:
    for frame in _recorded("storm_guard_frames", "role", "get_reply"):
        block = _parsed(frame)[BLOCK_KEY]

        assert len(block) == 7
        assert block[0] == 2
        assert block[1:3] == pytest.approx((450.0, 900.0))
        rebuilt = decode_header_message(
            build_ocean2_power_saving_payload(block[0], block[1:], "X" * 16)
        )[0][0]
        pdata = bytes.fromhex(rebuilt["pdata"])
        record = pdata[6:]
        assert pdata[:3] == encode_field_varint(1, ACTION_POWER_SAVING)
        assert pdata[3:6] == b"\xda\x03" + bytes([len(record)])
        # The very bytes the unit reported for field 67.
        assert encode_field_bytes(67, record) in frame


def test_the_block_keeps_an_unnamed_mode_as_its_wire_number() -> None:
    parsed = _parsed(_frame(_record(1, THRESHOLDS)))

    assert parsed[BLOCK_KEY] == (1, 450.0, 900.0, 1.0, 2.0, 3.0, 4.0)
    assert parsed["power_saving_mode"] is None


@pytest.mark.parametrize("missing", range(7))
def test_one_of_seven_missing_publishes_no_block(missing: int) -> None:
    mode: int | None = 2
    floats = list(THRESHOLDS)
    if missing == 0:
        mode = None
    else:
        floats[missing - 1] = None

    parsed = _parsed(_frame(_record(mode, floats) + encode_field_varint(10, 29)))

    assert BLOCK_KEY not in parsed
    assert parsed["backup_reserve_pct"] == 29


@pytest.mark.parametrize("bad", [float("nan"), float("inf")])
def test_a_non_finite_threshold_publishes_no_block(bad: float) -> None:
    floats = list(THRESHOLDS)
    floats[3] = bad

    parsed = _parsed(_frame(_record(2, floats) + encode_field_varint(10, 29)))

    assert BLOCK_KEY not in parsed
    assert parsed["backup_reserve_pct"] == 29


def test_a_report_without_field_67_publishes_no_block() -> None:
    assert BLOCK_KEY not in _parsed(_frame(encode_field_varint(10, 29)))
