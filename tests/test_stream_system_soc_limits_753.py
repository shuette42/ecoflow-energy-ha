"""Max Charge / Min Discharge SoC of a Stream Ultra (BK11) and Ultra X (BK61), #753.

The limits of a linked system are written to the unit that reports itself as
main, as the two-limit frame the app sends. This file holds the pieces that
need no Home Assistant: the frame builder against two recorded writes, the
table column and the bounds. The role predicate is tested beside the
coordinator, where Home Assistant is available.
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest
from ecoflow_energy.const import (
    STREAM_MAIN_SOC_BOUNDS,
    STREAM_NUMBER_CONTROLS,
    stream_number_allowed,
    stream_number_controls,
)
from ecoflow_energy.ecoflow.energy_stream import (
    build_stream_system_soc_limits_payload,
)
from ecoflow_energy.ecoflow.proto.decoder import decode_header_message
from ecoflow_energy.ecoflow.proto_encoding import encode_field_varint

FIXTURE = (
    Path(__file__).parent / "fixtures" / "stream" / "bk_system_soc_limits_753.json"
)
LIMIT_KEYS = ("stream_charge_limit", "stream_discharge_limit")


def _recorded() -> list[dict]:
    return json.loads(FIXTURE.read_text())["writes"]


def _pdata(payload: bytes) -> bytes:
    headers, _ = decode_header_message(payload)
    return bytes.fromhex(headers[0]["pdata"])


def _varint_field_numbers(pdata: bytes) -> list[int]:
    """Field numbers of a flat varint-only message."""
    numbers: list[int] = []
    i = 0
    while i < len(pdata):
        key = shift = 0
        while True:
            byte = pdata[i]
            i += 1
            key |= (byte & 0x7F) << shift
            shift += 7
            if not byte & 0x80:
                break
        numbers.append(key >> 3)
        assert key & 7 == 0
        while pdata[i] & 0x80:
            i += 1
        i += 1
    return numbers


class TestRecordedWrites:
    def test_the_fixture_holds_one_write_per_model(self) -> None:
        assert [item["model"] for item in _recorded()] == ["BK11", "BK61"]

    @pytest.mark.parametrize("index", [0, 1])
    def test_builder_reproduces_the_recorded_payload(self, index: int) -> None:
        item = _recorded()[index]
        payload = build_stream_system_soc_limits_payload(
            item["charge"],
            item["discharge"],
            f"{item['model']}TEST00000001",
            seq=1,
            timestamp=item["ts_unix"],
        )
        assert _pdata(payload) == bytes.fromhex(item["pdata_hex"])

    @pytest.mark.parametrize("index", [0, 1])
    def test_the_recorded_write_never_carried_the_backup_reserve(
        self, index: int
    ) -> None:
        pdata = bytes.fromhex(_recorded()[index]["pdata_hex"])
        assert _varint_field_numbers(pdata) == [6, 33, 34]

    def test_the_built_frame_has_no_field_102(self) -> None:
        payload = build_stream_system_soc_limits_payload(
            96, 10, "BK11TEST00000001", seq=1, timestamp=1_723_456_789
        )
        assert 102 not in _varint_field_numbers(_pdata(payload))


class TestSystemSocLimitsPayload:
    SN = "BK11TEST00000001"

    def test_carries_time_and_both_limits_and_no_reserve(self) -> None:
        payload = build_stream_system_soc_limits_payload(
            96, 10, self.SN, seq=1, timestamp=1_723_456_789
        )
        headers, _ = decode_header_message(payload)
        assert headers[0]["cmd_func"] == 254
        assert headers[0]["cmd_id"] == 17
        assert _pdata(payload) == b"".join(
            (
                encode_field_varint(6, 1_723_456_789),
                encode_field_varint(33, 96),
                encode_field_varint(34, 10),
            )
        )

    @pytest.mark.parametrize(("charge", "discharge"), [(101, 10), (96, -1), (9, 10)])
    def test_rejects_limits_the_wire_format_cannot_carry(
        self, charge: int, discharge: int
    ) -> None:
        with pytest.raises(ValueError):
            build_stream_system_soc_limits_payload(
                charge, discharge, self.SN, seq=1, timestamp=1
            )


class TestTableColumn:
    @pytest.mark.parametrize("prefix", ["BK11", "BK61"])
    def test_the_two_models_are_main_only_and_switched_on(self, prefix: str) -> None:
        sn = f"{prefix}TEST00000001"
        row = stream_number_controls(sn)
        assert row is not None
        assert row.soc_main_only is True
        assert row.soc_limits is True
        for key in LIMIT_KEYS:
            assert stream_number_allowed(sn, key)
            assert not stream_number_allowed(sn, key, enhanced_mode=False)

    def test_bk31_is_not_main_only(self) -> None:
        row = STREAM_NUMBER_CONTROLS["BK31"]
        assert row.soc_limits is True
        assert row.soc_main_only is False

    @pytest.mark.parametrize("prefix", ["BK11", "BK61"])
    def test_a_switched_on_main_only_row_is_enhanced_mode_only(
        self, monkeypatch: pytest.MonkeyPatch, prefix: str
    ) -> None:
        monkeypatch.setitem(
            STREAM_NUMBER_CONTROLS,
            prefix,
            replace(STREAM_NUMBER_CONTROLS[prefix], soc_limits=True),
        )
        sn = f"{prefix}TEST00000001"
        for key in LIMIT_KEYS:
            assert stream_number_allowed(sn, key, enhanced_mode=True), key
            assert not stream_number_allowed(sn, key, enhanced_mode=False), key

    def test_the_bounds_are_the_ones_the_linked_ac_pro_taught(self) -> None:
        assert STREAM_MAIN_SOC_BOUNDS == {
            "stream_charge_limit": (50, 100),
            "stream_discharge_limit": (0, 30),
        }
