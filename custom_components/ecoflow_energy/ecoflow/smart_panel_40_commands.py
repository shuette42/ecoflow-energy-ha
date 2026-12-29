"""SET command builder and ack parser for the OCEAN Smart Electrical Panel 40 (HR61).

Single-pole and two-pole circuit relays are controlled with a binary
ConfigWrite frame (cmd_func 254, cmd_id 17) carrying one or two
``LoadChCtrlSet`` submessages on fields ``386 + channel`` (channels 1..40),
with inner field 1 set to ``1`` (ON) or ``2`` (OFF) and field 2 omitted.

The panel replies on ``/set_reply`` with a ``ConfigWriteAck`` frame
(cmd_func 254, cmd_id 18, ``is_ack = 1``) echoing the sequence number,
the written field number in ``action_id`` (field 1), and ``config_ok = 1``
(field 2) when accepted.

This module uses its own envelope builder instead of sharing the Delta 3
``ConfigWrite`` helper because observed HR61 writes use ``dest = 11``,
``product_id = 95``, ``version = 4``, ``payload_ver = 1``, ``from = "Android"``,
and the device serial in fields 25, 26, and 27, while omitting ``d_dest``,
``enc_type``, and ``check_type``.
"""

from __future__ import annotations

import time
from collections.abc import Sequence
from typing import NamedTuple

from .delta3_commands import _read_varint_field
from .parsers.smart_panel_40_proto import CIRCUIT_COUNT
from .proto.decoder import decode_header_message
from .proto_encoding import encode_field_bytes, encode_field_varint

CMD_FUNC_PROPERTY = 254
CMD_ID_CONFIG_WRITE = 17
CMD_ID_CONFIG_WRITE_ACK = 18

SRC_APP = 32
DEST_PANEL = 11
PRODUCT_ID_HR61 = 95

LOAD_CH_CTRL_BASE_FIELD = 386
CTRL_ENABLE_ON = 1
CTRL_ENABLE_OFF = 2

_CTRL_ENABLE_FIELD = 1
_ACK_ACTION_ID_FIELD = 1
_ACK_CONFIG_OK_FIELD = 2


class SmartPanel40WriteAck(NamedTuple):
    """Decoded HR61 ConfigWriteAck (254/18)."""

    seq: int | None
    action_id: int | None
    config_ok: bool


def _validate_channels(channels: Sequence[int]) -> list[int]:
    """Validate 1 or 2 distinct circuit channel numbers in 1..CIRCUIT_COUNT."""
    if not isinstance(channels, Sequence) or isinstance(channels, (str, bytes)):
        raise ValueError("channels must be a sequence of 1 or 2 circuit numbers")
    if not 1 <= len(channels) <= 2:
        raise ValueError(f"channels must contain 1 or 2 items, got {len(channels)}")
    seen: set[int] = set()
    validated: list[int] = []
    for ch in channels:
        if type(ch) is not int or not 1 <= ch <= CIRCUIT_COUNT:
            raise ValueError(
                f"circuit channel must be an int in 1..{CIRCUIT_COUNT}, got {ch!r}"
            )
        if ch in seen:
            raise ValueError(f"duplicate circuit channel: {ch}")
        seen.add(ch)
        validated.append(ch)
    validated.sort()
    return validated


def hr61_write_fields(channels: Sequence[int]) -> frozenset[int]:
    """Return the ConfigWrite field numbers (386 + channel) for ``channels``."""
    ordered = _validate_channels(channels)
    return frozenset(LOAD_CH_CTRL_BASE_FIELD + ch for ch in ordered)


def build_hr61_circuit_write_payload(
    channels: Sequence[int],
    turn_on: bool,
    device_sn: str,
    seq: int = 0,
) -> bytes:
    """Build an HR61 ConfigWrite (254/17) payload for 1 or 2 circuit channels.

    Channels are sorted ascending so two-pole writes emit the lower field
    number first. ``ctrl_mode`` (inner field 2) is always omitted.
    """
    if not isinstance(device_sn, str) or not device_sn:
        raise ValueError("device_sn must be a non-empty ASCII string")
    try:
        serial = device_sn.encode("ascii")
    except UnicodeEncodeError as err:
        raise ValueError("device_sn must be pure ASCII") from err

    if type(turn_on) is not bool:
        raise ValueError(f"turn_on must be a bool, got {type(turn_on).__name__}")

    if type(seq) is not int or seq < 0:
        raise ValueError(f"seq must be a non-negative int, got {seq!r}")

    ordered = _validate_channels(channels)
    enable_val = CTRL_ENABLE_ON if turn_on else CTRL_ENABLE_OFF

    pdata_buf = bytearray()
    for ch in ordered:
        inner = encode_field_varint(_CTRL_ENABLE_FIELD, enable_val)
        pdata_buf.extend(encode_field_bytes(LOAD_CH_CTRL_BASE_FIELD + ch, inner))
    pdata = bytes(pdata_buf)

    if seq == 0:
        seq = (int(time.time() * 1000) & 0x7FFFFFFF) or 1

    header = bytearray()
    header.extend(encode_field_bytes(1, pdata))
    header.extend(encode_field_varint(2, SRC_APP))
    header.extend(encode_field_varint(3, DEST_PANEL))
    header.extend(encode_field_varint(4, 1))
    header.extend(encode_field_varint(8, CMD_FUNC_PROPERTY))
    header.extend(encode_field_varint(9, CMD_ID_CONFIG_WRITE))
    header.extend(encode_field_varint(10, len(pdata)))
    header.extend(encode_field_varint(11, 1))
    header.extend(encode_field_varint(14, seq))
    header.extend(encode_field_varint(15, PRODUCT_ID_HR61))
    header.extend(encode_field_varint(16, 4))
    header.extend(encode_field_varint(17, 1))
    header.extend(encode_field_bytes(23, b"Android"))
    header.extend(encode_field_bytes(25, serial))
    header.extend(encode_field_bytes(26, serial))
    header.extend(encode_field_bytes(27, serial))
    return encode_field_bytes(1, bytes(header))


def parse_hr61_write_ack(
    payload: bytes, *, expected_seq: int | None = None
) -> SmartPanel40WriteAck | None:
    """Decode an HR61 ConfigWriteAck (254/18) frame, or return None.

    Requires ``cmd_func == 254``, ``cmd_id == 18``, ``is_ack == 1``, and no
    payload encryption (``enc_type`` absent or 0). When ``expected_seq`` is
    provided, only a header whose ``seq`` equals ``expected_seq`` matches.
    """
    try:
        headers, _ = decode_header_message(payload)
    except Exception:  # noqa: BLE001 - malformed frames must not break MQTT ingest
        return None

    for header in headers:
        if (
            header.get("cmd_func") != CMD_FUNC_PROPERTY
            or header.get("cmd_id") != CMD_ID_CONFIG_WRITE_ACK
            or header.get("is_ack") != 1
        ):
            continue
        if header.get("enc_type"):
            continue
        raw_seq = header.get("seq")
        echoed_seq = raw_seq if type(raw_seq) is int else None
        if expected_seq is not None and echoed_seq != expected_seq:
            continue
        try:
            pdata = bytes.fromhex(header.get("pdata") or "")
        except (TypeError, ValueError):
            continue
        action_id = _read_varint_field(pdata, _ACK_ACTION_ID_FIELD)
        config_ok = _read_varint_field(pdata, _ACK_CONFIG_OK_FIELD) == 1
        return SmartPanel40WriteAck(
            seq=echoed_seq,
            action_id=action_id,
            config_ok=config_ok,
        )
    return None
