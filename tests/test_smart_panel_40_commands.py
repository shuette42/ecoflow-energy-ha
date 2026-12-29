"""Unit tests for HR61 Smart Panel 40 circuit SET commands and ack parsing."""

from __future__ import annotations

import pytest
from ecoflow_energy.ecoflow.proto.decoder import decode_header_message
from ecoflow_energy.ecoflow.proto_encoding import (
    encode_field_bytes,
    encode_field_varint,
)
from ecoflow_energy.ecoflow.smart_panel_40_commands import (
    CMD_FUNC_PROPERTY,
    CMD_ID_CONFIG_WRITE,
    CMD_ID_CONFIG_WRITE_ACK,
    CTRL_ENABLE_OFF,
    CTRL_ENABLE_ON,
    DEST_PANEL,
    LOAD_CH_CTRL_BASE_FIELD,
    PRODUCT_ID_HR61,
    SRC_APP,
    SmartPanel40WriteAck,
    build_hr61_circuit_write_payload,
    hr61_write_fields,
    parse_hr61_write_ack,
)

# Exact 106-byte Frame #2 (set, 254/17, circuits 30+32 OFF, seq=3, masked SN).
_FRAME_2_SET_30_32_OFF = bytes.fromhex(
    "0a680a0a821a020802921a0208021020180b200140fe014811500a58017003785f800104"
    "880101ba0107416e64726f6964ca011058585858585858585858585858585858d2011058"
    "585858585858585858585858585858da011058585858585858585858585858585858"
)

# Exact 95-byte Frame #3 (set_reply, 254/18, seq=3, action_id=418, config_ok=1).
_FRAME_3_ACK_418_OK = bytes.fromhex(
    "0a5d0a0508a2031001100b1820280140fe01481250055801600170037881be0180010488"
    "0101ca011058585858585858585858585858585858d20110585858585858585858585858"
    "58585858da011058585858585858585858585858585858"
)

_DUMMY_SN = "X" * 16


def _extract_pdata(frame: bytes) -> bytes:
    headers, _ = decode_header_message(frame)
    assert len(headers) == 1
    return bytes.fromhex(headers[0]["pdata"])


def _build_ack_frame(
    *,
    cmd_func: int = CMD_FUNC_PROPERTY,
    cmd_id: int = CMD_ID_CONFIG_WRITE_ACK,
    is_ack: int | None = 1,
    seq: int | None = 3,
    enc_type: int | None = None,
    action_id: int | None = 418,
    config_ok: int | None = 1,
) -> bytes:
    pdata = bytearray()
    if action_id is not None:
        pdata.extend(encode_field_varint(1, action_id))
    if config_ok is not None:
        pdata.extend(encode_field_varint(2, config_ok))

    header = bytearray()
    header.extend(encode_field_bytes(1, bytes(pdata)))
    header.extend(encode_field_varint(2, DEST_PANEL))
    header.extend(encode_field_varint(3, SRC_APP))
    if enc_type is not None:
        header.extend(encode_field_varint(6, enc_type))
    header.extend(encode_field_varint(8, cmd_func))
    header.extend(encode_field_varint(9, cmd_id))
    header.extend(encode_field_varint(10, len(pdata)))
    header.extend(encode_field_varint(11, 1))
    if is_ack is not None:
        header.extend(encode_field_varint(12, is_ack))
    if seq is not None:
        header.extend(encode_field_varint(14, seq))
    return encode_field_bytes(1, bytes(header))


class TestBuildHr61CircuitWritePayload:
    def test_matches_captured_frame_2_byte_for_byte(self) -> None:
        built = build_hr61_circuit_write_payload((30, 32), False, _DUMMY_SN, seq=3)
        assert len(built) == 106
        assert built == _FRAME_2_SET_30_32_OFF

    @pytest.mark.parametrize(
        ("channels", "turn_on", "expected_pdata_hex"),
        [
            ((30, 32), False, "821a020802921a020802"),
            ((30, 32), True, "821a020801921a020801"),
            ((5,), False, "ba18020802"),
            ((5,), True, "ba18020801"),
        ],
    )
    def test_exact_pdata_bytes_for_live_frames(
        self, channels: tuple[int, ...], turn_on: bool, expected_pdata_hex: str
    ) -> None:
        frame = build_hr61_circuit_write_payload(channels, turn_on, _DUMMY_SN, seq=19)
        pdata = _extract_pdata(frame)
        assert pdata == bytes.fromhex(expected_pdata_hex)
        # Inner LoadChCtrlSet is always exactly 2 bytes ({1: 1|2}); field 2
        # (ctrl_mode) is never encoded.
        headers, _ = decode_header_message(frame)
        header = headers[0]
        assert header["src"] == SRC_APP
        assert header["dest"] == DEST_PANEL
        assert header["cmd_func"] == CMD_FUNC_PROPERTY
        assert header["cmd_id"] == CMD_ID_CONFIG_WRITE
        assert header["product_id"] == PRODUCT_ID_HR61
        assert header["version"] == 4
        assert header["seq"] == 19

    def test_unsorted_two_pole_channels_sort_ascending(self) -> None:
        forward = build_hr61_circuit_write_payload((30, 32), False, _DUMMY_SN, seq=3)
        reversed_order = build_hr61_circuit_write_payload(
            (32, 30), False, _DUMMY_SN, seq=3
        )
        assert reversed_order == forward

    def test_default_seq_generates_nonzero_sequence_number(self) -> None:
        frame = build_hr61_circuit_write_payload((5,), True, _DUMMY_SN)
        headers, _ = decode_header_message(frame)
        assert isinstance(headers[0]["seq"], int)
        assert headers[0]["seq"] > 0

    def test_hr61_write_fields_matches_offset(self) -> None:
        assert hr61_write_fields((5,)) == frozenset({LOAD_CH_CTRL_BASE_FIELD + 5})
        assert hr61_write_fields((32, 30)) == frozenset({416, 418})
        assert CTRL_ENABLE_ON == 1
        assert CTRL_ENABLE_OFF == 2

    @pytest.mark.parametrize(
        "bad_channels",
        [
            (),
            (1, 2, 3),
            (5, 5),
            (0,),
            (41,),
            (-1,),
            (True,),
            (1, False),
        ],
    )
    def test_rejects_invalid_channels(self, bad_channels: tuple[object, ...]) -> None:
        with pytest.raises(ValueError):
            build_hr61_circuit_write_payload(
                bad_channels,  # type: ignore[arg-type]
                True,
                _DUMMY_SN,
                seq=1,
            )

    @pytest.mark.parametrize("bad_turn_on", [1, 0, "true", None])
    def test_rejects_non_bool_turn_on(self, bad_turn_on: object) -> None:
        with pytest.raises(ValueError):
            build_hr61_circuit_write_payload(
                (5,),
                bad_turn_on,  # type: ignore[arg-type]
                _DUMMY_SN,
                seq=1,
            )

    @pytest.mark.parametrize("bad_sn", ["", "HR61\u00e9TEST"])
    def test_rejects_invalid_device_sn(self, bad_sn: str) -> None:
        with pytest.raises(ValueError):
            build_hr61_circuit_write_payload((5,), True, bad_sn, seq=1)


class TestParseHr61WriteAck:
    def test_parses_captured_frame_3_ack(self) -> None:
        ack = parse_hr61_write_ack(_FRAME_3_ACK_418_OK, expected_seq=3)
        assert ack == SmartPanel40WriteAck(seq=3, action_id=418, config_ok=True)

    def test_expected_seq_mismatch_returns_none(self) -> None:
        assert parse_hr61_write_ack(_FRAME_3_ACK_418_OK, expected_seq=99) is None

    def test_expected_seq_missing_in_frame_returns_none(self) -> None:
        frame = _build_ack_frame(seq=None, action_id=391, config_ok=1)
        assert parse_hr61_write_ack(frame, expected_seq=7) is None
        assert parse_hr61_write_ack(frame, expected_seq=None) == SmartPanel40WriteAck(
            seq=None, action_id=391, config_ok=True
        )

    def test_config_ok_zero_or_omitted_decodes_false(self) -> None:
        frame_zero = _build_ack_frame(seq=10, action_id=391, config_ok=0)
        frame_omitted = _build_ack_frame(seq=10, action_id=391, config_ok=None)
        assert parse_hr61_write_ack(
            frame_zero, expected_seq=10
        ) == SmartPanel40WriteAck(seq=10, action_id=391, config_ok=False)
        assert parse_hr61_write_ack(
            frame_omitted, expected_seq=10
        ) == SmartPanel40WriteAck(seq=10, action_id=391, config_ok=False)

    def test_rejects_encrypted_or_non_ack_or_wrong_cmd(self) -> None:
        assert (
            parse_hr61_write_ack(_build_ack_frame(enc_type=1, seq=3), expected_seq=3)
            is None
        )
        assert (
            parse_hr61_write_ack(_build_ack_frame(is_ack=0, seq=3), expected_seq=3)
            is None
        )
        assert (
            parse_hr61_write_ack(_build_ack_frame(is_ack=None, seq=3), expected_seq=3)
            is None
        )
        assert (
            parse_hr61_write_ack(
                _build_ack_frame(cmd_id=CMD_ID_CONFIG_WRITE, seq=3), expected_seq=3
            )
            is None
        )
        assert parse_hr61_write_ack(b"\xff\xff\xff", expected_seq=3) is None
