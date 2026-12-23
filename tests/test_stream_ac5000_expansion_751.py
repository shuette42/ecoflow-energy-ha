"""STREAM 5000 expansion battery readings from the #751 recording."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from ecoflow_energy.ecoflow.parsers.stream_ac5000_proto import (
    _iter_fields,
    parse_stream_ac5000_message,
)
from ecoflow_energy.ecoflow.proto.decoder import decode_header_message
from ecoflow_energy.ecoflow.proto_encoding import (
    encode_field_bytes,
    encode_field_varint,
    encode_varint,
)

FIXTURES = Path(__file__).parent / "fixtures" / "stream_ac5000"
TWO_PACK = FIXTURES / "es21_two_pack_751.json"
TWO_PACK_872 = FIXTURES / "es21_two_pack_872_masked.json"
THREE_PACK = FIXTURES / "es21_three_pack_867.json"
DUAL_CT = FIXTURES / "es22_dual_ct_solar_596_masked.json"
GRID_INPUT = FIXTURES / "es22_grid_input_readback_masked.json"
FRAMES = {
    frame["source_index"]: bytes.fromhex(frame["hex"])
    for frame in json.loads(TWO_PACK.read_text(encoding="utf-8"))["frames"]
}
BMS = (32, 50)
TELEMETRY = (254, 39)
EXPANSION_SOC = "expansion_batt_1_soc_pct"
EXPANSION_TEMP = "expansion_batt_1_temp_c"
EXPANSION_CYCLES = "expansion_batt_1_cycles"
EXPANSION_SOH = "expansion_batt_1_soh_pct"
EXPANSION_2_SOC = "expansion_batt_2_soc_pct"
PACKS_ONLINE = "ems_bp_alive_num"


def _frame(command: tuple[int, int], pdata: bytes, *, seq: int = 0) -> bytes:
    header = (
        encode_field_bytes(1, pdata)
        + encode_field_varint(8, command[0])
        + encode_field_varint(9, command[1])
    )
    if seq:
        header += encode_field_varint(6, 1) + encode_field_varint(14, seq)
    return encode_field_bytes(1, header)


def _bms_payload(index: int, *omit: int) -> bytes:
    (header,), _ = decode_header_message(FRAMES[index])
    assert (header["cmd_func"], header["cmd_id"]) == BMS
    return b"".join(
        encode_field_bytes(number, raw)
        if wire_type == 2
        else encode_varint((number << 3) | wire_type) + raw
        for number, wire_type, raw in _iter_fields(bytes.fromhex(header["pdata"]))
        if number not in omit
    )


def _pack_entries(frame: bytes) -> list[bytes]:
    headers, _ = decode_header_message(frame)
    return [
        entry
        for header in headers
        if (header["cmd_func"], header["cmd_id"]) == TELEMETRY
        for number, wire_type, block in _iter_fields(bytes.fromhex(header["pdata"]))
        if (number, wire_type) == (38, 2)
        for number, wire_type, entry in _iter_fields(block)
        if (number, wire_type) == (1, 2)
    ]


def _pack_block(*entries: bytes) -> bytes:
    return encode_field_bytes(
        38, b"".join(encode_field_bytes(1, entry) for entry in entries)
    )


def _swap_heartbeats(frame: bytes) -> bytes:
    headers = [raw for _, _, raw in _iter_fields(frame)]
    decoded, _ = decode_header_message(frame)
    first, second = (
        i
        for i, header in enumerate(decoded)
        if (header["cmd_func"], header["cmd_id"]) == BMS
    )
    headers[first], headers[second] = headers[second], headers[first]
    return b"".join(encode_field_bytes(1, header) for header in headers)


def test_own_pack_readings_in_get_reply() -> None:
    result = parse_stream_ac5000_message(FRAMES[70])
    assert result is not None
    assert result["batt_temp_c"] == 33
    assert result["bms_cycles"] == 15


@pytest.mark.parametrize("swap", [False, True])
def test_bundled_heartbeat_order_does_not_change_readings(swap: bool) -> None:
    frame = _swap_heartbeats(FRAMES[29]) if swap else FRAMES[29]
    result = parse_stream_ac5000_message(frame)
    assert result is not None
    assert result["batt_temp_c"] == 35
    assert result[EXPANSION_TEMP] == 34
    assert result[EXPANSION_SOC] == 95
    assert result["max_charge_soc_pct"] == 95
    assert result["min_discharge_soc_pct"] == 0


def test_expansion_heartbeat_reports_only_its_expansion_keys() -> None:
    assert parse_stream_ac5000_message(FRAMES[59]) == {
        EXPANSION_TEMP: 32,
        EXPANSION_CYCLES: 0,
        EXPANSION_SOH: 100,
    }


def test_expansion_heartbeat_uses_the_last_temperature() -> None:
    pdata = _bms_payload(59) + encode_field_varint(9, 37)
    assert parse_stream_ac5000_message(_frame(BMS, pdata)) == {
        EXPANSION_TEMP: 37,
        EXPANSION_CYCLES: 0,
        EXPANSION_SOH: 100,
    }


def test_heartbeat_uses_the_last_pack_number() -> None:
    pdata = _bms_payload(59) + encode_field_varint(1, 3)
    assert parse_stream_ac5000_message(_frame(BMS, pdata)) is None


def test_heartbeat_without_num_describes_the_own_pack() -> None:
    expected = parse_stream_ac5000_message(FRAMES[61])
    assert expected is not None
    assert expected["batt_temp_c"] == 34
    assert parse_stream_ac5000_message(_frame(BMS, _bms_payload(61, 1))) == expected


def test_telemetry_uses_the_second_pack_entry_for_pack_one() -> None:
    assert parse_stream_ac5000_message(FRAMES[62]) == {
        PACKS_ONLINE: 2,
        EXPANSION_SOC: 94,
    }


def test_expansion_soc_is_zero_when_the_pack_reports_capacity_without_soc() -> None:
    fixture = json.loads(GRID_INPUT.read_text(encoding="utf-8"))
    (zero_soc_pack,) = _pack_entries(bytes.fromhex(fixture["frames"][0]["hex"]))
    own_pack, _ = _pack_entries(FRAMES[62])
    frame = _frame(TELEMETRY, _pack_block(own_pack, zero_soc_pack))
    assert parse_stream_ac5000_message(frame) == {
        PACKS_ONLINE: 2,
        EXPANSION_SOC: 0,
    }


def test_telemetry_ignores_a_fourth_pack_entry() -> None:
    block = _pack_block(*(encode_field_varint(1, soc) for soc in (93, 94, 95, 96)))
    assert parse_stream_ac5000_message(_frame(TELEMETRY, block)) == {
        PACKS_ONLINE: 4,
        EXPANSION_SOC: 94,
        EXPANSION_2_SOC: 95,
    }


def test_malformed_expansion_entry_preserves_other_telemetry() -> None:
    own_pack = encode_field_varint(1, 94)
    malformed_pack = encode_field_varint(1, 42) + b"\x08"  # Tag without a value.
    telemetry = encode_field_bytes(11, encode_field_varint(5, 73))
    result = parse_stream_ac5000_message(
        _frame(TELEMETRY, _pack_block(own_pack, malformed_pack) + telemetry)
    )
    assert result is not None
    assert result["soc_pct"] == 73
    assert not any(key.startswith("expansion_batt_") for key in result)


def test_expansion_soc_is_reported_when_pack_field_8_is_one() -> None:
    own_pack = encode_field_bytes(1, encode_field_varint(1, 94))
    expansion = encode_field_bytes(
        1, encode_field_varint(1, 97) + encode_field_varint(8, 1)
    )
    frame = _frame(TELEMETRY, encode_field_bytes(38, own_pack + expansion))
    assert parse_stream_ac5000_message(frame) == {
        PACKS_ONLINE: 2,
        EXPANSION_SOC: 97,
    }


@pytest.mark.parametrize("soc", [None, 0])
def test_expansion_entry_without_capacity_needs_a_soc(soc: int | None) -> None:
    own_pack = encode_field_bytes(1, encode_field_varint(1, 94))
    expansion = encode_field_bytes(
        1, b"" if soc is None else encode_field_varint(1, soc)
    )
    frame = _frame(TELEMETRY, encode_field_bytes(38, own_pack + expansion))
    assert parse_stream_ac5000_message(frame) == (
        {PACKS_ONLINE: 2} if soc is None else {PACKS_ONLINE: 2, EXPANSION_SOC: 0}
    )


@pytest.mark.parametrize(
    ("num", "temperature", "expected"),
    [(3, 32, None), (1, None, None), (1, 0, {EXPANSION_TEMP: 0})],
)
def test_only_packs_one_and_two_can_report_a_temperature(
    num: int, temperature: int | None, expected: dict[str, int] | None
) -> None:
    pdata = encode_field_varint(1, num) + _bms_payload(59, 1, 9, 14, 15)
    if temperature is not None:
        pdata += encode_field_varint(9, temperature)
    assert parse_stream_ac5000_message(_frame(BMS, pdata)) == expected


def test_a_masked_expansion_heartbeat_still_decodes() -> None:
    pdata = encode_field_varint(1, 1) + encode_field_varint(9, 32)
    seq = 0x40
    masked = bytes(value ^ seq for value in pdata)
    assert parse_stream_ac5000_message(_frame(BMS, masked, seq=seq)) == {
        EXPANSION_TEMP: 32
    }


def _captured_frames(node: object) -> Iterator[bytes]:
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "hex":
                yield bytes.fromhex(value)
            elif key == "pdata_hex":
                yield _frame(TELEMETRY, bytes.fromhex(value))
            else:
                yield from _captured_frames(value)
    elif isinstance(node, list):
        for item in node:
            yield from _captured_frames(item)


def test_dual_ct_capture_reports_expansion_soc_without_temperature() -> None:
    fixture = json.loads(DUAL_CT.read_text(encoding="utf-8"))
    soc_readings = []
    for frame in _captured_frames(fixture):
        result = parse_stream_ac5000_message(frame)
        assert result is not None
        assert EXPANSION_TEMP not in result
        soc_readings.append(result.get(EXPANSION_SOC))
    assert soc_readings == [97, None, 97, 97, None, 97]


@pytest.mark.parametrize(
    "path",
    sorted(
        set(FIXTURES.glob("*.json")) - {TWO_PACK, TWO_PACK_872, THREE_PACK, DUAL_CT}
    ),
)
def test_other_captures_report_no_expansion_keys(path: Path) -> None:
    fixture = json.loads(path.read_text(encoding="utf-8"))
    frames = list(_captured_frames(fixture))
    if "scalars" in fixture:
        assert not frames  # This file stores expectations without frame bytes.
        return
    assert frames, path.name
    for index, frame in enumerate(frames):
        result = parse_stream_ac5000_message(frame) or {}
        assert not any(key.startswith("expansion_") for key in result), index
