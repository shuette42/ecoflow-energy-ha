"""STREAM 5000 expansion pack 2 & diagnostic readings (Discussion #867)."""

from __future__ import annotations

import json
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

FIXTURE = (
    Path(__file__).parent / "fixtures" / "stream_ac5000" / "es21_three_pack_867.json"
)
FRAMES = {
    frame["role"]: bytes.fromhex(frame["hex"])
    for frame in json.loads(FIXTURE.read_text(encoding="utf-8"))["frames"]
}
BMS = (32, 50)
TELEMETRY = (254, 39)


def _frame(command: tuple[int, int], pdata: bytes) -> bytes:
    header = (
        encode_field_bytes(1, pdata)
        + encode_field_varint(8, command[0])
        + encode_field_varint(9, command[1])
    )
    return encode_field_bytes(1, header)


def _pack_block(*entries: bytes) -> bytes:
    return encode_field_bytes(
        38, b"".join(encode_field_bytes(1, entry) for entry in entries)
    )


def _signed_varint(field_num: int, value: int) -> bytes:
    """Encode a signed 64-bit two's-complement varint field (protobuf int32/int64)."""
    raw = value & 0xFFFFFFFFFFFFFFFF
    return encode_varint((field_num << 3) | 0) + encode_varint(raw)


def _telemetry_only_from_bundle(frame: bytes) -> bytes:
    """Extract only the 254/39 header from a bundled get_reply frame."""
    headers, _ = decode_header_message(frame)
    for header in headers:
        if (header["cmd_func"], header["cmd_id"]) == TELEMETRY:
            return _frame(TELEMETRY, bytes.fromhex(header["pdata"]))
    raise AssertionError("No 254/39 header in fixture frame")


def test_real_three_pack_f38_reports_packs_online_and_both_expansion_socs() -> None:
    telemetry = _telemetry_only_from_bundle(FRAMES["254/39 f38 with 3 pack entries"])
    result = parse_stream_ac5000_message(telemetry)
    assert result is not None
    assert result["ems_bp_alive_num"] == 3
    assert result["expansion_batt_1_soc_pct"] == 15
    assert result["expansion_batt_2_soc_pct"] == 15
    assert "expansion_batt_3_soc_pct" not in result
    # Own-pack SoC in f38.1[0] is 14; system soc_pct comes from f11.5 (not f38).
    assert result.get("bms_soc_pct") is None


def test_real_three_pack_bms_num0_reports_only_own_pack_keys() -> None:
    result = parse_stream_ac5000_message(FRAMES["32/50 num=0 own pack"])
    assert result is not None
    assert result["batt_temp_c"] == 11
    assert result["bms_cycles"] == 0
    assert result["bms_soh_pct"] == 100
    assert not any(key.startswith("expansion_batt_") for key in result)


def test_real_three_pack_bms_num1_reports_only_pack_1_keys() -> None:
    result = parse_stream_ac5000_message(FRAMES["32/50 num=1 expansion pack 1"])
    assert result == {
        "expansion_batt_1_temp_c": 10,
        "expansion_batt_1_cycles": 0,
        "expansion_batt_1_soh_pct": 100,
    }


def test_real_three_pack_bms_num2_reports_only_pack_2_keys() -> None:
    result = parse_stream_ac5000_message(FRAMES["32/50 num=2 expansion pack 2"])
    assert result == {
        "expansion_batt_2_temp_c": 9,
        "expansion_batt_2_cycles": 0,
        "expansion_batt_2_soh_pct": 100,
    }


def test_pack_2_zero_soc_rule_with_and_without_capacity() -> None:
    own = encode_field_varint(1, 50)
    pack1 = encode_field_varint(1, 60)
    # Entry 2 has capacity (.5) but omits SoC (.1) -> 0 %
    pack2_with_cap = encode_field_varint(5, 5024)
    result = parse_stream_ac5000_message(
        _frame(TELEMETRY, _pack_block(own, pack1, pack2_with_cap))
    )
    assert result == {
        "ems_bp_alive_num": 3,
        "expansion_batt_1_soc_pct": 60,
        "expansion_batt_2_soc_pct": 0,
    }

    # Entry 2 is bare (no .1 and no .5) -> no expansion_batt_2_soc_pct
    result_bare = parse_stream_ac5000_message(
        _frame(TELEMETRY, _pack_block(own, pack1, b""))
    )
    assert result_bare == {
        "ems_bp_alive_num": 3,
        "expansion_batt_1_soc_pct": 60,
    }


def test_four_pack_entries_count_all_four_and_ignore_pack_3() -> None:
    entries = [encode_field_varint(1, soc) for soc in (14, 15, 16, 17)]
    result = parse_stream_ac5000_message(_frame(TELEMETRY, _pack_block(*entries)))
    assert result == {
        "ems_bp_alive_num": 4,
        "expansion_batt_1_soc_pct": 15,
        "expansion_batt_2_soc_pct": 16,
    }


def test_bms_num3_is_ignored_without_leaking_own_pack_keys() -> None:
    pdata = (
        encode_field_varint(1, 3)
        + encode_field_varint(9, 25)
        + encode_field_varint(14, 5)
        + encode_field_varint(15, 99)
    )
    assert parse_stream_ac5000_message(_frame(BMS, pdata)) is None


@pytest.mark.parametrize("num", [1, 2])
def test_absent_cycles_or_soh_omitted_not_zero_filled(num: int) -> None:
    pdata = encode_field_varint(1, num) + encode_field_varint(9, 18)
    assert parse_stream_ac5000_message(_frame(BMS, pdata)) == {
        f"expansion_batt_{num}_temp_c": 18,
    }


@pytest.mark.parametrize("num", [1, 2])
def test_repeated_temp_cycles_soh_keeps_last_occurrence(num: int) -> None:
    pdata = (
        encode_field_varint(1, num)
        + encode_field_varint(9, 10)
        + encode_field_varint(14, 3)
        + encode_field_varint(15, 95)
        + encode_field_varint(9, 12)
        + encode_field_varint(14, 7)
        + encode_field_varint(15, 98)
    )
    assert parse_stream_ac5000_message(_frame(BMS, pdata)) == {
        f"expansion_batt_{num}_temp_c": 12,
        f"expansion_batt_{num}_cycles": 7,
        f"expansion_batt_{num}_soh_pct": 98,
    }


@pytest.mark.parametrize("num", [1, 2])
def test_out_of_range_soh_and_negative_cycles_rejected_while_siblings_decode(
    num: int,
) -> None:
    # Negative temp (-5 C) is valid; negative cycles and SOH=101 or SOH=-1 are rejected.
    pdata_high_soh = (
        encode_field_varint(1, num)
        + _signed_varint(9, -5)
        + _signed_varint(14, -1)
        + encode_field_varint(15, 101)
    )
    assert parse_stream_ac5000_message(_frame(BMS, pdata_high_soh)) == {
        f"expansion_batt_{num}_temp_c": -5,
    }

    pdata_neg_soh = (
        encode_field_varint(1, num)
        + encode_field_varint(9, 20)
        + encode_field_varint(14, 0)
        + _signed_varint(15, -2)
    )
    assert parse_stream_ac5000_message(_frame(BMS, pdata_neg_soh)) == {
        f"expansion_batt_{num}_temp_c": 20,
        f"expansion_batt_{num}_cycles": 0,
    }


def test_telemetry_without_f38_omits_ems_bp_alive_num() -> None:
    telemetry_only = encode_field_bytes(11, encode_field_varint(5, 73))
    result = parse_stream_ac5000_message(_frame(TELEMETRY, telemetry_only))
    assert result is not None
    assert result["soc_pct"] == 73
    assert "ems_bp_alive_num" not in result


def test_fixture_has_four_distinct_roles() -> None:
    assert set(FRAMES) == {
        "254/39 f38 with 3 pack entries",
        "32/50 num=0 own pack",
        "32/50 num=1 expansion pack 1",
        "32/50 num=2 expansion pack 2",
    }
    for frame in FRAMES.values():
        headers, _ = decode_header_message(frame)
        assert headers
        assert _iter_fields(bytes.fromhex(headers[0]["pdata"]))
