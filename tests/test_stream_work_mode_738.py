"""Stream Ultra (BK11) work mode write, frame side (#738).

Six app writes on a BK11 that reported itself as main, covering all three
modes. The frame carries field 6, the Unix timestamp of the write, and field
106 with the mode's subfield set to 1 (the subfield the unit reports in field
393), nothing else. The builder must give the app's frame byte for byte.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from ecoflow_energy.const import (
    STREAM_SELECTS,
    STREAM_WORK_MODE_CONTROL_PREFIXES,
    supports_stream_work_mode_control,
)
from ecoflow_energy.ecoflow.energy_stream import (
    STREAM_WORK_MODE_SUBFIELDS,
    build_stream_work_mode_payload,
)
from ecoflow_energy.ecoflow.parsers.stream_proto import parse_stream_proto_message
from ecoflow_energy.ecoflow.proto.decoder import decode_header_message
from ecoflow_energy.ecoflow.proto_encoding import (
    encode_field_bytes,
    encode_field_varint,
)

FIXTURE = Path(__file__).parent / "fixtures" / "stream" / "bk11_work_mode_738.json"
MASKED_SN = "X" * 16


def _cases() -> list[dict[str, Any]]:
    return json.loads(FIXTURE.read_text())["cases"]


def _header(frame: bytes) -> dict[str, Any]:
    headers, _ = decode_header_message(frame)
    return headers[0]


class TestRecordedWrites:
    @pytest.mark.parametrize("case", _cases(), ids=lambda c: c["written_at"][:19])
    def test_the_frame_is_the_app_frame_byte_for_byte(
        self, case: dict[str, Any]
    ) -> None:
        frame = build_stream_work_mode_payload(
            case["mode"], MASKED_SN, seq=case["seq"], timestamp=case["timestamp"]
        )
        assert frame.hex() == case["write"]

    def test_the_cases_cover_all_three_modes(self) -> None:
        assert {c["mode"] for c in _cases()} == set(STREAM_WORK_MODE_SUBFIELDS)

    def test_acknowledged_writes_carry_the_write_sequence(self) -> None:
        acked = [c for c in _cases() if c["ack"] is not None]
        assert len(acked) >= 5
        for case in acked:
            ack = _header(bytes.fromhex(case["ack"]["hex"]))
            assert (ack["cmd_func"], ack["cmd_id"]) == (254, 18)
            assert ack["seq"] == case["seq"]

    def test_the_ai_mode_and_self_powered_cases_keep_their_read_back(self) -> None:
        # An emptied read-back list would drop its case from the check below.
        assert {c["mode"] for c in _cases() if c["readback"]} == {
            "ai_mode",
            "self_powered",
        }

    @pytest.mark.parametrize(
        "case",
        [c for c in _cases() if c["readback"]],
        ids=lambda c: c["written_at"][:19],
    )
    def test_the_report_after_the_write_reads_the_new_mode(
        self, case: dict[str, Any]
    ) -> None:
        for readback in case["readback"]:
            parsed = parse_stream_proto_message(bytes.fromhex(readback["hex"]))
            assert parsed is not None
            assert parsed["work_mode"] == case["mode"]


class TestFrameShape:
    @pytest.mark.parametrize(("mode", "subfield"), STREAM_WORK_MODE_SUBFIELDS.items())
    def test_pdata_is_the_timestamp_and_the_mode_subfield(
        self, mode: str, subfield: int
    ) -> None:
        frame = build_stream_work_mode_payload(mode, MASKED_SN, timestamp=1234)
        pdata = bytes.fromhex(_header(frame)["pdata"])
        assert pdata == encode_field_varint(6, 1234) + encode_field_bytes(
            106, encode_field_varint(subfield, 1)
        )

    def test_the_write_subfields_are_the_reported_ones(self) -> None:
        # Field 393 of the report names the mode with the same subfield.
        for mode, subfield in STREAM_WORK_MODE_SUBFIELDS.items():
            pdata = encode_field_bytes(393, encode_field_varint(subfield, 1))
            header = (
                encode_field_bytes(1, pdata)
                + encode_field_varint(8, 254)
                + encode_field_varint(9, 21)
            )
            parsed = parse_stream_proto_message(encode_field_bytes(1, header))
            assert parsed is not None
            assert parsed["work_mode"] == mode

    def test_the_header_is_the_ios_config_write(self) -> None:
        header = _header(build_stream_work_mode_payload("custom", MASKED_SN))
        assert (header["cmd_func"], header["cmd_id"]) == (254, 17)
        assert (header["src"], header["dest"]) == (32, 2)

    @pytest.mark.parametrize("mode", ["intelligent_plus", "self_use", "", "Custom"])
    def test_an_unknown_mode_is_refused(self, mode: str) -> None:
        with pytest.raises(ValueError, match="unknown work mode"):
            build_stream_work_mode_payload(mode, MASKED_SN, timestamp=1)

    def test_a_timestamp_outside_uint32_is_refused(self) -> None:
        with pytest.raises(ValueError, match="uint32"):
            build_stream_work_mode_payload("custom", MASKED_SN, timestamp=-1)


class TestDefinition:
    def test_the_options_are_the_reported_modes(self) -> None:
        (select,) = STREAM_SELECTS
        assert select.key == "work_mode"
        assert select.state_key == "work_mode"
        assert select.options == ("self_powered", "custom", "ai_mode")
        assert select.enhanced_only is True

    def test_only_the_bk11_has_the_select(self) -> None:
        assert frozenset({"BK11"}) == STREAM_WORK_MODE_CONTROL_PREFIXES
        assert supports_stream_work_mode_control("BK11XXXXXXXXXXXX")
        assert not supports_stream_work_mode_control("BK31XXXXXXXXXXXX")
        assert not supports_stream_work_mode_control("")
