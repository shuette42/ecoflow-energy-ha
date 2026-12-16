"""Tests for the shared raw-frame capture helpers."""

import contextlib
import json
import random
import re
import signal
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from ecoflow_energy.const import (
    RAW_FRAME_BUNDLE_HARD_CAP,
    RAW_FRAME_BUNDLE_MAX_BYTES,
    RAW_FRAME_LOG_KEYS_MAX,
    RAW_FRAME_MAX_BYTES,
    RAW_FRAME_PER_KEY_MAX,
    RAW_FRAME_WINDOW_KEYS_MAX,
    RAW_FRAME_WINDOW_WRITE_RESERVE,
)
from ecoflow_energy.ecoflow import frame_capture
from ecoflow_energy.ecoflow.frame_capture import (
    _ANCHOR_DEPTH,
    _COORDINATE_PAIR,
    _KEYS_SEEN_MAX,
    _MAC_RUN,
    _SERIAL_RUN,
    WRITE_CLASS_RESERVE,
    TypedFrameBuffer,
    _anchored_string_fields,
    _delimited_fields,
    _delimited_spans_by_message,
    _encrypted_regions,
    _lan_address_fields,
    _mask_anchored_strings,
    _plain_passes,
    _slot,
    _xor,
    build_frame_entry,
    decode_cmd_headers,
    frame_budget,
    frame_key,
    is_proto_frame,
    sanitize_frame,
    write_frame_readings,
)
from ecoflow_energy.ecoflow.parsers.stream_proto import (
    _iter_fields,
    parse_stream_proto_message,
)
from ecoflow_energy.ecoflow.proto.decoder import (
    _read_varint,
    decode_header_message,
)
from ecoflow_energy.ecoflow.proto.ecocharge_pb2 import (
    HeaderMessage,
    JTS1BpStaReport,
)
from ecoflow_energy.ecoflow.proto_encoding import (
    encode_field_bytes,
    encode_field_varint,
    encode_varint,
)
from google.protobuf.internal.decoder import _DecodeVarint

# Frame timestamps are wall clock. Tests offset from a fixed epoch instead of
# starting at zero, so they exercise the same value range the capture sees.
_T0 = 1_785_000_000.0

# The six commands a STREAM AC 5000 bundles into one get_reply, in the order
# the reporter captures show them.
_ES22_BUNDLE = ((32, 50), (254, 39), (254, 40), (53, 77), (50, 2), (32, 2))


def _header(cmd_func: int, cmd_id: int, pdata: bytes) -> bytes:
    """Build one repeated-header entry of a protobuf frame."""
    header = bytearray()
    header.extend(encode_field_bytes(1, pdata))
    header.extend(encode_field_varint(8, cmd_func))
    header.extend(encode_field_varint(9, cmd_id))
    return encode_field_bytes(1, bytes(header))


def _frame_of(total: int, *commands: tuple[int, int]) -> bytes:
    """Build a decodable frame of exactly `total` bytes.

    Padding goes into the last message's payload rather than after the last
    header, because a trailing run of filler is not a valid tag and the whole
    frame would stop decoding - which would test the wrong thing.
    """
    prefix = b"".join(_header(func, ident, bytes(160)) for func, ident in commands[:-1])
    func, ident = commands[-1]
    for pad in range(total):
        frame = prefix + _header(func, ident, bytes(pad))
        if len(frame) == total:
            return frame
    raise AssertionError(f"no frame of exactly {total} B for {commands}")


def _entry(offset: float, **extra: Any) -> dict[str, Any]:
    """Build a stored frame `offset` seconds into the recording.

    Timestamps are supplied by the test, never read from a clock, so the
    span assertions below mean the same thing on every machine.
    """
    return {"ts": _T0 + offset, "topic": "property", "format": "proto", **extra}


@contextmanager
def _must_finish_within(seconds: int) -> Iterator[None]:
    """Fail instead of hanging forever.

    The defect these guard against is a loop that never terminates, so an
    assertion cannot express it: without a deadline the test run itself
    would hang and CI would time out with no clue which test did it.
    """

    def _expired(signum: int, frame: Any) -> None:
        raise AssertionError(f"did not finish within {seconds}s")

    previous = signal.signal(signal.SIGALRM, _expired)
    signal.alarm(seconds)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


def _enc_header(
    cmd_func: int,
    cmd_id: int,
    *,
    pdata_plain: bytes | None,
    enc_type: int | None = 1,
    seq: int | None = 7,
    prefix: bytes = b"",
) -> bytes:
    """Build one repeated-header entry with `pdata` XOR-masked as a device does.

    Mirrors `_header` above, adding `enc_type` (field 6) and `seq` (field 14).
    `pdata_plain` is XOR-ed with `seq & 0xFF` before being written into the
    frame, but only when `enc_type == 1` - a device never masks a header it
    did not flag, and a header carrying no `seq` has no key to mask with
    either, so the stored bytes are the plaintext unchanged in both cases.

    `prefix` is raw bytes written before `enc_type`, for a test that needs
    control over what sits ahead of the header's own fields - a real device
    never sends this, `_header_fields` walks straight past whatever bytes
    it turns out to be.
    """
    header = bytearray()
    header.extend(prefix)
    if enc_type is not None:
        header.extend(encode_field_varint(6, enc_type))
    header.extend(encode_field_varint(8, cmd_func))
    header.extend(encode_field_varint(9, cmd_id))
    if seq is not None:
        header.extend(encode_field_varint(14, seq))
    if pdata_plain is not None:
        # pdata goes last: the frame's other fields all encode as tag bytes
        # or small varints, none of which are alphanumeric ASCII on their
        # own - but a *serial-shaped* ciphertext run has no upper bound
        # either, so an alphanumeric tag byte placed right after it would
        # silently extend the match past the field it belongs to. Emitting
        # pdata last means nothing but the end of the header (or the end of
        # the frame) ever follows it.
        key = (seq & 0xFF) if (enc_type == 1 and seq is not None) else 0
        header.extend(encode_field_bytes(1, bytes(b ^ key for b in pdata_plain)))
    return encode_field_bytes(1, bytes(header))


def _decode_first_header(frame: bytes) -> dict[str, Any]:
    """Decode and return the first header submessage of a frame."""
    from ecoflow_energy.ecoflow.proto.decoder import decode_header_message

    headers, _ = decode_header_message(frame)
    return headers[0]


def _unmask_pdata(header: dict[str, Any]) -> bytes:
    """Undo the device's XOR mask on a decoded header's `pdata` field."""
    key = header.get("seq", 0) & 0xFF
    return bytes(b ^ key for b in bytes.fromhex(header["pdata"]))


_CASE_E_SERIAL = b"C376TESTPLAIN001"


def _case_e_frame(key: int) -> bytes:
    """Build a frame whose header declares a key but sends its data plain.

    `enc_type` is 1 and `seq` carries `key`, yet `pdata` is not masked: a
    serial followed by sixteen bytes that spell `A` once the key is applied.
    The plain passes mask the serial on the wire. Under the key the sixteen
    bytes read as a serial-shaped run, so the plaintext pass finds something
    of its own to change, and the region is rebuilt rather than left alone.
    """
    header = bytearray()
    header.extend(encode_field_varint(6, 1))  # enc_type = XOR, declared
    header.extend(encode_field_varint(14, key))  # seq
    header.extend(
        encode_field_bytes(1, _CASE_E_SERIAL + bytes([ord("A") ^ key]) * 16)
    )  # pdata NOT masked
    return encode_field_bytes(1, bytes(header))


def _serial_pieces(serial: bytes) -> list[bytes]:
    """Every 12-character piece of a serial, the shortest a reader could use."""
    return [serial[start : start + 12] for start in range(len(serial) - 11)]


class TestSanitizeFrame:
    def test_serial_is_replaced_by_equal_length_filler(self) -> None:
        """Byte offsets must survive masking, a field analysis depends on them."""
        sn = "RE11TEST00000001"
        payload = b"\x0a\x10" + sn.encode() + b"\x12\x04data"

        result = sanitize_frame(payload, [sn])

        assert sn.encode() not in result
        assert len(result) == len(payload)
        assert b"X" * len(sn) in result

    def test_case_variants_are_caught(self) -> None:
        sn = "Re11Test00000001"
        payload = b"\x0a" + sn.lower().encode() + sn.upper().encode()

        result = sanitize_frame(payload, [sn])

        assert sn.lower().encode() not in result
        assert sn.upper().encode() not in result

    def test_user_id_is_masked_too(self) -> None:
        payload = b"\x0a user12345 payload"

        result = sanitize_frame(payload, ["", "user12345"])

        assert b"user12345" not in result

    def test_empty_secret_is_ignored(self) -> None:
        payload = b"\x0a\x01\x02"

        assert sanitize_frame(payload, ["", ""]) == payload

    def test_unnamed_serials_are_masked_by_shape(self) -> None:
        """A frame carries serials the caller never knew about.

        Battery packs and attached accessories bring their own serials, and
        the coordinator can only name the device serial and the account id.
        Publishing a dump would otherwise expose them.
        """
        device_sn = "HJ31TEST00000001"
        pack_sn = "BP5000TEST000001"
        payload = b"\x0a\x10" + device_sn.encode() + b"\x12\x10" + pack_sn.encode()

        result = sanitize_frame(payload, [device_sn])

        assert device_sn.encode() not in result
        assert pack_sn.encode() not in result
        assert len(result) == len(payload)

    def test_masking_preserves_byte_offsets(self) -> None:
        """Both passes replace by length, so the frame layout is unchanged."""
        payload = b"\x0a\x10" + b"HJ31TEST00000001" + b"\x18\x2a"

        result = sanitize_frame(payload, ["HJ31TEST00000001"])

        assert result.startswith(b"\x0a\x10")
        assert result.endswith(b"\x18\x2a")
        assert len(result) == len(payload)

    def test_short_alphanumeric_runs_survive(self) -> None:
        """Over-masking would destroy the payload this capture exists for."""
        payload = b"\x0a\x04ABC1\x12\x02OK"

        assert sanitize_frame(payload, []) == payload


class TestDelimitedIdentifierMasking:
    """The third pass: identifiers too short for the shape pass to risk.

    A run of 12 upper-case alphanumerics turns up in ordinary binary, so a
    free-running pattern that short would corrupt frames instead of cleaning
    them. Protobuf supplies the boundary: a length-delimited field says how
    many bytes it holds, so the whole value can be tested rather than a run
    inside it.

    The vectors below are the real thing. A STREAM AC 5000 carries a
    12-character identifier this way in every frame it sends, and it reached
    a public issue attachment because the serial pass never matched it.
    """

    # The exact bytes the device sends, identifier replaced: tag for field 2
    # with wire type 2, length 12, then the value.
    REAL_SHAPE = b"\x08\x03\x12\x0cAABBCCDDEEFF\x1d\xfa\x7e\xe2\x41"

    def test_the_identifier_the_serial_pass_missed_is_masked(self) -> None:
        result = sanitize_frame(self.REAL_SHAPE, [])

        assert b"AABBCCDDEEFF" not in result
        assert result == b"\x08\x03\x12\x0cXXXXXXXXXXXX\x1d\xfa\x7e\xe2\x41"

    def test_the_serial_pass_alone_would_have_missed_it(self) -> None:
        """The control for the line above: without this pass, nothing fires.

        Twelve characters sit below the 15 the shape pattern requires, so a
        test asserting the identifier is gone proves nothing unless the old
        behaviour is pinned as well.
        """
        from ecoflow_energy.ecoflow.frame_capture import _SERIAL_RUN

        assert _SERIAL_RUN.search(b"AABBCCDDEEFF") is None

    def test_the_bytes_around_it_are_untouched(self) -> None:
        result = sanitize_frame(self.REAL_SHAPE, [])

        assert result.startswith(b"\x08\x03\x12\x0c")
        assert result.endswith(b"\x1d\xfa\x7e\xe2\x41")
        assert len(result) == len(self.REAL_SHAPE)

    def test_a_field_below_the_floor_survives(self) -> None:
        """Under 12 characters a field stops being an identifier.

        Model names and status words live there, and they are what a capture
        is read for.
        """
        payload = b"\x12\x0bSHORTID1234"

        assert sanitize_frame(payload, []) == payload

    def test_a_value_that_is_not_all_identifier_characters_survives(self) -> None:
        """One lower-case letter is enough to say this is not an identifier."""
        payload = b"\x12\x0cMODEL name12"

        assert sanitize_frame(payload, []) == payload

    def test_a_length_running_past_the_frame_is_ignored(self) -> None:
        """A truncated frame must not be read past its end.

        Frames are cut to a byte budget before they are stored, so a field
        announcing more than remains is the normal case at the cut, not a
        malformed device.
        """
        payload = b"\x12\x20AABBCCDDEEFF"

        assert sanitize_frame(payload, []) == payload

    def test_a_varint_field_is_not_read_as_a_length(self) -> None:
        """Only wire type 2 announces a length. The others must be skipped."""
        payload = b"\x08\x0cAABBCCDDEEFF"

        assert sanitize_frame(payload, []) == payload

    def test_two_identifiers_in_one_frame_both_go(self) -> None:
        payload = b"\x12\x0cAABBCCDDEEFF\x1a\x0c112233445566"

        result = sanitize_frame(payload, [])

        assert b"AABBCCDDEEFF" not in result
        assert b"112233445566" not in result
        assert len(result) == len(payload)

    def test_a_serial_sized_value_is_still_masked_once(self) -> None:
        """The passes overlap on a 16-character serial. That is fine as long
        as the result is a run of filler and not a run of filler masked
        again into something shorter.
        """
        payload = b"\x12\x10HJ31TEST00000001"

        result = sanitize_frame(payload, [])

        assert result == b"\x12\x10" + b"X" * 16


class TestAnchoredStringMasking:
    """The seventh pass: a neighbour's name and short id, masked by position.

    Neither the delimited pass nor any shape pattern above it can see these
    values on their own - the id is eight hex characters, under `_IDENT_MIN`,
    and the name mixes a lower-case run with an underscore, outside every
    alphabet above. The serial beside them is the boundary: within one
    protobuf message, a whole field that is serial-shaped anchors every
    other whole field of eight or more identifier-shaped characters
    (PLAN-133, ADR-025).
    """

    SN = "HJ31TESTBAM40TX5"
    FIELD2 = b"A1B2C3D4"
    FIELD5 = b"Ecoflow_1234"

    @staticmethod
    def _wrap(depth: int, payload: bytes) -> bytes:
        """Nest `payload` `depth` delimited levels deep in field 1.

        Matches how far `_delimited_spans_by_message` must descend before it
        reads `payload` as a message of its own.
        """
        for _ in range(depth):
            payload = encode_field_bytes(1, payload)
        return payload

    @classmethod
    def _record(
        cls,
        *,
        field2: bytes | None = FIELD2,
        field3: bytes | None = None,
        field5: bytes | None = FIELD5,
    ) -> bytes:
        """One record: a sequence number, then the fields under test."""
        out = encode_field_varint(1, 1)
        if field2 is not None:
            out += encode_field_bytes(2, field2)
        if field3 is not None:
            out += encode_field_bytes(3, field3)
        if field5 is not None:
            out += encode_field_bytes(5, field5)
        return out

    @classmethod
    def _depth3_frame(cls, **field_kwargs: bytes | None) -> bytes:
        """A record wrapped 3 delimited levels down: frame, header, pdata."""
        record = cls._record(field3=cls.SN.encode(), **field_kwargs)
        return cls._wrap(3, record)

    def test_the_record_the_other_passes_missed_is_masked(self) -> None:
        frame = self._depth3_frame()
        field2_offset = frame.index(self.FIELD2)
        field5_offset = frame.index(self.FIELD5)

        result = sanitize_frame(frame, [])

        assert self.FIELD2 not in result
        assert self.FIELD5 not in result
        assert result[field2_offset : field2_offset + len(self.FIELD2)] == (
            b"X" * len(self.FIELD2)
        )
        assert result[field5_offset : field5_offset + len(self.FIELD5)] == (
            b"X" * len(self.FIELD5)
        )

    def test_the_earlier_passes_alone_leave_both_values(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The control: without this pass, neither value is touched."""
        import ecoflow_energy.ecoflow.frame_capture as frame_capture_module

        monkeypatch.setattr(frame_capture_module, "_mask_anchored_strings", lambda p: p)
        frame = self._depth3_frame()

        result = sanitize_frame(frame, [])

        assert b"X" * len(self.SN) in result
        assert self.FIELD2 in result
        assert self.FIELD5 in result

    def test_the_eight_character_hex_id_is_masked(self) -> None:
        frame = self._depth3_frame(field5=None)
        offset = frame.index(self.FIELD2)

        result = sanitize_frame(frame, [])

        assert self.FIELD2 not in result
        assert result[offset : offset + 8] == b"X" * 8

    def test_the_name_with_an_underscore_is_masked(self) -> None:
        frame = self._depth3_frame(field2=None)
        offset = frame.index(self.FIELD5)

        result = sanitize_frame(frame, [])

        assert self.FIELD5 not in result
        assert result[offset : offset + 12] == b"X" * 12

    def test_a_string_without_a_serial_beside_it_survives(self) -> None:
        """`123` is not serial-shaped, so the message has no anchor at all."""
        record = encode_field_varint(1, 1)
        record += encode_field_bytes(2, self.FIELD2)
        record += encode_field_bytes(3, b"123")
        record += encode_field_bytes(7, b"plug_and_play")
        frame = self._wrap(3, record)

        assert sanitize_frame(frame, []) == frame

    def test_a_sibling_outside_the_shape_survives(self) -> None:
        """Under the floor, and outside the alphabet, in the same message.

        The serial goes last: right after its raw run, `_SERIAL_RUN` (an
        earlier, free-running pass) would otherwise swallow the very next
        tag byte too, whenever that byte happens to also read as
        `[A-Z0-9]` - corrupting the field this test means to check.
        """
        record = encode_field_varint(1, 1)
        record += encode_field_bytes(6, b"android")
        record += encode_field_bytes(8, b"V0.0.0")
        record += encode_field_bytes(3, self.SN.encode())
        frame = self._wrap(3, record)

        result = sanitize_frame(frame, [])

        assert b"android" in result
        assert b"V0.0.0" in result

    def test_a_serial_already_masked_is_still_the_anchor(self) -> None:
        """A serial `_SERIAL_RUN` already turned into filler still matches."""
        record = self._record(field3=b"X" * len(self.SN))
        frame = self._wrap(3, record)

        result = _mask_anchored_strings(frame)

        assert self.FIELD2 not in result
        assert self.FIELD5 not in result

    def test_a_name_after_the_serial_with_an_alphanumeric_tag_is_masked(self) -> None:
        """Field 8 follows the serial with the tag byte `B`, which is in
        `[A-Z0-9]`: the free-running serial pass would swallow that tag and
        blind the walk to the rest of the message. The anchored pass runs
        before it for exactly this case. Red when the pass moves back behind
        `_SERIAL_RUN`.
        """
        record = (
            encode_field_varint(1, 1)
            + encode_field_bytes(3, self.SN.encode())
            + encode_field_bytes(8, self.FIELD5)
        )
        frame = self._wrap(3, record)

        result = sanitize_frame(frame, [])

        assert self.FIELD5 not in result
        at = frame.index(self.FIELD5)
        assert result[at : at + len(self.FIELD5)] == b"X" * len(self.FIELD5)
        assert self.SN.encode() not in result

    def test_a_dotted_or_slashed_sibling_of_eight_characters_survives(self) -> None:
        """The alphabet is the boundary for these, not the floor: both are
        long enough to be candidates and are kept only because `.` and `/`
        are outside `[A-Za-z0-9_-]`. Red when either character joins it.
        """
        record = (
            encode_field_varint(1, 1)
            + encode_field_bytes(2, b"V1.0.1.2")
            + encode_field_bytes(3, self.SN.encode())
            + encode_field_bytes(4, b"Asia/Tokyo")
        )
        frame = self._wrap(3, record)

        result = _mask_anchored_strings(frame)

        assert result == frame

    def test_the_anchor_itself_is_not_a_candidate(self) -> None:
        """A serial matches the candidate shape too, and is left to the
        serial pass: the anchored pass never touches it, so two serials in
        one message anchor each other and both survive this pass intact.
        Red when the anchor exclusion is dropped.
        """
        other = "HJ31OTHERPACK001"
        record = (
            encode_field_varint(1, 1)
            + encode_field_bytes(2, self.FIELD2)
            + encode_field_bytes(3, self.SN.encode())
            + encode_field_bytes(4, other.encode())
        )
        frame = self._wrap(3, record)

        result = _mask_anchored_strings(frame)

        assert self.SN.encode() in result
        assert other.encode() in result
        assert self.FIELD2 not in result

    def test_the_anchor_does_not_reach_across_messages(self) -> None:
        anchored = self._record(field2=None, field3=self.SN.encode())
        unanchored = encode_field_varint(1, 2) + encode_field_bytes(2, b"Guest_Network")
        pdata = encode_field_bytes(9, anchored) + encode_field_bytes(10, unanchored)
        frame = self._wrap(2, pdata)

        result = sanitize_frame(frame, [])

        assert self.FIELD5 not in result
        assert b"Guest_Network" in result

    def test_masking_preserves_length_and_the_bytes_around_it(self) -> None:
        """Isolate the pass: `sanitize_frame` would also mask the serial
        between the two spans through the free-running shape pass, which
        would make the "everything else is untouched" claim false for the
        wrong reason.
        """
        frame = self._depth3_frame()
        field2_offset = frame.index(self.FIELD2)
        field5_offset = frame.index(self.FIELD5)

        result = _mask_anchored_strings(frame)

        assert len(result) == len(frame)
        assert result[:field2_offset] == frame[:field2_offset]
        between_start = field2_offset + len(self.FIELD2)
        assert result[between_start:field5_offset] == frame[between_start:field5_offset]
        after_start = field5_offset + len(self.FIELD5)
        assert result[after_start:] == frame[after_start:]

    def test_a_truncated_frame_comes_out_no_worse(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # (a) cut inside the record itself: no exception, and whatever the
        # six earlier passes already masked must not be undone.
        frame = self._depth3_frame()
        cut = frame[:-4]

        result = sanitize_frame(cut, [])
        assert result == _plain_passes(cut, [])

        import ecoflow_energy.ecoflow.frame_capture as frame_capture_module

        monkeypatch.setattr(frame_capture_module, "_mask_anchored_strings", lambda p: p)
        six_passes_only = sanitize_frame(cut, [])
        for index, byte in enumerate(six_passes_only):
            if byte == ord("X"):
                assert result[index] == ord("X")
        monkeypatch.undo()

        # (b) a two-header frame whose second header is cut short: the
        # intact first header's record is still masked. The second header
        # uses different values so the assertions below can only pass if
        # they came from the intact first one.
        header1 = self._wrap(3, self._record(field3=self.SN.encode()))
        header2 = self._wrap(
            3,
            self._record(
                field2=b"AABBCCDD", field3=self.SN.encode(), field5=b"Other_0001"
            ),
        )[:-6]
        two_header_frame = header1 + header2

        result2 = sanitize_frame(two_header_frame, [])

        assert self.FIELD5 not in result2
        assert self.FIELD2 not in result2

    def test_a_record_at_the_depth_cap_is_masked_and_one_below_is_not(self) -> None:
        """Isolate the pass itself: `sanitize_frame` would still mask the
        serial at any depth through the free-running shape pass, which would
        hide whether the anchored pass reached the record at all.
        """
        record = self._record(field3=self.SN.encode())
        at_cap = self._wrap(_ANCHOR_DEPTH, record)
        below_cap = self._wrap(_ANCHOR_DEPTH + 1, record)

        result_at_cap = _mask_anchored_strings(at_cap)
        result_below_cap = _mask_anchored_strings(below_cap)

        assert self.FIELD5 not in result_at_cap
        assert result_below_cap == below_cap
        # The cap is the depth the collateral was measured at (ADR-025
        # decision 3), so moving it is a measurement, not an edit. Pinned
        # here because the two assertions above move with the constant.
        assert _ANCHOR_DEPTH == 6


class TestUUIDMasking:
    """`_UUID_RUN`, shipped in #348 without a unit test of its own.

    A UUID is lower case and hyphenated, so no pass around it can see one:
    `_SERIAL_RUN` needs upper case, the delimited pass needs a whole
    alphanumeric field, and the joined-hex pass needs a serial behind it.
    Its own shape is the boundary, found 2026-09-04 in a reporter's
    diagnostics download for #234.
    """

    UUID = b"a2e0d4a0-8b4d-4e16-9e3b-fd5777dcb68b"

    def test_a_uuid_is_masked_by_shape(self) -> None:
        payload = b"\x7a\x24" + self.UUID

        result = sanitize_frame(payload, [])

        assert self.UUID not in result
        assert b"X" * len(self.UUID) in result

    def test_uuid_masking_preserves_length(self) -> None:
        payload = b"\x7a\x24" + self.UUID + b"\x10\x01"

        result = sanitize_frame(payload, [])

        assert len(result) == len(payload)
        assert result.startswith(b"\x7a\x24")
        assert result.endswith(b"\x10\x01")


class TestJoinedHexRunMasking:
    """The fourth pass: a lower-case hex run a hyphen joins to a serial.

    No pass above it can see this value: it is lower case, so `_SERIAL_RUN`
    and the delimited pass both refuse it, and it has none of a UUID's
    hyphenated shape for `_UUID_RUN`. The field is not a whole
    length-delimited value either - the hyphen sits inside a longer string -
    so the delimited pass could not reach it under any alphabet. The serial
    half is the boundary: `_SERIAL_RUN` has already turned it into a run of
    `X`, which still satisfies `[A-Z0-9]{15,}`.

    The synthetic value below is the shape a reporter's diagnostics download
    for #234 carried, not the value itself - a run of digits and `ab`
    identifies nobody, the reporter's unit does.
    """

    SERIAL = b"HJ31TEST00000001"
    # Tag for a length-delimited field, length 29: 12 hex characters, a
    # hyphen, and a 16-character serial.
    REAL_SHAPE = b"\x22\x1d" + b"0123456789ab-" + SERIAL

    def test_a_hex_run_joined_to_a_serial_is_masked(self) -> None:
        result = sanitize_frame(self.REAL_SHAPE, [])

        assert b"0123456789ab" not in result
        assert result == b"\x22\x1d" + b"X" * 12 + b"-" + b"X" * 16

    def test_the_joined_run_keeps_its_hyphen_and_length(self) -> None:
        result = sanitize_frame(self.REAL_SHAPE, [])

        assert result.startswith(b"\x22\x1d")
        assert b"-" in result
        assert len(result) == len(self.REAL_SHAPE)

    def test_a_hex_run_without_a_serial_behind_it_stays(self) -> None:
        """The anchor: nothing serial-shaped follows, so the run must stay.

        Ordinary binary does not join a lower-case hex run to a serial by
        chance (0 hits in 1556 frames outside the download this was found
        in), which is what makes the anchor safe. A bare run earns no such
        guarantee and must be left alone.
        """
        payload = b"\x22\x0c" + b"0123456789ab"

        assert sanitize_frame(payload, []) == payload

    def test_a_hex_run_below_the_floor_before_a_serial_stays(self) -> None:
        """The width floor is 12, pinned rather than measured.

        No frame on file shows an identifier this short joined to a serial,
        so an eight-character hex run must stay untouched even with a serial
        right behind it - the serial itself is still masked, by
        `_SERIAL_RUN`, which is a different pass and not under test here.
        """
        payload = b"\x22\x19" + b"01234567-" + self.SERIAL

        result = sanitize_frame(payload, [])

        assert b"01234567-" in result
        assert self.SERIAL not in result

    def test_a_lower_case_run_outside_hex_is_not_masked(self) -> None:
        """The alphabet is hex, and widening it must fail a test here.

        A pattern of `[0-9a-z]` would still mask everything this class
        checks, so without this case a widening of the alphabet passes the
        suite unnoticed. Lower-case letters beyond `f` are ordinary text,
        not an identifier this device writes.
        """
        payload = b"\x22\x1d" + b"ghijklmnopqr-" + self.SERIAL

        result = sanitize_frame(payload, [])

        assert b"ghijklmnopqr" in result

    def test_a_hex_run_touching_a_serial_without_a_hyphen_stays(self) -> None:
        """The hyphen is part of the shape, not decoration.

        Making it optional would let the pattern reach into any byte string
        that happens to end in hex before a serial, which is the free-running
        behaviour the anchor exists to avoid.
        """
        payload = b"\x22\x1c" + b"0123456789ab" + self.SERIAL

        result = sanitize_frame(payload, [])

        assert b"0123456789ab" in result

    def test_the_anchor_needs_a_full_length_serial_behind_it(self) -> None:
        """The anchor floor is 15, the same one `_SERIAL_RUN` uses.

        Lowering it would make the pattern fire on shorter upper-case runs,
        which ordinary binary produces often enough that the narrow alphabet
        elsewhere in this module exists to avoid exactly that.
        """
        payload = b"\x22\x19" + b"0123456789ab-" + b"HJ31TEST0000"

        result = sanitize_frame(payload, [])

        assert b"0123456789ab" in result

    def test_a_run_longer_than_a_uuid_is_masked_whole(self) -> None:
        """No upper bound: a partial mask is worse than none.

        A capped run masks its tail and leaves its front standing, and a
        front of twelve or more characters is itself the shape the fixture
        gate refuses. Nothing on file carries a run this long; the case is
        pinned so a later edit cannot reintroduce the cap unnoticed.
        """
        long_run = b"0123456789ab" * 10  # 120 characters
        payload = b"\x22\x7f" + long_run + b"-" + self.SERIAL

        result = sanitize_frame(payload, [])

        assert result == b"\x22\x7f" + b"X" * 120 + b"-" + b"X" * 16

    def test_a_json_timestamp_is_not_an_identifier(self) -> None:
        """The anchor against the free-running variant that was rejected.

        A free-running `[0-9a-f]{12,}` would also match a 13-digit
        millisecond timestamp inside a JSON set frame - 29 distinct values
        across 27 frames in the local capture corpus. None of them is
        followed by a serial-shaped run, so the anchored pass must leave
        this alone.
        """
        payload = b'{"timestamp":1786556254405,"cmdFunc":50}'

        assert sanitize_frame(payload, []) == payload


class TestJoinedHexRunAnchor:
    """The left anchor makes the scan linear and masks the same bytes (#835)."""

    # The pattern as it was before the anchor, the reference of the
    # differential test below.
    OLD = re.compile(rb"[0-9a-f]{12,}(?=-[A-Z0-9]{15,})")
    SERIAL = b"HJ31TEST00000001"

    @staticmethod
    def _mask(pattern: "re.Pattern[bytes]", data: bytes) -> bytes:
        return pattern.sub(lambda m: b"X" * len(m.group()), data)

    def test_the_anchored_mask_equals_the_old_one_on_generated_inputs(self) -> None:
        rng = random.Random(835)
        hexdigits = b"0123456789abcdef"
        upper = b"ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
        masked = 0
        for _ in range(5000):
            parts: list[bytes] = []
            for _ in range(rng.randint(1, 6)):
                kind = rng.randrange(4)
                if kind == 0:
                    parts.append(
                        bytes(rng.choice(hexdigits) for _ in range(rng.randint(0, 40)))
                    )
                elif kind == 1:
                    parts.append(
                        b"-"
                        + bytes(rng.choice(upper) for _ in range(rng.randint(10, 20)))
                    )
                elif kind == 2:
                    parts.append(
                        bytes(rng.randrange(256) for _ in range(rng.randint(1, 6)))
                    )
                else:
                    parts.append(b"-")
            data = b"".join(parts)
            old = self._mask(self.OLD, data)
            assert self._mask(frame_capture._JOINED_HEX_RUN, data) == old
            masked += old != data
        # The control: the generator reaches inputs that are masked at all.
        assert masked > 100

    @pytest.mark.parametrize(
        ("prefix", "masked"),
        [
            pytest.param(b"0123456789ab", 12, id="twelve-lowercase-masked"),
            pytest.param(b"0123456789abcdef" * 2 + b"0123456789ab", 44, id="44-masked"),
            pytest.param(b"0123456789AB", 0, id="uppercase-stays"),
            pytest.param(b"0123456789a", 0, id="eleven-stays"),
        ],
    )
    def test_named_runs_before_a_serial(self, prefix: bytes, masked: int) -> None:
        result = sanitize_frame(prefix + b"-" + self.SERIAL, [])

        assert result == (
            b"X" * masked + prefix[masked:] + b"-" + b"X" * len(self.SERIAL)
        )

    def test_a_run_not_followed_by_a_serial_stays(self) -> None:
        payload = b"0123456789ab-" + self.SERIAL[:14]

        assert sanitize_frame(payload, []) == payload

    def test_a_long_run_is_scanned_in_linear_time(self) -> None:
        payload = b"a" * 20_000 + b"-"

        started = time.perf_counter()
        result = sanitize_frame(payload, [])
        elapsed = time.perf_counter() - started

        assert result == payload
        assert elapsed < 0.5


class TestTimeZoneMasking:
    """The city half of a time zone goes, the region stays.

    A Delta 3 reports the owner's time zone as an IANA name, and it reached a
    diagnostics file attached to a public issue while the serial beside it was
    masked. It is not an identifier, so neither of the passes before this one
    could see it: lower case and a slash sit outside the identifier alphabet
    on purpose.

    Dropping it whole would cost something real, though. The region says which
    side of the world a device is on, and that is what a schedule behaving
    oddly is read against. So the region is kept.
    """

    def test_the_city_is_masked_and_the_region_survives(self) -> None:
        payload = b"\xb2\x08\x0fEurope/Budapest\xb8\x08"

        result = sanitize_frame(payload, [])

        assert result == b"\xb2\x08\x0fEurope/XXXXXXXX\xb8\x08"

    def test_neither_earlier_pass_would_have_caught_it(self) -> None:
        """Control for the test above, so it cannot pass for a wrong reason."""
        from ecoflow_energy.ecoflow.frame_capture import (
            _SERIAL_RUN,
            _mask_delimited_identifiers,
        )

        zone = b"Europe/Budapest"

        assert _SERIAL_RUN.search(zone) is None
        assert _mask_delimited_identifiers(b"\x12\x0f" + zone) == b"\x12\x0f" + zone

    @pytest.mark.parametrize(
        ("zone", "expected"),
        [
            (b"America/Denver", b"America/XXXXXX"),
            (b"Asia/Kolkata", b"Asia/XXXXXXX"),
            (b"Australia/Sydney", b"Australia/XXXXXX"),
            # Three-part zones exist and the whole tail goes, not just the
            # first component: the country is the part being removed.
            (b"America/Argentina/Salta", b"America/XXXXXXXXXXXXXXX"),
        ],
    )
    def test_other_regions_are_handled_the_same(
        self, zone: bytes, expected: bytes
    ) -> None:
        assert sanitize_frame(zone, []) == expected

    @pytest.mark.parametrize(
        "payload", [b"MODEL/NAME", b"AC/DC", b"\x12\x03H/P", b"V1.0.1"]
    )
    def test_a_slash_is_not_enough_to_look_like_a_place(self, payload: bytes) -> None:
        """The region is matched against the real area names, not by shape.

        A pattern that took any capitalised word before a slash would start
        masking model names, which is what a capture is read for.
        """
        assert sanitize_frame(payload, []) == payload

    def test_masking_preserves_length(self) -> None:
        payload = b"\xb2\x08\x0fEurope/Budapest\xb8\x08"

        assert len(sanitize_frame(payload, [])) == len(payload)


class TestEncryptedRegionMasking:
    """The mask under the mask: a header can flag its own `pdata` XOR-ed.

    `enc_type == 1` on a header means that header's `pdata` (or, on a
    single-header frame with no `pdata`, the shared field-2 payload) is
    XOR-ed with the low byte of that same header's `seq`. None of the plain
    passes above can see a string once this sits on top of it, which is how
    36 serial numbers and 4 time zones reached the sanitized output
    unchanged before this fix (PLAN-128).

    Most fixtures below use `_KEY`, a key chosen high enough (0x99) that
    XOR-ing any printable ASCII byte with it lands outside every alphabet
    the plain passes look for - so the ciphertext itself never coincides
    with a shape one of those passes would touch on its own. That keeps
    each test isolated to the one property its name describes.
    `test_a_region_the_raw_pass_touched_is_read_from_the_original` picks the
    opposite kind of key on purpose - one whose ciphertext IS shaped like a
    serial - because that coincidence is exactly the case it exists to
    catch.
    """

    _KEY = 0x99

    def test_a_serial_under_the_mask_is_masked(self) -> None:
        plain = b"HJ31TESTMASK0001"
        frame = _enc_header(254, 39, pdata_plain=plain, seq=self._KEY)

        result = sanitize_frame(frame, [])

        header = _decode_first_header(result)
        assert _unmask_pdata(header) == b"X" * 16

    def test_the_frame_is_unchanged_outside_the_region(self) -> None:
        plain = b"HJ31TESTMASK0001"
        frame = _enc_header(254, 39, pdata_plain=plain, seq=self._KEY)
        region = _encrypted_regions(frame)[0]

        result = sanitize_frame(frame, [])

        assert result[: region.start] == frame[: region.start]
        assert result[region.end :] == frame[region.end :]

    def test_masking_under_the_mask_preserves_length(self) -> None:
        plain = b"HJ31TESTMASK0001"
        frame = _enc_header(254, 39, pdata_plain=plain, seq=self._KEY)

        assert len(sanitize_frame(frame, [])) == len(frame)

    def test_the_header_numbers_survive(self) -> None:
        plain = b"HJ31TESTMASK0001"
        frame = _enc_header(254, 39, pdata_plain=plain, enc_type=1, seq=self._KEY)

        before = _decode_first_header(frame)
        after = _decode_first_header(sanitize_frame(frame, []))

        for name in ("enc_type", "seq", "cmd_func", "cmd_id"):
            assert after[name] == before[name]

    def test_the_region_stays_masked(self) -> None:
        """A naive reader must still see ciphertext, not plaintext."""
        plain = b"HJ31TESTMASK0001"
        frame = _enc_header(254, 39, pdata_plain=plain, seq=self._KEY)

        result = sanitize_frame(frame, [])

        header = _decode_first_header(result)
        ciphertext = bytes.fromhex(header["pdata"])
        assert ciphertext == bytes(b ^ self._KEY for b in b"X" * 16)
        assert ciphertext != b"X" * 16

    def test_the_raw_pass_alone_would_have_missed_it(self) -> None:
        """The mutation control: without the region walk, nothing fires.

        `_plain_passes` alone runs over the whole frame including the
        encrypted region, and the serial's ciphertext is not any of the
        shapes it looks for - so it must survive byte for byte. Without
        this test, `test_a_serial_under_the_mask_is_masked` passing would
        prove nothing about the region walk at all.
        """
        plain = b"HJ31TESTMASK0001"
        frame = _enc_header(254, 39, pdata_plain=plain, seq=self._KEY)
        ciphertext = bytes(b ^ self._KEY for b in plain)

        raw_only = _plain_passes(frame, [])

        assert ciphertext in raw_only

    def test_a_time_zone_under_the_mask_is_masked(self) -> None:
        plain = b"Europe/Budapest"
        frame = _enc_header(254, 39, pdata_plain=plain, seq=self._KEY)

        result = sanitize_frame(frame, [])

        header = _decode_first_header(result)
        assert _unmask_pdata(header) == b"Europe/XXXXXXXX"

    def test_a_uuid_under_the_mask_is_masked(self) -> None:
        plain = b"a2e0d4a0-8b4d-4e16-9e3b-fd5777dcb68b"
        frame = _enc_header(254, 39, pdata_plain=plain, seq=self._KEY)

        result = sanitize_frame(frame, [])

        header = _decode_first_header(result)
        assert _unmask_pdata(header) == b"X" * len(plain)

    def test_a_delimited_identifier_under_the_mask_is_masked(self) -> None:
        plain = b"\x12\x0cAABBCCDDEEFF"
        frame = _enc_header(254, 39, pdata_plain=plain, seq=self._KEY)

        result = sanitize_frame(frame, [])

        header = _decode_first_header(result)
        assert _unmask_pdata(header) == b"\x12\x0c" + b"X" * 12

    def test_a_named_secret_under_the_mask_is_masked(self) -> None:
        """The account id, an example of a secret only `secrets` can see.

        `"a1b2c3d4e5"` is invisible to every shape-based pass - too short
        and mixed with digits for `_SERIAL_RUN`, no hyphens for `_UUID_RUN`
        or `_JOINED_HEX_RUN`, no region prefix for `_TIME_ZONE`, and mixed
        case rules out `_mask_delimited_identifiers`. A serial-shaped value
        here would pass whether or not `secrets` ever reached the region.
        """
        secret = "a1b2c3d4e5"
        plain = secret.encode()
        frame = _enc_header(254, 39, pdata_plain=plain, seq=self._KEY)

        result = sanitize_frame(frame, [secret])

        header = _decode_first_header(result)
        assert _unmask_pdata(header) == b"X" * len(secret)

    def test_a_header_without_a_seq_is_left_alone(self) -> None:
        """No `seq` means no key - the region must not be damaged.

        `_enc_header` stores `pdata_plain` unmasked when `seq` is absent
        (there is nothing to derive a key from), so the plaintext sits in
        the frame exactly as if the plain passes alone had run.
        """
        plain = b"HJ31TESTMASK0001"
        frame = _enc_header(254, 39, pdata_plain=plain, enc_type=1, seq=None)

        result = sanitize_frame(frame, [])

        assert result == _plain_passes(frame, [])

    def test_a_zero_key_region_is_still_masked(self) -> None:
        """`seq & 0xFF == 0`: the plaintext sits there unencrypted, and it
        is still masked - XOR by zero is a no-op, not a reason to skip.

        This assertion also holds with the region walk removed entirely: a
        key-0 region is plaintext before that walk ever runs, and the
        whole-frame `_SERIAL_RUN` pass finds it there on its own. The test
        exists to document the intent - `key is None` skips, `key == 0`
        does not - not to guard an outcome the region path alone produces.
        """
        plain = b"HJ31TESTMASK0001"
        seq = 256  # seq & 0xFF == 0

        frame = _enc_header(254, 39, pdata_plain=plain, seq=seq)

        result = sanitize_frame(frame, [])

        header = _decode_first_header(result)
        assert bytes.fromhex(header["pdata"]) == b"X" * 16

    def test_each_header_uses_its_own_seq(self) -> None:
        """A frame-wide key would mask at most one of these two headers."""
        header_a = _enc_header(254, 39, pdata_plain=b"HJ31TESTMASK0001", seq=self._KEY)
        header_b = _enc_header(
            254, 40, pdata_plain=b"HJ31TESTMASK0002", seq=self._KEY + 1
        )
        frame = header_a + header_b

        result = sanitize_frame(frame, [])

        from ecoflow_energy.ecoflow.proto.decoder import decode_header_message

        headers, _ = decode_header_message(result)
        assert len(headers) == 2
        assert _unmask_pdata(headers[0]) == b"X" * 16
        assert _unmask_pdata(headers[1]) == b"X" * 16

    def test_a_plain_header_is_not_treated_as_encrypted(self) -> None:
        """`enc_type=0`: the region walk must emit nothing for this header,
        and the serial - which was never actually encrypted - is still
        masked exactly once, by the plain pass over the whole frame.
        """
        plain = b"HJ31TESTMASK0001"
        frame = _enc_header(254, 39, pdata_plain=plain, enc_type=0, seq=self._KEY)

        result = sanitize_frame(frame, [])

        header = _decode_first_header(result)
        assert bytes.fromhex(header["pdata"]) == b"X" * 16

    def test_a_single_header_frame_masks_its_field_two_payload(self) -> None:
        """No `pdata`, `enc_type=1`, exactly one header: the shared
        field-2 payload is the analyzer-parity fallback region.
        """
        plain = b"HJ31TESTMASK0001"
        header = _enc_header(254, 39, pdata_plain=None, enc_type=1, seq=self._KEY)
        frame = header + encode_field_bytes(2, bytes(b ^ self._KEY for b in plain))

        result = sanitize_frame(frame, [])

        from ecoflow_energy.ecoflow.proto.decoder import decode_header_message

        _, payload = decode_header_message(result)
        assert bytes(b ^ self._KEY for b in payload) == b"X" * 16

    def test_a_multi_header_frame_does_not_claim_the_shared_payload(self) -> None:
        """Two headers sharing one field-2 payload: which one owns it is
        undecidable, so nothing about the payload is spliced at all.
        """
        header_a = _enc_header(254, 39, pdata_plain=None, enc_type=1, seq=self._KEY)
        header_b = _enc_header(254, 40, pdata_plain=None, enc_type=0, seq=self._KEY + 1)
        plain = b"HJ31TESTMASK0001"
        ciphertext = bytes(b ^ self._KEY for b in plain)
        frame = header_a + header_b + encode_field_bytes(2, ciphertext)

        result = sanitize_frame(frame, [])

        assert result == _plain_passes(frame, [])

    def test_a_truncated_frame_is_masked_at_least_as_well_as_before(self) -> None:
        """Cut mid-header: the region walk must give up cleanly rather than
        act on a span that runs past the end of the frame.
        """
        plain = b"HJ31TESTMASK0001"
        frame = _enc_header(254, 39, pdata_plain=plain, seq=self._KEY)
        truncated = frame[: len(frame) - 5]

        result = sanitize_frame(truncated, [])

        assert result == _plain_passes(truncated, [])

    def test_a_frame_that_does_not_parse_does_not_raise(self) -> None:
        for payload in (
            b"",
            b"\xff" * 20,
            b"\x0a",
            bytes(range(256)),
            b"\x08" + b"\xff" * 12,  # oversized varint
        ):
            sanitize_frame(payload, [])  # must not raise

    def test_a_region_the_raw_pass_touched_is_read_from_the_original(self) -> None:
        """The property: a region's ciphertext is always sliced from `payload`.

        The plaintext here is itself serial-shaped, and - by construction of
        this particular key - so is its ciphertext. The very first,
        whole-frame `_plain_passes` call therefore already replaces the
        ciphertext with `X` * 16 in `sanitized`, before the region loop ever
        runs. Slicing from `sanitized` at that point would XOR that `X` run
        instead of the real ciphertext, never reach the actual plaintext
        underneath, and re-splice a value the unmask below would not accept.
        """
        plain = b"HJDEFGKILMNPQRST"
        key = 3
        ciphertext = bytes(b ^ key for b in plain)
        assert re.fullmatch(rb"[A-Z0-9]{16}", ciphertext), (
            "fixture must look like a serial"
        )
        frame = _enc_header(254, 39, pdata_plain=plain, seq=key)

        result = sanitize_frame(frame, [])

        header = _decode_first_header(result)
        assert _unmask_pdata(header) == b"X" * 16

    def test_the_region_pass_leaves_an_untouched_region_alone(self) -> None:
        plain = b"no identifiers in here."
        frame = _enc_header(254, 39, pdata_plain=plain, seq=7)

        result = sanitize_frame(frame, [])

        header = _decode_first_header(result)
        assert _unmask_pdata(header) == plain

    def test_the_region_pass_does_not_overwrite_the_raw_pass_mask(self) -> None:
        """The "leave an unchanged region alone" short-circuit, pinned.

        The plaintext here has nothing any pass can mask - lowercase
        letters match none of them - but at key `0x20` its ciphertext
        happens to spell an upper-case run the whole-frame pass masks
        before the region walk ever starts (XOR-ing ASCII with `0x20`
        flips case, nothing more). Unmasking that region again recovers
        the same harmless plaintext, so the region pass finds nothing to
        change. Without the short-circuit it splices the *original*
        ciphertext back into that span regardless, undoing the mask the
        whole-frame pass had already written there. Plan decision 4 calls
        the combination of the two passes strictly additive; this is the
        case that additivity depends on.
        """
        plain = b"abcdefghijklmnop"
        key = 0x20
        ciphertext = bytes(b ^ key for b in plain)
        assert re.fullmatch(rb"[A-Z]{16}", ciphertext), "must mask under the raw pass"
        frame = _enc_header(254, 39, pdata_plain=plain, seq=key)

        result = sanitize_frame(frame, [])

        header = _decode_first_header(result)
        assert bytes.fromhex(header["pdata"]) == b"X" * 16

    def test_a_prefix_the_whole_frame_pass_masks_is_still_read_from_the_original(
        self,
    ) -> None:
        """The property: regions are walked from `payload`, not `sanitized`.

        An 18-byte identifier-shaped run placed before this header's own
        `enc_type` field is exactly what `_SERIAL_RUN` looks for on the
        whole frame - and being greedy, it also swallows the adjacent
        `enc_type` tag byte (`0x30`, itself `[A-Z0-9]`), leaving only the
        tag's *value* byte standing alone where a field boundary used to
        be. Walking that masked span as if it were the frame - the
        property this test pins - never lands on a byte pair that reads
        `enc_type == 1` again, so the header's real region would be walked
        straight past. Walking the pristine `payload` still finds it,
        which the two assertions below check separately: first that the
        walk itself diverges, then that `sanitize_frame` uses the walk that
        still finds the header.
        """
        prefix = b"PLPOQNY5B2NPSEJEJ6"
        plain = b"HJ31TESTMASK0001"
        frame = _enc_header(254, 39, pdata_plain=plain, seq=self._KEY, prefix=prefix)

        payload_regions = _encrypted_regions(frame)
        sanitized_regions = _encrypted_regions(_plain_passes(frame, []))
        assert payload_regions and not sanitized_regions, (
            payload_regions,
            sanitized_regions,
        )

        result = sanitize_frame(frame, [])

        header = _decode_first_header(result)
        assert _unmask_pdata(header) == b"X" * 16

    def test_an_anchored_record_under_the_mask_is_masked(self) -> None:
        """A neighbour's name beside a serial is masked under the XOR mask too.

        The seventh pass runs inside `_plain_passes`, so a region a header
        declares masked gets it by the same route as the six before it
        (ADR-025 decision 5). Red when the pass is called from
        `sanitize_frame` over the raw frame instead of from the helper.
        """
        record = (
            encode_field_varint(1, 1)
            + encode_field_bytes(2, b"A1B2C3D4")
            + encode_field_bytes(3, b"HJ31TESTBAM40TX5")
            + encode_field_bytes(5, b"Ecoflow_1234")
        )
        plain = encode_field_bytes(1, record)
        frame = _enc_header(2, 133, pdata_plain=plain, seq=self._KEY)

        result = sanitize_frame(frame, [])

        assert len(result) == len(frame)
        regions = _encrypted_regions(frame)
        assert len(regions) == 1 and regions[0].key == self._KEY, regions
        region = regions[0]
        unmasked = _xor(result[region.start : region.end], self._KEY)
        for value in (b"A1B2C3D4", b"HJ31TESTBAM40TX5", b"Ecoflow_1234"):
            assert value not in unmasked
            at = plain.index(value)
            assert unmasked[at : at + len(value)] == b"X" * len(value), value
        assert result[: region.start] == frame[: region.start]
        assert result[region.end :] == frame[region.end :]


class TestMaskingDoesNotCorruptRealFrames:
    """The guard the history of this mask asks for.

    `diagnostics.py` records an over-broad mask that came back with 25 of 25
    captured frames destroyed. A rule written against a synthetic payload
    cannot see that, because a synthetic payload has no readings to lose. So
    the check is run over every recorded frame this repo holds: mask it, parse
    both versions, and require every number to survive.
    """

    @staticmethod
    def _captures() -> list[tuple[str, bytes]]:
        import json
        from pathlib import Path

        found: list[tuple[str, bytes]] = []
        root = Path(__file__).parent / "fixtures"
        for path in sorted(root.rglob("*.json")):
            try:
                data = json.loads(path.read_text())
            except ValueError:  # pragma: no cover - not a frame fixture
                continue
            if not isinstance(data, dict):
                continue
            # A fixture holding exactly one frame stores it inline, keyed
            # `frame_hex` or `hex`, with no `frames` list around it -
            # `tests/fixtures/delta3/p231_status_frame.json` is this shape.
            frames = data.get("frames") or (
                [data] if data.get("frame_hex") or data.get("hex") else []
            )
            for frame in frames:
                raw = frame.get("hex") or frame.get("frame_hex")
                if raw:
                    found.append((path.name, bytes.fromhex(raw)))
        return found

    @staticmethod
    def _captures_with_family() -> list[tuple[str, str, bytes]]:
        """Every recorded frame, tagged with its fixture family directory.

        `test_no_header_field_changes_under_masking` needs the family so a
        broken decode that silently emptied one device's frames shows up as
        a family with a checked count of zero, rather than disappearing into
        one repo-wide total.
        """
        import json
        from pathlib import Path

        found: list[tuple[str, str, bytes]] = []
        root = Path(__file__).parent / "fixtures"
        for path in sorted(root.rglob("*.json")):
            try:
                data = json.loads(path.read_text())
            except ValueError:  # pragma: no cover - not a frame fixture
                continue
            if not isinstance(data, dict):
                continue
            family = path.relative_to(root).parts[0]
            frames = data.get("frames") or (
                [data] if data.get("frame_hex") or data.get("hex") else []
            )
            for frame in frames:
                raw = frame.get("hex") or frame.get("frame_hex")
                if raw:
                    found.append((family, path.name, bytes.fromhex(raw)))
        return found

    def test_there_are_frames_to_check(self) -> None:
        """Positive control. A rglob that matched nothing would let the test
        below pass while checking no frame at all.
        """
        assert len(self._captures()) >= 50

    def test_every_recorded_frame_keeps_its_length(self) -> None:
        for name, raw in self._captures():
            assert len(sanitize_frame(raw, [])) == len(raw), name

    def test_no_reading_changes_under_masking(self) -> None:
        """Every pure parser that takes a raw frame, not the ES 5000 alone.

        A masking bug that corrupted a Stream or Smart Meter reading would
        have passed unnoticed while only the ES 5000 parser ran it back.
        """
        from ecoflow_energy.ecoflow.parsers.smart_meter_proto import (
            parse_smart_meter_message,
        )
        from ecoflow_energy.ecoflow.parsers.stream_ac5000_proto import (
            parse_stream_ac5000_message,
        )
        from ecoflow_energy.ecoflow.parsers.stream_proto import (
            parse_stream_proto_message,
        )

        parsers = (
            parse_stream_ac5000_message,
            parse_stream_proto_message,
            parse_smart_meter_message,
        )
        checked: dict[str, int] = {}
        for name, raw in self._captures():
            for parser in parsers:
                before = parser(raw) or {}
                if not before:
                    continue
                after = parser(sanitize_frame(raw, [])) or {}
                numeric_before = {
                    key: value
                    for key, value in before.items()
                    if isinstance(value, (int, float))
                }
                numeric_after = {
                    key: value
                    for key, value in after.items()
                    if isinstance(value, (int, float))
                }
                assert numeric_before == numeric_after, (parser.__name__, name)
                checked[parser.__name__] = checked.get(parser.__name__, 0) + len(
                    numeric_before
                )

        # Second positive control, per parser, counting VALUES COMPARED and
        # not frames visited. A counter that increments once per frame stays
        # healthy even when every parser has stopped returning numbers at
        # all - a stub returning `{"only": "text"}` passed the earlier shape
        # of this assertion with zero numbers compared. The floors sit just
        # under what the fixtures hold today (988, 382, 114), so a parser
        # that quietly stops reading most of its fields is caught, not only
        # one whose import fails outright.
        assert checked.get("parse_stream_ac5000_message", 0) >= 900
        assert checked.get("parse_stream_proto_message", 0) >= 350
        assert checked.get("parse_smart_meter_message", 0) >= 100

    def test_no_header_field_changes_under_masking(self) -> None:
        """The family-agnostic negative control.

        `parse_stream_ac5000_message` only understands one family's payload,
        so the check above cannot see whether masking disturbed a PowerOcean
        or Delta 3 frame's routing. `decode_header_message` reads the outer
        frame header every family shares, so this runs over all of them.

        String-typed fields (the serial, the account id, the payload itself)
        are excluded on purpose - masking changes those by design. Every
        other header field - `cmd_func`, `cmd_id`, `seq`, `src`, `dest`, and
        the rest of the routing fields - must be byte-for-byte identical.
        """
        from ecoflow_energy.ecoflow.proto.decoder import decode_header_message

        checked: dict[str, int] = {}
        for family, name, raw in self._captures_with_family():
            headers_before, _ = decode_header_message(raw)
            headers_after, _ = decode_header_message(sanitize_frame(raw, []))
            assert len(headers_before) == len(headers_after), (family, name)
            for before, after in zip(headers_before, headers_after, strict=True):
                for key, value in before.items():
                    if not isinstance(value, (int, float)):
                        continue  # string-typed: serial, account id, pdata
                    assert after.get(key) == value, (family, name, key)
                    checked[family] = checked.get(family, 0) + 1

        # Positive control, per family, counting FIELDS COMPARED and not
        # frames visited. A decoder returning no headers at all satisfies
        # `len(before) == len(after)` as `0 == 0`, never enters the loop,
        # and left the earlier per-frame counter looking healthy - measured
        # green with a decoder stubbed to return nothing. Counting inside
        # the comparison ties the number to the decoder's own output. The
        # floors sit just under what each family holds today.
        assert set(checked) >= {
            "delta3",
            "smart_meter",
            "solar_tracker",
            "stream",
            "stream_ac5000",
        }, checked
        assert checked["delta3"] >= 40, checked
        assert checked["smart_meter"] >= 180, checked
        assert checked["solar_tracker"] >= 90, checked
        assert checked["stream"] >= 320, checked
        assert checked["stream_ac5000"] >= 1050, checked

    def test_sanitizing_the_products_own_output_again_changes_nothing(
        self,
    ) -> None:
        """A masked region must survive a second pass unchanged.

        `X ^ key` is alphanumeric for many keys, so on the wire a masked
        serial can spell a sixteen-character run that the plain passes read
        as a serial and overwrite, and under the mask that overwrite is no
        longer `X`. Measured 2026-09-11 on the PowerPulse 2 settings-report
        fixture: two of nine frames (keys 0x1e and 0x0a, wire runs `F` and
        `R`) came back corrupted. Every frame of that fixture is the control.
        """
        import json
        from pathlib import Path

        fixture = (
            Path(__file__).parent
            / "fixtures"
            / "powerpulse"
            / "c376_run_data_sync_20260824.json"
        )
        frames = json.loads(fixture.read_text())["frames"]
        wire_runs_seen = 0
        for frame in frames:
            raw = bytes.fromhex(frame["hex"])
            if re.search(rb"[A-Z0-9]{12,}", raw):
                wire_runs_seen += 1
            assert sanitize_frame(raw, []) == raw
        # The control only means something if the shape is present.
        assert wire_runs_seen >= 2, wire_runs_seen

    def test_a_wire_run_reaching_past_a_masked_serial_is_restored(self) -> None:
        """A masked serial whose wire run spills into the next field survives.

        On the DELTA Pro Ultra fixture (#464) the battery heartbeat carries the
        masked serial under key 0x61, which spells `9` sixteen times, and the
        field tag after it (`0x20`) spells `A`, so the plain passes rewrote a
        seventeen-byte run whose plaintext was not all mask bytes. The second
        pass turned the masked serial into nines and broke the field tag.
        Every frame of that fixture is the control.
        """
        import json
        from pathlib import Path

        fixture = (
            Path(__file__).parent
            / "fixtures"
            / "delta_pro_ultra"
            / "y711_frames_issue464.json"
        )
        frames = json.loads(fixture.read_text())["frames"]
        spill_seen = 0
        for frame in frames:
            raw = bytes.fromhex(frame["hex"])
            if b"9" * 16 + b"A" in raw:
                spill_seen += 1
            assert sanitize_frame(raw, []) == raw
        # The control only means something if the shape is present.
        assert spill_seen >= 1, spill_seen

    def test_a_wire_run_over_unmasked_plaintext_is_still_rewritten(self) -> None:
        """Negative control for the restore above: it is limited to bytes whose
        plaintext already carries the mask byte. Plaintext `y` under key 0x3e
        reads as `G` on the wire; the plain passes leave lowercase alone and
        rewrite the uppercase wire run, and that rewrite must stay.
        """
        key = 0x3E
        plain = b"y" * 16
        header = bytearray()
        header.extend(encode_field_varint(6, 1))  # enc_type = XOR
        header.extend(encode_field_varint(14, key))  # seq
        header.extend(encode_field_bytes(1, _xor(plain, key)))  # pdata
        frame = encode_field_bytes(1, bytes(header))
        assert b"G" * 16 in frame
        sanitized = sanitize_frame(frame, [])
        assert b"X" * 16 in sanitized
        assert b"G" * 16 not in sanitized

    def test_a_plain_serial_in_a_region_that_only_declares_a_key_stays_masked(
        self,
    ) -> None:
        """Negative control for the restore: a header that declares the mask
        but sends plain bytes carries the serial on the wire. The raw pass
        masks it; the restore must not hand any byte of it back, even the
        ones that equal `X ^ key` by coincidence (with key 0x1e, `F`), which
        a per-byte restore did (review finding of 2026-09-11).
        """
        key = 0x1E
        serial = b"C376TESTPLAINFF1"  # two F, the byte `X ^ 0x1e` spells
        header = bytearray()
        header.extend(encode_field_varint(6, 1))  # enc_type = XOR, declared
        header.extend(encode_field_varint(14, key))  # seq
        header.extend(encode_field_bytes(1, serial))  # pdata NOT masked
        frame = encode_field_bytes(1, bytes(header))
        sanitized = sanitize_frame(frame, [])
        assert b"X" * 16 in sanitized
        assert serial not in sanitized
        assert b"F" not in sanitized[frame.index(serial) : frame.index(serial) + 16]

    @pytest.mark.parametrize("key", [0x07, 0x1E, 0x30, 0x61])
    def test_a_rebuilt_region_does_not_write_a_plain_serial_back(
        self, key: int
    ) -> None:
        """The region rebuild must not undo what the plain passes masked.

        The header declares a key and sends plain bytes, so the serial is on
        the wire and the plain passes mask it there. The bytes behind it spell
        `A` under the key, which makes the plaintext pass change something
        too, and the rebuild from the plaintext used to write the serial back
        (full serial for 0x1e and 0x30, a 12-character piece for 0x61;
        PLAN-167).
        """
        frame = _case_e_frame(key)
        assert _CASE_E_SERIAL in frame  # the serial is there to be found
        sanitized = sanitize_frame(frame, [])
        assert len(sanitized) == len(frame)
        for piece in _serial_pieces(_CASE_E_SERIAL):
            assert piece not in sanitized

    def test_a_sanitized_declared_key_frame_is_a_fixed_point(self) -> None:
        """Sanitizing the output again changes nothing.

        The wire carries `X` where the serial was. Under key 0x07 `X ^ key` is
        `_`, which no plain pass looks for, so the plaintext pass finds nothing
        in it and the second pass leaves the frame alone. Measured over all 255
        keys: 221 are fixed points, the other 34 are the next test.
        """
        frame = _case_e_frame(0x07)
        once = sanitize_frame(frame, [])
        assert once != frame  # the first pass does mask something
        assert sanitize_frame(once, []) == once

    @pytest.mark.parametrize("key", [0x1E, 0x61])
    def test_a_declared_key_frame_under_an_alphanumeric_mask_settles_by_the_second_pass(
        self, key: int
    ) -> None:
        """Where `X ^ key` is alphanumeric, the second pass is the last one.

        0x1e turns the wire's `X` into `F` and 0x61 into `9`. Read under the
        key, the run of them is serial-shaped, the plaintext pass masks it,
        and the rebuild writes `X ^ key` onto the wire: the second pass
        changes the frame, the third does not. Nothing of the serial is back
        at either step. This is the boundary of the fixed-point test above
        stated rather than hidden.
        """
        once = sanitize_frame(_case_e_frame(key), [])
        second = sanitize_frame(once, [])
        assert sanitize_frame(second, []) == second
        for piece in _serial_pieces(_CASE_E_SERIAL):
            assert piece not in once
            assert piece not in second

    @pytest.mark.parametrize("key", [0x1E, 0x30, 0x61, 0x80])
    def test_a_real_masked_region_still_comes_out_masked_under_the_mask(
        self, key: int
    ) -> None:
        """Positive control for the rebuild: an encrypted serial stays masked.

        The serial is XOR-ed the way a device does it, so only the plaintext
        pass can see it. It has to come out as `X` under the key, the bytes
        around it have to be untouched, and the frame still has to decode.
        """
        serial = b"HJ31TESTMASK0001"
        plain = b"\x12\x10" + serial + b"\x18\x01"
        frame = _enc_header(254, 39, pdata_plain=plain, seq=key)
        sanitized = sanitize_frame(frame, [])
        assert len(sanitized) == len(frame)
        header = _decode_first_header(sanitized)
        assert _unmask_pdata(header) == b"\x12\x10" + b"X" * 16 + b"\x18\x01"

    def test_an_encrypted_serial_with_an_alphanumeric_tag_still_unmasks_to_x(
        self,
    ) -> None:
        """Positive control for the per-byte guard.

        Under key 2 both the ciphertext of this serial and the tag after it
        (0x3a) are alphanumeric, so the wire pass masks seventeen bytes. The
        guard lets the plaintext mask win at the sixteen serial bytes, which
        must unmask to `X`, not to `X ^ key`. The tag byte keeps the wire mask
        (the accepted spill), so at most that one byte beside the serial
        differs from the plaintext.
        """
        serial = b"HJ31TESTSPILL001"
        plain = b"\x0a\x10" + serial + b"\x3a\x01\x61"
        frame = _enc_header(254, 39, pdata_plain=plain, seq=2)
        sanitized = sanitize_frame(frame, [])
        assert len(sanitized) == len(frame)
        unmasked = _unmask_pdata(_decode_first_header(sanitized))
        assert unmasked[2:18] == b"X" * 16
        outside = [
            i for i in range(len(plain)) if not 2 <= i < 18 and unmasked[i] != plain[i]
        ]
        assert len(outside) <= 1

    def test_the_accepted_spill_is_what_keeps_a_plain_serial_hidden(self) -> None:
        """Guard against the obvious fix of the one-byte spill.

        A header that declares key 2 but sends plain bytes: here the spill
        rule is what keeps every serial character masked. Excusing a span
        whose plaintext is a masked serial (the way to stop the spill) hands
        a character of this serial back, which an earlier rebuild also did.
        """
        serial = b"HJ31TESTSPILL008"
        pdata = b"\x0a\x10" + serial + b"\x10\x01"
        header = bytearray()
        header.extend(encode_field_varint(6, 1))  # enc_type = XOR, declared
        header.extend(encode_field_varint(14, 2))  # seq
        header.extend(encode_field_bytes(1, pdata))  # pdata NOT masked
        frame = encode_field_bytes(1, bytes(header))
        start = frame.index(serial)
        sanitized = sanitize_frame(frame, [])
        assert len(sanitized) == len(frame)
        for offset, char in enumerate(serial):
            assert sanitized[start + offset] != char, offset

    def test_a_plain_serial_beside_a_run_of_mask_bytes_stays_masked(self) -> None:
        """Third negative control for the restore: the run is not the span.

        A header that declares key 0x61 but sends plain bytes carries a serial
        followed by sixteen `9`, which is `X ^ 0x61`. The wire is one
        thirty-two byte run and the plain pass masks all of it. Under the key
        the span reads as sixteen foreign bytes and then sixteen mask bytes, so
        the restore must not treat it as a masked serial that merely spilled
        a byte: a search for fifteen mask bytes anywhere in the span did, and
        handed the whole plaintext serial back (review finding of 2026-10-02).
        The #464 fixture next to it is the positive control: one foreign byte
        on each side still restores.
        """
        key = 0x61
        serial = b"C376TESTPLAINABC"  # no `9`, so no byte of it equals X ^ key
        header = bytearray()
        header.extend(encode_field_varint(6, 1))  # enc_type = XOR, declared
        header.extend(encode_field_varint(14, key))  # seq
        header.extend(encode_field_bytes(1, serial + b"9" * 16))  # pdata plain
        frame = encode_field_bytes(1, bytes(header))
        sanitized = sanitize_frame(frame, [])
        assert serial not in sanitized
        assert serial[:15] not in sanitized
        assert b"X" * 32 in sanitized

    def test_no_identifier_survives_under_the_mask(self) -> None:
        """The guard for PLAN-128: an encrypted region must be clean too.

        Measured before this fix: 40 such regions across 40 frames in this
        corpus carried an identifier with nothing to catch it - 36 serials
        and 4 time zones. This walks every capture and every tracked
        fixture exactly the way `_encrypted_regions` does, unmasks each
        region of the **masked output**, and asserts none of them do
        anymore.

        The floor counts REGIONS UNMASKED, not frames visited - a walk that
        silently stopped finding regions would satisfy an empty loop just
        as well as a clean one.
        """
        identifier = re.compile(rb"[0-9A-Za-z]{12,}")
        checked = 0
        for name, raw in self._captures():
            sanitized = sanitize_frame(raw, [])
            for region in _encrypted_regions(sanitized):
                if region.key is None:
                    continue
                unmasked = _xor(sanitized[region.start : region.end], region.key)
                checked += 1
                for match in identifier.findall(unmasked):
                    assert set(match) == {ord("X")}, (name, match)

        # Measured on this corpus after the `frame_hex` fixture fix: 65
        # regions unmasked. The floor sits below that with headroom, not on
        # it, so one fixture removed does not silently pass.
        assert checked >= 61, checked

    def test_no_string_beside_a_serial_survives_in_a_tracked_frame(self) -> None:
        """The guard for PLAN-133: nothing beside a serial is left standing.

        Walks every tracked frame through `sanitize_frame`, then asks the
        product's own walker what still sits beside a serial - on the frame
        and under every region it unmasks - and requires every answer to be
        a run of X. The floor counts ANCHORED MESSAGES the walker found, not
        frames visited: a walker that silently stopped finding serials would
        satisfy an empty loop just as well as a clean one.
        """
        anchored = 0
        for name, raw in self._captures():
            sanitized = sanitize_frame(raw, [])
            views = [sanitized]
            for region in _encrypted_regions(sanitized):
                if region.key is None:
                    continue
                views.append(_xor(sanitized[region.start : region.end], region.key))
            for view in views:
                for spans in _delimited_spans_by_message(view):
                    if any(_SERIAL_RUN.fullmatch(view, s, e) for s, e in spans):
                        anchored += 1
                for start, end in _anchored_string_fields(view):
                    assert set(view[start:end]) == {ord("X")}, (name, view[start:end])

        # Measured on this corpus on 2026-09-09: 162 anchored messages over
        # 162 frames - every frame's header carries the device serial, so
        # the header itself is the anchored message. The floor sits below
        # that with headroom, so one fixture removed does not silently pass.
        assert anchored >= 150, anchored


class TestIsProtoFrame:
    def test_protobuf_header(self) -> None:
        assert is_proto_frame(b"\x0a\x10abc") is True

    def test_json_payload(self) -> None:
        assert is_proto_frame(b'{"soc": 50}') is False

    def test_empty_payload(self) -> None:
        assert is_proto_frame(b"") is False


class TestBuildFrameEntry:
    def test_masking_happens_before_truncation(self) -> None:
        """Truncating first could leave half a serial in the stored hex."""
        sn = "RE11TEST00000001"
        payload = b"\x0a" + sn.encode() + b"\xff" * 100

        entry = build_frame_entry("/app/device/property/x", payload, [sn], max_bytes=12)

        stored = bytes.fromhex(entry["hex"])
        assert len(stored) == 12
        assert b"RE11" not in stored

    def test_size_reports_the_original_length(self) -> None:
        payload = b"\x0a" + b"\x00" * 999

        entry = build_frame_entry("/topic", payload, [], max_bytes=16)

        assert entry["size"] == 1000
        assert len(bytes.fromhex(entry["hex"])) == 16

    def test_topic_is_classified(self) -> None:
        assert build_frame_entry("/a/get_reply", b"\x0a", [], 8)["topic"] == "get_reply"
        assert build_frame_entry("/a/property/x", b"\x0a", [], 8)["topic"] == "property"

    def test_parsed_keys_optional(self) -> None:
        assert "parsed_keys" not in build_frame_entry("/t", b"\x0a", [], 8)
        assert (
            build_frame_entry("/t", b"\x0a", [], 8, parsed_keys=3)["parsed_keys"] == 3
        )

    def test_a_cut_frame_says_so(self) -> None:
        """The mismatch was always derivable and nobody derived it."""
        entry = build_frame_entry("/t", b"\x0a" + b"\x00" * 999, [], 16)

        assert entry["truncated"] is True

    def test_a_whole_frame_carries_no_marker(self) -> None:
        """Absent, not False: an entry says nothing unless it was cut."""
        entry = build_frame_entry("/t", b"\x0a" + b"\x00" * 10, [], 512)

        assert "truncated" not in entry

    def test_a_serial_past_the_old_cap_is_masked(self) -> None:
        """Masking runs over the whole frame, not over the first 512 B.

        The larger budget stores bytes that used to be discarded, so a serial
        sitting a kilobyte into a bundle is now published unless the mask
        reaches it. This frame stays under its budget, so it proves the mask
        has no length assumption; the ordering against truncation is pinned
        by the straddle case below.
        """
        sn = "ES22TEST00000001"
        payload = b"\x0a" + b"\x00" * 700 + sn.encode() + b"\x00" * 700

        entry = build_frame_entry("/t", payload, [sn], RAW_FRAME_BUNDLE_MAX_BYTES)

        stored = bytes.fromhex(entry["hex"])
        assert len(stored) == len(payload)
        assert sn.encode() not in stored
        assert b"X" * len(sn) in stored

    def test_a_serial_cut_by_the_budget_leaves_no_fragment(self) -> None:
        """Masked first, truncated second - and this is the case that proves it.

        A serial straddling the cut is the only frame that tells the two
        orderings apart. Masked first, the cut lands inside a run of filler
        and the stored frame ends in mask bytes. Truncated first, the stored
        frame ends in the front half of a real serial - a fragment too short
        for the shape-based pass to ever catch, in a download users attach
        to public issues.
        """
        sn = "ES22TEST00000001"
        budget = 64
        # The serial starts 8 bytes before the cut, so exactly half of it
        # falls inside the stored window.
        payload = b"\x0a" + b"\x00" * (budget - 1 - 8) + sn.encode() + b"\x00" * 40

        entry = build_frame_entry("/t", payload, [sn], budget)

        stored = bytes.fromhex(entry["hex"])
        assert entry["truncated"] is True
        assert len(stored) == budget
        assert sn[:8].encode() not in stored
        assert stored.endswith(b"X" * 8)


class TestFrameBudget:
    """How much of a frame is kept follows from what the frame carries."""

    def test_a_single_message_gets_the_message_budget(self) -> None:
        cmds = [{"cmd_func": 254, "cmd_id": 39}]

        assert frame_budget(cmds, 1024, 2048, 8192) == 1024

    def test_an_undecoded_frame_gets_the_message_budget(self) -> None:
        """Nothing proves it carries more than one message."""
        assert frame_budget([], 1024, 2048, 8192) == 1024

    def test_a_bundle_gets_the_bundle_budget(self) -> None:
        cmds = [{"cmd_func": 32, "cmd_id": 50}, {"cmd_func": 254, "cmd_id": 39}]

        assert frame_budget(cmds, 1024, 2048, 8192) == 2048

    def test_a_wide_bundle_claims_one_message_budget_per_message(self) -> None:
        """What a fixed bundle number cannot do: follow the frame's own width."""
        cmds = [{"cmd_func": 254, "cmd_id": 46}] * 14

        assert frame_budget(cmds, 1024, 4096, 65536) == 14 * 1024

    def test_the_cap_bounds_the_claim(self) -> None:
        cmds = [{"cmd_func": 254, "cmd_id": 46}] * 40

        assert frame_budget(cmds, 1024, 4096, 16384) == 16384

    def test_a_narrow_bundle_keeps_the_floor(self) -> None:
        """Two wide messages were covered before this and stay covered.

        Their own width says nothing here - only the count is known at this
        point - so a budget of count alone would have cut a two-message frame
        to half of what it kept before.
        """
        cmds = [{"cmd_func": 96, "cmd_id": 1}, {"cmd_func": 96, "cmd_id": 8}]

        assert frame_budget(cmds, 1024, 4096, 16384) == 4096

    def test_the_ocean2_battery_report_survives_whole(self) -> None:
        """The frame this change exists for.

        The first RE11 capture (#145) holds nine of these across 16 hours, 12
        to 14 messages at 4956 to 5899 B, and the 4096 B bundle budget cut
        every single one. This is the widest of them.
        """
        payload = _frame_of(5899, *(((254, 46),) * 14))
        cmds = decode_cmd_headers(payload)

        entry = build_frame_entry(
            "/app/device/property/x",
            payload,
            [],
            frame_budget(
                cmds,
                RAW_FRAME_MAX_BYTES,
                RAW_FRAME_BUNDLE_MAX_BYTES,
                RAW_FRAME_BUNDLE_HARD_CAP,
            ),
        )

        assert len(cmds) == 14
        assert entry["size"] == 5899
        assert len(bytes.fromhex(entry["hex"])) == 5899
        assert "truncated" not in entry

    def test_the_stream_ac5000_get_reply_survives_whole(self) -> None:
        """The frame this whole split exists for.

        Reporter captures put it at 1434 to 1448 B in six messages, and the
        flat 512 B cap stored a third of it - the last three messages and the
        config block of the full-state message were simply gone, in a download
        that said nothing about it.
        """
        payload = _frame_of(1440, *_ES22_BUNDLE)
        cmds = decode_cmd_headers(payload)

        entry = build_frame_entry(
            "/app/device/property/x",
            payload,
            [],
            frame_budget(
                cmds,
                RAW_FRAME_MAX_BYTES,
                RAW_FRAME_BUNDLE_MAX_BYTES,
                RAW_FRAME_BUNDLE_HARD_CAP,
            ),
        )

        assert len(cmds) == 6
        assert entry["size"] == 1440
        assert len(bytes.fromhex(entry["hex"])) == 1440
        assert "truncated" not in entry

    def test_a_single_message_frame_above_the_budget_is_cut_and_marked(self) -> None:
        """The ceiling still exists; it just says when it applies."""
        payload = _frame_of(1100, (254, 39))
        cmds = decode_cmd_headers(payload)

        entry = build_frame_entry(
            "/app/device/property/x",
            payload,
            [],
            frame_budget(
                cmds,
                RAW_FRAME_MAX_BYTES,
                RAW_FRAME_BUNDLE_MAX_BYTES,
                RAW_FRAME_BUNDLE_HARD_CAP,
            ),
        )

        assert len(cmds) == 1
        assert entry["size"] == 1100
        assert len(bytes.fromhex(entry["hex"])) == RAW_FRAME_MAX_BYTES
        assert entry["truncated"] is True


class TestFrameKey:
    def test_proto_is_keyed_by_its_first_command(self) -> None:
        entry = {
            "format": "proto",
            "topic": "property",
            "cmds": [{"cmd_func": 254, "cmd_id": 21}],
        }

        assert frame_key(entry, b"\x0a\x01", []) == "property:proto/254.21"

    def test_a_bundle_keys_on_the_head_command(self) -> None:
        """An appended optional command must not split one message type."""
        head = {"cmd_func": 32, "cmd_id": 50}
        one = {"format": "proto", "topic": "property", "cmds": [head]}
        two = {
            "format": "proto",
            "topic": "property",
            "cmds": [head, {"cmd_func": 254, "cmd_id": 21}],
        }

        assert frame_key(one, b"\x0a\x01", []) == frame_key(two, b"\x0a\x01", [])

    def test_undecodable_proto_gets_its_own_bucket(self) -> None:
        entry = {"format": "proto", "topic": "property", "cmds": []}

        assert frame_key(entry, b"\x0a\x01", []) == "property:proto/undecoded"

    def test_get_reply_never_shares_a_bucket_with_a_push(self) -> None:
        """The full state dump is the richest frame; it keeps its own budget."""
        cmds = [{"cmd_func": 254, "cmd_id": 21}]
        push = {"format": "proto", "topic": "property", "cmds": cmds}
        reply = {"format": "proto", "topic": "get_reply", "cmds": cmds}

        assert frame_key(push, b"\x0a", []) != frame_key(reply, b"\x0a", [])

    def test_json_is_keyed_by_command_when_present(self) -> None:
        entry = {"format": "json", "topic": "property"}

        key = frame_key(entry, b'{"cmdFunc": 254, "cmdId": 21, "param": {}}', [])

        assert key == "property:json/254.21"

    def test_json_falls_back_to_the_type_code(self) -> None:
        entry = {"format": "json", "topic": "property"}

        key = frame_key(entry, b'{"typeCode": "pdStatus", "params": {}}', [])

        assert key == "property:json/typeCode=pdStatus"

    def test_json_without_a_discriminator_shares_one_bucket(self) -> None:
        entry = {"format": "json", "topic": "property"}

        assert frame_key(entry, b'{"soc": 50}', []) == "property:json"
        assert frame_key(entry, b'{"soc": 60}', []) == "property:json"

    def test_unparsable_json_is_kept_apart(self) -> None:
        entry = {"format": "json", "topic": "property"}

        assert frame_key(entry, b"not json at all", []) == "property:json/unparsed"

    def test_a_long_discriminator_cannot_grow_the_key(self) -> None:
        """The value is device-controlled and ends up in a diagnostics dump."""
        entry = {"format": "json", "topic": "property"}

        key = frame_key(entry, b'{"typeCode": "' + b"A" * 500 + b'"}', [])

        assert len(key) < 80

    def test_a_serial_in_a_discriminator_never_reaches_the_key(self) -> None:
        """Keys are exported, and diagnostics get attached to public issues.

        The discriminator is a string lifted straight out of the payload, so
        it goes through the same masking as the stored frame.
        """
        entry = {"format": "json", "topic": "property"}
        sn = "RE11TEST00000001"

        key = frame_key(entry, b'{"typeCode": "' + sn.encode() + b'"}', [sn])

        assert sn not in key

    def test_an_unnamed_serial_in_a_discriminator_is_masked_too(self) -> None:
        """Pack and accessory serials are never known to the caller."""
        entry = {"format": "json", "topic": "property"}

        key = frame_key(entry, b'{"typeCode": "BP5000TEST000001"}', [])

        assert "BP5000TEST000001" not in key


class TestTypedFrameBuffer:
    """The buffer that a six-hour Stream Micro capture proved was needed."""

    def test_a_rare_type_survives_a_flood_of_a_frequent_one(self) -> None:
        """The reported failure: 24 slots, all of one message type.

        The battery report and the frames carrying state of charge had been
        evicted by a push arriving every two seconds.
        """
        buffer = TypedFrameBuffer(keys_max=4, per_key_max=4)

        for i in range(1000):
            buffer.add("property:proto/254.21", _entry(float(i)))
            if i % 300 == 0:
                buffer.add("property:proto/32.50", _entry(float(i), rare=True))

        kept = buffer.frames()
        rare = [frame["ts"] - _T0 for frame in kept if frame.get("rare")]
        assert rare == [0.0, 300.0, 600.0, 900.0]

    def test_a_long_recording_keeps_its_span(self) -> None:
        """Six hours must not collapse into the last few minutes."""
        buffer = TypedFrameBuffer(keys_max=4, per_key_max=10)

        for i in range(10_800):  # 6 h of one message type every 2 s
            buffer.add("property:proto/254.21", _entry(i * 2.0))

        kept = buffer.frames()
        assert len(kept) <= 10
        assert kept[0]["ts"] == _T0  # the first sighting always survives
        assert kept[-1]["ts"] == _T0 + 21_598.0  # so does the newest
        # The reported capture spanned 199 s out of six recorded hours.
        assert kept[-1]["ts"] - kept[0]["ts"] > 6 * 3600 - 5

    def test_a_long_recording_is_covered_end_to_end(self) -> None:
        """Every part of the window must be represented, not just the ends.

        This is the assertion the first attempt at this fix failed. Dropping
        every second frame keeps the span intact - first frame and newest
        frame both survive - while the middle quietly empties out, because
        the freed slots refill at the arrival rate.
        """
        buffer = TypedFrameBuffer(keys_max=4, per_key_max=10)
        window = 6 * 3600.0

        for i in range(10_800):
            buffer.add("property:proto/254.21", _entry(i * 2.0))

        offsets = [frame["ts"] - _T0 for frame in buffer.frames()]
        sixths = [
            [off for off in offsets if window * n / 6 <= off < window * (n + 1) / 6]
            for n in range(6)
        ]
        assert all(sixths), f"gap in coverage: {[len(part) for part in sixths]}"

    def test_a_recording_that_outruns_the_budget_many_times_over(self) -> None:
        """A 24 h capture is the documented maximum; coverage must hold there."""
        buffer = TypedFrameBuffer(keys_max=4, per_key_max=10)
        window = 24 * 3600.0

        for i in range(86_400):  # 24 h, one frame per second
            buffer.add("property:proto/254.21", _entry(float(i)))

        offsets = [frame["ts"] - _T0 for frame in buffer.frames()]
        quarters = [
            [off for off in offsets if window * n / 4 <= off < window * (n + 1) / 4]
            for n in range(4)
        ]
        assert all(quarters), f"gap in coverage: {[len(part) for part in quarters]}"
        assert len(offsets) <= 10

    def test_a_burst_after_a_quiet_stretch_cannot_overshoot(self) -> None:
        """Thousands of frames in one instant still leave the caps intact."""
        buffer = TypedFrameBuffer(keys_max=4, per_key_max=10)

        buffer.add("k", _entry(0.0))
        for _ in range(5_000):
            buffer.add("k", _entry(3600.0))

        assert len(buffer.frames()) <= 10

    def test_key_budget_is_capped(self) -> None:
        buffer = TypedFrameBuffer(keys_max=3, per_key_max=4)

        for key in range(50):
            buffer.add(f"key{key}", _entry(1.0))

        stats = buffer.stats()
        assert stats["keys_tracked"] == 3
        assert stats["frames_dropped_key_budget"] == 47

    def test_dropped_types_are_named_not_only_counted(self) -> None:
        """A saturated capture must say which types it turned away.

        #247: a reporter's capture hit the ceiling and discarded 48 frames.
        The question that mattered was whether one particular message was
        among them, and the count alone could not answer it either way.
        """
        buffer = TypedFrameBuffer(keys_max=2, per_key_max=4)

        buffer.add("kept-a", _entry(1.0))
        buffer.add("kept-b", _entry(1.0))
        buffer.add("turned-away", _entry(1.0))
        buffer.add("turned-away", _entry(2.0))
        buffer.add("also-turned-away", _entry(3.0))

        stats = buffer.stats()
        assert stats["frames_dropped_key_budget"] == 3
        assert stats["dropped_per_key"] == {
            "turned-away": 2,
            "also-turned-away": 1,
        }
        assert stats["dropped_keys_untracked"] == 0

    def test_the_dropped_name_list_is_bounded_too(self) -> None:
        """The names come off the wire, so the list cannot grow freely.

        Past the cap the count of further distinct names is kept, which is
        what tells a reader the list is partial rather than complete.
        """
        buffer = TypedFrameBuffer(keys_max=2, per_key_max=4)

        for key in range(50):
            buffer.add(f"key{key}", _entry(1.0))

        stats = buffer.stats()
        assert len(stats["dropped_per_key"]) == 2
        assert stats["dropped_keys_untracked"] == 46
        assert stats["frames_dropped_key_budget"] == 48

    def test_worst_case_stays_inside_both_caps(self) -> None:
        keys_max, per_key_max = 3, 4
        buffer = TypedFrameBuffer(keys_max, per_key_max)

        for key in range(50):
            for i in range(200):
                buffer.add(f"key{key}", _entry(float(i)))

        stats = buffer.stats()
        assert len(buffer.frames()) <= keys_max * per_key_max
        assert stats["keys_tracked"] == keys_max
        assert all(entry["kept"] <= per_key_max for entry in stats["per_key"].values())

    def test_frames_are_ordered_by_timestamp_across_buckets(self) -> None:
        buffer = TypedFrameBuffer(keys_max=4, per_key_max=4)

        buffer.add("b", _entry(30.0))
        buffer.add("a", _entry(10.0))
        buffer.add("b", _entry(20.0))

        assert [frame["ts"] - _T0 for frame in buffer.frames()] == [10.0, 20.0, 30.0]

    def test_same_timestamp_keeps_arrival_order(self) -> None:
        """Frames captured within one clock tick must not shuffle."""
        buffer = TypedFrameBuffer(keys_max=4, per_key_max=4)

        buffer.add("a", _entry(5.0, n=1))
        buffer.add("b", _entry(5.0, n=2))
        buffer.add("a", _entry(5.0, n=3))

        assert [frame["n"] for frame in buffer.frames()] == [1, 2, 3]

    def test_stats_tell_a_quiet_device_from_a_thinned_capture(self) -> None:
        buffer = TypedFrameBuffer(keys_max=4, per_key_max=4)

        for i in range(100):
            buffer.add("property:proto/254.21", _entry(float(i)))
        buffer.add("property:proto/32.50", _entry(100.0))

        stats = buffer.stats()
        assert stats["frames_seen"] == 101
        assert stats["frames_kept"] == len(buffer.frames())
        assert stats["frames_kept"] < stats["frames_seen"]
        assert stats["per_key"]["property:proto/254.21"]["seen"] == 100
        assert stats["per_key"]["property:proto/32.50"] == {
            "seen": 1,
            "kept": 1,
            "novel": 0,
        }

    def test_span_covers_the_capture_window_not_the_last_bucket(self) -> None:
        """The span is what the reader uses to judge how long it ran."""
        buffer = TypedFrameBuffer(keys_max=4, per_key_max=4)

        for i in range(10_800):
            buffer.add("property:proto/254.21", _entry(i * 2.0))

        assert buffer.stats()["span_s"] == 21_598.0

    def test_a_clock_step_backwards_does_not_hang(self) -> None:
        """A single NTP correction backwards used to hang the Paho thread.

        A frame older than the bucket's first one took a negative slot, and
        _thin_to_slots only compares each frame against its predecessor, so
        the pattern [0, -1, 0] survived every doubling of the slot width and
        the loop in _sample widened forever. These are the coordinator's own
        buffer settings, where the budget leaves room for two samples.
        """
        buffer = TypedFrameBuffer(keys_max=20, per_key_max=3)

        with _must_finish_within(5):
            for offset in (0.0, -1.0, 0.5, 1.0, 1.5):
                buffer.add("property:proto/254.21", _entry(offset))

        assert len(buffer.frames()) <= 3

    def test_an_oscillating_clock_does_not_hang(self) -> None:
        """A guard, not a regression test - and labelled as one deliberately.

        The proven regression detector is the single backwards step above,
        which hangs on the unfixed code. This one does not: no oscillating
        sequence tried against the pre-fix implementation reproduced the hang,
        at either the coordinator's budget or the probe's. It stays because a
        clock moving both ways repeatedly is what a machine without a real
        time clock actually does, and a future change to the slot geometry
        could break it where the single step still passes.

        The offsets deliberately start above their own minimum: the first
        frame sets ``first_ts``, so a sequence beginning at its lowest value
        never produces a frame before the start of the recording at all.
        """
        buffer = TypedFrameBuffer(keys_max=20, per_key_max=3)
        offsets = [0.0] + [(-1.0 if i % 2 else float(i)) for i in range(1, 40)]
        assert min(offsets) < offsets[0], "frames must fall before first_ts"

        with _must_finish_within(5):
            for offset in offsets:
                buffer.add("property:proto/254.21", _entry(offset))

        assert len(buffer.frames()) <= 3

    def test_a_frame_older_than_the_first_shares_the_oldest_slot(self) -> None:
        """The clamp itself, not just the absence of a hang.

        Asserting only ordering would pass without the clamp: the point is
        that a frame before the start of the recording lands in slot 0
        alongside the oldest one instead of taking a slot of its own below
        zero, which is the shape no widening can merge.
        """
        key = "property:proto/254.21"
        buffer = TypedFrameBuffer(keys_max=4, per_key_max=3)
        # Enough frames that the budget was exceeded at least once, so the
        # bucket has a real slot width. Before that every frame gets its own
        # slot by arrival order and the clamp has nothing to act on.
        for offset in (0.0, 10.0, 20.0, 30.0, 40.0, 50.0):
            buffer.add(key, _entry(offset))
        bucket = buffer._buckets[key]
        assert bucket.slot_s > 0, "precondition: slot geometry must be active"

        assert _slot((998, _entry(0.0)), bucket) == 0
        assert _slot((999, _entry(-5.0)), bucket) == 0

    def test_an_empty_capture_reports_no_span(self) -> None:
        assert TypedFrameBuffer(keys_max=4, per_key_max=4).stats() == {
            "frames_seen": 0,
            "frames_kept": 0,
            "span_s": None,
            "keys_tracked": 0,
            "keys_max": 4,
            "write_slots_reserved": 8,
            "per_key_max": 4,
            "frames_dropped_key_budget": 0,
            "dropped_per_key": {},
            "dropped_keys_untracked": 0,
            "write_keys_evicted": {},
            "write_keys_readmitted": 0,
            "write_evictions_refused": 0,
            "per_key": {},
        }


class TestPowerOceanGetAllSurvivesTheBudget:
    """The size that raised the bundle cap, pinned against the real path.

    A PowerOcean answers a full-state request with one bundled frame. The
    measured one (#225) is 2906 B, against a cap that stood at 2048, and the
    eight message types in its tail reached the diagnostics download as names
    with no bytes behind them.

    The frame itself cannot become a fixture - the serial sits in the envelope
    of a live unit. What is reproduced here is its shape and its size, driven
    through the same two functions the ingest path calls.
    """

    _OBSERVED_GET_ALL_BYTES = 2906

    # Offset of the second serial, chosen to sit above the budget this
    # commit replaced. Bytes past 2048 are the ones a PowerOcean download
    # never contained before, so they are the ones whose masking was never
    # witnessed by any test.
    _TAIL_SERIAL_AT = 2500

    def _bundle(self, size: int, sn: str) -> bytes:
        """A multi-command frame of exactly `size` bytes, serial included.

        The serial appears twice: once in the head, where every budget ever
        reached, and once in the tail that only the raised budget exports.
        """
        head = b"\x0a" + b"\x00" * 40 + sn.encode()
        body = bytearray(b"\x2d" + b"\x00" * (size - len(head) - 1))
        at = self._TAIL_SERIAL_AT - len(head)
        body[at : at + len(sn)] = sn.encode()
        return head + bytes(body)

    def test_the_measured_get_all_is_stored_whole(self) -> None:
        sn = "HJ31TEST00000001"
        payload = self._bundle(self._OBSERVED_GET_ALL_BYTES, sn)
        budget = frame_budget(
            [{"cmd_func": 96, "cmd_id": 1}, {"cmd_func": 96, "cmd_id": 8}],
            RAW_FRAME_MAX_BYTES,
            RAW_FRAME_BUNDLE_MAX_BYTES,
            RAW_FRAME_BUNDLE_HARD_CAP,
        )

        entry = build_frame_entry("/t", payload, [sn], budget)

        assert "truncated" not in entry
        assert entry["size"] == self._OBSERVED_GET_ALL_BYTES
        assert len(bytes.fromhex(entry["hex"])) == self._OBSERVED_GET_ALL_BYTES

    def test_the_serial_is_still_masked_in_the_newly_exported_tail(self) -> None:
        """The bytes this commit newly exports are the untested ones.

        Masking runs over the whole payload before truncation, so a serial in
        the head is masked under any budget - an assertion about it would have
        passed before this change and proves nothing about it. The serial that
        matters sits past 2048, in the region a PowerOcean download never
        carried until the budget was raised. This repo has shipped two serial
        leaks into downloads users attach to public issues; both were in a
        region nobody was asserting over.
        """
        sn = "HJ31TEST00000001"
        payload = self._bundle(self._OBSERVED_GET_ALL_BYTES, sn)
        assert payload.count(sn.encode()) == 2
        assert payload.index(sn.encode(), 2048) > 2048

        entry = build_frame_entry("/t", payload, [sn], RAW_FRAME_BUNDLE_MAX_BYTES)

        stored = bytes.fromhex(entry["hex"])
        assert len(stored) == self._OBSERVED_GET_ALL_BYTES
        assert sn.encode() not in stored

    def test_a_single_push_is_not_given_the_bundle_budget(self) -> None:
        """The split still holds: one command, one message budget."""
        budget = frame_budget(
            [{"cmd_func": 96, "cmd_id": 8}],
            RAW_FRAME_MAX_BYTES,
            RAW_FRAME_BUNDLE_MAX_BYTES,
            RAW_FRAME_BUNDLE_HARD_CAP,
        )

        assert budget == RAW_FRAME_MAX_BYTES


class TestNovelReadingsSurviveThinning:
    """The frame a capture was opened for must not be thinned away.

    Shaped after the recording on #284, and deliberately not claiming what
    that recording shows. An owner changed a power limit in the vendor app
    while the raw capture ran. In his file the configuration block appears
    only in the device's answers to a get - five of them, all kept, all
    before the change - and never once on the incremental push bucket, whose
    118 frames were thinned to 8. So the file does not show a frame carrying
    the new value being dropped. What it shows is that the value never
    reached the recording at all, and either route to that is what these
    tests cover: a first appearance on a bucket, and a change to a value the
    bucket had been carrying unchanged.
    """

    # From the capture: frames and span of the incremental push bucket.
    _FRAMES = 118
    _SPAN_S = 213.0
    _CHANGE_AT = 127.0

    # Timestamps are wall clock, so a stored offset does not come back out
    # of `ts - _T0` bit for bit. Frames are seconds apart and the tolerance
    # is microseconds, so it cannot make a neighbouring frame match.
    _TS_EPSILON = 1e-6

    def _kept_at(self, buffer: TypedFrameBuffer, offset: float) -> bool:
        """Return whether the frame recorded at `offset` survived."""
        step = self._SPAN_S / self._FRAMES
        return any(
            offset - self._TS_EPSILON <= (entry["ts"] - _T0) < offset + step
            for entry in buffer.frames()
        )

    def _telemetry(self, i: int) -> dict[str, float]:
        """Readings that move on every frame, as live power does."""
        return {"grid_w": 100.0 + i, "soc_pct": 50.0 + (i % 7)}

    def _run(self, buffer: TypedFrameBuffer, *, config_from: int = 0) -> None:
        """Replay the capture with a limit that changes partway through.

        `config_from` is the frame at which the configuration block starts
        riding the push, so the same replay covers both the case where it
        was there all along and the case where it appears mid-recording.
        """
        step = self._SPAN_S / self._FRAMES
        for i in range(self._FRAMES):
            at = i * step
            readings = self._telemetry(i)
            if i >= config_from:
                readings["max_grid_input_power_w"] = (
                    2500 if at >= self._CHANGE_AT else 1200
                )
            buffer.add("property:proto/254.39", _entry(at), readings=readings)

    def test_a_changed_setting_is_kept(self) -> None:
        """The #284 question: the limit moves, on a key already being carried.

        This is the case a first-appearance rule does not catch, and the one
        that matters - the first appearance of that key carries the *old*
        value.
        """
        buffer = TypedFrameBuffer(keys_max=20, per_key_max=10)

        self._run(buffer)

        step = self._SPAN_S / self._FRAMES
        # The first frame at or after the change, which is the one that
        # carried the new value.
        changed_at = -(-self._CHANGE_AT // step) * step
        assert self._kept_at(buffer, changed_at)

    def test_a_setting_appearing_mid_recording_is_kept(self) -> None:
        """The other route to the same miss: the block starts arriving late."""
        buffer = TypedFrameBuffer(keys_max=20, per_key_max=10)
        appears_at = 60

        self._run(buffer, config_from=appears_at)

        assert self._kept_at(buffer, appears_at * self._SPAN_S / self._FRAMES)

    def test_live_telemetry_claims_no_slots(self) -> None:
        """Power moves on every frame and must never count as new.

        Otherwise every frame is novel, the cap keeps only the last four,
        and the mechanism becomes a second ring buffer.
        """
        buffer = TypedFrameBuffer(keys_max=20, per_key_max=10)

        for i in range(self._FRAMES):
            buffer.add(
                "property:proto/254.39", _entry(float(i)), readings=self._telemetry(i)
            )

        # One: the first frame, where every key appears for the first time.
        assert buffer.stats()["per_key"]["property:proto/254.39"]["novel"] == 1

    def test_the_recording_keeps_its_shape(self) -> None:
        """A novelty slot must not buy its frame out of the thinned history.

        The sampling exists so a long capture still has a middle. Novel
        frames are kept on top of the per-type budget rather than out of it,
        and there are at most a handful of them.
        """
        buffer = TypedFrameBuffer(keys_max=20, per_key_max=10)

        self._run(buffer)

        stats = buffer.stats()["per_key"]["property:proto/254.39"]
        assert stats["seen"] == self._FRAMES
        assert stats["kept"] <= 10 + 4
        kept = sorted(entry["ts"] - _T0 for entry in buffer.frames())
        assert kept[0] == 0.0
        assert kept[-1] > self._SPAN_S * 0.9

    def test_the_names_a_type_remembers_are_capped(self) -> None:
        """Undeclared-field names cannot grow the record for the process lifetime."""
        key = "property:proto/254.21"
        buffer = TypedFrameBuffer(keys_max=20, per_key_max=10)
        buffer.add(key, _entry(0.0), readings={"setting": 1})
        for i in range(600):
            buffer.add(key, _entry(float(i + 1)), readings={f"unknown:254/21:{i}": 1})
        bucket = buffer._buckets[key]
        assert len(bucket.keys_seen) == _KEYS_SEEN_MAX
        newest_novel = bucket.novel[-1][0]

        # A name past the cap is not novel, however often it appears.
        buffer.add(key, _entry(700.0), readings={"unknown:254/21:599": 1})
        assert bucket.novel[-1][0] == newest_novel

        # A name already held still updates and can be novel after a stable run.
        for i in range(6):
            buffer.add(key, _entry(800.0 + i), readings={"setting": 1})
        buffer.add(key, _entry(900.0), readings={"setting": 2})
        assert bucket.novel[-1][0] > newest_novel
        assert len(bucket.keys_seen) == _KEYS_SEEN_MAX

    def test_a_repeated_reading_is_not_novel(self) -> None:
        """Novelty is a change, not every appearance."""
        buffer = TypedFrameBuffer(keys_max=20, per_key_max=10)

        for i in range(50):
            buffer.add(
                "property:proto/254.39", _entry(float(i)), readings={"soc_pct": 50.0}
            )

        assert buffer.stats()["per_key"]["property:proto/254.39"]["novel"] == 1

    def test_a_change_before_the_value_settled_is_not_novel(self) -> None:
        """A reading has to hold still first, or telemetry qualifies too.

        Four frames of one value then a change is inside the run length and
        must not claim a slot; the boundary is worth pinning because it is
        what separates a setting from a fast-moving reading.
        """
        buffer = TypedFrameBuffer(keys_max=20, per_key_max=10)

        for i in range(4):
            buffer.add("property:proto/254.39", _entry(float(i)), readings={"x": 1.0})
        buffer.add("property:proto/254.39", _entry(4.0), readings={"x": 2.0})

        assert buffer.stats()["per_key"]["property:proto/254.39"]["novel"] == 1

    def test_novelty_is_judged_per_message_type(self) -> None:
        """A field in a full dump says nothing about whether it is pushed.

        That a get answered with a configuration block is not evidence the
        device ever reports it on its own, and the second is the question a
        control needs answered. So the buckets do not share what they have
        seen.
        """
        buffer = TypedFrameBuffer(keys_max=20, per_key_max=10)

        buffer.add(
            "get_reply:proto/254.39",
            _entry(0.0),
            readings={"max_grid_input_power_w": 1200},
        )
        buffer.add(
            "property:proto/254.39",
            _entry(1.0),
            readings={"max_grid_input_power_w": 1200},
        )

        per_key = buffer.stats()["per_key"]
        assert per_key["get_reply:proto/254.39"]["novel"] == 1
        assert per_key["property:proto/254.39"]["novel"] == 1

    def test_a_frame_with_no_readings_is_sampled_as_before(self) -> None:
        """A write or a reply carries no parsed keys and claims no slot."""
        buffer = TypedFrameBuffer(keys_max=20, per_key_max=10)

        for i in range(50):
            buffer.add("set:proto/254.38", _entry(float(i)))

        assert buffer.stats()["per_key"]["set:proto/254.38"]["novel"] == 0

    def test_an_unhashable_reading_does_not_break_the_capture(self) -> None:
        """Parsers emit lists too, and capture must never affect ingest."""
        buffer = TypedFrameBuffer(keys_max=20, per_key_max=10)

        for i in range(10):
            buffer.add(
                "property:proto/254.39", _entry(float(i)), readings={"packs": [1, 2]}
            )

        assert buffer.stats()["per_key"]["property:proto/254.39"]["seen"] == 10


class TestWriteSlotReserve:
    """Writes keep a place of their own, whatever telemetry arrived first.

    Rebuilt from the 2026-08-27 PowerOcean capture (#247): 20 of 20 type
    slots taken by telemetry, and every user write of the session evicted
    with nothing kept but a name and a count.
    """

    def test_a_write_gets_in_after_telemetry_filled_the_budget(self) -> None:
        buffer = TypedFrameBuffer(keys_max=3, per_key_max=4, write_reserve=2)

        for i in range(3):
            buffer.add(f"property:proto/96.{i}", _entry(float(i)))
        # The budget is full before the user touches anything.
        assert buffer.stats()["keys_tracked"] == 3

        buffer.add("set:proto/241.102", _entry(10.0, write=True))
        buffer.add("set_reply:proto/241.102", _entry(11.0, write=True))

        stats = buffer.stats()
        assert "set:proto/241.102" in stats["per_key"]
        assert "set_reply:proto/241.102" in stats["per_key"]
        assert stats["dropped_per_key"] == {}
        assert [f["ts"] - _T0 for f in buffer.frames() if f.get("write")] == [
            10.0,
            11.0,
        ]

    def test_the_reserve_does_not_come_out_of_the_telemetry_budget(self) -> None:
        """The guarantee this buffer already had must survive the new one.

        Taking the reserve out of `keys_max` would have starved telemetry -
        the first shape of this fix did exactly that and broke eleven tests.
        """
        buffer = TypedFrameBuffer(keys_max=4, per_key_max=4, write_reserve=8)

        for i in range(4):
            buffer.add(f"property:proto/96.{i}", _entry(float(i)))

        assert buffer.stats()["keys_tracked"] == 4
        assert buffer.stats()["dropped_per_key"] == {}

    def test_the_write_reserve_is_itself_bounded(self) -> None:
        buffer = TypedFrameBuffer(keys_max=2, per_key_max=4, write_reserve=1)

        buffer.add("set:proto/241.100", _entry(1.0, write=True))
        buffer.add("set:proto/241.102", _entry(2.0, write=True))

        stats = buffer.stats()
        assert "set:proto/241.100" in stats["per_key"]
        assert stats["dropped_per_key"] == {"set:proto/241.102": 1}

    def test_a_periodic_write_yields_its_slot_to_a_rare_one(self) -> None:
        """Rebuilt from the 2026-08-28 beta.24 capture (#247).

        The reserve was first-come among writes, and the app's own periodic
        write (96/97, 1157 frames in six hours) had taken a slot before the
        reporter touched anything. His mode changes (241/102, two frames)
        and every reply were dropped - the second capture in a row that lost
        exactly what it was opened for.
        """
        buffer = TypedFrameBuffer(keys_max=2, per_key_max=4, write_reserve=4)

        for i in range(200):
            buffer.add("set:proto/96.97", _entry(float(i), write=True))
        # A second periodic write, less busy: the busiest must be the one
        # to go, not the newest eligible one.
        for i in range(30):
            buffer.add("set:proto/96.98", _entry(250.0 + i, write=True))
        buffer.add("set:proto/96.22", _entry(300.0, write=True))
        buffer.add("set_reply:proto/96.22", _entry(301.0, write=True))
        assert buffer.stats()["keys_tracked"] == 4

        buffer.add("set:proto/241.102", _entry(400.0, write=True))
        buffer.add("set:proto/241.102", _entry(401.0, write=True))

        stats = buffer.stats()
        assert "set:proto/241.102" in stats["per_key"]
        assert stats["per_key"]["set:proto/241.102"]["seen"] == 2
        # The busiest periodic one is gone from the buckets but not from the
        # record; the less busy periodic one and the genuine writes stay.
        assert "set:proto/96.97" not in stats["per_key"]
        assert "set:proto/96.98" in stats["per_key"]
        assert "set:proto/96.22" in stats["per_key"]
        assert "set_reply:proto/96.22" in stats["per_key"]
        assert stats["write_keys_evicted"] == {"set:proto/96.97": 200}
        assert stats["dropped_per_key"] == {"set:proto/96.97": 200}
        # Nothing is lost from the count: 200 + 30 + 2 + 2 added.
        assert stats["frames_seen"] == 234
        assert stats["frames_dropped_key_budget"] == 200

    @staticmethod
    def _fill_periodic(
        buffer: TypedFrameBuffer,
        key: str,
        count: int,
        late_field: str | None = None,
        marker: str | None = None,
    ) -> None:
        """Repeat one write `count` times, with one rare frame in the middle.

        Every frame carries field 6, so the type's first frame is its one
        novel frame. The frame in the middle also carries `late_field`, a
        field number the type has not carried before, and is novel too.
        """
        base = "field:" + key.split("/", 1)[1].replace(".", "/") + ":6"
        for i in range(count):
            readings = {base: True}
            entry = _entry(float(i), write=True)
            if late_field and i == count // 2:
                readings[late_field] = True
                if marker:
                    entry["marker"] = marker
            buffer.add(key, entry, readings=readings)

    def test_the_rare_frame_of_a_periodic_type_outlives_a_quieter_one(self) -> None:
        """The reserve gives way at the bucket that holds nothing rare (#835).

        `254/17` is the busiest write and holds a second novel frame, the
        Backup Reserve write. `254/18` is quieter and holds only its first
        frame. A new write type used to evict the busiest, which took the
        rare frame with it.
        """
        buffer = TypedFrameBuffer(keys_max=2, per_key_max=4, write_reserve=3)
        self._fill_periodic(
            buffer, "set:proto/254.17", 200, "field:254/17:102", marker="rare"
        )
        self._fill_periodic(buffer, "set:proto/254.18", 30)
        buffer.add("set:proto/96.22", _entry(300.0, write=True))
        stats = buffer.stats()["per_key"]
        assert stats["set:proto/254.17"]["novel"] == 2
        assert stats["set:proto/254.18"]["novel"] == 1

        buffer.add("set:proto/241.102", _entry(400.0, write=True))

        after = buffer.stats()
        assert "set:proto/254.18" not in after["per_key"]
        assert "set:proto/254.17" in after["per_key"]
        assert "set:proto/241.102" in after["per_key"]
        assert after["write_keys_evicted"] == {"set:proto/254.18": 30}
        assert [f for f in buffer.frames() if f.get("marker") == "rare"] != []

    def test_the_busiest_is_evicted_when_every_candidate_holds_a_rare_frame(
        self,
    ) -> None:
        """The control: with nothing quieter to give, the old rule stands."""
        buffer = TypedFrameBuffer(keys_max=2, per_key_max=4, write_reserve=3)
        self._fill_periodic(buffer, "set:proto/254.17", 200, "field:254/17:102")
        self._fill_periodic(buffer, "set:proto/254.18", 30, "field:254/18:102")
        buffer.add("set:proto/96.22", _entry(300.0, write=True))
        stats = buffer.stats()["per_key"]
        assert stats["set:proto/254.17"]["novel"] == 2
        assert stats["set:proto/254.18"]["novel"] == 2

        buffer.add("set:proto/241.102", _entry(400.0, write=True))

        after = buffer.stats()
        assert "set:proto/254.17" not in after["per_key"]
        assert "set:proto/254.18" in after["per_key"]
        assert after["write_keys_evicted"] == {"set:proto/254.17": 200}

    def test_an_evicted_periodic_write_does_not_buy_its_slot_back(self) -> None:
        """The write evicted for repeating is the one certain to come back.

        Eighteen seconds after 96/97 lost its slot its next frame arrived as
        a "new" write type and, in the first shape of this rule, evicted
        the next busiest write to retake the slot - spending two evictions
        per rare newcomer. It stays out and is counted from then on.
        """
        buffer = TypedFrameBuffer(keys_max=2, per_key_max=4, write_reserve=2)

        for i in range(200):
            buffer.add("set:proto/96.97", _entry(float(i), write=True))
        for i in range(30):
            buffer.add("set:proto/96.98", _entry(250.0 + i, write=True))
        buffer.add("set:proto/241.102", _entry(400.0, write=True))
        assert buffer.stats()["write_keys_evicted"] == {"set:proto/96.97": 200}

        for i in range(30):
            buffer.add("set:proto/96.97", _entry(500.0 + i, write=True))

        stats = buffer.stats()
        assert "set:proto/96.97" not in stats["per_key"]
        assert set(stats["per_key"]) >= {"set:proto/96.98", "set:proto/241.102"}
        assert stats["write_keys_evicted"] == {"set:proto/96.97": 200}
        assert stats["dropped_per_key"] == {"set:proto/96.97": 230}
        assert stats["frames_seen"] == 261

    def test_a_genuine_write_is_never_evicted_for_another(self) -> None:
        """Only a write that repeats like telemetry gives way.

        Four presses on a button are a settings session, not a heartbeat;
        with every slot held by such writes the reserve stays bounded the
        way it was, and the newcomer is counted rather than admitted.
        """
        buffer = TypedFrameBuffer(keys_max=2, per_key_max=4, write_reserve=2)

        for i in range(4):
            buffer.add("set:proto/241.100", _entry(float(i), write=True))
        for i in range(4):
            buffer.add("set_reply:proto/241.100", _entry(10.0 + i, write=True))

        buffer.add("set:proto/241.102", _entry(20.0, write=True))

        stats = buffer.stats()
        assert set(stats["per_key"]) == {"set:proto/241.100", "set_reply:proto/241.100"}
        assert stats["dropped_per_key"] == {"set:proto/241.102": 1}
        assert stats["write_keys_evicted"] == {}

    @staticmethod
    def _flood(
        buffer: TypedFrameBuffer, key: str, count: int, value: int, start: float
    ) -> None:
        """`count` frames of one write type that all carry `value` in field 102."""
        name = "field:" + key.split("/", 1)[1].replace(".", "/") + ":102"
        for i in range(count):
            buffer.add(key, _entry(start + i, write=True), readings={name: value})

    def _evicted_buffer(self) -> TypedFrameBuffer:
        """254/18 evicted by 241/102 while 96/98 holds the other slot (30 frames)."""
        buffer = TypedFrameBuffer(keys_max=2, per_key_max=4, write_reserve=2)
        self._flood(buffer, "set:proto/254.18", 30, 18, 0.0)
        self._flood(buffer, "set:proto/96.98", 30, 1, 100.0)
        self._flood(buffer, "set:proto/241.102", 1, 7, 200.0)
        assert buffer.stats()["write_keys_evicted"] == {"set:proto/254.18": 30}
        return buffer

    def test_an_evicted_type_comes_back_with_a_new_value(self) -> None:
        """The Backup Reserve write of #835: 254/18 left for repeating, then
        the person moved the setting and the frame must not be turned away."""
        buffer = self._evicted_buffer()

        self._flood(buffer, "set:proto/254.18", 1, 15, 300.0)

        stats = buffer.stats()
        assert stats["write_keys_readmitted"] == 1
        assert stats["per_key"]["set:proto/254.18"]["novel"] == 1
        # The bucket kept what the type had said: 18 is old news, not novel.
        self._flood(buffer, "set:proto/254.18", 1, 18, 301.0)
        assert buffer.stats()["per_key"]["set:proto/254.18"]["novel"] == 1
        # A second eviction made room, and it is named like the first.
        assert stats["write_keys_evicted"] == {
            "set:proto/254.18": 30,
            "set:proto/96.98": 30,
        }

    def test_an_evicted_type_with_a_repeated_value_stays_out(self) -> None:
        buffer = self._evicted_buffer()

        self._flood(buffer, "set:proto/254.18", 1, 18, 300.0)

        stats = buffer.stats()
        assert stats["write_keys_readmitted"] == 0
        assert "set:proto/254.18" not in stats["per_key"]
        assert stats["dropped_per_key"]["set:proto/254.18"] == 31

    def test_a_type_evicted_twice_adds_its_frames_to_both_records(self) -> None:
        buffer = self._evicted_buffer()
        self._flood(buffer, "set:proto/254.18", 1, 18, 300.0)  # turned away: 31
        self._flood(buffer, "set:proto/254.18", 1, 15, 301.0)  # readmitted
        self._flood(buffer, "set:proto/254.18", 20, 15, 302.0)
        assert buffer.stats()["write_keys_readmitted"] == 1

        self._flood(buffer, "set:proto/7.7", 1, 3, 400.0)  # evicts it again

        stats = buffer.stats()
        assert stats["write_keys_evicted"]["set:proto/254.18"] == 30 + 21
        assert stats["dropped_per_key"]["set:proto/254.18"] == 31 + 21

    def test_a_counter_buys_its_slot_back_a_bounded_number_of_times(self) -> None:
        """Two types take turns and each round the first brings a new value."""
        buffer = TypedFrameBuffer(keys_max=100, per_key_max=4, write_reserve=1)
        for round_no in range(1, 31):
            self._flood(buffer, "set:proto/254.18", 21, round_no, round_no * 100.0)
            self._flood(buffer, f"set:proto/9.{round_no}", 21, 0, round_no * 100.0 + 50)

        # Values 2..8 are new for a field that remembers eight; the ninth and
        # every later one is not, so the type stays out.
        assert buffer.stats()["write_keys_readmitted"] == 7
        assert "set:proto/254.18" not in buffer.stats()["per_key"]

    def test_a_refused_readmission_does_not_consume_the_value(self) -> None:
        """No victim at the first try; the same value succeeds at the second."""
        buffer = TypedFrameBuffer(keys_max=2, per_key_max=4, write_reserve=2)
        self._flood(buffer, "set:proto/254.18", 30, 18, 0.0)
        self._flood(buffer, "set:proto/96.98", 5, 1, 100.0)
        self._flood(buffer, "set:proto/241.102", 1, 7, 200.0)
        assert "set:proto/254.18" in buffer.stats()["write_keys_evicted"]

        # Every bucket in the reserve has been seen fewer than 20 times.
        self._flood(buffer, "set:proto/254.18", 1, 15, 300.0)
        stats = buffer.stats()
        assert stats["write_keys_readmitted"] == 0
        assert stats["dropped_per_key"]["set:proto/254.18"] == 31

        self._flood(buffer, "set:proto/96.98", 20, 1, 400.0)
        self._flood(buffer, "set:proto/254.18", 1, 15, 500.0)
        assert buffer.stats()["write_keys_readmitted"] == 1

    def test_evicted_and_dropped_names_share_one_bound(self) -> None:
        buffer = TypedFrameBuffer(keys_max=20, per_key_max=4, write_reserve=8)
        for n in range(60):
            for i in range(25):
                buffer.add(f"set:proto/{n}.1", _entry(n * 100.0 + i, write=True))

        stats = buffer.stats()
        assert len(stats["write_keys_evicted"]) <= 20
        assert len(stats["dropped_per_key"]) <= 20
        assert stats["write_evictions_refused"] > 0
        assert stats["keys_tracked"] == 8
        # 52 of 60 types are not kept, 25 frames each.
        assert stats["frames_dropped_key_budget"] == 52 * 25

    def test_the_download_names_the_reserve(self) -> None:
        """A reader must be able to date a capture by its own stats block."""
        assert (
            TypedFrameBuffer(keys_max=4, per_key_max=4).stats()["write_slots_reserved"]
            == WRITE_CLASS_RESERVE
        )


class TestCoordinateStringMasking:
    """A string field that carries an installation address with coordinates.

    A Smart Home Panel 2 reports one in its plain settings frame: country,
    town, an empty part, then longitude and latitude with fourteen decimals
    (#464). The place below is made up. Every expectation here is the whole
    pdata, not a substring, so a mask that reaches a tag or a length byte
    shows as a difference and not as a pass.
    """

    PAIR = b"-71.12345678901234,42.12345678901234"
    ADDRESS = b"United States Springfield,," + PAIR
    # Shaped like what the device sends: a county between the town and the
    # empty part makes the length 78, which is the letter `N`.
    LONG_ADDRESS = b"United States Springfield Hampden County,," + PAIR

    @staticmethod
    def _pdata(field: int, address: bytes) -> bytes:
        return (
            encode_field_varint(1, 5)
            + encode_field_bytes(field, address)
            + encode_field_varint(2, 9)
        )

    @staticmethod
    def _masked(field: int, address: bytes) -> bytes:
        return (
            encode_field_varint(1, 5)
            + encode_field_bytes(field, b"X" * len(address))
            + encode_field_varint(2, 9)
        )

    @pytest.mark.parametrize(
        ("field", "tag_kind"),
        [(3, "control byte"), (7, "printable non-letter"), (8, "letter")],
    )
    def test_the_address_goes_and_the_frame_still_parses(
        self, field: int, tag_kind: str
    ) -> None:
        # The length is 63, `?`: printable in all three, with a tag of
        # 0x1a, `:` and `B`. A mask that starts at the first printable byte
        # or the first letter would take the tag of the last one.
        assert len(self.ADDRESS) == 63
        pdata = self._pdata(field, self.ADDRESS)
        frame = _header(12, 1, pdata)

        out = sanitize_frame(frame, [])

        assert len(out) == len(frame), tag_kind
        for leaked in (b"Springfield", b"United", b"12345678901234"):
            assert leaked not in out, tag_kind
        header = _decode_first_header(out)
        assert header["pdata"] == self._masked(field, self.ADDRESS).hex(), tag_kind
        assert (header["cmd_func"], header["cmd_id"]) == (12, 1)

    def test_a_length_byte_and_tag_that_are_letters_survive(self) -> None:
        # Length 78 is `N` and field 8 is `B`: both letters, both in front of
        # the string, neither part of the address.
        assert len(self.LONG_ADDRESS) == ord("N")
        pdata = self._pdata(8, self.LONG_ADDRESS)
        frame = _header(12, 1, pdata)

        out = sanitize_frame(frame, [])

        assert _decode_first_header(out)["pdata"] == (
            self._masked(8, self.LONG_ADDRESS).hex()
        )

    def test_the_address_under_the_device_mask_goes_too(self) -> None:
        # enc_type 1 with seq 7: the string is XOR-ed on the wire, so no
        # plain pass can see it; the region is un-XOR-ed, masked and put back.
        pdata = self._pdata(8, self.ADDRESS)
        frame = _enc_header(12, 1, pdata_plain=pdata, enc_type=1, seq=7)
        assert self.ADDRESS not in frame

        out = sanitize_frame(frame, [])

        assert len(out) == len(frame)
        header = _decode_first_header(out)
        assert header["seq"] == 7
        assert _unmask_pdata(header) == self._masked(8, self.ADDRESS)

    def test_a_decimal_that_is_not_a_pair_is_left_alone(self) -> None:
        # One long decimal, two readings of one place each, a pair the comma
        # does not join, and a firmware string: none of them is a position.
        pdata = (
            encode_field_bytes(2, b"offset -70.65")
            + encode_field_bytes(3, b"V1.2,3.4")
            + encode_field_bytes(4, b"lon -71.12345678901234 lat 42.12345678901234")
            + encode_field_bytes(5, b"V1.2.3.4567")
        )
        frame = _header(12, 1, pdata)

        assert sanitize_frame(frame, []) == frame

    @pytest.mark.parametrize("key", [7, 0x1E])
    @pytest.mark.parametrize("address", [ADDRESS, LONG_ADDRESS], ids=["63", "78"])
    def test_sanitizing_twice_changes_nothing(self, key: int, address: bytes) -> None:
        # Key 0x1e is the one for which `X ^ key` is `F`, alphanumeric on the
        # wire: the plain passes read the masked region as a serial there. The
        # 78 is `N` behind a field-8 tag `B`: a masked field with two
        # alphanumeric bytes stuck to it, which the serial pass used to take
        # into its run on the second go.
        pdata = self._pdata(8, address)
        for frame in (
            _header(12, 1, pdata),
            _enc_header(12, 1, pdata_plain=pdata, enc_type=1, seq=key),
        ):
            once = sanitize_frame(frame, [])
            assert once != frame
            assert sanitize_frame(once, []) == once

    def test_a_frame_cut_off_inside_the_string_is_masked_from_its_first_letter(
        self,
    ) -> None:
        # The walk cannot place a field whose length runs past the frame. The
        # fallback masks from the first letter of the text through the pair;
        # the tag `:` and the length `@` in front of it are not letters.
        whole = encode_field_bytes(7, self.ADDRESS + b"!")
        frame = whole[: 2 + len(self.ADDRESS)]
        assert frame[1] == len(self.ADDRESS) + 1  # claims one byte more

        out = sanitize_frame(frame, [])

        assert out == frame[:2] + b"X" * len(self.ADDRESS)

    def test_a_pair_in_text_is_masked_without_its_surroundings(self) -> None:
        # Not protobuf at all: the walk finds nothing, and the fallback must
        # stop at the JSON structure instead of running back to the first
        # letter of the frame.
        text = b'{"name":"panel","gps":[' + self.PAIR + b"]}"

        out = sanitize_frame(text, [])

        assert out == b'{"name":"panel","gps":[' + b"X" * len(self.PAIR) + b"]}"

    # A tag that spells a digit or a capital, in the three shapes the serial
    # pass reads as part of a run: field 6 varint is `0`, field 8 fixed64 is
    # `A`, and field 9 fixed32 is `M` with four alphanumeric bytes behind it.
    _TAILS = [
        pytest.param(encode_field_varint(6, 5), id="tag-0"),
        pytest.param(b"A" + b"\x01" * 8, id="tag-A"),
        pytest.param(b"M" + b"AB12", id="tag-M"),
    ]
    LAT_FIRST = b"United States Springfield,,42.12345678901234, -71.12345678901234"

    @pytest.mark.parametrize("key", [None, 7], ids=["plain", "xor"])
    @pytest.mark.parametrize(
        "address", [ADDRESS, LAT_FIRST], ids=["lon-lat", "lat-lon"]
    )
    @pytest.mark.parametrize("tail", _TAILS)
    def test_an_address_followed_by_an_alphanumeric_tag_goes_whole(
        self, tail: bytes, address: bytes, key: int | None
    ) -> None:
        # The fourteen decimals plus that tag byte are a serial-shaped run, and
        # the serial pass used to mask it first and break the pair, leaving the
        # country, the town and the first coordinate in clear.
        pdata = encode_field_varint(1, 5) + encode_field_bytes(8, address) + tail
        want = (
            encode_field_varint(1, 5)
            + encode_field_bytes(8, b"X" * len(address))
            + tail
        )
        if key is None:
            frame = _header(12, 1, pdata)
        else:
            frame = _enc_header(12, 1, pdata_plain=pdata, enc_type=1, seq=key)

        out = sanitize_frame(frame, [])

        header = _decode_first_header(out)
        got = bytes.fromhex(header["pdata"]) if key is None else _unmask_pdata(header)
        assert got == want
        assert (header["cmd_func"], header["cmd_id"]) == (12, 1)
        assert len(out) == len(frame)

    def test_a_pair_that_runs_past_its_field_does_not_reach_the_tags(self) -> None:
        # Ten decimals and a next tag of `8`: the pair match takes the tag for
        # one more digit and ends a byte past the field. The pair is still in
        # the field, and the tag `B`, the length `C` and that next tag are not
        # part of it. The fallback used to mask all three.
        address = b"United States Springfield Hampden Cty,,-71.1234567890,42.1234567890"
        assert chr(len(address)) == "C"
        tail = encode_field_varint(7, 5)
        assert tail[:1] == b"8"
        pdata = encode_field_varint(1, 5) + encode_field_bytes(8, address) + tail
        want = (
            encode_field_varint(1, 5)
            + encode_field_bytes(8, b"X" * len(address))
            + tail
        )

        out = sanitize_frame(_header(12, 1, pdata), [])

        header = _decode_first_header(out)
        assert header["pdata"] == want.hex()
        assert (header["cmd_func"], header["cmd_id"]) == (12, 1)

    @pytest.mark.parametrize(
        "pair",
        [
            b"-71.12345678901234,42.12345678901234",
            b"-71.1234567,  42.1234567",
            b"-71.1234567,\t42.1234567",
            b"-71.1234567;42.1234567",
            b"-71.1234567; 42.1234567",
            b"-71,1234567;42,1234567",
            b"-71.123,42.123",
            b"-71.12,42.12",
        ],
        ids=[
            "fourteen",
            "two-spaces",
            "tab",
            "semicolon",
            "semicolon-space",
            "decimal-commas",
            "three-places",
            "two-places",
        ],
    )
    def test_the_address_goes_whatever_the_pair_looks_like(self, pair: bytes) -> None:
        # Fewer places name a block or a neighbourhood, and any other
        # separator is still a position: the field must not stay in clear
        # because the pair is written another way.
        address = b"United States Springfield,," + pair
        pdata = self._pdata(8, address)
        out = sanitize_frame(_header(12, 1, pdata), [])
        assert _decode_first_header(out)["pdata"] == self._masked(8, address).hex()

    @pytest.mark.parametrize("key", [None, 220], ids=["plain", "xor"])
    def test_a_town_in_a_string_that_reads_as_a_message_goes_too(
        self, key: int | None
    ) -> None:
        # Field 16, the text of a made-up address, happens to read as a
        # message whose last field holds the pair. Masking only that field left
        # the country and the town in front of it.
        address = b"Espa\xc3\xb1a qnuJrWaR Bezirk,,-55.4781023, 64.19257583"
        inner = _delimited_fields(address, 0, len(address), strict=True)
        assert inner and any(_COORDINATE_PAIR.search(address, s, e) for s, e in inner)
        pdata = self._pdata(16, address)
        if key is None:
            frame = _header(12, 1, pdata)
        else:
            frame = _enc_header(12, 1, pdata_plain=pdata, enc_type=1, seq=key)

        out = sanitize_frame(frame, [])

        header = _decode_first_header(out)
        got = bytes.fromhex(header["pdata"]) if key is None else _unmask_pdata(header)
        assert got == self._masked(16, address)

    def test_a_message_of_one_printable_field_keeps_its_tag_and_length(self) -> None:
        # Field 8 is `B` and a length of 63 is `?`: a pdata that is only that
        # field is printable end to end and still no text. It has no varint
        # or fixed-width field in it, which is what a text string that parses
        # as a message always has.
        pdata = encode_field_bytes(8, self.ADDRESS)
        out = sanitize_frame(_header(12, 1, pdata), [])
        header = _decode_first_header(out)
        assert header["pdata"] == encode_field_bytes(8, b"X" * 63).hex()
        assert (header["cmd_func"], header["cmd_id"]) == (12, 1)

    def test_a_masked_field_is_not_read_as_an_identifier_with_its_length_byte(
        self,
    ) -> None:
        # A varint whose value byte is 0x2a ends in the bits of a
        # length-delimited tag, so the identifier walk reads the next byte, the
        # tag 0x12 (18), as a length: eighteen bytes from the length byte `N`.
        # With the field already masked those are `N` and seventeen `X`, all
        # in the identifier alphabet, and `N` was masked too.
        assert len(self.LONG_ADDRESS) == ord("N")
        pdata = encode_field_varint(1, 0x2A) + encode_field_bytes(2, self.LONG_ADDRESS)
        want = encode_field_varint(1, 0x2A) + encode_field_bytes(
            2, b"X" * len(self.LONG_ADDRESS)
        )

        out = sanitize_frame(_header(12, 1, pdata), [])

        assert _decode_first_header(out)["pdata"] == want.hex()

    def test_an_escaped_character_does_not_cut_the_address_short(self) -> None:
        # `json.dumps` writes a town's `ue` as `\u00fc`; the backslash must not
        # end the text, or the country in front of it stays.
        before = b'{"address":"'
        text = b"Deutschland M\\u00fcnchen,,11.57,48.13"
        out = sanitize_frame(before + text + b'"}', [])
        assert out == before + b"X" * len(text) + b'"}'

    def test_text_after_the_pair_in_the_same_string_goes_too(self) -> None:
        before = b'{"address":"'
        text = b"Springfield," + self.PAIR + b",12 Main Street"
        out = sanitize_frame(before + text + b'"}', [])
        assert out == before + b"X" * len(text) + b'"}'

    def test_a_pdata_that_does_not_read_exactly_is_masked_whole(self) -> None:
        # One stray byte after an otherwise valid pdata: the message cannot be
        # read exactly, so every field of it goes, the other fields too. That
        # leaks nothing; the alternative, reading the string's bytes as
        # fields, is how a town gets left behind.
        pdata = self._pdata(8, self.ADDRESS) + b"\x00"
        out = sanitize_frame(_header(12, 1, pdata), [])
        header = _decode_first_header(out)
        assert header["pdata"] == (b"X" * len(pdata)).hex()
        assert (header["cmd_func"], header["cmd_id"]) == (12, 1)


class TestNullPaddingUnderTheMask:
    """Zero padding whose wire bytes spell a serial (#464).

    A bytes field of nulls under key 0x38 is `8` repeated on the wire, and
    twenty of them match the serial shape. The Smart Home Panel 2 sends one
    in header 254.32 (enc_type 1, seq low byte 0x38). The plaintext has
    nothing to mask, so the only damage is the plain pass overwriting the
    wire run, which decodes to 0x60 instead of the nulls.
    """

    KEY = 0x38

    def _padded(self, tail: bytes) -> bytes:
        pdata = encode_field_varint(2, 9) + encode_field_bytes(3, b"\x00" * 20) + tail
        return _enc_header(254, 32, pdata_plain=pdata, enc_type=1, seq=self.KEY)

    @pytest.mark.parametrize(
        ("tail", "on_the_wire"),
        [
            # The next tag spells `(`: the run is exactly the padding.
            (encode_field_varint(2, 9), b"8" * 20),
            # The next tag is 0x08, which spells `0`: the wire run reaches
            # one byte into the next field, as the length byte can on a
            # device frame.
            (encode_field_varint(1, 5), b"8" * 20 + b"0"),
        ],
    )
    def test_twenty_nulls_that_spell_a_serial_come_back_unchanged(
        self, tail: bytes, on_the_wire: bytes
    ) -> None:
        frame = self._padded(tail)
        assert on_the_wire in frame  # premise: the serial shape is on the wire

        assert sanitize_frame(frame, []) == frame

    def test_padding_beside_a_masked_serial_survives_a_second_pass(self) -> None:
        # The serial makes the first pass take the other branch (rewrite the
        # plaintext, XOR it back); the second pass finds only masked bytes and
        # padding, and that is the path that has to give the padding back.
        pdata = (
            encode_field_bytes(3, b"\x00" * 20)
            + encode_field_bytes(4, b"HD31TESTPAD00001")
            + encode_field_varint(2, 9)
        )
        frame = _enc_header(254, 32, pdata_plain=pdata, enc_type=1, seq=self.KEY)

        once = sanitize_frame(frame, [])

        assert once != frame
        assert b"HD31TESTPAD00001" not in _unmask_pdata(_decode_first_header(once))
        assert b"\x00" * 20 in _unmask_pdata(_decode_first_header(once))
        assert sanitize_frame(once, []) == once

    def test_a_plain_serial_beside_sixteen_key_bytes_stays_masked(self) -> None:
        # A header that declares key 0x38 but sends plain bytes. Sixteen `8`
        # XOR to nulls, the serial in front XORs to sixteen foreign bytes,
        # which is more than the eleven the padding shape allows on a side.
        serial = b"HD31TESTPLAIN001"
        header = bytearray()
        header.extend(encode_field_varint(6, 1))  # enc_type = XOR, declared
        header.extend(encode_field_varint(14, self.KEY))  # seq
        header.extend(encode_field_bytes(1, serial + bytes([self.KEY]) * 16))
        frame = encode_field_bytes(1, bytes(header))

        sanitized = sanitize_frame(frame, [])

        assert serial not in sanitized
        assert b"X" * 32 in sanitized

    def test_a_plain_serial_with_a_short_key_run_stays_masked(self) -> None:
        # Fifteen wire bytes: ten foreign and five that XOR to nulls. Few
        # enough foreign bytes for the margin, too few nulls for the floor.
        wire = b"HD31TESTPL" + bytes([self.KEY]) * 5
        header = bytearray()
        header.extend(encode_field_varint(6, 1))
        header.extend(encode_field_varint(14, self.KEY))
        header.extend(encode_field_bytes(1, wire))
        frame = encode_field_bytes(1, bytes(header))

        sanitized = sanitize_frame(frame, [])

        assert wire not in sanitized
        assert b"X" * 15 in sanitized

    def test_a_serial_split_by_a_literal_mask_byte_stays_masked(self) -> None:
        # A header that declares key 0x30 but sends plain bytes. The `X` in the
        # serial is not rewritten by the mask, so the rewritten span after it
        # is eleven serial characters and twelve key bytes: a margin of eleven
        # took that for padding and handed the eleven back.
        key = 0x30
        wire = b"HJ31XABCDEFGHIJK" + bytes([key]) * 12
        header = bytearray()
        header.extend(encode_field_varint(6, 1))  # enc_type = XOR, declared
        header.extend(encode_field_varint(14, key))  # seq
        header.extend(encode_field_bytes(1, wire))
        frame = encode_field_bytes(1, bytes(header))

        sanitized = sanitize_frame(frame, [])

        assert b"ABCDEFGHIJK" not in sanitized
        assert b"HJ31" not in sanitized


def _wallbox_settings_session() -> list[tuple[str, dict[str, Any]]]:
    """A session in the shape of the #731 wallbox download.

    28 telemetry types, the first 20 of them busy before anything else
    arrives, and 16 write types: the app's periodic keepalive (96/97) seen
    150 times, then 15 rare writes ending in the 209/101 setting and its
    reply - the frames the recording was opened for.
    """
    frames: list[tuple[str, dict[str, Any]]] = []
    t = 0.0
    for _ in range(10):
        for i in range(20):
            t += 1.0
            frames.append((f"property:proto/209.{i}", _entry(t)))
    for _ in range(150):
        t += 1.0
        frames.append(("set:proto/96.97", _entry(t, write=True)))
    for i in range(20, 28):
        t += 1.0
        frames.append((f"property:proto/224.{i}", _entry(t)))
    t += 1.0
    frames.append(("set:proto/240.2", _entry(t, write=True)))
    for cmd in range(95, 102):
        for kind in ("set", "set_reply"):
            t += 1.0
            frames.append((f"{kind}:proto/209.{cmd}", _entry(t, write=True)))
    return frames


class TestDiagnosticWindowBudget:
    """While the 24-hour recording is open, a settings session fits (#731)."""

    def _run(self, keys_max: int, write_reserve: int) -> dict[str, Any]:
        buffer = TypedFrameBuffer(
            keys_max, RAW_FRAME_PER_KEY_MAX, write_reserve=write_reserve
        )
        for key, entry in _wallbox_settings_session():
            buffer.add(key, entry)
        return buffer.stats()

    def test_the_window_keeps_every_type_of_the_session(self) -> None:
        stats = self._run(RAW_FRAME_WINDOW_KEYS_MAX, RAW_FRAME_WINDOW_WRITE_RESERVE)

        session_keys = {key for key, _ in _wallbox_settings_session()}
        assert len(session_keys) == 28 + 16
        assert set(stats["per_key"]) == session_keys
        assert stats["dropped_per_key"] == {}
        assert "set:proto/209.101" in stats["per_key"]
        assert "set_reply:proto/209.101" in stats["per_key"]

    def test_the_always_on_budget_loses_part_of_the_same_session(self) -> None:
        """Control: the old limits really drop what the window keeps."""
        stats = self._run(RAW_FRAME_LOG_KEYS_MAX, WRITE_CLASS_RESERVE)

        dropped = set(stats["dropped_per_key"])
        assert {f"property:proto/224.{i}" for i in range(20, 28)} <= dropped
        assert "set:proto/209.101" in dropped
        assert "set_reply:proto/209.101" in dropped


_PV34_FIXTURE = (
    Path(__file__).parent / "fixtures" / "stream" / "bk_pv34_voltage_current.json"
)
# The three get_reply frames of that fixture carry field 1643 of header 254/22.
_MAC_FIELD = 1643
_MAC_FRAMES = (0, 2, 3)


def _pv34_frames() -> list[bytes]:
    frames = json.loads(_PV34_FIXTURE.read_text())["frames"]
    return [bytes.fromhex(f["hex"]) for f in frames]


def _mac_value_span(frame: bytes) -> tuple[int, int]:
    """Where field 1643 of header 254/22 sits in `frame`, found by the parser."""
    headers, _ = decode_header_message(frame)
    for header in headers:
        if (header["cmd_func"], header["cmd_id"]) != (254, 22):
            continue
        for number, wire_type, raw in _iter_fields(bytes.fromhex(header["pdata"])):
            if number == _MAC_FIELD and wire_type == 2:
                assert frame.count(raw) == 1
                start = frame.index(raw)
                return start, start + len(raw)
    raise AssertionError("no field 1643 in header 254/22")


def _synthetic_macs() -> dict[str, bytes]:
    """Addresses built from parts at run time, so no literal sits in the tree."""
    return {
        "colon_lower": ":".join(["02"] + ["00"] * 4 + ["01"]).encode(),
        "dash_upper": "-".join(f"{n:02X}" for n in (10, 27, 44, 61, 78, 95)).encode(),
    }


def _with_mac(frame: bytes, mac: bytes) -> bytes:
    start, end = _mac_value_span(frame)
    assert len(mac) == end - start
    return frame[:start] + mac + frame[end:]


class TestMacAddressMasking:
    """A Stream get_reply carries its MAC address as an ASCII string (ADR-035)."""

    @pytest.mark.parametrize("index", _MAC_FRAMES)
    @pytest.mark.parametrize("variant", sorted(_synthetic_macs()))
    def test_a_real_frame_with_a_mac_comes_out_as_the_committed_fixture(
        self, index: int, variant: str
    ) -> None:
        committed = _pv34_frames()[index]
        mac = _synthetic_macs()[variant]
        spliced = _with_mac(committed, mac)
        assert spliced != committed

        out = sanitize_frame(spliced, [])

        assert out == committed
        assert len(out) == len(spliced)
        assert mac not in out
        readings = parse_stream_proto_message(committed)
        assert readings is not None
        assert parse_stream_proto_message(out) == readings
        assert parse_stream_proto_message(spliced) == readings

    @pytest.mark.parametrize("index", range(6))
    def test_a_committed_fixture_frame_passes_through_unchanged(
        self, index: int
    ) -> None:
        frame = _pv34_frames()[index]
        assert sanitize_frame(frame, []) == frame

    @pytest.mark.parametrize("index", (0, 3))
    @pytest.mark.parametrize("variant", sorted(_synthetic_macs()))
    def test_a_mac_under_the_xor_mask_is_masked_and_stays_masked(
        self, index: int, variant: str
    ) -> None:
        """Every key 1..255: no MAC shape under the key, and a second pass is a no-op.

        With the separators kept (`XX:XX:...`) the unmasked bytes under key 0x0a
        read `RR0RR0...`, a serial-shaped run the second pass rewrites. All `X`
        is what keeps the pass idempotent.
        """
        committed = _pv34_frames()[index]
        headers, _ = decode_header_message(committed)
        pdata_plain = next(
            bytes.fromhex(h["pdata"])
            for h in headers
            if (h["cmd_func"], h["cmd_id"]) == (254, 22)
        )
        start, end = _mac_value_span(committed)
        mac = _synthetic_macs()[variant]
        value_at = pdata_plain.index(committed[start:end])
        spliced_plain = (
            pdata_plain[:value_at] + mac + pdata_plain[value_at + len(mac) :]
        )

        for key in range(1, 256):
            clean = _enc_header(254, 22, pdata_plain=pdata_plain, seq=key)
            frame = _enc_header(254, 22, pdata_plain=spliced_plain, seq=key)
            once = sanitize_frame(frame, [])
            twice = sanitize_frame(once, [])
            assert len(once) == len(frame)
            assert twice == once, f"key {key:#x}: second pass changed the frame"
            assert once == sanitize_frame(clean, []), f"key {key:#x}"
            unmasked = _unmask_pdata(_decode_first_header(once))
            assert mac not in unmasked
            assert _MAC_RUN.search(unmasked) is None

    def test_a_mac_beside_a_neighbour_string_is_idempotent_and_masks_the_neighbour(
        self,
    ) -> None:
        """The MAC pass runs before the anchored pass, so one pass is the final one.

        The 17 `X` the MAC pass writes fullmatch `_SERIAL_RUN`, so they anchor
        their message. Run after the anchored pass, the first pass left the
        14-character neighbour in clear and the second one masked it.
        """
        mac = _synthetic_macs()["colon_lower"]
        name = b"neighbourname1"
        assert len(mac) == 17 and len(name) == 14
        message = (
            b"\x08\x01"
            + b"\x12"
            + bytes([len(name)])
            + name
            + b"\x1a"
            + bytes([len(mac)])
            + mac
        )

        once = _plain_passes(message, [])
        twice = _plain_passes(once, [])

        assert len(once) == len(message)
        assert once == (
            b"\x08\x01\x12"
            + bytes([len(name)])
            + b"X" * len(name)
            + b"\x1a"
            + bytes([len(mac)])
            + b"X" * len(mac)
        )
        assert twice == once

    def test_a_longer_run_is_masked_whole(self) -> None:
        eui64 = ":".join(["02"] + ["00"] * 6 + ["01"]).encode()
        assert len(eui64) == 23
        out = _plain_passes(b"\x00\x01" + eui64 + b"\x02", [])
        assert out == b"\x00\x01" + b"X" * 23 + b"\x02"

    @pytest.mark.parametrize(
        "text",
        [b"12:30:54", b"2026-11-20", b"18:41:43-18:48:40", b"10:20:30:40:50"],
    )
    def test_a_time_a_date_and_a_mixed_window_stay_readable(self, text: bytes) -> None:
        framed = b"\x00" + text + b"\x00"
        assert _plain_passes(framed, []) == framed


# --- Wallbox vehicle id ------------------------------------------------------
#
# The oracle below reads a frame with its own few lines of wire walking, so a
# fault in the product's helper cannot hide in the check that is meant to find
# it. The path table is a second copy of the spec on purpose.

_ORACLE_PATHS: dict[tuple[int, int], list[tuple[int, ...]]] = {
    (209, 8): [(13,), (14,)],
    (209, 103): [(2,), (3,)],
    (241, 3): [(4, 7, 1), (4, 7, 2)],
    (241, 44): [(1, 4, 8, 5, 1), (1, 4, 8, 5, 2)],
    (2, 34): [(7,), (8,)],
    (2, 133): [(4,)],
    (2, 37): [(1, 7)],
}


def _wire_varint(buf: bytes, i: int) -> tuple[int, int]:
    value = shift = 0
    while True:
        byte = buf[i]
        i += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, i
        shift += 7


def _wire_fields(
    buf: bytes, start: int, end: int
) -> list[tuple[int, int, int, int, int]]:
    """(field, wire type, tag start, value start, value end) of one message."""
    out = []
    i = start
    while i < end:
        tag_start = i
        key, i = _wire_varint(buf, i)
        fn, wt = key >> 3, key & 7
        if wt == 0:
            _, j = _wire_varint(buf, i)
            out.append((fn, wt, tag_start, i, j))
            i = j
        elif wt == 2:
            length, i = _wire_varint(buf, i)
            out.append((fn, wt, tag_start, i, i + length))
            i += length
        elif wt in (1, 5):
            width = 8 if wt == 1 else 4
            out.append((fn, wt, tag_start, i, i + width))
            i += width
        else:
            raise ValueError("wire type")
    if i != end:
        raise ValueError("overrun")
    return out


def _oracle_regions(frame: bytes) -> list[dict[str, Any]]:
    """Every header of a frame with its cmd, key and pdata span."""
    outer = _wire_fields(frame, 0, len(frame))
    headers = [f for f in outer if f[0] == 1 and f[1] == 2]
    payload = next((f for f in outer if f[0] == 2 and f[1] == 2), None)
    regions = []
    for _, _, _, hs, he in headers:
        info: dict[str, Any] = {"cmd_func": None, "cmd_id": None, "enc": 0, "seq": 0}
        span = None
        for fn, wt, _, vs, ve in _wire_fields(frame, hs, he):
            if fn == 1 and wt == 2:
                span = (vs, ve)
            elif wt == 0:
                val, _ = _wire_varint(frame, vs)
                name = {6: "enc", 8: "cmd_func", 9: "cmd_id", 14: "seq"}.get(fn)
                if name:
                    info[name] = val
        if (span is None or span[0] == span[1]) and len(headers) == 1 and payload:
            span = (payload[3], payload[4])
        if span is None:
            continue
        info["span"] = span
        info["key"] = (info["seq"] & 0xFF) if info["enc"] == 1 else 0
        regions.append(info)
    return regions


def _leaves(
    frame: bytes, table: dict[tuple[int, int], list[tuple[int, ...]]]
) -> list[tuple[int, int, int]]:
    """(start, end, key) of every field at a path of `table`, in frame offsets.

    The walk runs over the plaintext of each region, and a span in plaintext
    coordinates is the same span in the frame because the mask keeps length.
    """
    found: list[tuple[int, int, int]] = []
    for region in _oracle_regions(frame):
        paths = table.get((region["cmd_func"], region["cmd_id"]))
        if not paths:
            continue
        start, end = region["span"]
        plain = _xor(frame[start:end], region["key"])
        for first, last in _walk_paths(plain, 0, len(plain), (), paths):
            found.append((start + first, start + last, region["key"]))
    return found


def _walk_paths(
    plain: bytes,
    start: int,
    end: int,
    prefix: tuple[int, ...],
    paths: list[tuple[int, ...]],
) -> list[tuple[int, int]]:
    """Spans of the length-delimited fields at `paths`, at every occurrence."""
    found: list[tuple[int, int]] = []
    for fn, wt, _, vs, ve in _wire_fields(plain, start, end):
        if wt != 2:
            continue
        here = prefix + (fn,)
        if here in paths:
            found.append((vs, ve))
        elif any(p[: len(here)] == here for p in paths):
            with contextlib.suppress(ValueError, IndexError):
                found.extend(_walk_paths(plain, vs, ve, here, paths))
    return found


def _fixture_frame(name: str, index: int) -> bytes:
    path = next((Path(__file__).parent / "fixtures").rglob(f"{name}.json"))
    return bytes.fromhex(json.loads(path.read_text())["frames"][index]["hex"])


def _with_digit_ids(frame: bytes) -> tuple[bytes, int]:
    """The frame with every id leaf rewritten to digits, and how many there are.

    A fixture may hold the id as it was recorded or already masked, and the
    test has to mean the same thing under both, so each leaf that is digits or
    mask is replaced by digits of its own length. A leaf that is neither (the
    `-1` a device sends for no vehicle) stays. Everything else in the frame is
    sanitized first, so a serial a fixture still holds cannot be mistaken for a
    change the id rule made.
    """
    frame = sanitize_frame(frame, [])
    out = bytearray(frame)
    count = 0
    for start, end, key in _leaves(frame, _ORACLE_PATHS):
        plain = _xor(frame[start:end], key)
        if plain.isdigit() or set(plain) == {ord("X")}:
            out[start:end] = _xor((b"7351" * 40)[: end - start], key)
            count += 1
    return bytes(out), count


_VEHICLE_ID_CASES = [
    ("r372_settings_731_20261113", 0),
    ("r372_settings_731_20261113", 2),
    ("r372_settings_731_20261113", 5),
    ("r372_settings_731_20261113", 8),
    ("r372_settings_731_20261113", 11),
    ("r372_timer_task_731_20261112", 4),
    ("c376_display_block_553_20261014", 0),
    ("c376_display_block_553_20261014", 1),
    ("c376_relayed_settings_553_20261014", 0),
    ("c376_relayed_settings_553_20261014", 1),
    ("c371_param_writes_20261113", 3),
    ("c371_param_writes_20261113", 4),
    ("c376_run_data_sync_20260824", 0),
    ("c376_param_set_echo_20260824", 9),
    ("c376_charging_mode_echo_20260913", 0),
]
_VEHICLE_ID_XOR = {
    ("r372_settings_731_20261113", 2),
    ("r372_settings_731_20261113", 5),
    ("r372_settings_731_20261113", 8),
    ("r372_settings_731_20261113", 11),
    ("c371_param_writes_20261113", 3),
    ("c376_run_data_sync_20260824", 0),
    ("c376_param_set_echo_20260824", 9),
}


def _rekeyed(frame: bytes, key: int) -> bytes:
    """The same frame with every XOR header re-keyed to `key` (1 to 255)."""
    out = bytearray()
    outer = _wire_fields(frame, 0, len(frame))
    for fn, wt, tag_start, vs, ve in outer:
        if not (fn == 1 and wt == 2):
            out += frame[tag_start:ve]
            continue
        region = next(
            r for r in _oracle_regions(frame) if r["span"] and vs <= r["span"][0] < ve
        )
        if region["enc"] != 1:
            out += frame[tag_start:ve]
            continue
        header = bytearray()
        for hfn, hwt, htag, hvs, hve in _wire_fields(frame, vs, ve):
            if hfn == 14:
                header += encode_field_varint(14, key)
            elif hfn == 1 and hwt == 2:
                plain = _xor(frame[hvs:hve], region["key"])
                header += encode_field_bytes(1, _xor(plain, key))
            else:
                header += frame[htag:hve]
        out += encode_field_bytes(1, bytes(header))
    return bytes(out)


class TestWallboxVehicleIdMasking:
    """The id the app assigns a wallbox vehicle is a whole string of digits.

    No existing pass sees it: it is too short for the serial shape and it has
    no serial beside it. It is masked by its place in a named command.
    """

    @staticmethod
    def _check(frame: bytes, out: bytes) -> None:
        assert len(out) == len(frame)
        leaves = _leaves(frame, _ORACLE_PATHS)
        assert leaves
        covered: set[int] = set()
        for start, end, key in leaves:
            covered.update(range(start, end))
            before = _xor(frame[start:end], key)
            after = _xor(out[start:end], key)
            if before.isdigit():
                assert after == b"X" * len(before)
            else:
                assert after == before
        changed = {i for i in range(len(frame)) if frame[i] != out[i]}
        assert changed <= covered
        assert sanitize_frame(out, []) == out

    @pytest.mark.parametrize(("name", "index"), _VEHICLE_ID_CASES)
    def test_real_frame_masks_the_id_and_nothing_else(
        self, name: str, index: int
    ) -> None:
        frame, count = _with_digit_ids(_fixture_frame(name, index))
        assert count >= 1
        is_xor = any(r["key"] for r in _oracle_regions(frame))
        assert is_xor == ((name, index) in _VEHICLE_ID_XOR)
        self._check(frame, sanitize_frame(frame, []))

    @pytest.mark.parametrize(("name", "index"), sorted(_VEHICLE_ID_XOR))
    def test_masked_under_every_key(self, name: str, index: int) -> None:
        base, _ = _with_digit_ids(_fixture_frame(name, index))
        for key in range(1, 256):
            frame = _rekeyed(base, key)
            assert any(r["key"] == key for r in _oracle_regions(frame))
            self._check(frame, sanitize_frame(frame, []))

    def test_the_no_vehicle_sentinel_survives(self) -> None:
        frame = _fixture_frame("c376_relayed_settings_553_20261014", 1)
        out = sanitize_frame(frame, [])
        kept = [
            out[s:e]
            for s, e, k in _leaves(out, _ORACLE_PATHS)
            if _xor(out[s:e], k) == b"-1"
        ]
        assert kept

    def test_paths_match_the_table(self) -> None:
        from ecoflow_energy.ecoflow.frame_capture import _VEHICLE_ID_PATHS

        assert {k: [tuple(p) for p in v] for k, v in _VEHICLE_ID_PATHS.items()} == (
            _ORACLE_PATHS
        )

    @pytest.mark.parametrize(
        ("name", "index", "cmd", "path"),
        [
            ("bk_pv34_voltage_current", 0, (254, 22), (1300, 1, 1)),
            ("p351_frames_masked", 0, (32, 50), (58,)),
        ],
    )
    def test_a_digit_field_of_another_device_is_left_alone(
        self, name: str, index: int, cmd: tuple[int, int], path: tuple[int, ...]
    ) -> None:
        seen = 0
        root = Path(__file__).parent / "fixtures"
        data = json.loads(next(root.rglob(f"{name}.json")).read_text())
        for entry in data["frames"]:
            frame = bytes.fromhex(entry["hex"])
            for s, e, k in _leaves(frame, {cmd: [path]}):
                if _xor(frame[s:e], k).isdigit():
                    seen += 1
                    assert sanitize_frame(frame, [])[s:e] == frame[s:e]
        assert seen

    def test_synthetic_frames(self) -> None:
        def frame(cmd: tuple[int, int], field: int, value: bytes) -> bytes:
            return _header(cmd[0], cmd[1], encode_field_bytes(field, value))

        plain = frame((209, 8), 13, b"7351")
        assert sanitize_frame(plain, []) == plain.replace(b"7351", b"XXXX")
        for same in (
            frame((209, 8), 15, b"7351"),  # path nobody registered
            frame((1, 1), 13, b"7351"),  # command nobody registered
            frame((209, 8), 13, b"abcd"),  # registered, but not digits
        ):
            assert sanitize_frame(same, []) == same
        no_cmd = encode_field_bytes(
            1, encode_field_bytes(1, encode_field_bytes(13, b"7351"))
        )
        assert sanitize_frame(no_cmd, []) == no_cmd

    def test_the_helper_reads_plaintext_under_a_command_and_skips_ciphertext(
        self,
    ) -> None:
        from ecoflow_energy.ecoflow.frame_capture import _vehicle_id_fields

        wire = encode_field_bytes(13, b"7351") + encode_field_bytes(14, b"-1")
        assert _vehicle_id_fields(wire, (209, 8)) == [(2, 6)]
        assert _vehicle_id_fields(wire, (209, 9)) == []
        # A header that declares the key but sends these bytes plain: read as
        # ciphertext they would be fields of a path by chance, and the helper
        # does not walk them. The id stays on the wire, the one accepted limit.
        declared = _enc_header(209, 8, pdata_plain=_xor(wire, 7), seq=7)
        assert _vehicle_id_fields(declared) == []
        undeclared = _header(209, 8, wire)
        assert len(_vehicle_id_fields(undeclared)) == 1

    @pytest.mark.parametrize(
        "junk", [b"", b"\xff" * 12, b"\x0a\x05\x08", bytes(range(64))]
    )
    def test_the_helper_never_raises(self, junk: bytes) -> None:
        from ecoflow_energy.ecoflow.frame_capture import _vehicle_id_fields

        assert isinstance(_vehicle_id_fields(junk), list)
        assert isinstance(_vehicle_id_fields(junk, (241, 3)), list)

    def test_a_number_at_an_id_path_is_left_alone(self) -> None:
        # 48 is one byte, the digit `0`; only a string field can be an id.
        frame = _header(209, 8, encode_field_varint(13, 48))
        assert sanitize_frame(frame, []) == frame

    def test_a_long_id_is_masked_whole_and_its_neighbour_tag_survives(self) -> None:
        # Sixteen digits fit the serial shape, and the tag of a varint field 6
        # is `0`: a serial pass that ran first would take the tag with the id.
        # No cap on the length either, or the tail of a long value stays.
        digits = b"7351" * 4
        tail = encode_field_varint(6, 5)
        plain = _header(209, 8, encode_field_bytes(13, digits) + tail)
        assert sanitize_frame(plain, []) == plain.replace(digits, b"X" * 16)

    def test_a_field_that_claims_more_than_its_message_holds_is_left_alone(
        self,
    ) -> None:
        # Field 1 of the inner message claims four bytes and has two; the two
        # bytes after the whole field are digits too and are not its own.
        inner = b"\x0a\x04" + b"73"
        message = encode_field_bytes(4, encode_field_bytes(7, inner)) + b"51"
        frame = _header(241, 3, message)
        assert sanitize_frame(frame, []) == frame

    @pytest.mark.parametrize("seq", [None, 256, 512])
    def test_a_declared_key_that_is_zero_leaves_the_bytes_plain(
        self, seq: int | None
    ) -> None:
        # The device leaves `seq` out when it is 0 and the key is then 0; a
        # `seq` of 256 has a low byte of 0 too. Either way the id is plain on
        # the wire, and the frame walk must read it and not skip the header.
        field = encode_field_bytes(13, b"7351")
        frame = _enc_header(209, 8, pdata_plain=field, seq=seq)
        out = sanitize_frame(frame, [])
        assert out == frame.replace(b"7351", b"XXXX")
        assert len(out) == len(frame)
        assert sanitize_frame(out, []) == out

    def test_a_header_without_a_seq_is_read_by_the_frame_walk(self) -> None:
        from ecoflow_energy.ecoflow.frame_capture import _vehicle_id_fields

        field = encode_field_bytes(13, b"7351")
        assert (
            len(_vehicle_id_fields(_enc_header(209, 8, pdata_plain=field, seq=None)))
            == 1
        )
        # With a `seq` the same bytes are ciphertext until the key is undone.
        assert _vehicle_id_fields(_enc_header(209, 8, pdata_plain=field, seq=7)) == []

    def test_a_keyed_region_without_a_command_is_not_read_as_a_frame(self) -> None:
        # The header names no command, so its plaintext has no command to be
        # read under. The plaintext is itself a frame with a 209/8 header
        # carrying digits: read as a whole frame it would be masked, and it
        # is not a vehicle command, so it must stay as it is.
        inner = _header(209, 8, encode_field_bytes(13, b"7351"))
        key = 7
        header = (
            encode_field_varint(6, 1)
            + encode_field_varint(14, key)
            + encode_field_bytes(1, _xor(inner, key))
        )
        frame = encode_field_bytes(1, header)
        assert sanitize_frame(frame, []) == frame


# --- Network address ---------------------------------------------------------
#
# Every address is built here at run time. Text uses the documentation ranges,
# numbers are made-up private hosts, so no literal address sits in the tree.


def _dotted(*octets: int) -> bytes:
    return ".".join(str(n) for n in octets).encode()


def _lan_varint(*octets: int) -> bytes:
    """An address as a device sends it: first octet low, int32 sign-extended."""
    value = int.from_bytes(bytes(octets), "little", signed=True)
    return encode_varint(value % 2**64)


def _zero_of(size: int) -> bytes:
    return b"\x80" * (size - 1) + b"\x00"


# A value that completes a field behind each tag byte 0x30 to 0x39, by the wire
# type in its low three bits (3, 4, 6 and 7 carry nothing a walk could read).
_AFTER_DIGIT_TAG = {
    0: b"\x05",
    1: b"\x01" * 8,
    2: b"\x02\x01\x02",
    5: b"\x01" * 4,
}
# Last numbers a digit can still extend (up to 255), then ones it cannot.
_DIGIT_TAG_CASES = [(n, tag) for n in (7, 20, 25) for tag in range(0x30, 0x3A)] + [
    (n, tag) for n in (99, 100, 255) for tag in (0x30, 0x32, 0x38)
]


def _address_then_tag(value: bytes, tag: int) -> bytes:
    """Field 2 holding `value`, followed by field 6 or 7 as `tag` names it."""
    after = _AFTER_DIGIT_TAG.get(tag & 7, b"\x01")
    return encode_field_bytes(2, value) + bytes([tag]) + after


def _device_order_frame(pdata: bytes, key: int) -> tuple[bytes, int, int]:
    """One XOR header with `pdata` first, and where the masked region sits."""
    wire = _xor(pdata, key)
    header = (
        encode_field_bytes(1, wire)
        + encode_field_varint(2, 53)
        + encode_field_varint(6, 1)
        + encode_field_varint(8, 254)
        + encode_field_varint(9, 39)
        + encode_field_varint(14, key)
    )
    frame = encode_field_bytes(1, header)
    start = frame.index(wire)
    return frame, start, start + len(wire)


class TestLanAddressMasking:
    """A unit reports its own network address, as text or as a number (ADR-037)."""

    @pytest.mark.parametrize(
        "frame_of",
        [
            lambda a: _header(
                254, 39, encode_field_bytes(75, encode_field_bytes(2, a))
            ),
            lambda a: b'{"params": {"ip": "' + a + b'"}}',
        ],
        ids=["proto", "json"],
    )
    @pytest.mark.parametrize(
        "address",
        [_dotted(192, 0, 2, 7), _dotted(198, 51, 100, 255)],
        ids=["short", "long"],
    )
    def test_text_is_masked_whole_and_keeps_its_length(
        self, frame_of: Any, address: bytes
    ) -> None:
        frame = frame_of(address)
        out = sanitize_frame(frame, [])
        assert out == frame_of(b"X" * len(address))
        assert len(out) == len(frame)
        assert sanitize_frame(out, []) == out

    @pytest.mark.parametrize(("last", "tag"), _DIGIT_TAG_CASES)
    def test_a_digit_tag_after_an_address_field_survives(
        self, last: int, tag: int
    ) -> None:
        """The tags of fields 6 and 7 are the digits `0` to `9`.

        A shape alone reads such a tag as part of a last number of 7, 20 or 25,
        and leaves an address ending in 99, 100 or 255 in place.
        """
        address = _dotted(192, 0, 2, last)
        masked = b"X" * len(address)
        frame = _header(254, 39, _address_then_tag(address, tag))

        out = sanitize_frame(frame, [])

        assert out == _header(254, 39, _address_then_tag(masked, tag))
        assert sanitize_frame(out, []) == out
        if tag & 7 in (0, 1, 2, 5):  # the wire types a field walk can read
            message = _address_then_tag(masked, tag)
            fields = _wire_fields(message, 0, len(message))
            assert [(f[0], f[1]) for f in fields] == [(2, 2), (tag >> 3, tag & 7)]

    @pytest.mark.parametrize("last", [7, 255])
    def test_a_two_byte_tag_field_is_read_by_its_length(self, last: int) -> None:
        address = _dotted(198, 51, 100, last)
        after = encode_field_varint(6, 1)
        assert len(encode_varint(75 << 3 | 2)) == 2 and after[:1] == b"0"
        frame = _header(254, 39, encode_field_bytes(75, address) + after)

        out = sanitize_frame(frame, [])

        masked = encode_field_bytes(75, b"X" * len(address)) + after
        assert out == _header(254, 39, masked)

    @pytest.mark.parametrize(
        "frame",
        [
            _header(254, 39, _address_then_tag(_dotted(0, 0, 0, 0), 0x30)),
            b"ip " + _dotted(0, 0, 0, 0) + b" unset",
            _header(254, 39, _address_then_tag(_dotted(0, 0, 0, 0) + b".", 0x30)),
        ],
        ids=["field", "free_text", "field_with_a_dot"],
    )
    def test_the_unset_address_stays(self, frame: bytes) -> None:
        assert sanitize_frame(frame, []) == frame

    @pytest.mark.parametrize(
        ("address", "frame_of"),
        [
            (_dotted(192, 0, 2, 123), lambda a: b'{"ip":"' + a + b'"}'),
            (_dotted(192, 0, 2, 123), lambda a: b'\n{"ip":"' + a + b'"}'),
            (
                _dotted(192, 0, 2, 5),
                lambda a: _header(
                    254, 39, encode_field_bytes(2, b"host " + a + b" up")
                ),
            ),
        ],
        ids=["json", "json_after_newline", "inside_a_string"],
    )
    def test_free_text_is_masked_by_its_shape(
        self, address: bytes, frame_of: Any
    ) -> None:
        out = sanitize_frame(frame_of(address), [])
        assert out == frame_of(b"X" * len(address))

    @pytest.mark.parametrize(
        "run",
        [_dotted(192, 0, 2, 7, 8), _dotted(8, 192, 0, 2, 7)],
        ids=["longer_after", "longer_before"],
    )
    def test_a_longer_dotted_run_stays(self, run: bytes) -> None:
        frame = b"version " + run + b" "
        assert sanitize_frame(frame, []) == frame

    @pytest.mark.parametrize(
        "address",
        [_dotted(192, 0, 2, 7), _dotted(255, 255, 255, 255)],
        ids=["short", "longest"],
    )
    def test_a_field_ending_in_a_dot_is_masked_with_the_dot(
        self, address: bytes
    ) -> None:
        value = address + b"."
        frame = _header(254, 39, _address_then_tag(value, 0x30))
        out = sanitize_frame(frame, [])
        assert out == _header(254, 39, _address_then_tag(b"X" * len(value), 0x30))
        assert sanitize_frame(out, []) == out

    def test_the_shortest_address_field_is_masked_before_a_digit_tag(self) -> None:
        """Seven characters is the shortest quad.

        No documentation range holds one, so this made-up one is outside them.
        """
        address = _dotted(1, 2, 3, 4)
        assert len(address) == 7
        frame = _header(254, 39, _address_then_tag(address, 0x30))
        out = sanitize_frame(frame, [])
        assert out == _header(254, 39, _address_then_tag(b"X" * 7, 0x30))

    @pytest.mark.parametrize(
        ("before", "after"),
        [(b"see .", b" now"), (b"host ", b". next"), (b"see .", b". next")],
        ids=["dot_before", "dot_after", "dot_both"],
    )
    @pytest.mark.parametrize(
        "address",
        [_dotted(192, 0, 2, 7), _dotted(198, 51, 100, 200)],
        ids=["9_chars", "14_chars"],
    )
    def test_an_address_beside_a_dot_is_masked_plain_and_under_every_key(
        self, address: bytes, before: bytes, after: bytes
    ) -> None:
        plain = before + address + after
        masked = before + b"X" * len(address) + after
        assert sanitize_frame(plain, []) == masked

        pdata = encode_field_bytes(2, plain)
        at = pdata.index(address)
        for key in range(1, 256):
            frame, start, end = _device_order_frame(pdata, key)
            once = sanitize_frame(frame, [])
            assert len(once) == len(frame)
            inner = _xor(once[start:end], key)
            assert inner[at : at + len(address)] == b"X" * len(address), key
            # A longer address in free text has the limit the next test pins.
            if len(address) == 9:
                assert inner == encode_field_bytes(2, masked), key
                assert sanitize_frame(once, []) == once, key

    @pytest.mark.parametrize(
        ("address", "before", "after", "stable"),
        [
            (_dotted(198, 51, 100, 200), b"host ", b" up", False),
            (_dotted(198, 51, 100, 20), b"ip ", b" ", False),
            (_dotted(198, 51, 100, 200), b"http://", b"/x", False),
            (_dotted(198, 51, 100, 200), b"ip:", b" ", False),
            (_dotted(192, 0, 2, 7), b"host ", b" up", True),
            (_dotted(198, 51, 100, 200), b"", b"", True),
        ],
        ids=["host_14", "ip_13", "url_14", "colon_14", "host_9", "whole_field_14"],
    )
    def test_a_second_pass_never_uncovers_an_address_under_a_key(
        self, address: bytes, before: bytes, after: bytes, stable: bool
    ) -> None:
        """Some 13 and 14 character cases in free text are not byte stable.

        What has to hold under every key: no byte of the address comes back, the
        length stays and nothing outside the XOR-masked region moves. A second
        pass can write the filler straight onto the wire, so a byte is then the
        filler either under the key or on the wire.
        """
        pdata = encode_field_bytes(2, before + address + after)
        at = pdata.index(address)
        for key in range(1, 256):
            frame, start, end = _device_order_frame(pdata, key)
            once = sanitize_frame(frame, [])
            twice = sanitize_frame(once, [])
            assert len(once) == len(twice) == len(frame)
            first = _xor(once[start:end], key)[at : at + len(address)]
            assert first == b"X" * len(address), key
            wire = twice[start + at : start + at + len(address)]
            second = _xor(twice[start:end], key)[at : at + len(address)]
            assert all(ord("X") in pair for pair in zip(wire, second, strict=True)), key
            for out in (once, twice):
                assert out[:start] == frame[:start], key
                assert out[end:] == frame[end:], key
            if stable:
                assert twice == once, key

    def test_the_numeric_pass_reads_the_frame_before_the_serial_pass(self) -> None:
        """The serial pass takes the tag of the field behind a serial.

        Field 8 starts with the byte `B`, so after that pass the walk no longer
        reaches field 1641.
        """
        head = encode_field_bytes(2, _CASE_E_SERIAL)
        head += encode_field_bytes(8, b"\x07\x07") + encode_varint(1641 << 3)
        frame = _header(254, 22, head + _lan_varint(192, 168, 1, 20))

        out = sanitize_frame(frame, [])

        assert len(out) == len(frame)
        assert encode_varint(1641 << 3) + _zero_of(5) in out
        assert _lan_varint(192, 168, 1, 20) not in out

    def test_the_accepted_limits_of_the_text_form(self) -> None:
        """Two accepted limits, pinned so that a change to either shows.

        A control byte from 7 to 16 before an address in free text is read as a
        length, and the digits past it stay. An address that ends a longer
        string takes a digit tag after it into its last number.
        """
        tabbed = b"\t" + _dotted(192, 0, 2, 12) + b"3"
        assert sanitize_frame(tabbed, []) == b"\t" + b"X" * 9 + b"23"

        address = _dotted(192, 0, 2, 5)
        tail = encode_field_bytes(6, b"\x01\x02")
        frame = _header(254, 39, encode_field_bytes(2, b"host " + address) + tail)
        assert tail[:1] == b"2"
        out = sanitize_frame(frame, [])
        assert out == frame.replace(address + b"2", b"X" * (len(address) + 1))

    @pytest.mark.parametrize(("last", "tag"), _DIGIT_TAG_CASES)
    def test_an_address_field_under_every_key_is_masked_and_stays_masked(
        self, last: int, tag: int
    ) -> None:
        address = _dotted(192, 0, 2, last)
        dirty = encode_field_bytes(75, _address_then_tag(address, tag))
        clean = encode_field_bytes(75, _address_then_tag(b"X" * len(address), tag))

        for key in range(1, 256):
            frame = _enc_header(254, 39, pdata_plain=dirty, seq=key)
            once = sanitize_frame(frame, [])
            assert len(once) == len(frame)
            assert sanitize_frame(once, []) == once, f"key {key:#x}: second pass"
            unmasked = _unmask_pdata(_decode_first_header(once))
            assert unmasked == clean, f"key {key:#x}"

    @pytest.mark.parametrize(
        ("cmd", "number", "octets", "size"),
        [
            ((254, 22), 1641, (10, 0, 0, 1), 4),
            ((254, 22), 1642, (192, 168, 1, 20), 5),
            ((2, 1), 29, (192, 168, 1, 200), 10),
            ((2, 1), 29, (172, 16, 0, 1), 4),
            ((2, 1), 29, (169, 254, 7, 99), 5),
        ],
    )
    def test_a_numeric_address_becomes_a_zero_of_the_same_length(
        self, cmd: tuple[int, int], number: int, octets: tuple[int, ...], size: int
    ) -> None:
        value = _lan_varint(*octets)
        assert len(value) == size
        tag = encode_varint(number << 3)
        tail = encode_field_varint(8, 5)
        frame = _header(*cmd, tag + value + tail)

        out = sanitize_frame(frame, [])

        assert out == _header(*cmd, tag + _zero_of(size) + tail)
        assert len(out) == len(frame)
        assert sanitize_frame(out, []) == out
        # Both readers of the integration get 0 and stop where the value ended.
        at = out.index(tag + _zero_of(size)) + len(tag)
        assert _read_varint(memoryview(out), at) == (0, at + size)
        assert _DecodeVarint(out, at) == (0, at + size)

    @pytest.mark.parametrize(
        "value",
        [
            encode_varint(0),
            encode_varint(2**24 - 1),
            _lan_varint(10, 0, 0, 0),
            _lan_varint(172, 15, 0, 1),
            _lan_varint(172, 32, 0, 1),
            _lan_varint(100, 64, 0, 1),
            _lan_varint(192, 169, 0, 1),
            _lan_varint(192, 0, 2, 7),
            # Too wide for an int32, though its low 32 bits read as an address.
            encode_varint(2**32 + int.from_bytes(bytes((10, 0, 0, 1)), "little")),
        ],
        ids=[
            "zero",
            "small",
            "no_host",
            "below_172_16",
            "above_172_31",
            "isp_range",
            "next_to_192_168",
            "documentation",
            "wider_than_int32",
        ],
    )
    def test_any_other_value_at_a_registered_place_stays(self, value: bytes) -> None:
        frame = _header(2, 1, encode_varint(29 << 3) + value)
        assert _lan_address_fields(frame) == []
        assert sanitize_frame(frame, []) == frame

    def test_generated_message_classes_read_a_masked_frame(self) -> None:
        """Stand-ins for the over-long zero, not classes of a parser path.

        Neither the Smart Plug nor the Stream parser uses a generated class for
        these commands. `JTS1BpStaReport` declares a field 29 (`bp_full_cap`)
        and does not declare field 1641, so it covers a known and an unknown one.
        """
        # A declared field after each address shows where the parser resumed.
        after = encode_field_varint(2, 55)
        plug_tag, stream_tag = encode_varint(29 << 3), encode_varint(1641 << 3)
        frame = _header(
            2, 1, plug_tag + _lan_varint(192, 168, 1, 200) + after
        ) + _header(254, 22, stream_tag + _lan_varint(192, 168, 1, 20) + after)

        out = sanitize_frame(frame, [])

        assert out == _header(2, 1, plug_tag + _zero_of(10) + after) + _header(
            254, 22, stream_tag + _zero_of(5) + after
        )
        envelope = HeaderMessage()
        envelope.ParseFromString(out)
        assert [(h.cmd_func, h.cmd_id) for h in envelope.header] == [
            (2, 1),
            (254, 22),
        ]
        for header in envelope.header:
            report = JTS1BpStaReport()
            report.ParseFromString(header.pdata)
            assert (report.bp_full_cap, report.bp_soc) == (0, 55)

    @pytest.mark.parametrize("source", ["stream_fixture", "plug_synthetic"])
    def test_a_numeric_address_under_every_key_is_masked_and_stays_masked(
        self, source: str
    ) -> None:
        if source == "stream_fixture":
            cmd = (254, 22)
            headers, _ = decode_header_message(_pv34_frames()[0])
            clean_pdata = next(
                bytes.fromhex(h["pdata"])
                for h in headers
                if (h["cmd_func"], h["cmd_id"]) == cmd
            )
            # The committed frame holds zeros; put made-up addresses back.
            dirty = bytearray(clean_pdata)
            spans = [
                (start, end)
                for number, wire_type, _, start, end in _wire_fields(
                    clean_pdata, 0, len(clean_pdata)
                )
                if number in (1641, 1642) and wire_type == 0
            ]
            assert len(spans) == 2
            for start, end in spans:
                assert clean_pdata[start:end] == _zero_of(end - start)
                last = {4: 2, 5: 20}[end - start]
                dirty[start:end] = _lan_varint(192, 168, 1, last)
            dirty_pdata = bytes(dirty)
        else:
            cmd = (2, 1)
            tag = encode_varint(29 << 3)
            head = encode_field_varint(8, 120) + tag
            tail = encode_field_varint(10, 345)
            dirty_pdata = head + _lan_varint(192, 168, 1, 200) + tail
            clean_pdata = head + _zero_of(10) + tail
        assert len(dirty_pdata) == len(clean_pdata)
        assert dirty_pdata != clean_pdata

        for key in range(1, 256):
            frame = _enc_header(*cmd, pdata_plain=dirty_pdata, seq=key)
            clean = _enc_header(*cmd, pdata_plain=clean_pdata, seq=key)
            once = sanitize_frame(frame, [])
            assert len(once) == len(frame)
            assert sanitize_frame(once, []) == once, f"key {key:#x}: second pass"
            assert once == sanitize_frame(clean, []), f"key {key:#x}"
            unmasked = _unmask_pdata(_decode_first_header(once))
            assert _lan_address_fields(unmasked, cmd) == [], f"key {key:#x}"

    @pytest.mark.parametrize(
        "tail", [b"", encode_field_varint(6, 1)], ids=["at_the_end", "before_a_digit"]
    )
    def test_one_pass_masks_a_long_address_and_its_neighbour(self, tail: bytes) -> None:
        """Both address text passes run before the anchored pass.

        The 15 `X` it writes fullmatch `_SERIAL_RUN` and so anchor their
        message; a later pass would leave the neighbour for a second call. Only
        three-digit octets reach 15 characters, so this is the broadcast one.
        """
        address = _dotted(255, 255, 255, 255)
        name = b"neighbourname1"
        assert len(address) == 15 and len(name) == 14

        def message(first: bytes, second: bytes) -> bytes:
            return (
                encode_field_varint(1, 1)
                + encode_field_bytes(2, first)
                + encode_field_bytes(3, second)
                + tail
            )

        once = _plain_passes(message(name, address), [])

        assert once == message(b"X" * 14, b"X" * 15)
        assert _plain_passes(once, []) == once


# --- Network names in JSON frames --------------------------------------------

# Built here at run time: a hardware address from the documentation range of
# RFC 7042 and a made-up network name.
_DOC_MAC = bytes((0x00, 0x00, 0x5E, 0x00, 0x53, 0xA1)).hex()
_DOC_SSID = "Test" + "Net"


def _compact_json(value: Any, *, ensure_ascii: bool = True) -> bytes:
    text = json.dumps(value, separators=(",", ":"), ensure_ascii=ensure_ascii)
    return text.encode()


def _status_frame(device: str, ssid: str, ap_ssid: str, mac: str) -> bytes:
    """A JSON status frame with every place a network name or id is sent."""
    return _compact_json(
        {
            "id": f"testdev-{device}",
            "src": f"testdev-{device}",
            "dst": f"testdev-{device}/rpc",
            "result": {
                "sta": {"ssid": ssid, "rssi": -41},
                "ap": {"ssid": f"Testdev-{ap_ssid}"},
                "mac": mac,
            },
        }
    )


def _dirty_status_frame() -> bytes:
    return _status_frame(_DOC_MAC, _DOC_SSID, _DOC_MAC.upper(), _DOC_MAC.upper())


def _clean_status_frame() -> bytes:
    """`_dirty_status_frame` with every value that has to go overwritten."""
    suffix = "X" * len(_DOC_MAC)
    ap_value = "X" * len(f"Testdev-{_DOC_MAC}")
    out = _status_frame(suffix, "X" * len(_DOC_SSID), suffix, suffix)
    return out.replace(f"Testdev-{suffix}".encode(), ap_value.encode())


class TestJsonNetworkMasking:
    """Network names and ids in a JSON frame (ADR-038)."""

    def test_every_name_and_id_goes_and_the_frame_still_parses(self) -> None:
        frame = _dirty_status_frame()

        out = sanitize_frame(frame, [])

        assert out == _clean_status_frame()
        assert len(out) == len(frame)
        parsed = json.loads(out)
        assert parsed["id"] == "testdev-" + "X" * 12
        assert parsed["result"]["sta"]["rssi"] == -41

    def test_whitespace_around_the_colon_is_read(self) -> None:
        frame = b'{"ssid" :\r\n\t "TestNet","mac": "abc"}'

        out = sanitize_frame(frame, [])

        assert out == b'{"ssid" :\r\n\t "XXXXXXX","mac": "XXX"}'

    @pytest.mark.parametrize(
        ("value", "ensure_ascii"),
        [
            ('Te"st', True),
            ('Test"', True),
            ("Test\\", True),
            ("T\u00fcst", True),
            ("T\u00fcst", False),
        ],
        ids=["quote", "quote_last", "backslash_last", "u_escape", "utf8"],
    )
    @pytest.mark.parametrize("key", ["ssid", "mac"])
    def test_an_escaped_value_is_masked_to_its_true_end(
        self, key: str, value: str, ensure_ascii: bool
    ) -> None:
        frame = _compact_json({key: value, "rssi": -41}, ensure_ascii=ensure_ascii)
        inner = _compact_json(value, ensure_ascii=ensure_ascii)[1:-1]

        out = sanitize_frame(frame, [])

        assert out == frame.replace(inner, b"X" * len(inner))
        assert json.loads(out) == {key: "X" * len(inner), "rssi": -41}

    @pytest.mark.parametrize(
        ("cut", "expected"),
        [
            (b'{"ssid":"Test', b'{"ssid":"XXXX'),
            (b'{"ssid":"Test\\', b'{"ssid":"XXXXX'),
            (b'{"ssi', b'{"ssi'),
            (b'{"ssid"', b'{"ssid"'),
            (b'{"ssid":', b'{"ssid":'),
            (b'{"ssid":"', b'{"ssid":"'),
        ],
        ids=[
            "inside_value",
            "after_backslash",
            "inside_key",
            "after_key",
            "after_colon",
            "after_quote",
        ],
    )
    def test_a_cut_frame_shows_nothing_of_the_value(
        self, cut: bytes, expected: bytes
    ) -> None:
        assert sanitize_frame(cut, []) == expected

    @pytest.mark.parametrize(
        "frame",
        [
            b'{"ssid":null,"mac":12,"sta":{"ssid":true},"ap":{"mac":{"a":"b"}}}',
            b'{"name":"Kitchen","lat":52.5}',
            f'{{"SSID":"abc","bssid":"{_DOC_MAC}","staMac":"abc","ssid2":"abc"}}'.encode(),
            rb'{"body":"{\"ssid\":\"abc\"}"}',
        ],
        ids=["no_string", "name_and_lat", "other_keys", "escaped_nested_key"],
    )
    def test_what_is_not_a_listed_string_stays(self, frame: bytes) -> None:
        assert sanitize_frame(frame, []) == frame

    @pytest.mark.parametrize(
        "value",
        [
            b"t-1700000000000",
            b"t-1700000000000/rpc",
            f"testdev-{_DOC_MAC[:-1]}".encode(),
            f"testdev-{_DOC_MAC}z".encode(),
            f"testdev-{_DOC_MAC} ".encode(),
            f"testdev{_DOC_MAC}".encode(),
        ],
        ids=[
            "ms_timestamp",
            "ms_timestamp_slash",
            "eleven_hex",
            "letter_behind",
            "space_behind",
            "no_hyphen",
        ],
    )
    def test_a_suffix_of_another_shape_stays(self, value: bytes) -> None:
        frame = b'{"id":"' + value + b'"}'
        assert sanitize_frame(frame, []) == frame

    def test_a_twelve_digit_date_time_is_masked_as_an_accepted_limit(self) -> None:
        frame = b'{"id":"run-202611291200"}'

        assert sanitize_frame(frame, []) == b'{"id":"run-XXXXXXXXXXXX"}'

    def test_json_inside_a_protobuf_field_is_masked_up_to_the_next_tag(
        self,
    ) -> None:
        after = encode_field_varint(2, 55)
        assert after[0] < 0x20

        def frame_with(value: bytes) -> bytes:
            text = encode_field_bytes(1, b'{"ssid":"' + value)
            return _header(254, 22, text + after)

        out = sanitize_frame(frame_with(b"TestNet"), [])

        assert out == frame_with(b"XXXXXXX")

    def test_sanitizing_twice_changes_nothing(self) -> None:
        once = sanitize_frame(_dirty_status_frame(), [])

        assert sanitize_frame(once, []) == once

    def test_the_names_under_every_key_stay_masked(self) -> None:
        """A second pass may write the filler straight onto the wire.

        So the invariants for values of any length are that no value byte comes
        back, the length stays and nothing outside the XOR-masked region moves.
        """
        dirty, clean = _dirty_status_frame(), _clean_status_frame()
        masked = [
            i for i, (a, b) in enumerate(zip(dirty, clean, strict=True)) if a != b
        ]
        for key in range(1, 256):
            frame, start, end = _device_order_frame(dirty, key)
            once = sanitize_frame(frame, [])
            twice = sanitize_frame(once, [])
            assert len(once) == len(twice) == len(frame)
            plain = _xor(once[start:end], key)
            assert all(plain[i] == ord("X") for i in masked), key
            plain_twice = _xor(twice[start:end], key)
            assert all(
                ord("X") in (plain_twice[i], twice[start + i]) for i in masked
            ), key
            for out in (once, twice):
                assert out[:start] == frame[:start], key
                assert out[end:] == frame[end:], key

    @pytest.mark.parametrize("name", [_DOC_SSID, _DOC_SSID + "1"], ids=["7", "8"])
    def test_a_short_name_under_every_key_is_stable(self, name: str) -> None:
        """Up to 8 characters; from 9 a second pass moves the JSON around it."""
        dirty = _compact_json({"ssid": name, "rssi": -41})
        clean = _compact_json({"ssid": "X" * len(name), "rssi": -41})
        for key in range(1, 256):
            frame, start, end = _device_order_frame(dirty, key)
            once = sanitize_frame(frame, [])
            assert _xor(once[start:end], key) == clean, key
            assert sanitize_frame(once, []) == once, f"key {key:#x}: second pass"

    def test_a_cut_through_a_suffix_stores_none_of_it(self) -> None:
        head = b'{"id":"testdev-'
        payload = head + _DOC_MAC.encode() + b'","rssi":-41}'

        entry = build_frame_entry("t/property", payload, [], len(head) + 6)

        assert entry["truncated"] is True
        assert bytes.fromhex(entry["hex"]) == head + b"X" * 6

    @pytest.mark.parametrize(
        ("before", "after"),
        [
            (b'{"id":"', b'"}'),
            (b'{"dst":"', b'/rpc"}'),
        ],
        ids=["quote_behind", "slash_behind"],
    )
    def test_a_uuid_in_json_still_goes_whole(self, before: bytes, after: bytes) -> None:
        """The last group of a UUID is a hyphen and 12 hex digits too."""
        uuid = _synthetic_uuid()

        out = sanitize_frame(before + uuid + after, [])

        assert out == before + b"X" * len(uuid) + after

    def test_a_uuid_before_field_4_still_goes_whole(self) -> None:
        """The tag of a length-delimited field 4 is the byte of a quote."""
        uuid = _synthetic_uuid()
        after = encode_field_bytes(4, b"ab")
        assert after[:1] == b'"'

        def frame_with(value: bytes) -> bytes:
            return _header(254, 22, encode_field_bytes(1, value) + after)

        out = sanitize_frame(frame_with(uuid), [])

        assert out == frame_with(b"X" * len(uuid))

    def test_a_cut_behind_a_backslash_keeps_the_next_tag(self) -> None:
        after = encode_field_varint(2, 55)

        def frame_with(value: bytes) -> bytes:
            return encode_field_bytes(1, b'{"ssid":"' + value) + after

        out = sanitize_frame(frame_with(b"Test\\"), [])

        assert out == frame_with(b"XXXXX")
        assert _read_varint(memoryview(out), len(out) - 1) == (55, len(out))

    def test_a_cut_value_before_a_later_field_is_masked_past_its_tag(
        self,
    ) -> None:
        """Accepted limit: only the tag of fields 1 to 3 is a control byte."""
        text = encode_field_bytes(1, b'{"ssid":"Test')
        after = encode_field_varint(5, 55)
        assert min(after) >= 0x20

        out = sanitize_frame(text + after, [])

        assert out == encode_field_bytes(1, b'{"ssid":"Test')[:-4] + b"XXXXXX"


def _synthetic_uuid() -> bytes:
    return "-".join(("a1b2c3d4", "0000", "4000", "8000", _DOC_MAC)).encode()


# The stand-in for a named identifier the caller passes to the sanitizer.
_NAMED = "test_password"


def _older_shapes() -> dict[str, bytes]:
    """One made-up value for every shape an earlier pass masks."""
    serial = "TESTSERIAL000001"
    colon = ":".join(_DOC_MAC[i : i + 2] for i in range(0, 12, 2))
    uuid = _synthetic_uuid().decode()
    shapes = {
        "named": _NAMED,
        "mac_colon": colon,
        "mac_hyphen": colon.replace(":", "-"),
        "mac_eight_octets": colon + ":00:01",
        "address": ".".join(("192", "0", "2", "7")),
        "serial": serial,
        "uuid": uuid,
        "uuid_upper": uuid.upper(),
        "uuid_behind_a_name": "model-" + uuid,
        "hex_joined_to_serial": f"{_DOC_MAC}-{serial}",
        "serial_then_hex": f"{serial}-{_DOC_MAC}",
        "time_zone": "Europe/Testville",
        "coordinates": "-71.1234,42.1234",
    }
    return {name: value.encode() for name, value in shapes.items()}


def _older_frames() -> dict[str, bytes]:
    """Every shape in every place a new pass reads, and the masks by place."""
    frames: dict[str, bytes] = {}
    for name, value in _older_shapes().items():
        frames[f"{name}-quote"] = b'{"id":"' + value + b'"}'
        frames[f"{name}-slash"] = b'{"id":"' + value + b'/rpc"}'
        frames[f"{name}-suffix"] = b'{"id":"model-' + value + b'"}'
        frames[f"{name}-ssid"] = b'{"ssid":"' + value + b'"}'
        frames[f"{name}-mac"] = b'{"mac":"' + value + b'"}'
        frames[f"{name}-field4"] = _header(
            254, 22, encode_field_bytes(1, value) + encode_field_bytes(4, b"ab")
        )
    serial = encode_field_bytes(1, b"TESTSERIAL000001")
    for name, neighbour in (
        ("anchored", b"neighbour_01"),
        ("anchored_suffix", f"model-{_DOC_MAC}".encode()),
        ("anchored_json", b'{"ssid":"TestNet"}'),
    ):
        pdata = serial + encode_field_bytes(2, neighbour)
        frames[name] = _header(254, 22, pdata + encode_field_bytes(4, b"ab"))
    frames["delimited"] = _header(254, 22, encode_field_bytes(3, b"ABCDEF012345"))
    frames["vehicle_id"] = _header(2, 133, encode_field_bytes(4, b"1234"))
    frames["numeric_address"] = _header(
        254,
        22,
        encode_field_bytes(1, b'{"ssid":"TestNet"}')
        + encode_varint(1641 << 3)
        + _lan_varint(192, 168, 1, 20),
    )
    return frames


@pytest.mark.parametrize("name", sorted(_older_frames()))
def test_the_json_passes_switch_no_older_mask_off(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every byte masked without the two JSON passes is masked with them."""
    frame = _older_frames()[name]
    on = sanitize_frame(frame, [_NAMED])
    monkeypatch.setattr(frame_capture, "_mask_json_network_values", lambda raw: raw)
    monkeypatch.setattr(frame_capture, "_JOINED_MAC_SUFFIX", re.compile(rb"(?!)()"))
    off = sanitize_frame(frame, [_NAMED])

    # A bare value with no pass of its own in this place proves nothing.
    assert off != frame, "the older passes found nothing to compare"
    assert len(on) == len(off) == len(frame)
    shrunk = [i for i, byte in enumerate(frame) if off[i] != byte and on[i] == byte]
    assert shrunk == []


# A JSON value cut off inside a protobuf field, with no closing quote.
_CUT_VALUE = b'{"ssid":"Te'
_LATER_FIELDS = (5, 9, 15)


def _assert_stable(frame: bytes, out: bytes) -> None:
    assert len(out) == len(frame)
    assert sanitize_frame(out, []) == out


@pytest.mark.parametrize("later", _LATER_FIELDS)
def test_a_cut_value_keeps_the_name_beside_a_serial_masked(later: int) -> None:
    name = b"neighbour_01"
    pdata = (
        encode_field_bytes(1, b"TESTSERIAL000001")
        + encode_field_bytes(2, _CUT_VALUE)
        + encode_field_bytes(later, name)
    )
    frame = _header(254, 22, pdata)

    out = sanitize_frame(frame, [])

    assert name not in out
    _assert_stable(frame, out)


@pytest.mark.parametrize("later", _LATER_FIELDS)
def test_a_cut_value_keeps_a_whole_field_identifier_masked(later: int) -> None:
    identifier = b"ABCDEF012345"
    pdata = encode_field_bytes(2, _CUT_VALUE) + encode_field_bytes(later, identifier)
    frame = _header(254, 22, pdata)

    out = sanitize_frame(frame, [])

    assert identifier not in out
    _assert_stable(frame, out)


@pytest.mark.parametrize("before", ["cmd_func", "cmd_id"])
@pytest.mark.parametrize("value", ["numeric_address", "vehicle_id"])
def test_a_cut_value_keeps_the_masks_by_place(value: str, before: str) -> None:
    """The cut value runs over a command tag of the header that names the place."""
    if value == "numeric_address":
        command, tag = (2, 1), encode_varint(29 << 3)
        dirty = _lan_varint(192, 168, 1, 20)
        clean = _zero_of(len(dirty))
    else:
        command, tag = (209, 8), encode_varint(13 << 3 | 2) + encode_varint(4)
        dirty, clean = b"1234", b"XXXX"
    cut = encode_field_bytes(25, _CUT_VALUE)
    func = encode_field_varint(8, command[0])
    ident = encode_field_varint(9, command[1])
    tail = cut + func + ident if before == "cmd_func" else func + cut + ident
    frame = encode_field_bytes(1, encode_field_bytes(1, tag + dirty) + tail)

    out = sanitize_frame(frame, [])

    assert tag + clean in out
    _assert_stable(frame, out)


# A linked group id as a Stream reports it (field 984 of 254/21), a dummy.
_GROUP_ID = 987_654_321
_GROUP_ROLE = 1


def _group_report() -> bytes:
    """The plaintext of one 254/21 report: group id and role, nothing else."""
    return encode_field_varint(984, _GROUP_ID) + encode_field_varint(990, _GROUP_ROLE)


def _group_id_value(pdata: bytes) -> int | None:
    """Field 984 of one plaintext 254/21 payload, or None when absent."""
    for field_num, _wire_type, raw in _iter_fields(pdata):
        if field_num == 984:
            return _DecodeVarint(raw, 0)[0]
    return None


class TestLinkedGroupIdMasking:
    """The linked group id is tied to the owner's account (#753)."""

    def test_plain_report_reads_zero_and_keeps_role_and_length(self) -> None:
        frame = _header(254, 21, _group_report())
        out = sanitize_frame(frame, [])
        assert len(out) == len(frame)
        pdata = bytes.fromhex(decode_header_message(out)[0][0]["pdata"])
        assert _group_id_value(pdata) == 0
        role = parse_stream_proto_message(frame)["linked_system_role"]
        assert role is not None
        assert parse_stream_proto_message(out)["linked_system_role"] == role
        assert sanitize_frame(out, []) == out

    def test_xor_masked_report_reads_zero_under_its_key(self) -> None:
        frame = _enc_header(254, 21, pdata_plain=_group_report(), seq=7)
        assert _group_id_value(_unmask_pdata(decode_header_message(frame)[0][0])) == (
            _GROUP_ID
        )
        out = sanitize_frame(frame, [])
        assert len(out) == len(frame)
        assert _group_id_value(_unmask_pdata(decode_header_message(out)[0][0])) == 0


# Field 6 is a Unix timestamp above the value bound, so it reads by presence.
_WRITE_NAMES = {"field:254/17:6": True, "field:254/17:102": 13}


def _write_pdata() -> bytes:
    """A `254/17` write payload: timestamp in field 6, the setting in 102."""
    return encode_field_varint(6, 1_785_000_000) + encode_field_varint(102, 13)


class TestWriteFrameReadings:
    """A write has no parser, so its field numbers are its readings (#835)."""

    def test_a_plain_write_names_its_fields(self) -> None:
        frame = _header(254, 17, _write_pdata())
        assert write_frame_readings("set", frame) == _WRITE_NAMES

    def test_a_masked_write_gives_the_same_names(self) -> None:
        frame = _enc_header(254, 17, pdata_plain=_write_pdata(), enc_type=1, seq=7)
        # The control: read as plain, the bytes on the wire name other fields.
        on_the_wire = bytes(b ^ 7 for b in _write_pdata())
        assert write_frame_readings("set", _header(254, 17, on_the_wire)) != (
            _WRITE_NAMES
        )
        assert write_frame_readings("set", frame) == _WRITE_NAMES

    def test_a_masked_write_without_a_seq_gives_no_names(self) -> None:
        frame = _enc_header(254, 17, pdata_plain=_write_pdata(), enc_type=1, seq=None)
        assert write_frame_readings("set", frame) == {}

    def test_a_single_header_frame_reads_its_field_2_payload(self) -> None:
        header = encode_field_varint(8, 254) + encode_field_varint(9, 17)
        frame = encode_field_bytes(1, header) + encode_field_bytes(2, _write_pdata())
        assert write_frame_readings("set", frame) == _WRITE_NAMES

    def test_a_reply_gives_its_names(self) -> None:
        frame = _header(254, 17, _write_pdata())
        assert write_frame_readings("set_reply", frame) == _WRITE_NAMES

    @pytest.mark.parametrize("topic_class", ["property", "get_reply", ""])
    def test_only_writes_and_replies_are_read(self, topic_class: str) -> None:
        frame = _header(254, 17, _write_pdata())
        assert write_frame_readings(topic_class, frame) == {}

    def test_a_cut_field_keeps_what_was_read_before_it(self) -> None:
        pdata = _write_pdata() + encode_field_bytes(3, b"abcdef")[:-3]
        frame = _header(254, 17, pdata)
        assert write_frame_readings("set", frame) == _WRITE_NAMES

    def test_a_truncated_frame_does_not_raise(self) -> None:
        frame = _header(254, 17, _write_pdata())
        for cut in range(len(frame)):
            assert isinstance(write_frame_readings("set", frame[:cut]), dict)

    def test_the_names_never_reach_the_export(self) -> None:
        buffer = TypedFrameBuffer(keys_max=4, per_key_max=4, write_reserve=2)
        frame = _header(254, 17, _write_pdata())
        buffer.add(
            "set:proto/254.17",
            _entry(0.0, hex=frame.hex(), write=True),
            readings=write_frame_readings("set", frame),
        )
        assert buffer.stats()["per_key"]["set:proto/254.17"]["novel"] == 1
        exported = json.dumps([buffer.frames(), buffer.stats()])
        assert "field:" not in exported


class TestSignedWriteReadings:
    """A negative int32 is a 10-byte varint and reads as the number it is."""

    MINUS_ONE = (1 << 64) - 1
    NAME = "field:254/17:102"

    @staticmethod
    def _write(value: int) -> bytes:
        return _header(254, 17, encode_field_varint(102, value))

    def test_a_negative_value_reads_signed(self) -> None:
        readings = write_frame_readings("set", self._write(self.MINUS_ONE))
        assert readings == {self.NAME: -1}
        assert readings[self.NAME] is not True

    def test_a_second_negative_value_is_novel_and_the_bytes_stay(self) -> None:
        buffer = TypedFrameBuffer(keys_max=4, per_key_max=10, write_reserve=2)
        frames = [self._write(self.MINUS_ONE), self._write(self.MINUS_ONE - 1)]
        for frame in frames:
            entry = build_frame_entry("/open/acct/set", frame, [], 4096)
            buffer.add(
                "set:proto/254.17", entry, readings=write_frame_readings("set", frame)
            )
            assert entry["hex"] == frame.hex()
        assert buffer.stats()["per_key"]["set:proto/254.17"]["novel"] == 2

    def test_a_large_unsigned_value_still_reads_by_presence(self) -> None:
        readings = write_frame_readings("set", self._write((1 << 63) - 1))
        assert readings == {self.NAME: True}

    def test_a_large_negative_value_reads_by_presence(self) -> None:
        """-2**30 is far from a setting: the bound applies to the magnitude."""
        readings = write_frame_readings("set", self._write((1 << 64) - (1 << 30)))
        assert readings == {self.NAME: True}


_WRITE_KEY = "set:proto/254.17"


def _timed_write(
    ts: int, setting: int | None = None, counter: int | None = None
) -> bytes:
    """A `254/17` write: a moving timestamp, an optional counter and setting.

    Shaped like the periodic writes a Stream Ultra X sends (timestamp in
    field 6) with the setting the app moves in field 102. Built here because
    the recorded download of #753 is not part of the repository.
    """
    pdata = encode_field_varint(6, ts)
    if counter is not None:
        pdata += encode_field_varint(7, counter)
    if setting is not None:
        pdata += encode_field_varint(102, setting)
    return _header(254, 17, pdata)


def _add_write(buffer: TypedFrameBuffer, offset: float, frame: bytes) -> None:
    buffer.add(
        _WRITE_KEY,
        _entry(offset, hex=frame.hex(), write=True),
        readings=write_frame_readings("set", frame),
    )


def _novel_frames(buffer: TypedFrameBuffer) -> list[bytes]:
    bucket = buffer._buckets[_WRITE_KEY]
    return [bytes.fromhex(entry["hex"]) for _seq, entry in bucket.novel]


class TestWriteValueNovelty:
    """A write on a field the type already used is kept when its value is new (#835)."""

    def _periodic(self, buffer: TypedFrameBuffer, count: int) -> None:
        for n in range(count):
            _add_write(
                buffer, n * 5.0, _timed_write(1_785_000_000 + n * 300, counter=n)
            )

    def test_the_second_setting_write_is_kept(self) -> None:
        buffer = TypedFrameBuffer(keys_max=4, per_key_max=10, write_reserve=2)
        self._periodic(buffer, 50)
        first = _timed_write(1_785_020_000, setting=18)
        second = _timed_write(1_785_020_300, setting=15)
        _add_write(buffer, 260.0, first)
        self._periodic(buffer, 5)
        _add_write(buffer, 300.0, second)
        self._periodic(buffer, 20)
        kept = _novel_frames(buffer)
        assert first in kept
        assert second in kept

    def test_the_same_value_again_is_not_kept(self) -> None:
        buffer = TypedFrameBuffer(keys_max=4, per_key_max=10, write_reserve=2)
        _add_write(buffer, 0.0, _timed_write(1_785_020_000, setting=18))
        before = len(_novel_frames(buffer))
        _add_write(buffer, 5.0, _timed_write(1_785_020_300, setting=18))
        assert len(_novel_frames(buffer)) == before

    def test_a_moving_counter_stops_claiming_slots(self) -> None:
        buffer = TypedFrameBuffer(keys_max=4, per_key_max=10, write_reserve=2)
        self._periodic(buffer, 8)
        after_eight = len(_novel_frames(buffer))
        self._periodic(buffer, 100)
        # The control: the counter did claim novelty while it counted up to
        # the bound, and the cap holds it at eight frames.
        assert 1 < after_eight <= 8
        assert len(_novel_frames(buffer)) <= 8
        bucket = buffer._buckets[_WRITE_KEY]
        assert bucket.values_seen["field:254/17:7"] is None
        before = list(bucket.novel)
        self._periodic(buffer, 20)
        assert list(buffer._buckets[_WRITE_KEY].novel) == before

    def test_the_ninth_value_of_a_field_is_not_kept(self) -> None:
        buffer = TypedFrameBuffer(keys_max=4, per_key_max=10, write_reserve=2)
        # Eight counter values are all new; the ninth is the first past the
        # bound and must not claim a slot (the control is the eighth, kept).
        for n in range(8):
            _add_write(buffer, n * 5.0, _timed_write(1_785_000_000 + n, counter=n))
        bucket = buffer._buckets[_WRITE_KEY]
        assert bucket.values_seen["field:254/17:7"] == set(range(8))
        before = list(bucket.novel)
        ninth = _timed_write(1_785_000_100, counter=8)
        _add_write(buffer, 100.0, ninth)
        assert list(bucket.novel) == before
        assert ninth not in _novel_frames(buffer)
        assert bucket.values_seen["field:254/17:7"] is None

    def test_a_timestamp_above_the_bound_never_counts_by_value(self) -> None:
        buffer = TypedFrameBuffer(keys_max=4, per_key_max=10, write_reserve=2)
        for n in range(30):
            _add_write(buffer, n * 5.0, _timed_write(1_785_000_000 + n))
        bucket = buffer._buckets[_WRITE_KEY]
        assert bucket.values_seen["field:254/17:6"] is None
        assert len(bucket.novel) == 1

    def test_a_write_type_keeps_up_to_eight_novel_frames(self) -> None:
        buffer = TypedFrameBuffer(keys_max=4, per_key_max=10, write_reserve=2)
        for n, setting in enumerate(range(10, 18)):
            _add_write(
                buffer, n * 5.0, _timed_write(1_785_000_000 + n, setting=setting)
            )
        assert len(_novel_frames(buffer)) == 8

    def test_telemetry_keeps_its_cap_of_four(self) -> None:
        buffer = TypedFrameBuffer(keys_max=4, per_key_max=10, write_reserve=2)
        for n in range(8):
            buffer.add(
                "property:proto/254.21",
                _entry(n * 5.0, hex=f"{n:02x}"),
                readings={f"name{n}": 1},
            )
        bucket = buffer._buckets["property:proto/254.21"]
        assert not bucket.write
        assert len(bucket.novel) == 4

    def test_values_never_reach_the_export(self) -> None:
        buffer = TypedFrameBuffer(keys_max=4, per_key_max=10, write_reserve=2)
        _add_write(buffer, 0.0, _timed_write(1_785_020_000, setting=18))
        exported = json.dumps([buffer.frames(), buffer.stats()])
        assert "values_seen" not in exported
        assert "field:" not in exported
