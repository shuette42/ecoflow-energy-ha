"""Raw frame capture for diagnostics.

A device variant can only be diagnosed against the bytes it actually
sends. Two callers need that: the coordinator, for a device that is
routed but decodes wrongly, and the unrouted-device probe, for a device
with no parser at all.

Both store the same shape, so a diagnostics reader sees one format
regardless of which path captured the frame.

``TypedFrameBuffer`` adds the sampling policy the probe needs for long
recordings - see its docstring for why a plain ring buffer is not enough.

No Home Assistant dependencies - stdlib only.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Mapping
from typing import Any, NamedTuple

# Filler byte for masked identifiers. Replacing a secret with a run of the
# same length keeps every byte offset in the frame intact, which is what a
# field-layout analysis depends on.
_MASK_BYTE = b"X"

# EcoFlow serials are 16 alphanumeric upper-case characters and appear in
# frames as plain ASCII. The caller can only name the identifiers it knows,
# which is the device serial and the account id - a frame also carries the
# serial of every battery pack and of any attached accessory, and those are
# nobody's to publish either. This catches them by shape.
_SERIAL_MIN_LEN = 15
_SERIAL_RUN = re.compile(rb"[A-Z0-9]{%d,}" % _SERIAL_MIN_LEN)
# A serial-shaped run that is the mask with fewer than this many other bytes
# in it is a masked field and a tag; see `_mask_serial_run`.
_SERIAL_FOREIGN_MIN = 3

# The shape of a masked serial that a wire run spilled over: the mask byte at
# least `_SERIAL_MIN_LEN` times, with at most one other byte on each side (the
# length byte before it and the next field's tag after it). Matched against a
# whole span, never searched inside one: a plain serial that sits beside such a
# run must not borrow the run's evidence.
_MASKED_SERIAL_SPAN = re.compile(
    rb"[^%b]?%b{%d,}[^%b]?"
    % (
        re.escape(_MASK_BYTE),
        re.escape(_MASK_BYTE),
        _SERIAL_MIN_LEN,
        re.escape(_MASK_BYTE),
    )
)

# The shape of zero padding under the device's payload mask: the null byte at
# least `_PAD_MIN_LEN` times, at most `_PAD_MARGIN` other bytes on each side.
# A bytes field of nulls sent under key `K` is `K` repeated on the wire, and
# for an alphanumeric `K` a run of them reads as a serial (`0x38` is `8`, and
# twenty of them is a serial-shaped run). Matched against a whole span like
# `_MASKED_SERIAL_SPAN`, for the same reason. The margin is the length byte in
# front and the next field's tag behind, a byte more for a two-byte length;
# every padding span measured has one byte or none (4 frames of the PowerPulse 2
# fixture). It is kept that small because a literal `X` inside a plain serial
# is left as it is by the mask and splits the rewritten span, so a tail of the
# serial can sit beside the nulls: with a margin of eleven, `HJ31X` + eleven
# serial characters + twelve key bytes was handed back (#464 review).
_PAD_BYTE = b"\x00"
_PAD_MIN_LEN = 12
_PAD_MARGIN = 2
_NULL_PADDING_SPAN = re.compile(
    rb"[^%b]{0,%d}%b{%d,}[^%b]{0,%d}"
    % (
        re.escape(_PAD_BYTE),
        _PAD_MARGIN,
        re.escape(_PAD_BYTE),
        _PAD_MIN_LEN,
        re.escape(_PAD_BYTE),
        _PAD_MARGIN,
    )
)

# Identifiers shorter than a serial cannot be caught by shape alone. A run of
# 12 upper-case alphanumerics appears in ordinary binary often enough that a
# free-running pattern of that length would corrupt frames rather than clean
# them, which is the failure `diagnostics.py` records: an over-broad mask once
# came back with 25 of 25 captured frames destroyed.
#
# Protobuf gives the missing boundary for free. A length-delimited field
# announces exactly how many bytes follow, so a candidate can be tested as a
# whole value rather than as a lucky run inside one: tag byte with wire type
# 2, a single length byte, then that many characters, all of them
# `[A-Z0-9]`. Nothing shorter than `_IDENT_MIN` is masked, because below that
# the field stops being an identifier and starts being a model name or a
# status word.
#
# The STREAM AC 5000 carries a 12-character identifier this way, stable across
# every frame of every capture on file, which the serial mask never reached.
# It was found in a reporter's diagnostics download on 2026-08-26, in a file
# he had attached to a public issue because this project asked him to.
_IDENT_MIN = 12
_IDENT_MAX = 32

# A UUID is an identifier by definition and none of the passes above can see
# one: it is lower case, it carries hyphens, and its runs of hex are shorter
# than any threshold that would be safe to lower. Its own shape is the
# boundary, so no length guess is needed and no ordinary binary matches it.
#
# Found on 2026-09-04 in a reporter's diagnostics download for #234, in a file
# he had attached to a public issue because this project asked him to, and only
# because the fixture sweep in `tests/test_fixture_identifiers.py` refused the
# frame. The masking that ran over that download did not touch it. What such a
# UUID identifies is not established here; masking it does not depend on the
# answer, and a value nobody can explain is exactly the kind that should not
# travel.
_UUID_RUN = re.compile(
    rb"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}"
    rb"-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)

# A device also joins a short lower-case hex value to its own serial with a
# hyphen inside one string field: `<hex>-<serial>`. Neither pass above can
# see the hex half - lower case rules out `_SERIAL_RUN` and the delimited
# pass below, and it has none of a UUID's hyphens for `_UUID_RUN` to match -
# and the field is not a whole value the delimited pass could test either,
# because the hyphen sits inside it. Widening that pass's alphabet was
# measured and rejected: it would still not reach a value that is not a
# whole field, and it matched nothing on file (PLAN-121, ADR-016).
#
# The serial half is the boundary instead: `[A-Z0-9]{15,}` right after the
# hyphen is not a shape ordinary binary produces (0 hits in 1556 frames
# outside the download this was found in), so anchoring on it is safe at a
# width a free-running pattern would not be. A free-running `[0-9a-f]{12,}`
# was measured too and rejected - it also matches 13-digit millisecond
# timestamps inside JSON set frames, 29 of them across 27 frames in the
# local capture corpus, which is exactly the kind of corpus damage the
# narrow alphabet above exists to avoid.
#
# `_SERIAL_RUN` masks the serial half first, to a run of `X`, which still
# satisfies `[A-Z0-9]{15,}` - so the order between the two passes does not
# matter.
#
# Found 2026-09-04 in the same reporter's diagnostics download as
# `_UUID_RUN`, in a header sub-message field, 8 occurrences in 8 frames,
# never on its own. What the hex half identifies is not established here;
# masking it does not depend on the answer.
#
# Two details the pattern depends on and which a later edit must not undo:
#
# The run has no upper bound. An earlier form capped it at 32, the width of
# a UUID without its hyphens, and a cap masks the LAST 32 characters of a
# longer run while leaving the front of it standing - a partial mask, which
# is worse than none, because a 44-character run would leave 12 characters
# behind and those are themselves an identifier-shaped run. The anchor
# carries the safety here, not the width, so the width is not a second
# safety and only costs that case. No run over 12 exists on file either
# way, so this changes no byte of any recording.
#
# `_MASK_BYTE` must stay inside `[A-Z0-9]`. `_SERIAL_RUN` runs first and
# replaces the serial half with mask bytes, and the anchor below still has
# to match what it left behind. That holds for `X` and fails for any other
# choice, which is why the two are not independent.
#
# The left anchor `(?<![0-9a-f])` tries a match only at the start of a run. A
# greedy run from any start inside one maximal run ends at the same byte and
# meets the same lookahead, so the leftmost start decides for all of them and
# the later starts only repeated the scan: without the anchor a long run that
# no serial follows took quadratic time (10 KB: 0.556 s, with it 0.0002 s).
_JOINED_HEX_RUN = re.compile(rb"(?<![0-9a-f])[0-9a-f]{12,}(?=-[A-Z0-9]{15,})")

# A Stream reports the MAC address of its network interface as a 17-character
# ASCII string of six colon-separated hex octets, the whole value of one field
# of a get_reply header. No pass above sees it: the colons and the lower-case
# or digit-only octets are outside `_SERIAL_RUN`'s alphabet, it is not a UUID,
# and it has no serial beside it for `_mask_anchored_strings` to anchor on.
#
# The shape is the boundary, as it is for `_UUID_RUN`: six two-digit hex octets
# under one separator, `:` or `-`, never a mix (a recording window such as
# `18:41:43-18:48:40` has to stay readable). The trailing group takes a longer
# run, such as an eight-octet EUI-64, whole. A pattern that stopped at six
# octets would mask the first 17 characters and leave the rest standing, which
# is the partial mask the `_JOINED_HEX_RUN` comment warns against.
#
# The whole run goes to `X`, separators included, and not only the octets. Kept
# separators leave `XX:XX:XX:XX:XX:XX`, and under an XOR key such as 0x0a that
# reads `RR0RR0RR0...` on the wire: a 17-character `[A-Z0-9]` run that
# `_SERIAL_RUN` rewrites when the region is sanitized a second time, so the
# second pass would corrupt a field the first one had masked (the failure class
# `_wire_masked_region` describes for the PowerPulse 2). An all-`X` run is what
# `_mask_serial_run` and `_MASKED_SERIAL_SPAN` already treat as masked.
#
# Found in a Stream get_reply, field 1643 of header 254/22 (not 254/21), in
# diagnostics downloads: 423 frames out of 423 hits, 19 downloads, BK11, BK31
# and BK61, and every regex hit was exactly that field. No hit in any tracked
# fixture, and no false positive over the local capture corpora. Frames only:
# the text path (`diagnostics._redact_serials`) had no MAC hit and is not
# widened (ADR-035).
_MAC_RUN = re.compile(
    rb"[0-9A-Fa-f]{2}([:-])(?:[0-9A-Fa-f]{2}\1){4}[0-9A-Fa-f]{2}"
    rb"(?:\1[0-9A-Fa-f]{2})*"
)

# The same address can arrive as text, and then its shape is its own boundary,
# as for a MAC: four numbers from 0 to 255 joined by dots, with no digit next
# to it and no digit one dot away, on either side, so a sentence may end after
# it and a run of five numbers stays. The whole match goes, dots included:
# kept dots would leave short `X` groups that can read as a serial-shaped run
# under an XOR key. `0.0.0.0` stays, it names no host and says the unit had no
# address (ADR-037). An address that is the whole value of a field, with or
# without a final dot, is found first by the length byte in front of it
# (`_mask_address_fields`) and masked to exactly that length, so a tag byte
# after it that happens to be a digit (field 6 or 7) is never read as part of
# the address. The shape pass then covers free text, JSON included. There a
# digit straight after an address is read as part of it, which can take a tag
# byte only where an address ends a longer string; no frame on file has one.
# Measured: 4 local frames carry one, none is a false hit, no tracked fixture
# holds one.
_OCTET = rb"(?:25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9]?[0-9])"
_IPV4_FULL = re.compile(rb"(?:%s\.){3}%s" % (_OCTET, _OCTET))
_IPV4_TEXT = re.compile(
    rb"(?<![0-9])(?<![0-9]\.)%s(?![0-9]|\.[0-9])" % _IPV4_FULL.pattern
)
_IPV4_FIELD = re.compile(_IPV4_FULL.pattern + rb"\.?")
_ADDRESS_MIN, _ADDRESS_MAX = 7, 16
_UNSET_ADDRESS = b"0.0.0.0"

# A JSON status frame names the network a unit is on: the name of the joined
# network and of the unit's own access point under `ssid`, and a hardware
# address without separators under `mac`. A name has no shape and 12 hex digits
# are below every shape floor, so they go by their key: these two, exact case, at
# any depth, and only a string value. Every byte of the value goes to `X`,
# escapes included; the quotes, the key and the colon stay, so the frame still
# parses. The value ends at a quote that no backslash consumed, at a byte below
# 0x20 (a JSON string holds none raw, RFC 8259 section 7, and a backslash does
# not take one) or at the end of the payload, so a cut frame shows nothing of it.
# When JSON text sits inside a protobuf field and is cut, the control byte stops
# the scan only in front of fields 1 to 3, whose tags are below 0x20; in front of
# a later field the mask runs on to the next quote or control byte. The passes
# that read fields have run by then, so this hides bytes but switches no other
# mask off. A key escaped
# inside another string is not matched. `null`, numbers, booleans, objects and
# lists stay, and so does every other key: a widening needs a frame (ADR-016,
# ADR-038).
_JSON_NETWORK_KEYS = ("ssid", "mac")
_JSON_NETWORK_VALUE = re.compile(
    rb'("(?:%s)"[ \t\r\n]*:[ \t\r\n]*")'
    rb'((?:\\[^\x00-\x1f]|[^"\\\x00-\x1f])*\\?)' % "|".join(_JSON_NETWORK_KEYS).encode()
)

# The same address also ends a name: a model name, a hyphen and 12 hex digits,
# in the ids and topics of those frames and in the access point name. This is not
# the free 12-hex run the `_JOINED_HEX_RUN` comment rejects, since it is bounded
# on both sides: a hyphen in front, a quote or a slash behind. A millisecond
# timestamp has 13 digits and fails the exact width. Only the 12 digits go.
# Measured over 19055 frames on file, 266 of them JSON: 31 hits in one
# diagnostics download, 0 in every other frame. A 12-digit date and time in the
# same place would be masked too (none on file), a small cost next to an address.
# On protobuf bytes the quote is also the tag of a length-delimited field 4.
#
# `_UUID_RUN` runs first, so the last group of a UUID is already masked when
# this pass runs.
_JOINED_MAC_SUFFIX = re.compile(rb"-([0-9A-Fa-f]{12})(?=[\"/])")

# A device also reports the owner's time zone, as an IANA name like
# `Europe/Budapest`. It is not an identifier and the pass above cannot see
# it: lower case and a slash are outside that alphabet, by design, because
# widening it would start masking model names.
#
# It is not dropped either. The region says which side of the world a device
# is on, and that is worth having when a schedule behaves oddly. What goes is
# the half that narrows it to a country: the region is kept and everything
# after the first slash is masked, so `Europe/Budapest` becomes
# `Europe/XXXXXXXX` and stays the same length.
#
# Found on 2026-08-26 in a diagnostics download attached to a public issue,
# in the same week as the identifier below it. Serials were masked in that
# file and this was not.
# The region half is matched against the IANA area names rather than by
# shape, so a model name with a slash in it cannot be mistaken for a place.
_TIME_ZONE = re.compile(
    rb"((?:Africa|America|Antarctica|Arctic|Asia|Atlantic|Australia"
    rb"|Europe|Indian|Pacific)/)([A-Za-z_/+-]{3,40})"
)
_IDENT_ALPHABET = frozenset(b"ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")
_WIRE_TYPE_LENGTH_DELIMITED = 2


def _mask_delimited_identifiers(payload: bytes) -> bytes:
    """Mask length-delimited fields whose whole value looks like an identifier.

    Walks byte by byte rather than parsing: a frame that failed to parse would
    be masked incompletely, and a frame is at its most interesting exactly
    when it does not parse. Reading a tag and a length wherever they appear
    costs a false positive of roughly one in a hundred billion per position,
    since a value only qualifies when every one of its 12 or more bytes lands
    in a 36-character alphabet. Length is preserved, so byte offsets survive
    for a field-layout analysis.
    """
    out = bytearray(payload)
    index = 0
    limit = len(payload) - 2
    while index < limit:
        if payload[index] & 0x07 != _WIRE_TYPE_LENGTH_DELIMITED:
            index += 1
            continue
        length = payload[index + 1]
        start = index + 2
        end = start + length
        if not _IDENT_MIN <= length <= _IDENT_MAX or end > len(payload):
            index += 1
            continue
        if all(byte in _IDENT_ALPHABET for byte in payload[start:end]):
            out[start:end] = _MASK_BYTE * length
            index = end
            continue
        index += 1
    return bytes(out)


# A device also sends a record about a neighbour: a serial, and beside it a
# short id and a name. On file the id is eight upper-case hex characters and
# the name is `Ecoflow_` plus four digits - a lower-case run and an
# underscore - so neither is reachable by any shape above: eight is under
# `_IDENT_MIN`, and the alphabet the delimited pass tests is upper case only.
# Widening that alphabet was measured and rejected: it costs a key string
# (`plug_and_play`, nine times in the same device's frames) and still reaches
# no name under twelve characters. A name an owner typed has no spelling to
# catch at all.
#
# What such a record does have is the serial, and the serial is the boundary
# (ADR-016). Within one protobuf message - the fields read from one delimited
# span - a whole delimited field that is serial-shaped anchors the message,
# and every other whole delimited field of eight or more characters from
# `[A-Za-z0-9_-]` in that same message is masked. Nothing is masked in a
# message without an anchor, so the key string above survives and so does
# ordinary binary. Measured 2026-09-09 over 20,324 hex blobs of every family
# on file: 18 of 18 values reached, 0 other fields touched. The other whole
# fields that share a message with a serial anywhere on file are `ios`,
# `android` (seven characters, which is why the floor is eight), `V0.0.0`
# (the dot stays outside the alphabet for it), `Europe/Berlin` (the slash
# likewise) and fields that are not printable at all.
#
# The walk descends into every delimited span as if it were a message, to
# `_ANCHOR_DEPTH` levels below the payload it receives, because the record
# sits three levels down (frame, header, `pdata`, record list) and the
# collateral above was measured at six. A candidate has no upper bound: a
# cap would mask the tail of a long value and leave its front standing,
# which is worse than either choice (ADR-016, amendment).
#
# This pass runs before the free-running ones, right after the named
# secrets, and the order is load-bearing. `_SERIAL_RUN` is greedy and knows
# nothing about fields: when the byte after a serial is itself in
# `[A-Z0-9]` it is swallowed too, and for a length-delimited field that byte
# is the tag - fields 6, 8, 9, 10 and 11 carry the tags `2`, `B`, `J`, `R`
# and `Z`. A tag turned to `X` reads as a varint, and the walk loses the
# rest of that message, name included. Measured: a name at field 8 after
# the serial survived when this pass ran last, and is masked when it runs
# first. Every pass is `X` for `X` idempotent, so the order costs nothing.
#
# Two couplings remain, both already relied on by `_JOINED_HEX_RUN`: the
# anchor accepts a run of `X` as well as a real serial - a named secret
# masked one line earlier, or a fixture already masked on disk, still
# anchors, and the fixture gate walks masked files with this same helper -
# which holds only because `_MASK_BYTE` is inside `[A-Z0-9]`; and a
# 12-character identifier this pass masks is what the delimited pass would
# have masked anyway, `X` for `X`.
#
# A field that holds a whole sub-message is a candidate too when every one
# of its bytes happens to fall in the alphabet, and would be masked whole,
# children included. No such field exists on file; it is recorded rather
# than guarded against, because a guard would need to parse the value to
# decide, and a value that parses as a message is exactly what a name
# cannot be told from.
#
# Found 2026-09-09 in a reporter's diagnostics downloads, in message `2/133`
# of a PowerPulse 2: 9 frames in two downloads, 18 occurrences of four
# distinct values, while the serial beside them was masked (PLAN-133,
# ADR-025).
_ANCHORED_STRING = re.compile(rb"[A-Za-z0-9_-]{8,}")
_ANCHOR_DEPTH = 6


def _delimited_spans_by_message(payload: bytes) -> list[list[tuple[int, int]]]:
    """The whole delimited fields of every message the walk can read.

    One inner list per message, each entry a `(start, end)` span into
    `payload` itself, so a caller can test and mask in place. The payload is
    depth 0; every delimited span is read as a message of its own down to
    `_ANCHOR_DEPTH`, and a span below the cap is not descended into. Each
    descent is into a strictly shorter span, so the walk ends, and the cap
    bounds it at `_ANCHOR_DEPTH + 1` visits per byte.

    Within a message the walk is tolerant the way `_header_fields` is: it
    reads fields until the first one it cannot read and keeps what it read,
    because a frame is at its most interesting when it does not parse, and
    a truncated later field must not cost an intact earlier one its record.
    A field number of zero is not valid protobuf and ends the message too,
    which is what keeps a string read as a message from yielding much.
    Wrapped so a malformed payload can never raise: on any failure the
    messages read so far are returned, and a capture path never affects
    ingest.
    """
    from .proto.decoder import _read_varint

    messages: list[list[tuple[int, int]]] = []
    try:
        mv = memoryview(payload)
        pending: list[tuple[int, int, int]] = [(0, len(mv), 0)]
        while pending:
            start, end, depth = pending.pop()
            spans: list[tuple[int, int]] = []
            i = start
            while i < end:
                key, i = _read_varint(mv, i)
                if key is None:
                    break
                fn, wt = key >> 3, key & 0x07
                if fn == 0:
                    break
                if wt == 0:
                    val, i = _read_varint(mv, i)
                    if val is None:
                        break
                elif wt == 2:
                    length, i = _read_varint(mv, i)
                    if length is None:
                        break
                    field_end = i + length
                    if field_end > end:
                        break
                    spans.append((i, field_end))
                    if depth < _ANCHOR_DEPTH and length:
                        pending.append((i, field_end, depth + 1))
                    i = field_end
                elif wt == 1:
                    i += 8
                elif wt == 5:
                    i += 4
                else:
                    break
            if spans:
                messages.append(spans)
    except Exception:  # noqa: BLE001
        pass
    return messages


def _anchored_string_fields(payload: bytes) -> list[tuple[int, int]]:
    """Spans of every string that sits beside a serial in its own message.

    A message is anchored when one of its whole delimited fields matches
    `_SERIAL_RUN`; an anchor is never itself a candidate. In an anchored
    message every other whole delimited field that matches
    `_ANCHORED_STRING` is returned. A message without an anchor yields
    nothing, whatever it carries. The fixture gate imports this so it sees
    exactly what the product sees.
    """
    found: list[tuple[int, int]] = []
    for spans in _delimited_spans_by_message(payload):
        anchored = any(_SERIAL_RUN.fullmatch(payload, s, e) for s, e in spans)
        if not anchored:
            continue
        for s, e in spans:
            if _SERIAL_RUN.fullmatch(payload, s, e):
                continue
            if _ANCHORED_STRING.fullmatch(payload, s, e):
                found.append((s, e))
    return found


def _mask_anchored_strings(payload: bytes) -> bytes:
    """Mask every string `_anchored_string_fields` finds, length preserved."""
    spans = _anchored_string_fields(payload)
    if not spans:
        return payload
    out = bytearray(payload)
    for start, end in spans:
        out[start:end] = _MASK_BYTE * (end - start)
    return bytes(out)


# A wallbox keeps the id the app assigns to a vehicle in the owner's account
# in the commands that start a charge, set a timer or report the settings:
# a whole length-delimited string of three or four digits, in a field that
# differs by command. Across the fixtures this project tracks it sits in 299
# fields of 16 files, and in 12 more inside hex literals of two test sources;
# frames like these reach diagnostics downloads attached to public issues. No
# pass above sees it: it is too short for the serial shape, and in 251 of the
# 299 fixture fields no serial sits beside it for the anchored pass to use
# (2/133: 26, 2/34: 86, 241/3: 75, 241/44: 64; with a serial: 209/8: 38,
# 2/37: 10). Both obvious widenings were rejected. Masking any short digit
# field would hit the readings of every Stream and the bytes of packed varints,
# and lowering the floor of the anchored pass would still miss those 251 and
# start to hit strings such as `ios` that name a platform and nobody.
#
# So the rule goes by place. `_VEHICLE_ID_PATHS` names, per command, the
# fields (counted from the start of the command's own payload) that hold an
# id, and a field qualifies only when all of it is digits. There is no upper
# bound on the length, because a cap would leave part of a long value in
# clear. A device sends `-1` where no vehicle is set, and that is not digits.
# The fixture gate imports `_vehicle_id_fields` so it sees what the product
# sees.
#
# Two limits are accepted. A header that declares the XOR key with a `seq` but
# sends plain bytes is not walked on the wire, because ciphertext read as
# fields can match a path by chance and the splice would keep that damage, and
# its region is walked under the key, where plain bytes are noise. Its id stays
# readable there. And a bundle of several headers with empty `pdata` and one
# shared field-2 payload gets no span at all, the same reading
# `_encrypted_regions` has of it, so an id in that payload stays readable too.
# The corpus holds neither frame. A header that declares the key but names no
# `seq` is not one of these: it is read as key 0, because a `seq` of zero is
# not sent on the wire, and is walked as plain. No such frame is on file, and
# the parse path returns nothing for such a header.
#
# Every row below was measured on recorded frames except (209, 103): no frame
# of it is on file. It is the command that writes the id to the wallbox, taken
# from that command's layout as the vendor's web client uses it.
_VEHICLE_ID_PATHS: dict[tuple[int, int], tuple[tuple[int, ...], ...]] = {
    (209, 8): ((13,), (14,)),
    (209, 103): ((2,), (3,)),
    (241, 3): ((4, 7, 1), (4, 7, 2)),
    (241, 44): ((1, 4, 8, 5, 1), (1, 4, 8, 5, 2)),
    (2, 34): ((7,), (8,)),
    (2, 133): ((4,),),
    (2, 37): ((1, 7),),
}
_VEHICLE_ID = re.compile(rb"[0-9]+")
# Stands for "a plaintext whose command is unknown" so that a region without a
# command is never read as a whole frame.
_NO_COMMAND = (-1, -1)


# A unit also reports its own network address. As a number it has no shape of
# its own, so it goes by place plus value: `_LAN_ADDRESS_PATHS` names the
# fields per command, and a field qualifies only when it is a varint that reads
# as a private or link-local host address (octets low byte first). Measured on
# recorded frames: 254/22 fields 1641 (unit) and 1642 (gateway) in 3 tracked
# and 556 local frames, 2/1 field 29 in 305 local frames, 262 of those as
# 10-byte varints. Any other value at these places is a reading and stays,
# 103 small ones on file. As text the address goes by shape (`_IPV4_TEXT`).
_LAN_ADDRESS_PATHS: dict[tuple[int, int], tuple[tuple[int, ...], ...]] = {
    (254, 22): ((1641,), (1642,)),
    (2, 1): ((29,),),
}


# Decides whether one leaf at a registered path is a hit: wire type, payload,
# start and end of the value bytes, and the number for a varint (else None).
_LeafCheck = Callable[[int, bytes, int, int, int | None], bool]


def _leaf_spans(
    payload: bytes,
    start: int,
    end: int,
    paths: tuple[tuple[int, ...], ...],
    accept: _LeafCheck,
) -> list[tuple[int, int]]:
    """Spans of every accepted field at one of `paths` inside one message.

    A leaf is a varint or a length-delimited field, and its span covers the
    value bytes only. Repeated fields are walked at every occurrence. The walk
    follows only the prefixes of `paths`, stops at the first field it cannot
    read and keeps what it found.
    """
    from .proto.decoder import _read_varint

    found: list[tuple[int, int]] = []
    mv = memoryview(payload)

    def walk(first: int, last: int, prefix: tuple[int, ...]) -> None:
        i = first
        while i < last:
            key, i = _read_varint(mv, i)
            if key is None:
                return
            fn, wt = key >> 3, key & 0x07
            here = prefix + (fn,)
            if wt == 0:
                at = i
                val, i = _read_varint(mv, i)
                if val is None or i > last:
                    return
                if here in paths and accept(wt, payload, at, i, val):
                    found.append((at, i))
            elif wt == 2:
                length, i = _read_varint(mv, i)
                if length is None or i + length > last:
                    return
                if here in paths:
                    if accept(wt, payload, i, i + length, None):
                        found.append((i, i + length))
                elif any(p[: len(here)] == here for p in paths):
                    walk(i, i + length, here)
                i += length
            elif wt == 1:
                i += 8
            elif wt == 5:
                i += 4
            else:
                return

    walk(start, end, ())
    return found


def _placed_fields(
    payload: bytes,
    cmd: tuple[int, int] | None,
    table: dict[tuple[int, int], tuple[tuple[int, ...], ...]],
    accept: _LeafCheck,
) -> list[tuple[int, int]]:
    """Spans of every accepted field at a place `table` registers.

    With `cmd` set, `payload` is the plaintext payload of that command. With
    none, it is a frame: each header's `pdata` (or the frame's field-2 payload
    when the frame has one header, as `_encrypted_regions` reads it) is walked
    under the command that header names, and a header with `enc_type == 1` and
    a `seq` is skipped, since its bytes are ciphertext until `sanitize_frame`
    has undone the mask. Without a `seq` the key is 0 and the bytes are plain.
    Never raises: a capture path never affects ingest.
    """
    try:
        if cmd is not None:
            paths = table.get(cmd, ())
            if not paths:
                return []
            return _leaf_spans(payload, 0, len(payload), paths, accept)
        found: list[tuple[int, int]] = []
        headers, payload_span = _walk_headers(payload)
        for fields in headers:
            if fields.get("enc_type") == _ENC_TYPE_XOR and isinstance(
                fields.get("seq"), int
            ):
                continue
            func, ident = fields.get("cmd_func"), fields.get("cmd_id")
            if func is None or ident is None:
                continue
            paths = table.get((func, ident), ())
            span = fields.get("pdata_span")
            if span is None or span[1] <= span[0]:
                span = payload_span if len(headers) == 1 else None
            if paths and span is not None:
                found.extend(_leaf_spans(payload, span[0], span[1], paths, accept))
        return found
    except Exception:  # noqa: BLE001
        return []


def _is_vehicle_id(
    wire_type: int, payload: bytes, start: int, end: int, value: int | None
) -> bool:
    """A length-delimited field that is digits and nothing else."""
    if wire_type != _WIRE_TYPE_LENGTH_DELIMITED:
        return False
    return _VEHICLE_ID.fullmatch(payload, start, end) is not None


def _vehicle_id_spans(
    payload: bytes, start: int, end: int, paths: tuple[tuple[int, ...], ...]
) -> list[tuple[int, int]]:
    """Spans of every all-digit field at one of `paths` inside one message."""
    return _leaf_spans(payload, start, end, paths, _is_vehicle_id)


def _vehicle_id_fields(
    payload: bytes, cmd: tuple[int, int] | None = None
) -> list[tuple[int, int]]:
    """Spans of every wallbox vehicle id in `payload` (see `_placed_fields`)."""
    return _placed_fields(payload, cmd, _VEHICLE_ID_PATHS, _is_vehicle_id)


def _is_lan_address(
    wire_type: int, payload: bytes, start: int, end: int, value: int | None
) -> bool:
    """A varint that holds a private or link-local IPv4 host address.

    The first octet is the low byte. A last octet of 128 or more arrives as a
    negative int32, sign-extended to 64 bits.
    """
    if wire_type != 0 or value is None:
        return False
    if not (value < 2**32 or 2**64 - 2**31 <= value < 2**64):
        return False
    address = value & 0xFFFFFFFF
    first, second = address & 0xFF, (address >> 8) & 0xFF
    # Readings at these places sit below 2**16: third and fourth octet both 0.
    if address >> 16 == 0:
        return False
    return (
        first == 10
        or (first == 172 and 16 <= second <= 31)
        or (first, second) in ((192, 168), (169, 254))
    )


def _lan_address_fields(
    payload: bytes, cmd: tuple[int, int] | None = None
) -> list[tuple[int, int]]:
    """Spans of every numeric LAN address in `payload` (see `_placed_fields`)."""
    return _placed_fields(payload, cmd, _LAN_ADDRESS_PATHS, _is_lan_address)


def _mask_vehicle_ids(payload: bytes, cmd: tuple[int, int] | None) -> bytes:
    """Mask every span `_vehicle_id_fields` finds, length preserved."""
    spans = _vehicle_id_fields(payload, cmd)
    if not spans:
        return payload
    out = bytearray(payload)
    for start, end in spans:
        out[start:end] = _MASK_BYTE * (end - start)
    return bytes(out)


def _mask_json_network_values(payload: bytes) -> bytes:
    """Mask the string under every `_JSON_NETWORK_KEYS` key, length preserved."""
    return _JSON_NETWORK_VALUE.sub(
        lambda m: m.group(1) + _MASK_BYTE * len(m.group(2)), payload
    )


def _mask_address_text(match: re.Match[bytes]) -> bytes:
    """Mask one dotted address, unless it is the unset one."""
    text = match.group()
    return text if text == _UNSET_ADDRESS else _MASK_BYTE * len(text)


def _mask_address_fields(payload: bytes) -> bytes:
    """Mask an address, or one with a final dot, that is a whole field value.

    The length byte in front of it bounds the value, so a tag byte after it is
    never read as a digit of it. The tag itself is not read, so it may take one
    byte or two. Length preserved; `0.0.0.0` stays.
    """
    out = bytearray(payload)
    i, size = 0, len(payload)
    while i < size - _ADDRESS_MIN:
        n, start = payload[i], i + 1
        end = start + n
        if (
            _ADDRESS_MIN <= n <= _ADDRESS_MAX
            and end <= size
            and _IPV4_FIELD.fullmatch(payload, start, end)
            and payload[start:end].removesuffix(b".") != _UNSET_ADDRESS
        ):
            out[start:end] = _MASK_BYTE * n
            i = end
            continue
        i += 1
    return bytes(out)


def _mask_lan_addresses(payload: bytes, cmd: tuple[int, int] | None) -> bytes:
    """Zero every span `_lan_address_fields` finds, length preserved.

    `X` cannot sit in a varint, so the value bytes become a zero written over
    as many bytes (`80 ... 80 00`). A reader gets 0 and the same end offset,
    and a second pass finds no address in it.
    """
    return _zero_varints(payload, _lan_address_fields(payload, cmd))


def _zero_varints(payload: bytes, spans: list[tuple[int, int]]) -> bytes:
    """Write a zero over every varint span, as many bytes as it had."""
    if not spans:
        return payload
    out = bytearray(payload)
    for start, end in spans:
        out[start:end] = b"\x80" * (end - start - 1) + b"\x00"
    return bytes(out)


# A Stream in a linked system reports the id of its group, a number tied to the
# owner's account (field 984 of 254/21, #753). The role beside it (field 990)
# stays: it is what a diagnostics reader needs. Any nonzero varint there is the
# id, zeroed the way an address is.
_GROUP_ID_PATHS: dict[tuple[int, int], tuple[tuple[int, ...], ...]] = {
    (254, 21): ((984,),),
}


def _is_group_id(
    wire_type: int, payload: bytes, start: int, end: int, value: int | None
) -> bool:
    """A nonzero varint: a zeroed one is already masked."""
    return wire_type == 0 and bool(value)


def _group_id_fields(
    payload: bytes, cmd: tuple[int, int] | None = None
) -> list[tuple[int, int]]:
    """Spans of every linked group id in `payload` (see `_placed_fields`)."""
    return _placed_fields(payload, cmd, _GROUP_ID_PATHS, _is_group_id)


# A Smart Home Panel 2 (`HD31`) reports where it is installed as one text
# field of its plain settings frame: a country, a town, an empty part, then
# longitude and latitude with fourteen decimals, e.g.
# `United States Springfield,,-71.12345678901234,42.12345678901234` (a
# made-up place; the real one reached a public diagnostics download on
# 2026-10-02, #464). None of the passes above can see it: it has spaces and
# lower case, so it is no identifier, and a coordinate pair is no shape any
# of them knows.
#
# The pair is the anchor, because the address text around it varies. Two
# decimals of at least two places each, joined by `,` or `;` and up to two
# spaces or a tab: the fixed-point shape the device uses, and a shape a version
# string, an address on a network or a single reading does not have. Two places
# still name a neighbourhood, and the cost is lopsided: a false hit masks one
# string in a download, a miss leaves the whole address, so the floor is low
# (the corpus holds the same nine frames at two places as at four). A decimal
# comma is accepted only beside a `;`, where it cannot be a list separator.
_COORDINATE_DOT = rb"-?\d{1,3}\.\d{2,}"
_COORDINATE_COMMA = rb"-?\d{1,3},\d{2,}"
_COORDINATE_PAIR = re.compile(
    rb"%b[,;][ \t]{0,2}%b|%b;[ \t]{0,2}%b"
    % (_COORDINATE_DOT, _COORDINATE_DOT, _COORDINATE_COMMA, _COORDINATE_COMMA)
)
# What the fallback below stops at when it walks over text next to a pair:
# control bytes and the characters that structure JSON, so a text frame holding
# a pair in an array is not masked from its start, plus a quote that is not
# escaped (`\u00fc` and `\"` stay inside the string). Bytes from 0x80 on do not
# stop it: a town name is UTF-8.
_ADDRESS_STOP = frozenset(range(0x20)) | frozenset(b"\x7f{}[]:")
_QUOTE = 0x22
_BACKSLASH = 0x5C
_ADDRESS_START = re.compile(rb"[A-Za-z\x80-\xff]")
# What may follow a pair before more of the same text carries on: the
# separators the pair itself uses. A letter or a digit there is more likely the
# next field's tag.
_ADDRESS_GAP = frozenset(b",; ")
# What the shape passes see in place of an address while they run. They must
# not read its digits, which join the next tag byte into a serial-shaped run.
_NEUTRAL_BYTE = b"x"


def _stops_address_text(payload: bytes, i: int) -> bool:
    """Whether the byte at `i` ends the run of text a pair sits in."""
    byte = payload[i]
    if byte in _ADDRESS_STOP:
        return True
    return byte == _QUOTE and (i == 0 or payload[i - 1] != _BACKSLASH)


def _read_message(
    payload: bytes, start: int, end: int, strict: bool
) -> tuple[list[tuple[int, int]], bool] | None:
    """Read one message: its length-delimited fields, and whether it has others.

    Returns the `(start, end)` span of every length-delimited field and a flag
    that is true when the message also carries a varint or a fixed-width field.

    `strict` demands that the bytes read as a message exactly: every tag a
    known wire type, every length inside the span, the last field ending on
    `end`. A span that does not returns `None`. Without `strict` the fields
    read before the first one that cannot be read are returned, which is how
    a frame that did not parse is still walked as far as it goes.
    """
    from .proto.decoder import _read_varint

    spans: list[tuple[int, int]] = []
    scalar = False

    def give_up() -> tuple[list[tuple[int, int]], bool] | None:
        return None if strict else (spans, scalar)

    mv = memoryview(payload)
    i = start
    while i < end:
        key, i = _read_varint(mv, i)
        if key is None or key >> 3 == 0 or i > end:
            return give_up()
        wire_type = key & 0x07
        if wire_type == 0:
            value, i = _read_varint(mv, i)
            if value is None or i > end:
                return give_up()
            scalar = True
        elif wire_type == _WIRE_TYPE_LENGTH_DELIMITED:
            length, i = _read_varint(mv, i)
            if length is None or i + length > end:
                return give_up()
            spans.append((i, i + length))
            i += length
        elif wire_type in (1, 5):
            i += 8 if wire_type == 1 else 4
            if i > end:
                return give_up()
            scalar = True
        else:
            return give_up()
    return spans, scalar


def _delimited_fields(
    payload: bytes, start: int, end: int, strict: bool
) -> list[tuple[int, int]] | None:
    """The `(start, end)` span of every length-delimited field in one message.

    See `_read_message` for `strict`; `None` is a span that does not read.
    """
    read = _read_message(payload, start, end, strict)
    return None if read is None else read[0]


def _coordinate_fields(payload: bytes) -> list[tuple[int, int]]:
    """Spans of every string field that holds a coordinate pair.

    The frame is read as a message, and so is every field that holds a pair,
    for as long as it reads as a message exactly (`_delimited_fields` with
    `strict`) and one of its own fields holds the pair. The field where that
    stops is the string. A message that wraps the string is therefore never
    returned, and its tag and length bytes stay intact even when they are
    printable (`:` and `<` are field 7 and a length of 60).

    The one thing the walk can misread is a text string that happens to parse
    as a message, with a sub-field that holds the pair: masking only that
    sub-field would leave the country and the town in front of it. A wrapper
    is told from such a string by its contents. Where the path down to the
    pair has a field with no byte below 0x20 that also reads as a message with
    a varint or a fixed-width field in it, the outermost one is returned. A
    wrapper has a control byte in a tag or a length of some field, and one
    that is all printable text bytes is all length-delimited fields.

    A message that does not read exactly is returned whole, with its other
    fields: one stray byte after an otherwise valid pdata masks all of it. That
    leaks nothing and is not worth guessing around, since a retry that reads a
    string's bytes as fields would be the misreading again.

    The depth is capped like `_delimited_spans_by_message`, and nothing raises:
    a capture path never affects ingest. The fallback in `_coordinate_spans`
    still catches what the walk does not return.
    """
    found: list[tuple[int, int]] = []
    try:
        pending: list[
            tuple[list[tuple[int, int]] | None, int, tuple[int, int] | None]
        ] = [(_delimited_fields(payload, 0, len(payload), strict=False), 0, None)]
        while pending:
            fields, depth, text_root = pending.pop()
            for start, end in fields or ():
                if _COORDINATE_PAIR.search(payload, start, end) is None:
                    continue
                read = (
                    _read_message(payload, start, end, strict=True)
                    if depth < _ANCHOR_DEPTH
                    else None
                )
                inner, scalar = read if read else (None, False)
                root = text_root
                if root is None and scalar and min(payload[start:end]) >= 0x20:
                    root = (start, end)
                if inner and any(
                    _COORDINATE_PAIR.search(payload, s, e) for s, e in inner
                ):
                    pending.append((inner, depth + 1, root))
                else:
                    found.append(root or (start, end))
    except Exception:  # noqa: BLE001
        pass
    return found


def _coordinate_spans(payload: bytes) -> list[tuple[int, int]]:
    """Every span of `payload` that holds an installation address.

    The whole string field goes, not only the pair: the town and country in
    front of it are the address, and so is text behind it. A pair is placed
    when it starts inside a field `_coordinate_fields` returned, by its start
    and not its end: the match runs on through a digit-valued tag byte after
    the field, and that is no reason to treat the pair as unplaced. A pair the
    walk does not place - a frame cut off inside the string, or one that was
    never protobuf - is masked from the first letter of the text run in front
    of it, and on past it while the pair's own separators carry on. That
    cannot leave the town behind, but it may overwrite a printable tag, which
    is why it is the fallback and not the rule.

    Not handled: an address split over two fields, with the pair in the second.
    No device is known to send one.
    """
    pairs = [m.span() for m in _COORDINATE_PAIR.finditer(payload)]
    if not pairs:
        return []
    fields = _coordinate_fields(payload)
    spans = list(fields)
    for pair_start, pair_end in pairs:
        if any(start <= pair_start < end for start, end in fields):
            continue
        run_start = pair_start
        while run_start > 0 and not _stops_address_text(payload, run_start - 1):
            run_start -= 1
        letter = _ADDRESS_START.search(payload, run_start, pair_start)
        start = letter.start() if letter else pair_start
        end = pair_end
        if end < len(payload) and payload[end] in _ADDRESS_GAP:
            while end < len(payload) and not _stops_address_text(payload, end):
                end += 1
        spans.append((start, end))
    return spans


def _fill_spans(payload: bytes, spans: list[tuple[int, int]], fill: bytes) -> bytes:
    """Overwrite every span with `fill`, length preserved."""
    if not spans:
        return payload
    out = bytearray(payload)
    for start, end in spans:
        out[start:end] = fill * (end - start)
    return bytes(out)


def _mask_serial_run(match: re.Match[bytes]) -> bytes:
    """Mask one serial-shaped run, unless it is a mask with a tag stuck to it.

    A run that is the mask byte with fewer than three other bytes in it is a
    field that was masked already, and a tag or length byte beside it. Growing
    the mask over those two bytes is what made a second pass over a masked
    frame differ from the first.
    """
    run = match.group()
    if len(run.strip(_MASK_BYTE)) < _SERIAL_FOREIGN_MIN:
        return run
    return _MASK_BYTE * len(run)


def _plain_passes(
    payload: bytes, secrets: list[str], cmd: tuple[int, int] | None = None
) -> bytes:
    """Every mask this module applies, over bytes that are already plain.

    Named identifiers are masked first, then anything written as a MAC
    address, then anything written as an IPv4 address, then any string that
    shares a protobuf message with a serial, then the wallbox vehicle id and
    then a numeric network address, both by their place in the command (`cmd`
    names the command when `payload` is the plaintext of one region, else the
    frame's own headers say), then anything else shaped like a serial, then anything
    written as a UUID, then a lower-case hex run a hyphen joins to a
    serial-shaped run, then the city half of any time zone the device
    reports, then anything a device presents as a whole length-delimited
    field of identifier-shaped characters, then the network names and ids of a
    JSON frame by their key, then 12 hex digits a hyphen joins to a name, and
    last every span `_coordinate_spans` found. The MAC pass sits ahead of the
    anchored one
    because the `X` run it writes is itself
    serial-shaped and anchors its message: run after the anchored pass, it
    left a neighbouring string for a second `sanitize_frame` to mask. Hex
    digits and separators never carry a length or a tag byte, so masking them
    early does not blind the field walk. The address text pass sits there for
    the same two reasons, since 15 `X` are serial-shaped too: first for a whole
    field, by its length byte, then by shape alone. The numeric
    one runs before the serial pass so the walk still reads every tag. The
    anchored pass catches what no
    shape can: a neighbour's name and short id, by their position beside its
    serial - and it runs before the free-running passes that follow because
    those can mask the tag byte after a serial and blind a walk that reads
    fields. The serial pass matters because a frame also carries the serial
    of every battery pack and of any attached accessory, and the caller
    cannot name what it has not discovered yet. The UUID, the joined hex run
    and the MAC address catch identifiers too short, or too oddly shaped, for
    the serial pass to risk matching: a UUID by its own hyphenated shape, a
    MAC address by its separated octets, and a hex run by the serial it is
    joined to - which is how a 12-character one reached a public issue
    attachment before anyone noticed. Masking preserves length, so byte
    offsets survive every pass and a field-layout analysis still works. A
    numeric address is the one value not filled with `X` (see
    `_mask_lan_addresses`). The two JSON passes run last, before the coordinate
    fill: a cut JSON value inside a protobuf field can run over the tags behind
    it, and every pass that reads fields has to have seen them first.

    The coordinate spans are found on the incoming bytes, before any pass
    runs, and every pass sees them as lower-case filler until the last one
    writes the mask. The pair is fourteen digits and the byte after the string
    is often a tag that spells a digit or a capital, so the serial pass would
    otherwise take the digits for a serial, break the pair, and leave the town
    and the country in clear (#464). Writing the mask last is also what keeps
    the delimited-identifier walk from reading a masked field and the tag and
    length bytes in front of it as one identifier-shaped window.

    "Plain" is the operative word: none of these passes can see a string
    once the device has XOR-masked it. `sanitize_frame` is what runs this
    over both the frame at large and the one region a header may declare
    encrypted.
    """
    spans = _coordinate_spans(payload)
    sanitized = _fill_spans(payload, spans, _NEUTRAL_BYTE)
    for secret in secrets:
        if not secret:
            continue
        for variant in {secret, secret.upper(), secret.lower()}:
            raw = variant.encode("ascii", "ignore")
            if raw and raw in sanitized:
                sanitized = sanitized.replace(raw, _MASK_BYTE * len(raw))
    # Before the anchored pass: the 17 `X` it writes fullmatch `_SERIAL_RUN`, so
    # they anchor their message, and a pass that ran after would leave a
    # neighbour for the second `sanitize_frame` to mask.
    sanitized = _MAC_RUN.sub(lambda m: _MASK_BYTE * len(m.group()), sanitized)
    sanitized = _mask_address_fields(sanitized)
    sanitized = _IPV4_TEXT.sub(_mask_address_text, sanitized)
    sanitized = _mask_anchored_strings(sanitized)
    # The serial pass is greedy and can take a tag byte beside a digit string,
    # which would blind the walk that finds the id by its place.
    sanitized = _mask_vehicle_ids(sanitized, cmd)
    sanitized = _mask_lan_addresses(sanitized, cmd)
    sanitized = _zero_varints(sanitized, _group_id_fields(sanitized, cmd))
    sanitized = _SERIAL_RUN.sub(_mask_serial_run, sanitized)
    sanitized = _UUID_RUN.sub(lambda m: _MASK_BYTE * len(m.group()), sanitized)
    sanitized = _JOINED_HEX_RUN.sub(lambda m: _MASK_BYTE * len(m.group()), sanitized)
    sanitized = _TIME_ZONE.sub(
        lambda m: m.group(1) + _MASK_BYTE * len(m.group(2)), sanitized
    )
    sanitized = _mask_delimited_identifiers(sanitized)
    # Last before the coordinate fill: a cut JSON value inside a protobuf field
    # can run over the tags behind it, and every pass that reads fields has to
    # have seen them first (ADR-038).
    sanitized = _mask_json_network_values(sanitized)
    sanitized = _JOINED_MAC_SUFFIX.sub(
        lambda m: b"-" + _MASK_BYTE * len(m.group(1)), sanitized
    )
    return _fill_spans(sanitized, spans, _MASK_BYTE)


# The device does not always send a string plainly. Some commands mark their
# header `enc_type == 1` and XOR every byte of that header's `pdata` (or, on
# a single-header frame with no `pdata`, the whole field-2 payload) with the
# low byte of that header's own `seq`. None of the passes above can see a
# string once this mask sits on top of it - it is neither the shape of a
# serial, a UUID, a MAC address, a hex run, a time zone, nor a delimited
# identifier, because XOR with a non-zero key does not preserve the alphabet a
# byte started in.
_ENC_TYPE_XOR = 1
_HDR_FIELD_PDATA = 1
_HDR_FIELD_ENC_TYPE = 6
_HDR_FIELD_CMD_FUNC = 8
_HDR_FIELD_CMD_ID = 9
_HDR_FIELD_SEQ = 14


class _EncRegion(NamedTuple):
    """One byte span a header declares XOR-masked.

    ``key`` is ``None`` when the header set ``enc_type`` but named no
    ``seq`` - the span exists but there is nothing to derive a key from, so
    the region is walked and then left alone rather than guessed at. ``cmd``
    is the ``(cmd_func, cmd_id)`` the header names, ``None`` when it names
    neither.
    """

    start: int
    end: int
    key: int | None
    cmd: tuple[int, int] | None = None


def _header_fields(mv: memoryview, start: int, end: int) -> dict[str, Any]:
    """Walk one header submessage span, reading its enc_type, seq and pdata span.

    ``start``/``end`` and the returned ``pdata_span`` are all offsets into
    ``mv`` itself - the full frame, not a copy of the header - so a caller
    can slice the region straight out of the original payload.
    """
    from .proto.decoder import _read_varint

    out: dict[str, Any] = {}
    i = start
    while i < end:
        key, i = _read_varint(mv, i)
        if key is None:
            break
        fn, wt = key >> 3, key & 0x07
        if wt == 0:
            val, i = _read_varint(mv, i)
            if val is None:
                break
            if fn == _HDR_FIELD_ENC_TYPE:
                out["enc_type"] = val
            elif fn == _HDR_FIELD_SEQ:
                out["seq"] = val
            elif fn == _HDR_FIELD_CMD_FUNC:
                out["cmd_func"] = val
            elif fn == _HDR_FIELD_CMD_ID:
                out["cmd_id"] = val
        elif wt == 2:
            length, i = _read_varint(mv, i)
            if length is None:
                break
            field_end = i + length
            if field_end > end:
                break
            if fn == _HDR_FIELD_PDATA:
                out["pdata_span"] = (i, field_end)
            i = field_end
        elif wt == 1:
            i += 8
        elif wt == 5:
            i += 4
        else:
            break
    return out


def _walk_headers(
    payload: bytes,
) -> tuple[list[dict[str, Any]], tuple[int, int] | None]:
    """Fields of every header of a frame, and the span of its field-2 payload.

    The outer walk `_encrypted_regions` and `_vehicle_id_fields` share: field 1
    (wire type 2) is a repeatable header submessage, field 2 (wire type 2) is
    the payload, everything else is skipped by wire type. Each header's dict is
    what `_header_fields` read. Stops at the first field it cannot read and
    keeps what it read; callers wrap it so a malformed frame never raises.
    """
    from .proto.decoder import _read_varint

    mv = memoryview(payload)
    n = len(mv)
    i = 0
    header_spans: list[tuple[int, int]] = []
    payload_span: tuple[int, int] | None = None
    while i < n:
        field_key, i = _read_varint(mv, i)
        if field_key is None:
            break
        fn, wt = field_key >> 3, field_key & 0x07
        if fn == 1 and wt == 2:
            length, i = _read_varint(mv, i)
            if length is None:
                break
            end = i + length
            if end > n:
                break
            header_spans.append((i, end))
            i = end
        elif fn == 2 and wt == 2:
            length, i = _read_varint(mv, i)
            if length is None:
                break
            end = i + length
            if end > n:
                break
            payload_span = (i, end)
            i = end
        elif wt == 0:
            val, i = _read_varint(mv, i)
            if val is None:
                break
        elif wt == 1:
            i += 8
        elif wt == 2:
            length, i = _read_varint(mv, i)
            if length is None:
                break
            i += length
        elif wt == 5:
            i += 4
        else:
            break
    headers = [_header_fields(mv, start, end) for start, end in header_spans]
    return headers, payload_span


def _encrypted_regions(payload: bytes) -> list[_EncRegion]:
    """Byte spans of every payload a header declares XOR-masked.

    Walks the outer frame exactly as `decode_header_message` does - field 1
    (wire type 2) is a repeatable header submessage, field 2 (wire type 2)
    is the payload, everything else is skipped by wire type - but records
    byte spans instead of decoded values, because `sanitize_frame` needs to
    slice and splice at those offsets rather than read them.

    A region is emitted only when a header's `enc_type` is
    `_ENC_TYPE_XOR`: its own `pdata` span if that field is present and
    non-empty, else the frame's field-2 payload span if this is the only
    header the frame carries (a shared payload with more than one header is
    undecidable and gets no region at all). The frame analyzer this project
    uses applies the same fallback, so the sanitizer and the analyzer agree
    on what a frame is.

    Wrapped so a malformed frame can never raise here: on any failure this
    returns `[]` and the frame keeps the plain passes' behaviour, mirroring
    the guarantee `decode_cmd_headers` makes for the same reason - a capture
    path must never affect ingest.
    """
    try:
        headers, payload_span = _walk_headers(payload)
        regions: list[_EncRegion] = []
        for fields in headers:
            if fields.get("enc_type") != _ENC_TYPE_XOR:
                continue
            seq = fields.get("seq")
            region_key = (seq & 0xFF) if isinstance(seq, int) else None
            func, ident = fields.get("cmd_func"), fields.get("cmd_id")
            cmd = (func, ident) if func is not None and ident is not None else None
            pdata_span = fields.get("pdata_span")
            if pdata_span is not None and pdata_span[1] > pdata_span[0]:
                regions.append(
                    _EncRegion(pdata_span[0], pdata_span[1], region_key, cmd)
                )
            elif len(headers) == 1 and payload_span is not None:
                regions.append(
                    _EncRegion(payload_span[0], payload_span[1], region_key, cmd)
                )
        return regions
    except Exception:  # noqa: BLE001
        return []


def _xor(blob: bytes, key: int) -> bytes:
    """Apply the device's payload mask. Its own inverse; key 0 is a no-op."""
    return blob if not key else bytes(value ^ key for value in blob)


def _wire_masked_region(
    ciphertext: bytes,
    on_the_wire: bytes,
    inner: bytes,
    cleaned: bytes,
    key: int,
) -> bytes:
    """Return the bytes that replace one XOR-declared region in the output.

    `ciphertext` is the region as the device sent it, `on_the_wire` the same
    span after the plain passes ran over the whole frame, `inner` the
    ciphertext under the region's key and `cleaned` that plaintext after the
    plain passes ran over it. A header that declares a key does not always
    carry one: `_pdata_candidates` keeps a fallback for exactly that, so the
    bytes may be ciphertext or plain, and the output has to hide an
    identifier under either reading.

    One rule serves both outcomes of the plaintext pass. The region starts
    from `_xor(cleaned, key)`: the plaintext masks put back under the key,
    which is the ciphertext itself when the passes found nothing in it. Then
    every span the plain passes rewrote on the wire (where `on_the_wire`
    differs from `ciphertext`) keeps the wire-side mask, because the wire is
    where a plain serial is found, and a rebuild from `cleaned` alone would
    write it back: a header that declares a key but sends plain bytes, with a
    plain serial beside bytes that are `A ^ key`, was handed its serial again
    by that rebuild (PLAN-167; the corpus holds no such header, so this is
    hardening). A byte the plaintext pass masked as well keeps that mask
    instead: the ciphertext of a real serial can itself be serial-shaped
    (`test_a_region_the_raw_pass_touched_is_read_from_the_original`), and
    there the region has to unmask to the mask byte, not to `X ^ key`.

    Applied to its own output, a frame that declares a key and sends plain
    data is left alone under 221 of the 255 keys. Under the other 34, where
    `X ^ key` is alphanumeric (0x1e is `F`, 0x61 is `9`), the wire's mask
    reads as a serial-shaped run under the key, the plaintext pass masks it,
    and the second pass is the last that changes the frame. Nothing of a
    serial comes back at any pass.

    The wire mask can reach one byte past an identifier into the next field,
    and that byte now stays masked where the rebuild used to restore it. It
    happens on a header that declares a key and sends plain bytes (18 of
    20,000 generated frames), and on a real encrypted frame whose serial and
    the tag after it are both alphanumeric under the key (67 of 102,000
    generated frames; none of the recorded frames, re-keyed under every key).
    That is kept on purpose: excusing such a span would hand a serial
    character back on the declared-key reading
    (`test_the_accepted_spill_is_what_keeps_a_plain_serial_hidden`).

    Where the plaintext under a whole rewritten span is already the mask byte,
    the region was masked before and the rewrite corrupts it: `X ^ key` is
    itself alphanumeric for many keys (0x1e gives F, 0x0a gives R), so the
    product's own output, sanitized a second time, came back with `F` where
    `X` had been (measured 2026-09-11 on the PowerPulse 2 settings-report
    fixture). Such a span keeps the region's own bytes. The decision is per
    span, never per byte: a header can declare a mask it does not carry, and
    there a real identifier sits on the wire whose bytes equal `X ^ key` only
    by coincidence, one here and one there; restoring those would hand back
    one letter of it per frame. Any span whose plaintext is not all mask
    bytes keeps the wire-side mask.

    A span also keeps the region's own bytes when its plaintext is a masked
    serial and nothing more: the mask byte at least `_SERIAL_MIN_LEN` times
    with at most one other byte on each side (`_MASKED_SERIAL_SPAN`). The wire
    run can reach past the mask into the length byte or the next field's tag,
    which under the key is alphanumeric too (`" " ^ 0x61` is `A`, measured on
    the DELTA Pro Ultra fixture, #464), and that one byte must not decide for
    the sixteen beside it. The match is anchored on the whole span. A header
    that only declares a key can send plain bytes, and there `inner` is not
    plaintext: `cleaned == inner` says nothing about the wire, and a plain
    serial lying beside a run of `X ^ key` bytes is a span with a long foreign
    stretch around its mask bytes. A search for the run anywhere inside the
    span would hand that serial back.

    A span whose plaintext is zero padding keeps the region's own bytes as
    well (`_NULL_PADDING_SPAN`): twelve or more nulls with at most two other
    bytes on each side. Nulls under key `K` are `K` on the wire, and `0x38` is
    `8`, so twenty bytes of padding read as a serial, were overwritten, and
    came back as `0x60` on the next decode (header 254.32 of the Smart Home
    Panel 2 fixture, #464). A null run cannot hide a serial behind a margin
    that small. A plain byte only becomes a null where it equals the key, so a
    serial without the key byte is all foreign under the key, and a span holds
    at most two of those beside the nulls. One that does carry the key byte
    has to repeat it around a run of twelve. The span is not always the whole
    serial, though: a literal `X` in a plain serial is not rewritten and
    splits the span, which is why the margin is two and not the eleven a
    serial would still fit under (`HJ31X` + eleven characters + twelve key
    bytes).
    """
    region = bytearray(_xor(cleaned, key))
    offset = 0
    length = len(ciphertext)
    while offset < length:
        if ciphertext[offset] == on_the_wire[offset]:
            offset += 1
            continue
        span_start = offset
        while offset < length and ciphertext[offset] != on_the_wire[offset]:
            offset += 1
        span_plain = inner[span_start:offset]
        if (
            all(byte == _MASK_BYTE[0] for byte in span_plain)
            or _MASKED_SERIAL_SPAN.fullmatch(span_plain) is not None
            or _NULL_PADDING_SPAN.fullmatch(span_plain) is not None
        ):
            continue
        for position in range(span_start, offset):
            if cleaned[position] == inner[position]:
                region[position] = on_the_wire[position]
    return bytes(region)


def sanitize_frame(payload: bytes, secrets: list[str]) -> bytes:
    """Mask identifying strings inside a raw frame.

    Protobuf frames carry the device serial and, on some commands, the
    account user id as plain ASCII. Each is replaced by a filler of equal
    length, in every case variant the payload might use. `_plain_passes`
    holds the full set of masks this applies to bytes that are already
    plain; see its docstring for what each one catches and why.

    Some commands do not send a string plainly. A header whose `enc_type`
    field (proto field 6) is 1 has XOR-masked its `pdata` (or, on a
    single-header frame with no `pdata`, the shared field-2 payload) with
    the low byte of that same header's own `seq` field (proto field 14) -
    the key lives beside the ciphertext it protects, in the same header, and
    nowhere else. None of the plain passes can see a string once this mask
    sits on top of it, because XOR with a non-zero key does not preserve any
    of the alphabets those passes look for. So every region a header
    declares masked this way is un-XOR-ed, run back through the same plain
    passes, and - only if that changed anything - XOR-ed again and spliced
    back at the same offsets, except where the plain passes had already
    masked the same bytes on the wire (`_wire_masked_region`). A region
    nobody could derive a key for is walked and then left untouched rather
    than guessed at.

    Measured across the capture corpus and the tracked fixtures: 40 regions
    in 40 frames carried a string this way with nothing to catch it - 36
    serial numbers and 4 time zones, 3 of the time zones inside fixtures
    this repo tracks and ships.

    Three properties a later edit must not undo, each pinned by a test in
    `tests/test_frame_capture.py`:

    - The ciphertext for a region is always sliced from `payload`, the
      **original** argument, never from `sanitized` - a region spliced
      earlier in the loop must not corrupt a later one's input.
    - The splice writes back at the same offsets it read from, and every
      pass preserves length, so `len(sanitized) == len(payload)` always.
    - Regions are walked from `payload` too, so an earlier splice can never
      move a later region's offsets out from under it.
    """
    sanitized = _plain_passes(payload, secrets)
    for region in _encrypted_regions(payload):
        if region.key is None:
            continue
        ciphertext = payload[region.start : region.end]
        inner = _xor(ciphertext, region.key)
        cleaned = _plain_passes(inner, secrets, region.cmd or _NO_COMMAND)
        on_the_wire = sanitized[region.start : region.end]
        if cleaned == inner and on_the_wire == ciphertext:
            continue
        sanitized = (
            sanitized[: region.start]
            + _wire_masked_region(ciphertext, on_the_wire, inner, cleaned, region.key)
            + sanitized[region.end :]
        )
    return sanitized


def is_proto_frame(payload: bytes) -> bool:
    """Return whether a payload looks like a protobuf frame.

    Mirrors the check the ingest path uses to decide between the JSON and
    the protobuf branch, so capture and parsing never disagree about what
    a frame is.
    """
    return b"\x0a" in payload[:4]


def frame_budget(
    cmds: list[Any], message_max: int, bundle_max: int, bundle_cap: int
) -> int:
    """Return how many bytes of a frame to keep.

    The two kinds of frame a device sends differ by an order of magnitude,
    so one number for both is the wrong shape. A change is pushed as a
    single message - 41 to 587 B across every capture in the corpus - while
    the answer to a get bundles the whole state into one frame: 1434 to
    1465 B in six messages on a STREAM AC 5000, 1009 B in two on a
    PowerOcean. A budget that fits the pushes cuts every bundle, and the
    bundle is the frame a field layout is read from.

    Deciding per frame rather than raising one constant keeps the cost
    where the bytes are: a device that never bundles is bounded by
    ``message_max``, and only a frame that demonstrably carries several
    messages may claim more.

    How much more follows from the frame as well. A fixed bundle budget was
    too small twice, most recently against an Ocean 2 whose battery report
    bundles 12 to 14 messages at 4956 to 5899 B - every bundle in a 16 hour
    capture cut, and the count moving between frames on the same unit. A
    bundle of n messages may therefore claim n message budgets, so the
    budget grows with the width the frame itself declares rather than with
    the next device that surprises us. ``bundle_max`` stays as the floor,
    because a narrow bundle of wide messages was already covered by it and
    must not come out worse, and ``bundle_cap`` bounds the claim.

    A frame whose headers did not decode counts as one message. Nothing
    proves it carries more, and the entry says it was cut if it was.
    """
    if len(cmds) <= 1:
        return message_max
    return min(bundle_cap, max(bundle_max, len(cmds) * message_max))


# How many of a buffer's type slots stay available for writes and their
# replies, whatever telemetry arrived first. `_topic_class` already gives a
# write its own bucket so telemetry cannot share it - but the slots
# themselves were handed out first-come, which defeated that intent the
# moment a device had more telemetry types than slots. Measured 2026-08-27
# on a PowerOcean with two accessories: 20 of 20 slots taken by telemetry,
# and every user write of the session (241/100, 241/102, 96/127, 96/145,
# 96/22, each with its reply) evicted with nothing kept but a name and a
# count. A capture opened to record what a user changed then holds
# everything except that.
#
# Four writes with their replies is what a settings session looks like, so
# eight slots is the reserve. Telemetry keeps the rest.
WRITE_CLASS_RESERVE = 8

# A write type that has repeated this often is not a person pressing a
# button, it is the vendor app talking to itself. The 2026-08-28 beta.24
# capture (#247) held 96/97 1157 times in six hours - once every eighteen
# seconds while the app was open - and it had taken a reserve slot before the
# reporter changed anything. His mode change, 241/102, arrived twice and was
# dropped. Four presses on a button in a settings session stay far below
# this, so a genuine write never gives way to another.
_PERIODIC_WRITE_MIN_SEEN = 20

_WRITE_CLASSES = ("set", "set_reply")


def _is_write_key(key: str) -> bool:
    """Whether a bucket key belongs to a write or its reply.

    `frame_key` puts the topic class in front, so the prefix is the class.
    """
    return key.split(":", 1)[0] in _WRITE_CLASSES


def _top_level_fields(blob: bytes) -> list[tuple[int, int | None]]:
    """Field numbers of the top level of one message, with plain varint values.

    The value is the field's varint when its wire type is a varint and None
    for every other wire type, which a presence reading cannot compare.

    Stops at the first field it cannot read and keeps what it read, like the
    other walks in this module. Nothing about a field is interpreted: the
    number is all a presence reading needs.
    """
    from .proto.decoder import _read_varint

    fields: list[tuple[int, int | None]] = []
    mv = memoryview(blob)
    end = len(mv)
    i = 0
    while i < end:
        key, i = _read_varint(mv, i)
        if key is None:
            break
        number, wire_type = key >> 3, key & 0x07
        if number == 0:
            break
        varint: int | None = None
        if wire_type == 0:
            varint, i = _read_varint(mv, i)
            if varint is None:
                break
        elif wire_type == _WIRE_TYPE_LENGTH_DELIMITED:
            length, i = _read_varint(mv, i)
            if length is None:
                break
            i += length
        elif wire_type == 1:
            i += 8
        elif wire_type == 5:
            i += 4
        else:
            break
        # One bound for every wire type: a field that runs past the end of
        # the message is cut off, and its number is not a reading.
        if i > end:
            break
        fields.append((number, varint))
    return fields


def write_frame_readings(topic_class: str, payload: bytes) -> dict[str, bool | int]:
    """Names the fields a write or a reply carries, for the novelty test.

    A write is never parsed, so the buffer sees no readings for it and keeps
    it by thinning alone. On a Stream Ultra X the app repeats two `254/17`
    writes every few minutes, which thinned the one Backup Reserve write of a
    session away (#835). The field numbers of the command payload are enough
    to tell that write from its periodic neighbours: a write type is novel
    when it carries a field number it has not carried before.

    The name is `field:<cmd_func>/<cmd_id>:<number>`, with a prefix of its own
    so it never collides with a parser name or an `unknown:` name. The value
    is the field's own varint when it is at most `_WRITE_VALUE_MAX`, and the
    constant `True` for every other field. A setting (a percent, a wattage, a
    mode) sits far below the bound, so the second Backup Reserve write of a
    session, on the field the first one used, still reads as something new
    (#835). A timestamp or an id sits above it, and a counter below it turns
    presence-only once `_note_novelty` has seen `_WRITE_VALUES_MAX` values of
    it, so a periodic write whose value moves does not claim a slot on each
    move and push the rare frame out again. The slots stay bounded by the
    field numbers a type uses and eight values of each.

    A header that declares the XOR mask is read under it, because masked
    bytes walk to random field numbers and every frame would then look novel.
    With the mask declared and no `seq` there is no key, and that header
    yields nothing, exactly as it did before this reading existed.

    Only the classes in `_WRITE_CLASSES` are read; telemetry and `get_reply`
    keep their own readings. Never raises: a capture path never affects
    ingest.
    """
    if topic_class not in _WRITE_CLASSES:
        return {}
    try:
        headers, payload_span = _walk_headers(payload)
        readings: dict[str, bool | int] = {}
        for fields in headers:
            func, ident = fields.get("cmd_func"), fields.get("cmd_id")
            if func is None or ident is None:
                continue
            span = fields.get("pdata_span")
            if span is None or span[1] <= span[0]:
                span = payload_span if len(headers) == 1 else None
            if span is None:
                continue
            blob = payload[span[0] : span[1]]
            if fields.get("enc_type") == _ENC_TYPE_XOR:
                seq = fields.get("seq")
                if not isinstance(seq, int):
                    continue
                blob = _xor(blob, seq & 0xFF)
            for number, varint in _top_level_fields(blob):
                # A negative int32 or int64 is sent as a 10-byte varint at or
                # above 2**63; read it as the signed number it stands for, so
                # -1 and -2 are two values and not the same large one.
                if varint is not None and varint >= 1 << 63:
                    varint -= 1 << 64
                small = varint is not None and abs(varint) <= _WRITE_VALUE_MAX
                readings[f"{_WRITE_FIELD_PREFIX}{func}/{ident}:{number}"] = (
                    varint if small and varint is not None else True
                )
        return readings
    except Exception:  # noqa: BLE001
        return {}


def _topic_class(topic: str) -> str:
    """Return the bucket a topic belongs to.

    Four classes rather than two. `frame_key` puts the class in front of
    the message type, so a write gets its own bucket and cannot be crowded
    out of the capture by telemetry - which outnumbers it by four orders of
    magnitude on a live device.

    `set_reply` is not a write and does not share its bucket. It is the
    device answering one, which is the half that says whether a write was
    accepted rather than merely sent, and it is worth its own place for the
    same reason the write is.
    """
    if "get_reply" in topic:
        return "get_reply"
    if topic.endswith("/set_reply"):
        return "set_reply"
    if topic.endswith("/set"):
        return "set"
    return "property"


def build_frame_entry(
    topic: str,
    payload: bytes,
    secrets: list[str],
    max_bytes: int,
    parsed_keys: int | None = None,
) -> dict[str, Any]:
    """Build one diagnostics entry for a raw frame.

    The frame is masked first and truncated second, so truncation can
    never cut a mask in half and leave a fragment of a serial behind.
    `size` reports the original length.

    A cut frame carries ``truncated``. `size` alone technically said the
    same thing - it disagrees with the length of the stored hex - but
    nobody read it that way: three STREAM AC 5000 downloads went through
    analysis with their full-state frames cut to a third, and the missing
    fields were reported as fields the device does not send. A flag that
    has to be derived is a flag that gets missed, so this one is written
    down. It is absent rather than false on a whole frame, which also
    dates the entry: a capture whose frames never carry the key predates
    the marker and has to be checked by hand.
    """
    sanitized = sanitize_frame(payload, secrets)
    entry: dict[str, Any] = {
        "ts": time.time(),
        "topic": _topic_class(topic),
        "size": len(payload),
        "hex": sanitized[:max_bytes].hex(),
    }
    if len(sanitized) > max_bytes:
        entry["truncated"] = True
    if parsed_keys is not None:
        entry["parsed_keys"] = parsed_keys
    return entry


def decode_cmd_headers(payload: bytes) -> list[dict[str, Any]]:
    """Return the (cmd_func, cmd_id) pairs a frame carries.

    Used for diagnostics readability only: knowing which commands a device
    sends is the first thing a field-layout analysis needs. A frame that
    does not decode yields an empty list rather than raising, because a
    capture path must never affect ingest.
    """
    from .proto.decoder import decode_header_message

    try:
        headers, _ = decode_header_message(payload)
    except Exception:  # noqa: BLE001
        return []
    return [
        {"cmd_func": header.get("cmd_func"), "cmd_id": header.get("cmd_id")}
        for header in (headers or [])
        if isinstance(header, dict)
    ]


# A discriminator read out of a payload is device-controlled input. Keys end up
# in a diagnostics dump and in a dict that is capped by key count, so the value
# is length-limited before it becomes part of a key.
_KEY_VALUE_MAX_CHARS = 32

# JSON discriminators, in the order they are tried. Every device family that
# pushes JSON marks its message type with one of these: Delta 2 uses
# ``typeCode``, Delta 3 and the Smart Plug use ``cmdFunc``/``cmdId``, and SET
# echoes carry ``operateType``/``moduleType``.
_JSON_TYPE_FIELDS = ("typeCode", "operateType", "moduleType")


def _key_value(value: Any) -> str:
    """Return a discriminator value that is safe to use inside a key."""
    return str(value)[:_KEY_VALUE_MAX_CHARS]


def frame_key(entry: dict[str, Any], payload: bytes, secrets: list[str]) -> str:
    """Return the message-type key a frame is bucketed under.

    The key is the topic class plus the message type, because the same
    message type means something different on ``get_reply`` (a full state
    dump, answered on request) than on ``property`` (an incremental push),
    and the full dump is the single most useful frame for building a
    parser. Giving it its own bucket keeps a frequent push from crowding
    it out.

    For a protobuf frame the message type is the **first** ``(cmd_func,
    cmd_id)`` header. A frame can bundle several commands, and the first
    one is used because a bundle's composition is stable per message type
    in every capture observed so far - keying on the whole list would
    split one message type across buckets whenever a device appends an
    optional command. The remaining headers stay visible in the entry's
    ``cmds`` field, so nothing is lost for the reader.

    For a JSON frame the message type is the payload's own type
    discriminator. A payload that carries none falls back to a single
    JSON bucket, which is the honest answer: without a discriminator
    there is nothing to tell its messages apart by.

    ``secrets`` is required rather than optional because that JSON
    discriminator is a string copied out of the payload, and the key it
    becomes is exported to diagnostics - which users are asked to attach
    to public issue reports. The payload is masked first, exactly as the
    stored frame is, so a device that puts an identifier where a type
    marker belongs cannot smuggle it past the export as a dict key.
    """
    topic = str(entry.get("topic", "?"))
    if entry.get("format") == "json":
        return f"{topic}:{_json_key(sanitize_frame(payload, secrets))}"
    cmds = entry.get("cmds") or []
    if cmds and isinstance(cmds[0], dict):
        head = cmds[0]
        return f"{topic}:proto/{head.get('cmd_func')}.{head.get('cmd_id')}"
    return f"{topic}:proto/undecoded"


def _json_key(payload: bytes) -> str:
    """Return the type discriminator of a JSON push, or a shared fallback."""
    try:
        data = json.loads(payload)
    except Exception:  # noqa: BLE001
        return "json/unparsed"
    if not isinstance(data, dict):
        return "json"
    cmd_func = data.get("cmdFunc")
    cmd_id = data.get("cmdId")
    if cmd_func is not None or cmd_id is not None:
        return f"json/{_key_value(cmd_func)}.{_key_value(cmd_id)}"
    for field in _JSON_TYPE_FIELDS:
        value = data.get(field)
        if isinstance(value, (str, int, float)) and not isinstance(value, bool):
            return f"json/{field}={_key_value(value)}"
    return "json"


class _Bucket:
    """The frames kept for one message type.

    Split in two on purpose. ``samples`` is the thinned history, one
    frame per time slot across the whole recording. ``latest`` always
    holds the newest frame of this type, so the end of the capture is
    never a slot width stale - a reporter who downloads diagnostics right
    after doing something on the device has to see that frame.
    """

    __slots__ = (
        "first_ts",
        "keys_seen",
        "latest",
        "novel",
        "samples",
        "seen",
        "slot_s",
        "values_seen",
        "write",
    )

    def __init__(self) -> None:
        self.samples: list[tuple[int, dict[str, Any]]] = []
        self.latest: tuple[int, dict[str, Any]] | None = None
        self.first_ts = 0.0
        # Width of one sampling slot in seconds. Zero means "keep every
        # frame" and holds until the budget is first exceeded.
        self.slot_s = 0.0
        self.seen = 0
        # What this message type has said before: the last value of every
        # reading, and how many frames in a row it has held it. Both are
        # needed - see TypedFrameBuffer for why a first appearance alone
        # does not catch the case this exists for.
        self.keys_seen: dict[str, tuple[Any, int]] = {}
        self.novel: list[tuple[int, dict[str, Any]]] = []
        # The values a write field has carried, for the value rule of
        # `_write_field_is_new`: a set of at most `_WRITE_VALUES_MAX`, or None
        # once the field has moved past that and counts by presence only.
        # Held in memory beside `keys_seen` and never exported.
        self.values_seen: dict[str, set[int] | None] = {}
        # Whether this bucket holds a write or a reply, which gets a larger
        # novel cap than telemetry (`_NOVEL_PER_WRITE_KEY_MAX`).
        self.write = False

    def items(self) -> list[tuple[int, dict[str, Any]]]:
        """Return every frame kept for this type, without repeating one.

        A novel frame is also offered to the thinned history, so the two
        lists can hold the same frame. They are merged on the arrival
        sequence, which is unique per frame.
        """
        merged = dict(self.novel)
        merged.update(self.samples)
        if self.latest is not None:
            merged[self.latest[0]] = self.latest[1]
        return sorted(merged.items())


class TypedFrameBuffer:
    """Frame store that keeps a sample of every message type.

    A single ring buffer is the wrong shape for this job, and a six-hour
    recording proved it: a Stream Micro sent one message type every two
    seconds, so the 24 slots held its last 199 seconds and nothing else.
    The frames a parser actually needed - the battery report, the frames
    carrying state of charge - had been pushed out by the most frequent
    one. The recording was fine; the buffer threw it away.

    Two rules fix that:

    **One bucket per message type.** A rare type competes only with
    itself, so a report that arrives once an hour can never be displaced
    by one that arrives every two seconds. The number of buckets is
    capped so a chatty device cannot grow the capture without bound;
    frames beyond that cap are counted, not silently dropped.

    **One frame per time slot; when the budget is full, double the slot
    width and re-thin.** Slots are counted from the first frame of the
    type, so slot zero - the start of the recording - is kept for as long
    as the capture runs, and every later slot in which the device said
    anything is represented by exactly one frame. Nothing in the middle
    can be lost while the ends survive, because the rule never
    distinguishes between old and new: doubling the width merges
    neighbouring slots pairwise across the whole span at once. That is
    the property a plain "drop every second frame" ring does not have -
    there the freed slots refill at the arrival rate and the middle
    empties out within minutes, which is how the first attempt at this
    fix failed its own test.

    Slots are measured on frame timestamps, which are wall clock, so an
    NTP correction can hand a frame a timestamp older than the bucket's
    first one. Such a frame shares slot 0 with the oldest frame instead of
    getting a slot of its own below zero. That is not cosmetic: widening
    merges neighbouring slots, and a below-zero slot sitting between two
    zero slots is a pattern no widening can merge, so the loop that widens
    until the budget holds would never reach it.

    Not thread-safe by itself, and ``add`` is not atomic the way appending
    to a deque is. Both callers write from the Paho thread and read on the
    event loop, so each holds a lock of its own around every call: the
    probe its capture lock, the coordinator its raw-frame lock. A third
    caller has to bring one too.
    """

    def __init__(
        self,
        keys_max: int,
        per_key_max: int,
        write_reserve: int = WRITE_CLASS_RESERVE,
    ) -> None:
        self._keys_max = keys_max
        self._per_key_max = per_key_max
        # Writes get slots BESIDE the budget, not out of it. Taking them
        # from `keys_max` would starve telemetry in a small buffer and, worse,
        # break the guarantee this buffer exists for: that a rare type
        # survives a flood of a frequent one. A reserve that costs an
        # existing guarantee is not a fix.
        self._write_reserve = max(write_reserve, 0)
        # One slot of every type's budget is reserved for the newest frame.
        self._samples_max = max(per_key_max - 1, 1)
        # Novel frames are kept on top of that budget rather than out of it:
        # taking their slots from the thinned history would trade the shape
        # of the recording for its contents, and the sampling exists so that
        # a six-hour capture still has a middle.
        self._novel_max = _NOVEL_PER_KEY_MAX
        # Insertion-ordered: the first message types a device sends are the
        # ones that get a bucket.
        self._buckets: dict[str, _Bucket] = {}
        self._dropped_frames = 0
        # Which types were turned away, not only how many frames. A bare
        # count cannot answer "was the message I am looking for among
        # them", which is the only question a saturated capture ever
        # raises. Names carry no payload, so recording them costs nothing
        # a reader could not already see.
        self._dropped_per_key: dict[str, int] = {}
        self._dropped_keys_untracked = 0
        # Write types that gave their reserve slot to a rarer write, with how
        # often they had been seen. Named in the download so a reader can
        # tell "this write never happened" from "this write was periodic and
        # made room".
        self._write_keys_evicted: dict[str, int] = {}
        # What an evicted write type had said before it left, so a frame of it
        # that says something new can buy a slot back (`_may_take_slot`). It
        # holds the `values_seen` of the evicted bucket and is handed to the
        # bucket that replaces it.
        self._evicted_values: dict[str, dict[str, set[int] | None]] = {}
        self._write_keys_readmitted = 0
        self._write_evictions_refused = 0
        # The one bound on every name list this buffer keeps off the wire:
        # `_dropped_per_key`, `_write_keys_evicted` and `_evicted_values`. Names
        # come from the device, so none of them may grow past it.
        self._names_max = keys_max
        self._seq = 0

    def add(
        self,
        key: str,
        entry: dict[str, Any],
        readings: Mapping[str, Any] | None = None,
    ) -> None:
        """Store one frame under its message-type key.

        ``readings`` are what the parser took out of this frame, names and
        values. They decide whether the frame said something its message
        type has not said before, which is the one thing the thinned
        history cannot preserve on its own.
        """
        bucket = self._buckets.get(key)
        if bucket is None:
            if (
                not self._has_slot_for(key)
                and _is_write_key(key)
                and self._may_take_slot(key, readings)
            ):
                # The reserve is full. A slot held by a write that repeats
                # like telemetry is worth less than the one that just
                # arrived, because the newcomer is by definition the rarer
                # of the two, and rare writes are what the reserve is for.
                # A key that already gave up its slot does not get to buy
                # it back by merely coming again: it was evicted for
                # repeating, so it is the one write guaranteed to come back,
                # and eighteen seconds later it would spend a second eviction
                # on itself. It buys the slot back only with a frame that
                # carries a value its type had not carried (`_may_take_slot`),
                # which is the rare write the reserve is for (#835).
                self._evict_periodic_write()
            if not self._has_slot_for(key):
                # No budget left for a new type. Counted rather than ignored,
                # so a reader can tell a saturated capture from a complete one.
                self._dropped_frames += 1
                self._note_dropped(key)
                return
            bucket = self._buckets[key] = _Bucket()
            bucket.write = _is_write_key(key)
            bucket.first_ts = _entry_ts(entry)
            inherited = self._evicted_values.pop(key, None)
            if inherited is not None:
                # Back after an eviction: the type keeps what it had said, so
                # the frame that bought the slot is novel for its new value
                # and the next periodic frame of the type is not novel again.
                bucket.values_seen = inherited
                self._write_keys_readmitted += 1
        bucket.seen += 1
        self._seq += 1
        if bucket.latest is not None:
            # The frame that was newest until now competes for a sampling
            # slot; the incoming one takes over the reserved newest slot.
            self._sample(bucket, bucket.latest)
        bucket.latest = (self._seq, entry)
        if readings is not None:
            self._note_novelty(bucket, (self._seq, entry), readings)

    def _has_slot_for(self, key: str) -> bool:
        """Whether a new message type can still get a bucket.

        Two independent ceilings. Telemetry fills `keys_max` as it always
        did; writes and their replies draw on a reserve of their own beside
        it. They cannot take each other's slots in either direction, which
        is the point: telemetry arrives first on every device, and
        first-come over one shared budget is what emptied the reserve.
        """
        if _is_write_key(key):
            writes = sum(1 for k in self._buckets if _is_write_key(k))
            return writes < self._write_reserve
        telemetry = sum(1 for k in self._buckets if not _is_write_key(k))
        return telemetry < self._keys_max

    def _may_take_slot(self, key: str, readings: Mapping[str, Any] | None) -> bool:
        """Whether a write type with no slot may evict one for this frame.

        A type never evicted may, as before. A type that was evicted may only
        when this frame carries a field value its bucket had not carried, by
        the same predicate and the same eight-value cap per field that
        `_note_novelty` applies (`_write_value_is_new`), so a counter cannot
        buy its slot back on every frame. Nothing is recorded here: a frame
        that finds no victim leaves the stored values alone and can still try
        again.
        """
        values = self._evicted_values.get(key)
        if values is None:
            return True
        if readings is None:
            return False
        return any(
            _write_value_is_new(values, str(name), value)
            for name, value in readings.items()
            if str(name).startswith(_WRITE_FIELD_PREFIX)
        )

    def _evict_periodic_write(self) -> None:
        """Free one reserve slot held by a write that repeats like telemetry.

        Picks the write bucket seen most often, and only when it has been
        seen at least `_PERIODIC_WRITE_MIN_SEEN` times; below that every
        write in the reserve counts as a person's action and none gives way.
        A bucket that holds at most one novel frame is preferred: with the
        field numbers of a write as its readings, the first frame of every
        type is novel, so a second one is a write that said something the
        type had not said, the rare frame a capture is taken for (#835). It
        is the busiest bucket that most often carries it, so the busiest
        bucket without one gives way first; only when every candidate holds
        more than one does the busiest go, as before. A periodic type with
        two shapes counts as holding a rare frame too, which only changes
        which repeating bucket leaves.
        The evicted type keeps its name and count in the dropped list, which
        is what the reserve's first shape recorded for every write - the
        difference is that now it happens to the app's heartbeat instead of
        the reporter's setting.

        Evictions chain: an evicted type can be re-admitted and evicted again,
        and each new victim is a new name. The names are therefore bounded by
        `_names_max` (`keys_max`), the bound `_note_dropped` uses: at most
        `keys_max` keys, after which evictions stop and
        `write_evictions_refused` counts the attempts (one per frame that
        found a victim, not one per type). Past the bound the reserve is
        first-come again. A type evicted again after `_dropped_per_key` is
        full adds to `dropped_keys_untracked` each time; its frames still
        reach `frames_dropped_key_budget`.

        A `set` and the `set_reply` of the same type are judged on their
        own counts, not as a pair. Only a periodic half is eligible, the
        first-come reserve had already split such pairs (in the reporter's
        capture 96/97 had no reply tracked and 96/112 no write), and both
        halves stay pairable by name in the dropped list. Pairing them
        would cost two slots per eviction and buy nothing.
        """
        busiest: str | None = None
        busiest_plain: str | None = None
        for key, bucket in self._buckets.items():
            if not _is_write_key(key) or bucket.seen < _PERIODIC_WRITE_MIN_SEEN:
                continue
            if busiest is None or bucket.seen > self._buckets[busiest].seen:
                busiest = key
            if len(bucket.novel) <= 1 and (
                busiest_plain is None or bucket.seen > self._buckets[busiest_plain].seen
            ):
                busiest_plain = key
        busiest = busiest_plain or busiest
        if busiest is None:
            return
        if (
            len(self._write_keys_evicted) >= self._names_max
            and busiest not in self._write_keys_evicted
        ):
            self._write_evictions_refused += 1
            return
        bucket = self._buckets.pop(busiest)
        seen = bucket.seen
        self._write_keys_evicted[busiest] = (
            self._write_keys_evicted.get(busiest, 0) + seen
        )
        self._evicted_values[busiest] = bucket.values_seen
        self._dropped_frames += seen
        self._note_dropped(busiest, seen)

    def _note_dropped(self, key: str, frames: int = 1) -> None:
        """Record the name of a type that found no bucket, with its frames.

        Bounded the same way the buckets are, because the keys come off
        the wire and a device that saturates the budget is exactly the one
        that might keep inventing names. Past the cap only the count of
        further distinct names is kept, so a reader still knows the list
        is partial instead of reading it as complete.
        """
        counted = self._dropped_per_key.get(key)
        if counted is not None:
            self._dropped_per_key[key] = counted + frames
        elif len(self._dropped_per_key) < self._names_max:
            self._dropped_per_key[key] = frames
        else:
            self._dropped_keys_untracked += 1

    def _note_novelty(
        self,
        bucket: _Bucket,
        item: tuple[int, dict[str, Any]],
        readings: Mapping[str, Any],
    ) -> None:
        """Keep a frame that said something its message type had not said.

        A configuration readback is the case this exists for. It rides the
        same message type as the telemetry around it and arrives once, so
        the one frame a recording was opened for competes with a push that
        repeats every two seconds, and loses.

        Two things count as new, because the first alone is not enough. A
        reading the type has never carried is the obvious one. A reading
        whose value changed after holding still is the one that matters for
        a setting somebody just moved in the vendor app, and the first
        appearance of that key will usually have been its **old** value.

        Holding still is what separates a setting from telemetry, and it is
        why the second rule does not simply keep every change. Grid power
        moves on every frame and would claim a slot on every frame, which
        is the crowding the sampling exists to prevent. A value that has
        been the same for `_STABLE_RUN` frames and then moves is a setting
        on any device this integration talks to.

        Novelty is judged per message type rather than per device. The same
        reading can arrive both in an answer to a get and in an incremental
        push, and those are different buckets on purpose: that a full dump
        once carried a field says nothing about whether the device ever
        pushes it on its own, which is the question a control needs
        answered.

        The keys a type has carried are bounded by `_KEYS_SEEN_MAX`, so the
        record cannot grow without bound. Values are kept only to be
        compared with the next one, never exported. The frames kept are
        capped separately, keeping the most recent: the first frames of a
        recording introduce every key a device reports, and those are
        already kept as the start of the thinned history.
        """
        novel = False
        for name, value in readings.items():
            key = str(name)
            if key.startswith(_WRITE_FIELD_PREFIX):
                # A write's own rule, see `_write_field_is_new`.
                if self._write_field_is_new(bucket, key, value):
                    novel = True
                continue
            previous = bucket.keys_seen.get(key)
            if previous is None:
                if len(bucket.keys_seen) >= _KEYS_SEEN_MAX:
                    continue
                novel = True
                bucket.keys_seen[key] = (value, 1)
                continue
            last, run = previous
            if _same_reading(last, value):
                bucket.keys_seen[key] = (last, run + 1)
                continue
            if run >= _STABLE_RUN:
                novel = True
            bucket.keys_seen[key] = (value, 1)
        if not novel:
            return
        bucket.novel.append(item)
        cap = (
            max(self._novel_max, _NOVEL_PER_WRITE_KEY_MAX)
            if bucket.write
            else self._novel_max
        )
        if len(bucket.novel) > cap:
            del bucket.novel[0]

    @staticmethod
    def _write_field_is_new(bucket: _Bucket, key: str, value: Any) -> bool:
        """Whether one field of a write said something new for its type.

        A first appearance is new, as it always was. After that a value the
        field has not carried before is new too, which is what keeps the
        second Backup Reserve write of a session (#835): same field as the
        first, a different value. A field that has shown
        `_WRITE_VALUES_MAX` distinct values is a counter or a clock and
        counts by presence only from then on, so a periodic write cannot
        claim a slot on every frame. `True` stands for a value that is not
        compared (a timestamp, an id, a length-delimited field).

        Two cases are not new on purpose: a value that comes back (18, 15,
        18 keeps the first two) and a field first seen small and later above
        the bound. The frame that first carried each is already kept.
        """
        compared = isinstance(value, int) and not isinstance(value, bool)
        seen = bucket.values_seen.get(key)
        if not _write_value_is_new(bucket.values_seen, key, value):
            if seen is not None and compared and value not in seen:
                # Only the cap gets here: a ninth value turns the field into
                # a counter that counts by presence only.
                bucket.values_seen[key] = None
            return False
        if seen is None:
            bucket.values_seen[key] = {value} if compared else None
        else:
            seen.add(value)
        return True

    def _sample(self, bucket: _Bucket, item: tuple[int, dict[str, Any]]) -> None:
        """Offer one frame to the thinned history of its type."""
        if bucket.samples and _slot(item, bucket) == _slot(bucket.samples[-1], bucket):
            return
        bucket.samples.append(item)
        # A loop, not a single doubling: an arrival burst can overshoot the
        # budget by more than one factor of two, and the invariant
        # len(samples) <= samples_max has to hold on the way out regardless.
        while len(bucket.samples) > self._samples_max:
            span = _entry_ts(bucket.samples[-1][1]) - bucket.first_ts
            bucket.slot_s = (
                bucket.slot_s * 2
                if bucket.slot_s > 0
                else max(span / self._samples_max, _MIN_SLOT_S)
            )
            before = len(bucket.samples)
            widest = max(
                _entry_ts(item[1]) - bucket.first_ts for item in bucket.samples
            )
            bucket.samples = _thin_to_slots(bucket.samples, bucket)
            if len(bucket.samples) >= before and bucket.slot_s > max(
                widest, _MIN_SLOT_S
            ):
                # Unreachable while slots stay non-negative and monotonic in
                # the timestamp: once a slot is wider than the whole span,
                # every sample falls into slot 0 and thinning leaves one. It
                # stays as a backstop because the alternative is a loop that
                # never ends, on the Paho thread and under the caller's lock,
                # which stops ingest outright and blocks the next diagnostics
                # read behind the same lock.
                del bucket.samples[0]

    def frames(self) -> list[dict[str, Any]]:
        """Return every kept frame, oldest first.

        Sorted by the timestamp the reader sees, with arrival order as the
        tie-break so frames captured within the same clock tick keep the
        sequence they arrived in.
        """
        merged = [item for bucket in self._buckets.values() for item in bucket.items()]
        merged.sort(key=lambda item: (_entry_ts(item[1]), item[0]))
        return [entry for _, entry in merged]

    def stats(self) -> dict[str, Any]:
        """Return what was heard versus what was kept.

        Without this a reader cannot tell a quiet device from a saturated
        capture: both show a short frame list. ``span_s`` covers the whole
        capture window rather than one type, because the first and the
        newest frame of every type are always kept.
        """
        kept = self.frames()
        timestamps = [ts for ts in map(_entry_ts, kept) if ts > 0]
        return {
            "frames_seen": (
                sum(bucket.seen for bucket in self._buckets.values())
                + self._dropped_frames
            ),
            "frames_kept": len(kept),
            "span_s": (
                round(timestamps[-1] - timestamps[0], 1)
                if len(timestamps) > 1
                else None
            ),
            "keys_tracked": len(self._buckets),
            "keys_max": self._keys_max,
            # Named in the download so a reader can tell a capture that
            # protected its writes from one taken before this existed.
            "write_slots_reserved": self._write_reserve,
            "per_key_max": self._per_key_max,
            "frames_dropped_key_budget": self._dropped_frames,
            "dropped_per_key": dict(self._dropped_per_key),
            "dropped_keys_untracked": self._dropped_keys_untracked,
            "write_keys_evicted": dict(self._write_keys_evicted),
            # An evicted type that came back with a value it had not carried,
            # and the eviction attempts the name bound refused, counted per
            # frame (`_evict_periodic_write`).
            "write_keys_readmitted": self._write_keys_readmitted,
            "write_evictions_refused": self._write_evictions_refused,
            "per_key": {
                key: {
                    "seen": bucket.seen,
                    "kept": len(bucket.items()),
                    # Frames held for carrying a reading this type had not
                    # carried before. A zero here on a type that clearly
                    # changed during the recording says the parser never saw
                    # the change, which is a different fault from a thinned
                    # capture and needs a different answer.
                    "novel": len(bucket.novel),
                }
                for key, bucket in self._buckets.items()
            },
        }


# Floor for the sampling slot, used when a type's first frames all carry the
# same timestamp and the observed span is therefore zero.
_MIN_SLOT_S = 0.001

# How many frames a message type may keep for having said something new.
# Four rather than one because a single change in the vendor app can move
# several settings at once, and rather than many because these sit on top of
# the per-type budget instead of inside it. Worst case for a whole capture is
# therefore keys_max * (per_key_max + 4) frames rather than
# keys_max * per_key_max: 280 rather than 200 for 20 types at depth 10.
# The write reserve raises the type count the same way, beside the budget
# rather than inside it, and its buckets keep up to eight novel frames
# (`_NOVEL_PER_WRITE_KEY_MAX`): keys_max * (per_key_max + 4)
# + WRITE_CLASS_RESERVE * (per_key_max + 8), 424 rather than 280 at 20 types,
# depth 10 and the default reserve of 8.
_NOVEL_PER_KEY_MAX = 4

# The same cap for a write or a reply. Four changes of one setting plus the
# mode and plan writes recorded on the same message type would push each
# other out at four. Write frames are small and write types few, so four
# more frames per type is the whole cost (#835).
_NOVEL_PER_WRITE_KEY_MAX = 8

# Largest varint a write field reports as its value. A percent, a wattage or
# a mode sits far below it; a Unix timestamp in seconds or milliseconds and a
# linked-group id sit far above it and are read by presence only from the
# first frame.
_WRITE_VALUE_MAX = 0xFFFFFF

# Distinct values of one write field a type remembers. A field that shows
# more is a counter and counts by presence only for the rest of the recording.
_WRITE_VALUES_MAX = 8

# Prefix of the reading names `write_frame_readings` builds.
_WRITE_FIELD_PREFIX = "field:"

# How many frames a reading must hold one value before a change to it is
# worth a slot. Telemetry moves on nearly every frame and never reaches this;
# a setting holds for as long as nobody touches it. Five is deliberately low:
# the cost of a false positive is one kept frame, the cost of a false negative
# is the frame the recording was opened for.
_STABLE_RUN = 5

# Most distinct reading names one message type remembers. The parser's own key
# space is small, but undeclared fields enter as names of their own, and a
# device that sets the masking flag without masking decodes to random field
# numbers. Past the cap a new name is neither stored nor counted as novel,
# while the names already held keep updating.
_KEYS_SEEN_MAX = 512


def _write_value_is_new(
    values_seen: Mapping[str, set[int] | None], key: str, value: Any
) -> bool:
    """Whether a write field value is new for what `values_seen` holds.

    A pure check, shared by `_write_field_is_new` (which then records) and the
    re-admission of an evicted type (which must not). An absent field is new
    while the record has room; a held field is new for a compared int it has
    not carried, until it has carried `_WRITE_VALUES_MAX`.
    """
    compared = isinstance(value, int) and not isinstance(value, bool)
    if key not in values_seen:
        return len(values_seen) < _KEYS_SEEN_MAX
    seen = values_seen[key]
    if seen is None or not compared or value in seen:
        return False
    return len(seen) < _WRITE_VALUES_MAX


def _same_reading(previous: Any, current: Any) -> bool:
    """Return whether a reading is unchanged, tolerating unhashable values.

    Values come out of a parser and are mostly numbers, but a list or a dict
    reaches here too. Equality is compared rather than identity, and anything
    that refuses to compare counts as changed - which costs at most one kept
    frame and never hides one.
    """
    try:
        return bool(previous == current)
    except Exception:  # noqa: BLE001
        return False


def _slot(item: tuple[int, dict[str, Any]], bucket: _Bucket) -> int:
    """Return which sampling slot a frame falls into."""
    if bucket.slot_s <= 0:
        # Every frame gets its own slot until the budget is first exceeded.
        return item[0]
    # Clamped at zero: a frame older than the bucket's first one would other-
    # wise take a negative slot, and _thin_to_slots compares each frame only
    # against its predecessor, so [0, -1, 0] survives every doubling.
    offset = _entry_ts(item[1]) - bucket.first_ts
    return int(offset // bucket.slot_s) if offset > 0 else 0


def _thin_to_slots(
    items: list[tuple[int, dict[str, Any]]], bucket: _Bucket
) -> list[tuple[int, dict[str, Any]]]:
    """Keep the earliest frame of each slot, discarding the rest."""
    thinned: list[tuple[int, dict[str, Any]]] = []
    last_slot: int | None = None
    for item in items:
        slot = _slot(item, bucket)
        if slot != last_slot:
            thinned.append(item)
            last_slot = slot
    return thinned


def _entry_ts(entry: dict[str, Any]) -> float:
    """Return the entry timestamp, tolerating a missing or odd value."""
    ts = entry.get("ts")
    return (
        float(ts) if isinstance(ts, (int, float)) and not isinstance(ts, bool) else 0.0
    )
