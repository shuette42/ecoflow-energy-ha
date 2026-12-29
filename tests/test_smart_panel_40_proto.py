"""Tests for the OCEAN Smart Electrical Panel 40 (`HR61`) protobuf parser.

Frames come from a 46-frame capture of a live installation (issue #434), with
serial numbers already masked to `X` runs at the source. A subset needed by
these tests is copied verbatim into `tests/fixtures/hr61/hr61_frames.json`,
keyed by the original capture index (`i`) so a value quoted here can be
checked back against the owner's recording on issue #434.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from ecoflow_energy.ecoflow.parsers.smart_panel_40_proto import (
    CIRCUIT_COUNT,
    PANEL_ACCESS_DEV_SLOTS_KEY,
    PANEL_CONTROLLABILITY_INVALID_KEY,
    PANEL_CONTROLLABILITY_READY_KEY,
    PANEL_EXCLUDED_CIRCUITS_KEY,
    PANEL_FULL_STATE_KEY,
    PANEL_MODULE_MASK_KEY,
    Hr61CircuitTarget,
    _parse_property,
    parse_hr61_proto_message,
    resolve_hr61_circuit_target,
)
from ecoflow_energy.ecoflow.proto_encoding import (
    encode_field_bytes,
    encode_field_varint,
)

_FIXTURE_PATH = Path(__file__).parent / "fixtures" / "hr61" / "hr61_frames.json"


def _load_frames() -> dict[int, bytes]:
    frames = json.loads(_FIXTURE_PATH.read_text())
    return {frame["i"]: bytes.fromhex(frame["hex"]) for frame in frames}


_FRAMES = _load_frames()


def _parse(i: int, state: dict[str, Any] | None = None) -> dict[str, Any]:
    """Parse frame `i`; with `state`, merge into it the way the coordinator's
    `_device_data.update()` does and return the merged store."""
    frame = parse_hr61_proto_message(_FRAMES[i])
    if state is None:
        result = frame
    else:
        state.update(frame or {})
        result = state
    assert result is not None, f"frame {i} produced no HR61 fields"
    return result


class TestLoadBalance:
    """`load = grid + pv - battery` on two different frames, plus the L1/L2 sum."""

    @pytest.mark.parametrize("frame_i", [5, 16])
    def test_load_equals_grid_plus_pv_minus_battery(self, frame_i: int) -> None:
        data = _parse(frame_i)
        computed_load = (
            data["grid_power_w"] + data["pv_power_w"] - data["battery_power_w"]
        )
        assert computed_load == pytest.approx(data["load_power_w"], abs=0.01)

    @pytest.mark.parametrize("frame_i", [5, 16])
    def test_grid_l1_plus_l2_matches_grid_total(self, frame_i: int) -> None:
        data = _parse(frame_i)
        l1_l2_sum = data["grid_l1_power_w"] + data["grid_l2_power_w"]
        assert l1_l2_sum == pytest.approx(data["grid_power_w"], abs=15.0)

    def test_frame_16_matches_the_decode_note_numbers(self) -> None:
        # From the owner's recording on issue #434: 0 + 2 + 7644.78 = 7646.78
        data = _parse(16)
        assert data["grid_power_w"] == pytest.approx(0.0, abs=0.01)
        assert data["pv_power_w"] == pytest.approx(2.0, abs=0.01)
        assert data["battery_power_w"] == pytest.approx(-7644.78, abs=0.01)
        assert data["load_power_w"] == pytest.approx(7646.78, abs=0.01)


class TestIncrementalMerge:
    """A `254/21` push is incremental: absent keys keep the prior value.

    Frame 11 is a full-state `get_reply`. Frame 15 is a live push that
    carries no top-level field at all (only `LoadChSta` for circuits 12-20) -
    a genuinely keyless frame for `grid_l1_voltage_v`, so the merge is
    exercised rather than assumed. Frame 22 does carry the field, with a
    different value, and must overwrite it.
    """

    def test_key_absent_from_a_push_keeps_its_prior_value(self) -> None:
        state = _parse(11, {})
        assert state["grid_l1_voltage_v"] == pytest.approx(121.0)

        # Frame 15 carries no `956` - confirmed against the capture, not
        # assumed: a push that happened to carry the same value would pass
        # this test even with the merge broken.
        state = _parse(15, state)
        assert state["grid_l1_voltage_v"] == pytest.approx(121.0)

    def test_a_later_push_that_carries_the_key_updates_it(self) -> None:
        state = _parse(11, {})
        state = _parse(15, state)
        state = _parse(22, state)
        assert state["grid_l1_voltage_v"] == pytest.approx(122.0)


class TestCircuitSign:
    """Raw negative (device consumption) becomes exposed positive (drawing)."""

    def test_consuming_circuit_power_is_negated(self) -> None:
        data = _parse(5)
        # circuit 7 on frame 5: raw field `1021.2` = -188.5430908203125
        assert data["circuit_7_power_w"] == pytest.approx(188.5430908203125)


class TestCreateOnReport:
    """Circuits get keys only once their message is seen, never pre-declared."""

    def test_all_reported_circuits_have_keys_and_no_others_do(self) -> None:
        data = _parse(5)
        for n in range(1, CIRCUIT_COUNT + 1):
            assert f"circuit_{n}_voltage_v" in data, f"circuit {n} missing"
            assert f"circuit_{n}_name" in data, f"circuit {n} name missing"
        for n in range(CIRCUIT_COUNT + 1, CIRCUIT_COUNT + 9):
            assert f"circuit_{n}_voltage_v" not in data
            assert f"circuit_{n}_name" not in data


class TestTwoPole:
    """Circuits 38/40 ("OCEAN Pro", a source) stay separate, cross-linked keys."""

    def test_circuits_38_and_40_are_independent_and_cross_linked(self) -> None:
        data = _parse(5)
        assert data["circuit_38_power_w"] == pytest.approx(-1470.8646240234375)
        assert data["circuit_40_power_w"] == pytest.approx(-1250.884033203125)
        assert data["circuit_38_power_w"] != data["circuit_40_power_w"]
        assert data["circuit_38_link"] == 40
        assert data["circuit_40_link"] == 38
        assert "circuit_38_40_power_w" not in data
        assert "circuit_40_38_power_w" not in data


class TestSafetyParams:
    """`254/25` is parsed once and survives a later `254/21`-only push."""

    def test_grid_code_and_nominal_values_survive_a_later_property_push(self) -> None:
        state = _parse(11, {})
        assert state["grid_code"] == 6
        assert state["grid_nominal_voltage_v"] == pytest.approx(120.0)
        assert state["grid_nominal_frequency_hz"] == pytest.approx(60.0)

        # Frame 15 carries no `254/25` header at all.
        state = _parse(15, state)
        assert state["grid_code"] == 6
        assert state["grid_nominal_voltage_v"] == pytest.approx(120.0)
        assert state["grid_nominal_frequency_hz"] == pytest.approx(60.0)


class TestCurrentScaling:
    """Grid L1/L2 current is milliamps on the wire, published in amps."""

    def test_grid_l1_current_is_raw_field_over_1000(self) -> None:
        data = _parse(5)
        # raw field `1485` on frame 5 = 6849
        assert data["grid_l1_current_a"] == pytest.approx(6.849)


class TestPowerZeroFill:
    """A circuit's `.2` (power) is omitted when the reading is exactly zero,
    the same rule already applied to `.3` (current) - not "unchanged"."""

    def test_a_later_full_state_without_dot2_zeroes_the_prior_power(self) -> None:
        # Frame 8 and frame 9 are consecutive real get_reply frames (issue
        # #434): circuit 6 reports raw `1020.2` = -157.98477172851562 on
        # frame 8, then frame 9's circuit 6 message carries no `.2` at all -
        # a real device pair, not a hand-edited one.
        state = _parse(8, {})
        assert state["circuit_6_power_w"] == pytest.approx(157.98477172851562)

        state = _parse(9, state)
        assert state["circuit_6_power_w"] == pytest.approx(0.0)

    def test_circuit_1_gets_a_zero_power_key_on_its_first_report(self) -> None:
        # Circuit 1 never carries `.2` in this capture (it draws 0 W
        # throughout) - unfixed, it never got a `circuit_1_power_w` key at
        # all rather than one holding 0.0.
        data = _parse(5)
        assert data["circuit_1_power_w"] == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# Shapes the recording does not contain, built as raw protobuf. Circuit 5's
# sample block is field 1019 (1014 + 5), its state block field 798 (793 + 5).
# ---------------------------------------------------------------------------


def _varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _tag(field: int, wire: int) -> bytes:
    return _varint(field << 3 | wire)


def _f32(field: int, value: float) -> bytes:
    import struct

    return _tag(field, 5) + struct.pack("<f", value)


def _msg(field: int, body: bytes) -> bytes:
    return _tag(field, 2) + _varint(len(body)) + body


def _sample(voltage: float | None, power: float | None) -> bytes:
    body = b""
    if voltage is not None:
        body += _f32(1, voltage)
    if power is not None:
        body += _f32(2, power)
    return _msg(1019, body)


class TestShapesNotInTheRecording:
    def test_a_breaker_state_block_without_its_state_field_is_off(self) -> None:
        on = _parse_property(_msg(798, _tag(1, 0) + _varint(1)))
        off = _parse_property(_msg(798, _msg(5, b"Garage")))
        assert on["circuit_5_on"] is True
        assert off["circuit_5_on"] is False
        assert off["circuit_5_name"] == "Garage"

    def test_a_blank_circuit_name_is_published_empty(self) -> None:
        parsed = _parse_property(_msg(798, _tag(1, 0) + _varint(1)))
        assert parsed["circuit_5_name"] == ""

    def test_a_nan_power_is_not_taken_for_an_omitted_zero(self) -> None:
        parsed = _parse_property(_sample(121.0, float("nan")))
        assert "circuit_5_power_w" not in parsed

    def test_voltage_is_not_zero_filled(self) -> None:
        parsed = _parse_property(_sample(None, -300.0))
        assert "circuit_5_voltage_v" not in parsed
        assert parsed["circuit_5_power_w"] == 300.0

    def test_a_circuit_missing_from_a_push_keeps_its_values(self) -> None:
        state: dict[str, Any] = {}
        state.update(_parse_property(_sample(121.0, -300.0)))
        state.update(_parse_property(_f32(515, 10.0)))
        assert state["circuit_5_power_w"] == 300.0
        assert state["circuit_5_voltage_v"] == 121.0


def _wrap_header(pdata: bytes, *, cmd_func: int = 254, cmd_id: int = 21) -> bytes:
    header = (
        encode_field_bytes(1, pdata)
        + encode_field_varint(8, cmd_func)
        + encode_field_varint(9, cmd_id)
        + encode_field_varint(10, len(pdata))
    )
    return encode_field_bytes(1, header)


def _load_ch_sta_field(circuit: int) -> int:
    return 793 + circuit if circuit <= 12 else 907 + circuit


def _load_ch_sta(
    circuit: int,
    *,
    load_sta: int | None = 1,
    name: str = "Load",
    link_mark: int | None = None,
    link_ch: int | None = None,
) -> bytes:
    body = bytearray()
    if load_sta is not None:
        body.extend(encode_field_varint(1, load_sta))
    if link_mark is not None or link_ch is not None:
        split = bytearray()
        if link_mark is not None:
            split.extend(encode_field_varint(1, link_mark))
        if link_ch is not None:
            split.extend(encode_field_varint(2, link_ch))
        body.extend(encode_field_bytes(2, bytes(split)))
    if name:
        body.extend(encode_field_bytes(5, name.encode("utf-8")))
    return encode_field_bytes(_load_ch_sta_field(circuit), bytes(body))


def _access_dev(
    field_num: int,
    *,
    dev_type: int,
    chanel_num: tuple[int, ...] = (),
    cfg_chanel_num: tuple[int, ...] = (),
    packed: bool = True,
) -> bytes:
    body = bytearray()
    if dev_type:
        body.extend(encode_field_varint(1, dev_type))
    if chanel_num:
        if packed:
            packed_bytes = b"".join(_varint(v) for v in chanel_num)
            body.extend(encode_field_bytes(3, packed_bytes))
        else:
            for v in chanel_num:
                body.extend(encode_field_varint(3, v))
    if cfg_chanel_num:
        if packed:
            packed_bytes = b"".join(_varint(v) for v in cfg_chanel_num)
            body.extend(encode_field_bytes(4, packed_bytes))
        else:
            for v in cfg_chanel_num:
                body.extend(encode_field_varint(4, v))
    return encode_field_bytes(field_num, bytes(body))


class TestLoadStaAndSplitphase:
    @pytest.mark.parametrize(
        ("load_sta", "expected_on"),
        [
            (None, False),
            (0, False),
            (1, True),
            (2, True),
            (3, False),
            (4, False),
            (99, False),
        ],
    )
    def test_load_sta_enum_decoding(
        self, load_sta: int | None, expected_on: bool
    ) -> None:
        parsed = _parse_property(_load_ch_sta(5, load_sta=load_sta, name="Light"))
        assert parsed["circuit_5_on"] is expected_on

    def test_splitphase_sets_and_clears_link_explicitly(self) -> None:
        linked = _parse_property(
            _load_ch_sta(30, load_sta=1, name="Pool", link_mark=1, link_ch=32)
        )
        assert linked["circuit_30_link"] == 32

        # Parser only clears circuit_{n}_link on explicit splitphase with
        # link_mark=0; omitted splitphase stays absent so partial replies never
        # wipe cached pair links (state_apply clears omitted links only after
        # validating a complete full-state snapshot).
        inc_no_split = _parse_property(_load_ch_sta(30, load_sta=1, name="Pool"))
        assert "circuit_30_link" not in inc_no_split

        partial_full_no_mask = _parse_property(
            _load_ch_sta(30, load_sta=1, name="Pool"), full_state=True
        )
        assert "circuit_30_link" not in partial_full_no_mask

        unlinked_mark_zero = _parse_property(
            _load_ch_sta(30, load_sta=1, name="Pool", link_mark=0, link_ch=32)
        )
        assert unlinked_mark_zero["circuit_30_link"] is None

        # link_mark=1 without link_ch publishes 0 sentinel so resolver fails closed.
        missing_ch = _parse_property(
            _load_ch_sta(30, load_sta=1, name="Pool", link_mark=1, link_ch=None)
        )
        assert missing_ch["circuit_30_link"] == 0

        # Packed 3-/4-pole link_ch (>40) is preserved for fail-closed rejection.
        multi_pole = _parse_property(
            _load_ch_sta(1, load_sta=1, name="3Pole", link_mark=1, link_ch=771)
        )
        assert multi_pole["circuit_1_link"] == 771


class TestControllabilityMetadata:
    @staticmethod
    def _module0_circuits() -> bytes:
        return b"".join(_load_ch_sta(ch, name=f"Circuit {ch}") for ch in range(1, 9))

    def test_module_mask_full_vs_incremental(self) -> None:
        with_mask_partial = encode_field_varint(1223, 0b00001) + _load_ch_sta(
            5, name="Light"
        )
        parsed_inc = parse_hr61_proto_message(
            _wrap_header(with_mask_partial), full_state=False
        )
        assert parsed_inc is not None
        assert parsed_inc[PANEL_MODULE_MASK_KEY] == 1
        assert PANEL_FULL_STATE_KEY not in parsed_inc

        without_mask = _load_ch_sta(5, name="Light")
        parsed_inc_no_mask = parse_hr61_proto_message(
            _wrap_header(without_mask), full_state=False
        )
        assert parsed_inc_no_mask is not None
        assert PANEL_MODULE_MASK_KEY not in parsed_inc_no_mask
        assert PANEL_FULL_STATE_KEY not in parsed_inc_no_mask

        # A partial get_reply omitting f1223 must NOT claim full_state or wipe
        # access_dev slots (fail-closed against partial get_reply responses).
        parsed_full_no_mask = parse_hr61_proto_message(
            _wrap_header(without_mask), full_state=True
        )
        assert parsed_full_no_mask is not None
        assert PANEL_MODULE_MASK_KEY not in parsed_full_no_mask
        assert PANEL_FULL_STATE_KEY not in parsed_full_no_mask
        assert PANEL_ACCESS_DEV_SLOTS_KEY not in parsed_full_no_mask

        # A get_reply carrying f1223 without ALL circuits of installed modules
        # (even with one circuit present) is NOT a complete snapshot.
        parsed_partial_module = parse_hr61_proto_message(
            _wrap_header(with_mask_partial), full_state=True
        )
        assert parsed_partial_module is not None
        assert parsed_partial_module[PANEL_MODULE_MASK_KEY] == 1
        assert PANEL_FULL_STATE_KEY not in parsed_partial_module
        assert PANEL_ACCESS_DEV_SLOTS_KEY not in parsed_partial_module

        # Full module-0 coverage (circuits 1..8) with f1223=0b00001 IS complete.
        with_mask_complete = (
            encode_field_varint(1223, 0b00001) + self._module0_circuits()
        )
        parsed_full_with_mask = parse_hr61_proto_message(
            _wrap_header(with_mask_complete), full_state=True
        )
        assert parsed_full_with_mask is not None
        assert parsed_full_with_mask[PANEL_MODULE_MASK_KEY] == 1
        assert parsed_full_with_mask[PANEL_FULL_STATE_KEY] is True
        assert parsed_full_with_mask[PANEL_ACCESS_DEV_SLOTS_KEY] == {}

    def test_access_dev_packed_and_unpacked_and_slot_clearing(self) -> None:
        pdata = (
            encode_field_varint(1223, 0b00001)
            + self._module0_circuits()
            + _access_dev(807, dev_type=5, cfg_chanel_num=(37, 39), packed=True)
            + _access_dev(
                894, dev_type=3, chanel_num=(11,), cfg_chanel_num=(13,), packed=False
            )
            + _access_dev(808, dev_type=0, cfg_chanel_num=(2, 4), packed=True)
        )
        parsed = parse_hr61_proto_message(_wrap_header(pdata), full_state=True)
        assert parsed is not None
        assert parsed[PANEL_FULL_STATE_KEY] is True
        assert parsed[PANEL_ACCESS_DEV_SLOTS_KEY] == {
            1: frozenset({37, 39}),
            2: frozenset(),
            5: frozenset({11, 13}),
        }

    def test_corrupt_access_dev_fails_closed(self) -> None:
        # 1) Truncated packed varint inside field 4 while f1223=0 removes modules.
        corrupt_access_dev = encode_field_bytes(
            807, encode_field_varint(1, 5) + encode_field_bytes(4, b"\x80")
        )
        pdata = (
            encode_field_varint(1223, 0)
            + corrupt_access_dev
            + _load_ch_sta(5, name="Light")
        )
        parsed = parse_hr61_proto_message(_wrap_header(pdata), full_state=True)
        assert parsed is not None
        assert parsed["circuit_5_on"] is True
        assert parsed[PANEL_MODULE_MASK_KEY] == 0
        assert parsed[PANEL_CONTROLLABILITY_INVALID_KEY] is True
        assert PANEL_FULL_STATE_KEY not in parsed
        assert PANEL_ACCESS_DEV_SLOTS_KEY not in parsed

        # 2) Unexpected wire type (fixed32) for AccessDevInfo field 4 must also
        # fail closed instead of silently decoding as an empty channel set.
        fixed32_field4 = encode_field_bytes(
            807, encode_field_varint(1, 5) + _f32(4, 37.0)
        )
        pdata_wt = (
            encode_field_varint(1223, 0b00001)
            + self._module0_circuits()
            + fixed32_field4
        )
        parsed_wt = parse_hr61_proto_message(_wrap_header(pdata_wt), full_state=True)
        assert parsed_wt is not None
        assert parsed_wt[PANEL_CONTROLLABILITY_INVALID_KEY] is True
        assert PANEL_FULL_STATE_KEY not in parsed_wt
        assert PANEL_ACCESS_DEV_SLOTS_KEY not in parsed_wt

    def test_safety_only_frame_never_emits_full_state(self) -> None:
        safety_frame = _wrap_header(encode_field_varint(112, 6), cmd_id=25)
        parsed = parse_hr61_proto_message(safety_frame, full_state=True)
        assert parsed is not None
        assert parsed["grid_code"] == 6
        assert PANEL_FULL_STATE_KEY not in parsed


class TestResolveHr61CircuitTarget:
    @staticmethod
    def _base_data() -> dict[str, Any]:
        return {
            PANEL_CONTROLLABILITY_READY_KEY: True,
            PANEL_MODULE_MASK_KEY: 0b11111,
            PANEL_EXCLUDED_CIRCUITS_KEY: [37, 39],
            "circuit_5_on": True,
            "circuit_5_name": "Master Lighting",
            "circuit_5_link": None,
            "circuit_30_on": True,
            "circuit_30_name": "Pool Pump",
            "circuit_30_link": 32,
            "circuit_32_on": True,
            "circuit_32_name": "Pool Pump",
            "circuit_32_link": 30,
            "circuit_37_on": True,
            "circuit_37_name": "OCEAN Pro",
            "circuit_37_link": 39,
            "circuit_39_on": True,
            "circuit_39_name": "OCEAN Pro",
            "circuit_39_link": 37,
        }

    def test_single_pole_and_symmetric_two_pole_primary(self) -> None:
        data = self._base_data()
        assert resolve_hr61_circuit_target(data, 5) == Hr61CircuitTarget(5, (5,))
        assert resolve_hr61_circuit_target(data, 30) == Hr61CircuitTarget(30, (30, 32))
        # Secondary leg returns None.
        assert resolve_hr61_circuit_target(data, 32) is None

    def test_equipment_and_uninstalled_module_excluded(self) -> None:
        data = self._base_data()
        # Single-pole equipment circuit (e.g. SPD on ch 2) tests primary
        # exclusion independently of the 2-pole partner check.
        data["circuit_2_on"] = True
        data["circuit_2_name"] = "SPD"
        data["circuit_2_link"] = None
        data[PANEL_EXCLUDED_CIRCUITS_KEY] = [2, 37, 39]
        assert resolve_hr61_circuit_target(data, 2) is None
        assert resolve_hr61_circuit_target(data, 37) is None
        assert resolve_hr61_circuit_target(data, 39) is None

        # Only module 0 (circuits 1..8) installed -> circuit 5 ok, 30 refused.
        data[PANEL_MODULE_MASK_KEY] = 0b00001
        assert resolve_hr61_circuit_target(data, 5) == Hr61CircuitTarget(5, (5,))
        assert resolve_hr61_circuit_target(data, 30) is None

    def test_not_ready_or_missing_excluded_fails_closed(self) -> None:
        data = self._base_data()
        data[PANEL_CONTROLLABILITY_READY_KEY] = False
        assert resolve_hr61_circuit_target(data, 5) is None

        data = self._base_data()
        del data[PANEL_EXCLUDED_CIRCUITS_KEY]
        assert resolve_hr61_circuit_target(data, 5) is None

    def test_asymmetric_half_link_refuses_both_legs(self) -> None:
        data = self._base_data()
        data["circuit_30_link"] = None  # 32 still points to 30
        assert resolve_hr61_circuit_target(data, 30) is None
        assert resolve_hr61_circuit_target(data, 32) is None

    def test_three_way_collision_refuses_all(self) -> None:
        data = self._base_data()
        data["circuit_34_on"] = True
        data["circuit_34_name"] = "Bogus"
        data["circuit_34_link"] = 30
        assert resolve_hr61_circuit_target(data, 30) is None
        assert resolve_hr61_circuit_target(data, 32) is None
        assert resolve_hr61_circuit_target(data, 34) is None

    def test_partner_excluded_or_missing_module_refuses_primary(self) -> None:
        data = self._base_data()
        data[PANEL_EXCLUDED_CIRCUITS_KEY] = [32]
        assert resolve_hr61_circuit_target(data, 30) is None

        # Cross-module pair (8 in module 0, 10 in module 1) with only module 0.
        data = self._base_data()
        data[PANEL_MODULE_MASK_KEY] = 0b00001
        data["circuit_8_on"] = True
        data["circuit_8_name"] = "Cross"
        data["circuit_8_link"] = 10
        data["circuit_10_on"] = True
        data["circuit_10_name"] = "Cross"
        data["circuit_10_link"] = 8
        assert resolve_hr61_circuit_target(data, 8) is None

    @pytest.mark.parametrize("bad_link", [0, 30, 41, 771])
    def test_invalid_or_multipole_link_refused(self, bad_link: int) -> None:
        data = self._base_data()
        data["circuit_30_link"] = bad_link
        assert resolve_hr61_circuit_target(data, 30) is None

    def test_panel_2_empty_exclusions_allows_controllable_circuits(self) -> None:
        data = self._base_data()
        data[PANEL_EXCLUDED_CIRCUITS_KEY] = []
        assert resolve_hr61_circuit_target(data, 37) == Hr61CircuitTarget(37, (37, 39))
