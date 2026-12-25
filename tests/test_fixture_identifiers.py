"""Every capture fixture in this repo, checked for surviving identifiers.

The fixtures are real device bytes and this repo is public, so masking is the
only thing between a contributor's meter UUID and the world. The guard used to
live next to each parser's tests, one copy per family, each with its own idea
of what an identifier looks like. That is how a lowercase dashed UUID reached a
public branch in 2026-08: the check it passed through looked for
``[A-Z0-9]{15,}``, which cannot match a string containing hyphens and lowercase
letters, and the fixture it guarded was not the one the UUID was in.

So there is one check, it walks the fixture tree rather than a list of paths,
and a fixture added tomorrow is covered without anyone remembering to add it.
"""

from __future__ import annotations

import ast
import base64
import json
import re
from pathlib import Path

import pytest
from ecoflow_energy.ecoflow import frame_capture
from ecoflow_energy.ecoflow.frame_capture import (
    _NO_COMMAND,
    _anchored_string_fields,
    _encrypted_regions,
    _lan_address_fields,
    _vehicle_id_fields,
    _xor,
    sanitize_frame,
)
from ecoflow_energy.ecoflow.proto_encoding import (
    encode_field_bytes,
    encode_field_varint,
)

FIXTURE_ROOT = Path(__file__).parent / "fixtures"

# One pattern per shape, because a single regex is what got this wrong before.
_UUID = re.compile(r"[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
# One separator throughout, as a real MAC is written. A mixed form also matched
# a recording window such as `18:41:43-18:48:40` in a fixture note.
_MAC = re.compile(r"[0-9A-Fa-f]{2}([:-])(?:[0-9A-Fa-f]{2}\1){4}[0-9A-Fa-f]{2}")
# A serial, an account id or a certificate name, whatever its case. Masked
# bytes read as a run of X, which is what every fixture in the tree uses.
#
# Twelve characters, not six: a payload is protobuf, and six alphanumeric bytes
# in a row happen by chance in binary data (`Cstivc` in one capture is three
# floats meeting each other). An EcoFlow serial is 16, a certificate account
# longer, and the shortest identifier anyone has ever pasted into a fixture was
# a 32 character UUID, which the pattern above catches on its own.
_RUN = re.compile(r"[0-9A-Za-z]{12,}")

# A network address written as text. Looser than a sanitizer needs to be on
# purpose (no octet bounds, nothing asked of the byte after), so an address it
# leaves behind turns this gate red. Applied to frame bytes only: a fixture
# note may carry a version string of the same shape.
_ADDRESS_TEXT = re.compile(
    rb"(?<![0-9])(?<![0-9]\.)(?:[0-9]{1,3}\.){3}[0-9]{1,3}(?!\.[0-9])"
)

# Network names and ids in JSON text. All three are wider than the product on
# purpose, so a variant it leaves behind turns this gate red: any key that
# contains `ssid` or `mac` in any case with a string value, cut or not, a hyphen
# and 12 hex digits whatever follows them, and a number under a position key,
# which the product does not mask (no frame on file has one, ADR-038).
_JSON_NETWORK_TEXT = re.compile(
    rb'"([^"\x00-\x1f]*?(?:ssid|mac)[^"\x00-\x1f]*)"\s*:\s*'
    rb'"((?:\\[^\x00-\x1f]|[^"\\\x00-\x1f])*\\?)',
    re.IGNORECASE,
)
# The product keeps a list under such a key, so the gate reads its strings.
_JSON_NETWORK_LIST = re.compile(
    rb'"([^"\x00-\x1f]*?(?:ssid|mac)[^"\x00-\x1f]*)"\s*:\s*\[([^\[\]]*)',
    re.IGNORECASE,
)
_JSON_STRING = re.compile(rb'"((?:\\[^\x00-\x1f]|[^"\\\x00-\x1f])*)"?')
_NAME_SUFFIX = re.compile(rb"-[0-9A-Fa-f]{12}(?![0-9A-Fa-f])")
# A UUID whose last group alone was masked: `_UUID` needs all five groups and
# would pass the four that are left.
_UUID_HEAD = re.compile(r"[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-X{12}")
_JSON_POSITION = re.compile(
    rb'"(lat|lon|latitude|longitude)"\s*:\s*'
    rb"(-?[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)",
    re.IGNORECASE,
)

# Plaintext under a keyed region that a wire run may stand for without being
# an identifier: a masked serial with at most one foreign byte on either side,
# or zero padding with fewer than twelve on either side - the same twelve
# `_RUN` needs before anything counts as identifier-shaped (see `_leaks`).
_EXCUSED_PLAINTEXT = re.compile(
    rb"[^X]?X{15,}[^X]?|[^\x00]{0,11}\x00{12,}[^\x00]{0,11}"
)

# Deliberate placeholders that are not identifiers and must not be masked
# further, since masking them would hide what the field is. The four unit
# serials are the synthetic stand-ins of the linked-pair fixtures: the export
# masks both units to the same run of X, and a per-unit block is only a test
# of anything once its two entries can be told apart (#177 for `f54`, #401
# for `f50`).
_PLACEHOLDERS = frozenset(
    {
        "AABBCCDDEEFF",
        "ES21TESTUNITAAAA",
        "ES21TESTUNITBBBB",
        "ES22TESTUNITAAAA",
        "ES22TESTUNITBBBB",
        # The Stream Ultra beside an ES22 in `es22_ultra_pv_pair_masked.json`.
        "BK11TESTUNITBBBB",
        # The wallbox serial in the PowerOcean's relayed settings frames of
        # `c376_relayed_settings_553_20261014.json` (#553): the block is
        # routed by that serial, so a masked run of X would reach no wallbox.
        # The same dummy the two-coordinator tests give the wallbox.
        "C376TEST00000007",
    }
)


# Wire runs that spell letters only because a keyed region XORs ordinary
# protobuf. Under the key 0x4a the zero varints of a RIVER 3 battery heartbeat
# (`3e 08 00 10 02 18 01 20 00 28 00 30 00 38 00`) read as `tBJZHRKjJbJzJrJ`
# (#296). The pass under the mask checks that plaintext and finds no
# identifier in it. The second run is the same heartbeat from the reporter's
# second recording, under the key 0x79 (`18 01 20 00 28 00 30 00 38 00 40 01
# 48`). Listed by exact run on purpose: a rule loose enough to cover these
# would also excuse a plain serial sent under a declared key. The last three
# are a RIVER 3 Plus status frame under the key 0x63 (#296): a list of empty
# submessages (`0a 00` repeated), and small varint pairs (`0a 04 08 04 10 0b
# ...`); the serial in the same region is masked.
_KEYED_PROTOBUF_RUNS = frozenset(
    {
        "tBJZHRKjJbJzJrJ",
        "axYyQyIyAy9x1",
        "icicicicicicic",
        "igkgshigkfsdifkes",
        "riakdicicicicicicicicicicicicicicicicicicicicicicicic",
        # A PowerHeat report relayed by a PowerOcean Plus under the key 0x41
        # (#707): the tail of a nine-byte state field and the next tags
        # (`09 07 00 02 00 00 00 00 10 03 22 0c 08`), no identifier.
        "HFACAAAAQBcMI",
        # A RIVER 3 (`R653`) 254/22 report under the key 0x66 (#873): a list
        # of indexed submessages (`0a 02 08 02`, `0a 02 08 03`, ... up to
        # 0x1a) with a few varint values between them, no identifier.
        "bldndldneldnbldnclcn",
        "uldnalbnnvplcnov",
        "bldnlldnmldnjldnkldnhldnildnvldnwldntldnuldnrldnsldnpldnqldn",
    }
)


def _is_masked(run: str) -> bool:
    """Whether an alphanumeric run is the mask, give or take the bytes beside it.

    A masked serial is a run of `X`. On the wire a serial is followed by the
    next field's bytes, and when those happen to be letters or digits the
    run the sweep sees is the mask plus a tail. On a parallel energy stream
    row (PLAN-148) that tail can be up to ten characters: the tag of field
    9 (`0x4d`, `M`), its four float bytes, the tag of field 10 (`0x55`, `U`)
    and four more float bytes, every one of which may fall in `[0-9A-Za-z]`.
    So the tolerance is not one byte. What matters is whether anything
    identifier-shaped survived beside the mask, and the threshold for that
    is the same twelve characters `_RUN` uses: strip the mask from both ends
    and judge what is left by the rule everything else is judged by.
    """
    return len(run.strip("X")) < 12


def _fixture_files() -> list[Path]:
    """Every fixture file, not only the JSON ones.

    `r374_get_all_masked.bin` is raw device bytes with no JSON around it, and a
    glob for `*.json` would have walked straight past it.
    """
    return sorted(p for p in FIXTURE_ROOT.rglob("*") if p.is_file())


# The shortest string `_hex_frames` takes for a frame: 24 hex digits, twelve
# bytes. `_RUN` needs twelve alphanumeric characters before anything counts as
# an identifier, so a shorter value cannot hold one by the gate's own rule.
# Measured on the tree: the shortest string under a `hex` or `frame_hex` key
# is 60 digits, the hex-only strings below 24 are 118 two-digit values (a
# counter or a flag written as hex), 8 of four, 2 of six, 7 of eight and 2 of
# twelve, and none of them is a frame or a payload.
_MIN_HEX_CHARS = 24
_HEX_ONLY = re.compile(r"(?:[0-9a-fA-F]{2})+")


def _hex_frames(payload: object, path: str = "$") -> list[tuple[str, str, dict]]:
    """Every hex frame in a fixture, at any depth, as (JSON path, hex, parent).

    A fixture used to give up its frames only at the top level, under
    `frames`, `raw_frames` or `pushes`, or as a dict with a `hex` key. A
    contributor fixture that nested them (`cases[3].readback[0].hex`) yielded
    none, so the checks below never saw a frame it carried a Wi-Fi address in.
    The shape is the only filter now: any string of even length that is only
    hex digits and at least `_MIN_HEX_CHARS` long, under any key. `parent` is
    the dict holding the string (an empty dict for a string in a list), which
    is where a frame's `topic` sits.
    """
    found: list[tuple[str, str, dict]] = []
    if isinstance(payload, dict):
        for key, value in payload.items():
            if isinstance(value, str):
                if len(value) >= _MIN_HEX_CHARS and _HEX_ONLY.fullmatch(value):
                    found.append((f"{path}.{key}", value, payload))
            else:
                found.extend(_hex_frames(value, f"{path}.{key}"))
    elif isinstance(payload, list):
        for index, value in enumerate(payload):
            if isinstance(value, str):
                if len(value) >= _MIN_HEX_CHARS and _HEX_ONLY.fullmatch(value):
                    found.append((f"{path}[{index}]", value, {}))
            else:
                found.extend(_hex_frames(value, f"{path}[{index}]"))
    return found


def _fixture_frame_bytes(payload: object) -> list[bytes]:
    """The `hex` / `frame_hex` frames of a fixture, in document order."""
    return [
        bytes.fromhex(hex_payload)
        for where, hex_payload, _ in _hex_frames(payload)
        if where.rsplit(".", 1)[-1] in ("hex", "frame_hex")
    ]


def _frame_leaks(frames: list[tuple[str, str, dict]], name: str) -> list[str]:
    """Every finding over a fixture's hex frames, each named by JSON path."""
    messages: list[str] = []
    for where, hex_payload, parent in frames:
        label = f"{name}{where[1:]}"
        messages.extend(
            f"{label}: {finding}" for finding in _leaks(bytes.fromhex(hex_payload))
        )
        # Only where the field is an actual MQTT topic. Several fixtures reuse
        # the same key for the message type ("property", "get_reply"), which
        # carries no identifier and must not be asked to look templated.
        topic = parent.get("topic")
        if (
            isinstance(topic, str)
            and "/" in topic
            and "{sn}" not in topic
            and "XXXX" not in topic
        ):
            messages.append(f"{label}: raw topic {topic}")
    return messages


# Encodings a frame can be stored in that `_hex_frames` does not read. A frame
# in one of them would pass every check above without being looked at, so the
# walk below fails on each instead. What counts, with the hits measured on the
# fixture tree (100 files, 4829 strings, 1130 of them accepted hex frames):
#   0x-prefixed or separated hex (space, colon, dash, comma, twelve groups)  0
#   hex-only of odd length, 25 digits or more                                0
#   standard base64, 24 characters or more, with a digit or `+/=` and a
#   letter                                                                   0
#   a list of twelve or more ints, each 0..255                               6
# The base64 floor was 16 first: it hit nine 16-character dummy serials
# (`ES21TESTUNITAAAA`). 20, 24, 28 and 32 all measure 0; 24 keeps the margin
# and sits far under the shortest frame in the tree (60 hex digits, 40
# base64 characters). Masks (`XXXX...`), plain words and tags with `_` or `-`
# fail the digit-and-letter rule or the alphabet. The six int lists are the
# `pd.icoBytes` icon bitmaps in `usb_a_ports_frames.json` (14 ints each), a
# named exception rather than a longer floor. A list made only of 48 (the
# character "0", 16 of them) is an empty battery pack serial in the two
# DELTA Pro quotas (`bmsMaster.packSn`, #889): it carries no identifier and no
# frame. It is exempt by content, not by name, so a pack serial that does
# spell something still fails here.
_MIN_BASE64_CHARS = 24
_MIN_INT_LIST = 12
_INT_LISTS_NOT_FRAMES = frozenset({"icoBytes"})
_BLANK_SERIAL_BYTE = ord("0")
_ZERO_X_HEX = re.compile(r"0[xX](?:[0-9a-fA-F]{2}){12,}")
_SEPARATED_HEX = re.compile(r"(?:[0-9a-fA-F]{2}[ :,\-]){11,}[0-9a-fA-F]{2}")
_ODD_HEX = re.compile(r"[0-9a-fA-F]{25,}")
_BASE64 = re.compile(rf"[A-Za-z0-9+/]{{{_MIN_BASE64_CHARS},}}={{0,2}}")


def _foreign_encoding(value: str) -> str | None:
    """Name the unread encoding a string looks like, or None."""
    if len(value) >= _MIN_HEX_CHARS and _HEX_ONLY.fullmatch(value):
        return None  # an accepted hex frame, read by `_hex_frames`
    if len(value) % 2 and _ODD_HEX.fullmatch(value):
        return "odd-length hex"
    if _ZERO_X_HEX.search(value):
        return "0x-prefixed hex"
    if _SEPARATED_HEX.search(value):
        return "separated hex"
    if (
        _BASE64.fullmatch(value)
        and len(value) % 4 == 0
        and any(ch.isdigit() or ch in "+/=" for ch in value)
        and any(ch.isalpha() for ch in value)
    ):
        return "base64"
    return None


def _foreign_encodings(payload: object, path: str = "$") -> list[tuple[str, str]]:
    """(JSON path, encoding) for every value stored in an encoding not read."""
    found: list[tuple[str, str]] = []
    if isinstance(payload, dict):
        for key, value in payload.items():
            found.extend(_foreign_encodings(value, f"{path}.{key}"))
    elif isinstance(payload, list):
        is_ints = len(payload) >= _MIN_INT_LIST and all(
            type(item) is int and 0 <= item <= 255 for item in payload
        )
        blank = all(item == _BLANK_SERIAL_BYTE for item in payload)
        if (
            is_ints
            and not blank
            and path.rsplit(".", 1)[-1] not in _INT_LISTS_NOT_FRAMES
        ):
            found.append((path, "list of byte ints"))
        for index, value in enumerate(payload):
            found.extend(_foreign_encodings(value, f"{path}[{index}]"))
    elif isinstance(payload, str):
        encoding = _foreign_encoding(payload)
        if encoding:
            found.append((path, encoding))
    return found


def test_the_fixture_tree_is_not_empty() -> None:
    """A guard over an empty glob passes for the wrong reason.

    Without this, deleting or moving the fixture directory would turn every
    check below into a silent no-op that still reports green.
    """
    files = _fixture_files()
    assert len(files) >= 6, [str(p) for p in files]


def _vehicle_id_findings(raw: bytes) -> list[str]:
    """Unmasked wallbox vehicle ids in a frame, on the wire and under the mask.

    The product's own walker decides what an id is (a digits-only string at a
    registered command path), so the gate and the sanitizer cannot disagree.
    A finding names the length, never the value.
    """
    findings = [
        f"unmasked vehicle id, len {end - start}"
        for start, end in _vehicle_id_fields(raw)
    ]
    for region in _encrypted_regions(raw):
        if region.key is None:
            continue
        inner = _xor(raw[region.start : region.end], region.key)
        findings.extend(
            f"unmasked vehicle id under the mask, len {end - start}"
            for start, end in _vehicle_id_fields(inner, region.cmd or _NO_COMMAND)
        )
    return findings


def _lan_address_findings(raw: bytes) -> list[str]:
    """Unmasked network addresses in a frame, on the wire and under the mask.

    A number counts where the product's walker finds one. Text counts anywhere
    in the frame bytes, except `0.0.0.0`, which names no host. A finding names
    the length, never the value.
    """
    views = [(raw, _lan_address_fields(raw), "")]
    for region in _encrypted_regions(raw):
        if region.key is None:
            continue
        inner = _xor(raw[region.start : region.end], region.key)
        spans = _lan_address_fields(inner, region.cmd or _NO_COMMAND)
        views.append((inner, spans, " under the mask"))
    findings: list[str] = []
    for data, spans, where in views:
        findings.extend(
            f"unmasked numeric address{where}, len {end - start}"
            for start, end in spans
        )
        findings.extend(
            f"unmasked address text{where}, len {len(text)}"
            for text in _ADDRESS_TEXT.findall(data)
            # The unset address, also as read into a digit byte behind it.
            if not text.startswith(b"0.0.0.0")
        )
    return findings


def _json_network_findings(raw: bytes) -> list[str]:
    """Network names and ids left in a frame, on the wire and under the mask.

    A finding names the key and the length of the value, never the value.
    """
    views = [(raw, "")]
    views.extend(
        (_xor(raw[region.start : region.end], region.key), " under the mask")
        for region in _encrypted_regions(raw)
        if region.key is not None
    )
    findings: list[str] = []
    for data, where in views:
        findings.extend(
            f"unmasked value under {key.decode('latin1')!r}, len {len(value)}{where}"
            for key, value in _JSON_NETWORK_TEXT.findall(data)
            if value.strip(b"X")
        )
        findings.extend(
            f"unmasked list value under {key.decode('latin1')!r}, "
            f"len {len(value)}{where}"
            for key, body in _JSON_NETWORK_LIST.findall(data)
            for value in _JSON_STRING.findall(body)
            if value.strip(b"X")
        )
        findings.extend(
            f"unmasked 12-hex name suffix, len 12{where}"
            for _ in _NAME_SUFFIX.finditer(data)
        )
        findings.extend(
            f"unmasked number under {key.decode()!r}, len {len(number)}{where}"
            for key, number in _JSON_POSITION.findall(data)
            if float(number) != 0
        )
    return findings


def _leaks(raw: bytes) -> list[str]:
    """Every identifier a masked frame should no longer carry, as messages.

    One entry per finding rather than the first failed assertion, so a single
    dirty frame reports everything wrong with it in one run. Covers the same
    ground the fixture gate used to check inline: a UUID or MAC anywhere in
    the frame text, an unmasked identifier run, the same three checks again on
    every region an `enc_type == 1` header XOR-hides (PLAN-128), and a
    neighbour's name or short id sitting beside its own serial
    (`_anchored_string_fields`, PLAN-133, ADR-025), a wallbox vehicle id
    (`_vehicle_id_findings`), a network address (`_lan_address_findings`), and
    network names and ids in JSON text (`_json_network_findings`).
    """
    findings: list[str] = []
    text = raw.decode("latin1")
    if _UUID.search(text):
        findings.append("unmasked UUID")
    if _UUID_HEAD.search(text):
        findings.append("partly masked UUID")
    if _MAC.search(text):
        findings.append("unmasked MAC")
    # A serial masked to `X` and then re-masked with the region's key reads
    # as a run of `X ^ key` on the wire, which for many keys is itself
    # alphanumeric (`0x36` gives `n`, `0x1e` gives `F`). The product
    # sanitizer's own output on the 2026-08-24 settings report tripped this
    # pass that way on 2026-09-11. Such a run is skipped here only when its
    # plaintext under the region's key is entirely the mask byte. A declared
    # key is not proof of a mask (a header can set the flag and send plain
    # bytes), so a run whose plaintext is anything else stays a finding, and
    # a region without a key is scanned on the wire like everything else.
    keyed_regions = [
        region for region in _encrypted_regions(raw) if region.key is not None
    ]
    for match in _RUN.finditer(text):
        run = match.group()
        if run in _PLACEHOLDERS or run in _KEYED_PROTOBUF_RUNS:
            continue
        # A wire run over a masked serial can reach a byte past the mask on
        # either side (the length byte, the next field tag), which spells a
        # letter under the key too (#464: `q` and `A` around sixteen `9`
        # under key 0x61). It is excused only when its plaintext IS a masked
        # serial: fifteen or more mask bytes with at most one other byte on
        # each side, matched against the whole run. A search for the mask
        # bytes anywhere inside the run would also excuse a run that carries
        # a plaintext serial next to them (a header that declares a key and
        # sends plain bytes), which is a leak this guard has to keep
        # reporting. The plaintext itself is checked under the mask below.
        #
        # Zero padding is excused as well: a bytes field of null bytes spells
        # the key itself on the wire (#464, Smart Home Panel 2: 24 nulls under
        # key 0x63 read as 24 `c`), and the neighbouring fields' tag, length
        # and value bytes can extend the run by several letters on either
        # side. Fewer than twelve per side cannot hold an identifier on their
        # own; a plain serial beside the run is twelve or more and is still
        # reported.
        if any(
            region.start <= match.start()
            and match.end() <= region.end
            and _EXCUSED_PLAINTEXT.fullmatch(
                _xor(raw[match.start() : match.end()], region.key)
            )
            is not None
            for region in keyed_regions
        ):
            continue
        if not _is_masked(run):
            findings.append(f"unmasked run {run!r}")

    for start, end in _anchored_string_fields(raw):
        value = raw[start:end]
        if set(value) == {ord("X")}:
            continue
        decoded = value.decode("latin1")
        if decoded in _PLACEHOLDERS:
            continue
        findings.append(f"unmasked string beside a serial {decoded!r}")

    # The mask under the mask: unmask every region the header itself declares
    # XOR-ed and run the same checks over that plaintext. A region with no
    # `seq` has no key to derive and is left alone here too - `sanitize_frame`
    # cannot mask what it cannot decrypt either.
    for region in _encrypted_regions(raw):
        if region.key is None:
            continue
        region_raw = _xor(raw[region.start : region.end], region.key)
        region_text = region_raw.decode("latin1")
        if _UUID.search(region_text):
            findings.append("unmasked UUID under the mask")
        if _UUID_HEAD.search(region_text):
            findings.append("partly masked UUID under the mask")
        if _MAC.search(region_text):
            findings.append("unmasked MAC under the mask")
        for run in _RUN.findall(region_text):
            if run in _PLACEHOLDERS:
                continue
            if not _is_masked(run):
                findings.append(f"unmasked run under the mask {run!r}")
        for start, end in _anchored_string_fields(region_raw):
            value = region_raw[start:end]
            if set(value) == {ord("X")}:
                continue
            decoded = value.decode("latin1")
            if decoded in _PLACEHOLDERS:
                continue
            findings.append(
                f"unmasked string beside a serial under the mask {decoded!r}"
            )

    findings.extend(_vehicle_id_findings(raw))
    findings.extend(_lan_address_findings(raw))
    findings.extend(_json_network_findings(raw))
    return findings


@pytest.mark.parametrize("path", _fixture_files(), ids=lambda p: p.name)
def test_no_identifier_survived_masking(path: Path) -> None:
    """No serial, UUID, MAC, account id, or neighbour string may reach a public fixture.

    Frames are found by `_hex_frames` at any depth. Measured on this corpus:
    1132 hex frames across the fixture tree (the old top-level discovery saw
    1009 in the JSON files), 0 leaks from any of the checks `_leaks` runs.
    """
    text_of_file = path.read_bytes().decode("latin1")
    try:
        frames = _hex_frames(json.loads(text_of_file))
    except ValueError:
        # A raw byte fixture. It gets the text scan below plus the run check on
        # its own bytes, which is what the frame loop would have done anyway.
        frames = [("$", path.read_bytes().hex(), {})]

    # Every fixture is scanned as text first, whatever shape it has. A fixture
    # this file cannot read as frames used to be skipped, and a skipped guard
    # reports green for the same reason a passing one does. The two patterns
    # below are safe on a file full of hex blobs: both need separators, which
    # hex strings do not contain.
    assert not _UUID.search(text_of_file), f"{path.name}: unmasked UUID"
    assert not _MAC.search(text_of_file), f"{path.name}: unmasked MAC"

    findings = _frame_leaks(frames, path.name)
    assert findings == [], findings


@pytest.mark.parametrize(
    ("text", "is_mac"),
    [
        ("a4:cf:12:9e:3b:01", True),
        ("A4-CF-12-9E-3B-01", True),
        ("recorded 18:41:43-18:48:40 UTC", False),
        ("a4:cf:12-9e:3b:01", False),
    ],
)
def test_the_mac_pattern_needs_one_separator(text: str, is_mac: bool) -> None:
    """A MAC in either notation is caught; a time range in a note is not."""
    assert bool(_MAC.search(text)) is is_mac


def _report_frame(mac: bytes) -> bytes:
    """A report frame with a Wi-Fi address as a text field, as a unit sends it.

    The address is ASCII inside the protobuf (`aa:bb:...`), so the file text
    shows only hex digits and the text scan over the fixture misses it; the
    frame check reads the decoded bytes. Field 1643 is the one the product
    masks (`_MAC_RUN`).
    """
    return (
        encode_field_varint(1, 5)
        + encode_field_bytes(1643, mac)
        + encode_field_bytes(2, b"a note with no identifier")
    )


def _nested_fixture(mac: bytes) -> dict:
    """A contributor-shaped fixture: `cases`, each with a nested `readback`."""
    clean = _report_frame(b"X" * 17).hex()
    return {
        "note": "0a0b",
        "cases": [
            {"write": clean, "ack": {"hex": clean}, "readback": [{"hex": clean}]},
            {
                "write": clean,
                "ack": {"hex": clean},
                "readback": [{"hex": _report_frame(mac).hex()}],
                "reported_entry": {"count": 3},
            },
        ],
    }


def test_the_walk_finds_a_mac_in_a_nested_frame() -> None:
    """Positive control: a frame under `cases[1].readback[0]` is found and fails.

    The address is the made-up `02:00:00:00:00:01`, written the way the unit
    reports it. The same fixture with the mask in its place is clean, so the
    finding comes from the address and not from the shape of the fixture.
    """
    dirty = _nested_fixture(b"02:00:00:00:00:01")
    frames = _hex_frames(dirty)
    assert [where for where, _, _ in frames] == [
        "$.cases[0].write",
        "$.cases[0].ack.hex",
        "$.cases[0].readback[0].hex",
        "$.cases[1].write",
        "$.cases[1].ack.hex",
        "$.cases[1].readback[0].hex",
    ]
    assert _frame_leaks(frames, "nested.json") == [
        "nested.json.cases[1].readback[0].hex: unmasked MAC"
    ]

    clean = _nested_fixture(b"X" * 17)
    assert _frame_leaks(_hex_frames(clean), "nested.json") == []


def test_the_walk_finds_frames_in_a_list_and_checks_their_topic() -> None:
    """A bare hex string in a list is a frame; a frame dict keeps its topic check."""
    frame = _report_frame(b"X" * 17).hex()
    payload: dict[str, list] = {
        "batch": [frame, {"hex": frame, "topic": "/app/device/XXXX/get"}]
    }
    assert [where for where, _, _ in _hex_frames(payload)] == [
        "$.batch[0]",
        "$.batch[1].hex",
    ]
    assert _frame_leaks(_hex_frames(payload), "f.json") == []

    raw_topic = "/app/device/real-looking/get"
    payload = {"batch": [frame, {"hex": frame, "topic": raw_topic}]}
    assert _frame_leaks(_hex_frames(payload), "f.json") == [
        "f.json.batch[1].hex: raw topic /app/device/real-looking/get"
    ]


@pytest.mark.parametrize(
    "value",
    ["0a0b", "a" * 23, "a" * 25, "zz" * 20, "recorded 18:41:43", 7, None],
)
def test_the_walk_ignores_what_is_no_frame(value: object) -> None:
    """Short, odd-length, non-hex and non-string values are not frames."""
    assert _hex_frames({"k": value, "list": [value]}) == []


def test_the_walk_takes_the_shortest_frame_length() -> None:
    """The boundary itself: 24 digits is a frame, 22 is not."""
    assert len(_hex_frames({"k": "ab" * 12})) == 1
    assert _hex_frames({"k": "ab" * 11}) == []


def test_the_walk_reads_uppercase_hex() -> None:
    """Upper-case digits are a frame too, and the leak inside is still found.

    A fixture written by a tool that prints `0A1B...` would otherwise yield no
    frame at all and pass every check below it unread.
    """
    dirty = _report_frame(b"02:00:00:00:00:01").hex().upper()
    assert dirty != dirty.lower()
    frames = _hex_frames({"hex": dirty})
    assert [(where, text) for where, text, _ in frames] == [("$.hex", dirty)]
    assert _frame_leaks(frames, "up.json") == ["up.json.hex: unmasked MAC"]


def test_a_non_string_topic_is_ignored_not_a_crash() -> None:
    """`topic` may hold a number or a list in a fixture; only a string is a topic."""
    frame = _report_frame(b"X" * 17).hex()
    for topic in (5, ["a/b"], {"a": "b/c"}, None):
        frames = _hex_frames({"hex": frame, "topic": topic})
        assert _frame_leaks(frames, "t.json") == []


def _frame_in_every_encoding() -> dict[str, object]:
    """One frame stored as each encoding the walk must refuse to pass silently."""
    raw = _report_frame(b"X" * 17)
    digits = raw.hex()
    pairs = [digits[i : i + 2] for i in range(0, len(digits), 2)]
    return {
        "odd-length hex": digits + "a",
        "0x-prefixed hex": "0x" + digits,
        "separated hex": " ".join(pairs),
        "separated hex (colon)": ":".join(pairs),
        "base64": base64.b64encode(raw).decode("ascii"),
        "list of byte ints": list(raw),
    }


@pytest.mark.parametrize(
    "encoding",
    [
        "odd-length hex",
        "0x-prefixed hex",
        "separated hex",
        "separated hex (colon)",
        "base64",
        "list of byte ints",
    ],
)
def test_a_frame_in_another_encoding_is_found_by_path(encoding: str) -> None:
    """Positive control: each encoding is named, with the path it sits at."""
    value = _frame_in_every_encoding()[encoding]
    expected = encoding.split(" (")[0]
    found = _foreign_encodings({"cases": [{"readback": value}]})
    assert found == [("$.cases[0].readback", expected)]


@pytest.mark.parametrize(
    "value",
    [
        "ab" * 12,  # an accepted hex frame, read by `_hex_frames`
        "AB" * 12,
        "a" * 23,  # odd, but under the 25-digit floor
        "0x1f",
        "0x" + "ab" * 8,  # under twelve bytes, and under the base64 floor
        "00:1a:2b:3c:4d:5e",  # a MAC-sized group run, not twelve groups
        "2026-09-19",
        "recorded 18:41:43",
        "X" * 32,  # a mask
        "ThisIsAPlainWordWithNoDigitsAtAll",
        "storm-on_get_reply_f21_080010001800_0",  # a tag: `_` and `-` are no base64
        "ES21TESTUNITAAAA",  # a 16-character dummy serial, under the floor
        "Zm9v" * 5,  # 20 characters: under the 24-character floor
        "",
    ],
)
def test_what_is_no_other_encoding_is_left_alone(value: str) -> None:
    """Negative control: masks, words, tags, dates and short values do not trip it."""
    assert _foreign_encodings({"k": value, "list": [value]}) == []


@pytest.mark.parametrize(
    "ints",
    [
        [1] * 11,  # one under the floor
        [300] * 12,  # not bytes
        [True] * 12,  # booleans are not bytes
        [-1] * 12,
        [1.0] * 12,
    ],
)
def test_a_list_that_is_no_byte_frame_is_left_alone(ints: list) -> None:
    """Negative control for the int list: short, out-of-range and non-int lists."""
    assert _foreign_encodings({"k": ints}) == []


def test_the_known_icon_byte_lists_are_the_only_int_list_exception() -> None:
    """`pd.icoBytes` is excused by name; the same ints under another key are not."""
    ints = list(range(14))
    assert _foreign_encodings({"pd": {"icoBytes": ints}}) == []
    assert _foreign_encodings({"pd": {"payload": ints}}) == [
        ("$.pd.payload", "list of byte ints")
    ]


def test_a_blank_pack_serial_is_excused_by_content_only() -> None:
    """Sixteen "0" characters are no serial; one other character makes it one."""
    blank = [48] * 16
    spelled = [48] * 15 + [65]
    assert _foreign_encodings({"bmsMaster": {"packSn": blank}}) == []
    assert _foreign_encodings({"bmsMaster": {"packSn": spelled}}) == [
        ("$.bmsMaster.packSn", "list of byte ints")
    ]


def test_no_fixture_hides_a_frame_in_an_unread_encoding() -> None:
    """Every string and list in every fixture is held against `_foreign_encodings`.

    A frame stored as `0x...`, spaced hex, odd-length hex, base64 or a list of
    ints is read by nothing in this file, so it would pass unlooked-at. This
    fails instead and names the file and the JSON path. Measured on the tree:
    0 findings across 98 JSON fixtures (the two raw byte files are scanned as
    bytes by `test_no_identifier_survived_masking`).
    """
    findings: list[str] = []
    parsed = 0
    for path in _fixture_files():
        try:
            payload = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        except ValueError:
            continue
        parsed += 1
        findings.extend(
            f"{path.name}{where[1:]}: frame stored as {encoding}"
            for where, encoding in _foreign_encodings(payload)
        )
    assert parsed > 50, f"only {parsed} JSON fixtures were read"
    assert findings == [], findings


def test_the_guard_reports_a_plain_serial_beside_a_long_run_of_mask_bytes() -> None:
    """Positive control for the wire-run excuse in `_leaks`.

    The excuse exists so a masked serial with one spilled byte is not reported.
    It must not also silence a run that carries a plaintext serial. This frame
    is what the sanitizer wrote on 2026-10-02 for a header that declares key
    0x20 and sends plain bytes (a serial field and a name field): the serial
    still stands on the wire, followed by eighteen `x` that read as `X` under
    the key. It is built by hand rather than through `sanitize_frame`, so the
    control keeps its meaning if that sanitizer leak is ever closed. The guard
    has to say something about it; a `_leaks` that returns `[]` here is a guard
    that went quiet on a leak it used to report.
    """
    serial = b"C376TESTPLAINAB1"
    pdata = encode_field_bytes(1, serial) + b"x" * 18
    header = bytearray()
    header.extend(encode_field_varint(6, 1))  # enc_type = XOR, declared
    header.extend(encode_field_varint(14, 0x20))  # seq, the key
    header.extend(encode_field_bytes(1, pdata))
    frame = encode_field_bytes(1, bytes(header))

    # The excuse has to be in reach for the control to test it: the run does
    # sit inside the keyed region and its plaintext does hold fifteen mask bytes.
    region = next(r for r in _encrypted_regions(frame) if r.key == 0x20)
    on_the_wire = frame[region.start : region.end]
    assert b"X" * 15 in _xor(on_the_wire, region.key)

    findings = _leaks(frame)
    assert any(serial.decode() in finding for finding in findings), findings


def test_the_guard_still_excuses_a_masked_serial_with_one_spilled_byte() -> None:
    """Negative control for the anchored excuse: the #464 shape stays clean.

    Sixteen `9` between a length byte and a field tag is a masked serial under
    key 0x61, and the whole run reads as letters on the wire. Anchoring the
    excuse must not turn that into a finding: one foreign byte on each side
    stays allowed.
    """
    # A leading `a` reads as NUL on the wire, so the run starts at the length
    # byte (`\x10` is `q`) and ends at the tag byte (` ` is `A`).
    pdata = b"a\x10" + b"X" * 16 + b" "
    header = bytearray()
    header.extend(encode_field_varint(6, 1))
    header.extend(encode_field_varint(14, 0x61))
    header.extend(encode_field_bytes(1, bytes(b ^ 0x61 for b in pdata)))
    frame = encode_field_bytes(1, bytes(header))
    assert b"9" * 16 in frame
    assert _leaks(frame) == []


def _keyed_frame(plain: bytes, key: int) -> bytes:
    header = bytearray()
    header.extend(encode_field_varint(6, 1))
    header.extend(encode_field_varint(14, key))
    header.extend(encode_field_bytes(1, bytes(b ^ key for b in plain)))
    return encode_field_bytes(1, bytes(header))


def test_the_guard_excuses_zero_padding_under_the_key() -> None:
    """Negative control: a bytes field of nulls is not an identifier.

    The Smart Home Panel 2 (#464) sends a 24-byte field of nulls under key
    0x63, which reads as 24 `c` on the wire, between its length byte and the
    next field tag.
    """
    frame = _keyed_frame(b"\x1a\x18" + b"\x00" * 24 + b"\x10\x01", 0x63)
    assert b"c" * 24 in frame
    assert _leaks(frame) == []


def test_the_guard_reports_a_plain_serial_beside_zero_padding() -> None:
    """Positive control for the zero-padding excuse: it is anchored too.

    A header that declares a key and sends plain bytes puts a serial on the
    wire as it is. Next to a run of bytes equal to the key it still has to
    be reported, the same way the masked-serial excuse keeps reporting it.
    """
    key = 0x63
    serial = b"HD31TESTPLAIN001"
    pdata = serial + bytes([key]) * 16  # the 16 bytes XOR to nulls
    header = bytearray()
    header.extend(encode_field_varint(6, 1))
    header.extend(encode_field_varint(14, key))
    header.extend(encode_field_bytes(1, pdata))  # sent plain
    frame = encode_field_bytes(1, bytes(header))
    assert serial in frame
    assert _leaks(frame) != []


def test_the_encrypted_region_walk_still_finds_its_headers() -> None:
    """A floor on what the region check inspects, not only on what it flags.

    `test_no_identifier_survived_masking` only fails when a region it looked
    at was dirty. A `_encrypted_regions` that silently started returning `[]`
    for every frame would make every one of those assertions vacuously true,
    and the corpus would read as clean for the wrong reason - a counter that
    counts the loop instead of the comparison, which this repo has been
    burned by before.

    Measured on this corpus: 1132 hex frames across the fixture tree (nested
    ones included, the old top-level discovery saw 1009 in the JSON files),
    and between them 408 `enc_type == 1` regions. Both are floors rather
    than exact counts, so a new fixture may raise them without breaking this
    test.
    """
    blobs = regions = 0
    for path in _fixture_files():
        try:
            frames = _hex_frames(
                json.loads(path.read_text(encoding="utf-8", errors="replace"))
            )
        except ValueError:
            frames = [("$", path.read_bytes().hex(), {})]
        for _, hex_payload, _ in frames:
            blobs += 1
            regions += len(_encrypted_regions(bytes.fromhex(hex_payload)))
    assert blobs >= 1132, blobs
    assert regions >= 408, regions


def test_the_region_check_has_a_positive_control() -> None:
    """Confirm the pattern applied under the mask can actually fail.

    Every fixture on file reports clean because `sanitize_frame` already
    cleaned it - that alone does not prove the region-aware assertions in
    `test_no_identifier_survived_masking` have any way to fail. This is that
    check's positive control: it builds one XOR-masked
    header directly, the way a device would send it, without running it
    through `sanitize_frame` first, and confirms `_encrypted_regions` finds
    the region and `_UUID` finds the identifier once it is decrypted with
    the header's own key - the same two steps the fixture gate performs.
    """
    key = 0x42
    uuid_plain = b"a1b2c3d4-0000-4000-8000-abcdefabcdef"
    header = bytearray()
    header.extend(encode_field_varint(6, 1))  # enc_type = XOR
    header.extend(encode_field_varint(14, key))  # seq
    header.extend(encode_field_bytes(1, bytes(b ^ key for b in uuid_plain)))  # pdata
    frame = encode_field_bytes(1, bytes(header))

    regions = _encrypted_regions(frame)
    assert len(regions) == 1
    region = regions[0]
    plain = _xor(frame[region.start : region.end], region.key)

    assert _UUID.search(plain.decode("latin1"))


def _wrap_as_record(record: bytes) -> bytes:
    """Nest a record three levels deep, the way a real frame carries it.

    `frame -> header -> pdata -> record list` (PLAN-133, ADR-025): a payload
    handed straight to `_leaks` is depth 0, and the record only becomes a
    message of its own once the walk has descended three delimited fields.
    """
    return encode_field_bytes(1, encode_field_bytes(1, encode_field_bytes(1, record)))


def test_the_gate_sees_a_string_beside_a_serial() -> None:
    """Positive control: a name and a short id beside an anchor both leak.

    The anchor here is an already-masked serial (`X` * 16) rather than a real
    one, on purpose: that is what a real frame looks like after the serial
    pass has already run and before the anchored-string pass runs after it,
    which is the exact order `_plain_passes` uses.
    """
    record = (
        encode_field_varint(1, 1)
        + encode_field_bytes(2, b"A1B2C3D4")
        + encode_field_bytes(3, b"X" * 16)
        + encode_field_bytes(5, b"Ecoflow_1234")
    )
    frame = _wrap_as_record(record)

    findings = _leaks(frame)
    assert len(findings) == 2, findings
    assert any("A1B2C3D4" in finding for finding in findings), findings
    assert any("Ecoflow_1234" in finding for finding in findings), findings

    assert _leaks(sanitize_frame(frame, [])) == []


def test_the_gate_sees_a_string_beside_a_serial_under_the_mask() -> None:
    """Positive control for the region branch of the anchored check.

    The product masks a neighbour's name under the XOR mask by running the
    same passes over the unmasked region (ADR-023, ADR-025); the gate has
    to see it there too, or it would accept a fixture the product would
    have cleaned. Same record as above, carried as the XOR-ed `pdata` of a
    header that declares `enc_type = 1` and its own `seq`.
    """
    key = 0x99
    record = (
        encode_field_varint(1, 1)
        + encode_field_bytes(2, b"A1B2C3D4")
        + encode_field_bytes(3, b"X" * 16)
        + encode_field_bytes(5, b"Ecoflow_1234")
    )
    plain = encode_field_bytes(1, record)
    header = bytearray()
    header.extend(encode_field_varint(6, 1))
    header.extend(encode_field_varint(14, key))
    header.extend(encode_field_bytes(1, bytes(b ^ key for b in plain)))
    frame = encode_field_bytes(1, bytes(header))

    findings = [f for f in _leaks(frame) if "beside a serial under the mask" in f]

    assert len(findings) == 2, findings
    assert any("A1B2C3D4" in f for f in findings), findings
    assert any("Ecoflow_1234" in f for f in findings), findings
    assert _leaks(sanitize_frame(frame, [])) == []


def test_the_gate_is_quiet_without_a_serial() -> None:
    """Negative control: the same shapes without an anchor leak nothing.

    Without a whole field that fullmatches a serial, `_anchored_string_fields`
    yields no candidates at all, however identifier-shaped its neighbours are.
    """
    record = encode_field_bytes(2, b"plug_and_play") + encode_field_bytes(
        3, b"A1B2C3D4"
    )
    frame = _wrap_as_record(record)

    assert _leaks(frame) == []


_RUN_DATA_SYNC_FIXTURE = (
    FIXTURE_ROOT / "powerpulse" / "c376_run_data_sync_20260824.json"
)


def _run_data_sync_frame() -> bytes:
    """The first PowerPulse 2 settings report on file, masked with `X` under
    the XOR mask; on the wire the masked serial reads as sixteen `n`."""
    frames = json.loads(_RUN_DATA_SYNC_FIXTURE.read_text())["frames"]
    return bytes.fromhex(frames[0]["hex"])


def test_a_masked_serial_under_a_keyed_region_is_not_a_wire_leak() -> None:
    """Negative control: the product sanitizer's own output must pass.

    `X ^ 0x36` is `n`, so the wire bytes of this frame carry a sixteen-`n`
    run where the serial was. The region's plaintext is what gets checked,
    and there the run is `X` * 16.
    """
    raw = _run_data_sync_frame()
    assert b"n" * 16 in raw, "the control frame no longer shows the shape"
    region = next(r for r in _encrypted_regions(raw) if r.key is not None)
    assert b"X" * 16 in _xor(raw[region.start : region.end], region.key)
    assert _leaks(raw) == []


def test_a_plain_serial_in_a_region_that_only_declares_a_key_is_a_leak() -> None:
    """Positive control for the wire skip itself: a header that declares the
    mask but sends plain bytes carries the serial on the wire. Its plaintext
    under the key is not the mask byte, so the skip must not apply and the
    wire scan reports it. Without the skip the result is the same; with an
    unconditional skip it would be empty.
    """
    key = 0x1E
    serial = b"C376TESTPLAIN001"
    header = bytearray()
    header.extend(encode_field_varint(6, 1))  # enc_type = XOR, declared
    header.extend(encode_field_varint(14, key))  # seq
    header.extend(encode_field_bytes(1, serial))  # pdata NOT masked
    frame = encode_field_bytes(1, bytes(header))
    region = next(r for r in _encrypted_regions(frame) if r.key is not None)
    assert region.start <= frame.index(serial) < region.end
    assert any("unmasked run" in f for f in _leaks(frame)), _leaks(frame)


def test_a_real_serial_under_a_keyed_region_is_still_a_leak() -> None:
    """Positive control: skipping the wire scan inside a keyed region must
    not let an unmasked serial hide there. The same frame with a serial-shaped
    run written into the plaintext and re-masked is reported under the mask.
    """
    raw = bytearray(_run_data_sync_frame())
    region = next(r for r in _encrypted_regions(bytes(raw)) if r.key is not None)
    plain = bytearray(_xor(bytes(raw[region.start : region.end]), region.key))
    at = plain.index(b"X" * 16)
    plain[at : at + 16] = b"C376TEST00000001"
    raw[region.start : region.end] = _xor(bytes(plain), region.key)
    findings = _leaks(bytes(raw))
    assert any("under the mask" in finding for finding in findings), findings


def test_the_mask_tolerates_a_tail_below_the_identifier_threshold() -> None:
    """Eleven bytes beside the mask are wire bytes; twelve are an identifier."""
    mask = "X" * 16

    assert _is_masked(mask)
    assert _is_masked(mask + "M")
    assert _is_masked(mask + "MabcdUefgh1")
    assert not _is_masked(mask + "ABCDEFGHIJKL")
    assert not _is_masked("ABCDEFGHIJKL" + mask)
    assert not _is_masked("ABCDEF" + mask + "GHIJKL")


def _fixture_frames(*parts: str) -> list[bytes]:
    path = FIXTURE_ROOT.joinpath(*parts)
    return _fixture_frame_bytes(json.loads(path.read_text()))


def _with_ids_restored(
    raw: bytes, monkeypatch: pytest.MonkeyPatch
) -> tuple[bytes, int]:
    """A masked fixture frame with made-up digits where its vehicle ids were.

    The mask `X` is not a digit, so the product walker is pointed at `X` runs
    for this one call. XOR is bytewise: a digit written into a keyed region's
    plaintext goes on the wire as `digit ^ key`.
    """
    out = bytearray(raw)
    restored = 0
    with monkeypatch.context() as patch:
        patch.setattr(frame_capture, "_VEHICLE_ID", re.compile(rb"X+"))
        for start, end in _vehicle_id_fields(raw):
            for at in range(start, end):
                out[at] = ord("1") + at % 9
            restored += 1
        for region in _encrypted_regions(raw):
            if region.key is None:
                continue
            inner = _xor(raw[region.start : region.end], region.key)
            for start, end in _vehicle_id_fields(inner, region.cmd or _NO_COMMAND):
                for at in range(start, end):
                    out[region.start + at] = (ord("1") + at % 9) ^ region.key
                restored += 1
    return bytes(out), restored


def test_the_gate_sees_a_vehicle_id_on_the_wire(monkeypatch) -> None:
    """Positive control: a plain frame whose id is put back is reported."""
    frame = _fixture_frames("powerpulse", "r372_settings_731_20261113.json")[0]
    assert _leaks(frame) == []
    leaky, restored = _with_ids_restored(frame, monkeypatch)
    assert restored > 0
    findings = _leaks(leaky)
    assert any(f.startswith("unmasked vehicle id, len") for f in findings), findings
    assert _leaks(sanitize_frame(leaky, [])) == []


def test_the_gate_sees_a_vehicle_id_under_the_mask(monkeypatch) -> None:
    """Positive control for the region branch: the id sits under the XOR key."""
    frame = _fixture_frames("powerpulse", "r372_settings_731_20261113.json")[2]
    assert _leaks(frame) == []
    leaky, restored = _with_ids_restored(frame, monkeypatch)
    assert restored > 0
    findings = _leaks(leaky)
    assert any("unmasked vehicle id under the mask" in f for f in findings), findings
    assert _leaks(sanitize_frame(leaky, [])) == []


def _plain_header_frame(cmd: tuple[int, int], pdata: bytes) -> bytes:
    """One plain header (no `enc_type`) naming `cmd`, carrying `pdata`."""
    header = (
        encode_field_bytes(1, pdata)
        + encode_field_varint(8, cmd[0])
        + encode_field_varint(9, cmd[1])
    )
    return encode_field_bytes(1, header)


def test_the_gate_is_quiet_on_a_digit_leaf_off_the_vehicle_path() -> None:
    """Negative control: a digits-only leaf at 254/22 is a reading, not an id.

    The leaf must be there, or the control proves nothing: the same path is
    walked here under a registered table, and every digit leaf it finds is one
    the real table leaves alone.
    """
    frames = _fixture_frames("stream", "bk_pv34_voltage_current.json")
    assert frames
    digit_leaves = 0
    for frame in frames:
        headers, _ = frame_capture._walk_headers(frame)
        for fields in headers:
            if (fields.get("cmd_func"), fields.get("cmd_id")) != (254, 22):
                continue
            start, end = fields["pdata_span"]
            digit_leaves += len(
                frame_capture._vehicle_id_spans(frame, start, end, ((1300, 1, 1),))
            )
        assert _vehicle_id_fields(frame) == []
        assert _leaks(frame) == []
    assert digit_leaves > 0


def test_the_gate_is_quiet_on_a_registered_path_shape_under_another_command() -> None:
    """Negative control: field 13 of 209/8 is an id, the same field of 254/22 is not."""
    on_path = _plain_header_frame((209, 8), encode_field_bytes(13, b"7351"))
    assert len(_vehicle_id_fields(on_path)) == 1
    off_path = _plain_header_frame((254, 22), encode_field_bytes(13, b"7351"))
    assert _vehicle_id_fields(off_path) == []
    assert _leaks(off_path) == []
    assert sanitize_frame(off_path, []) == off_path


def test_the_gate_sees_a_vehicle_id_in_a_header_that_names_no_seq() -> None:
    """Positive control: the device omits `seq` when it is 0, so the key is 0.

    A header with `enc_type == 1` and no `seq` carries plain bytes. The wire
    walk must read it, or an id in it passes the gate and the sanitizer alike.
    """
    header = (
        encode_field_varint(6, 1)
        + encode_field_varint(8, 209)
        + encode_field_varint(9, 8)
        + encode_field_bytes(1, encode_field_bytes(13, b"7351"))
    )
    frame = encode_field_bytes(1, header)
    findings = _vehicle_id_findings(frame)
    assert findings == ["unmasked vehicle id, len 4"], findings
    assert _leaks(sanitize_frame(frame, [])) == []


def test_the_gate_is_quiet_on_the_no_vehicle_sentinel() -> None:
    """Negative control: `-1` is the placeholder for "no car" and stays."""
    frame = _fixture_frames("powerpulse", "c376_relayed_settings_553_20261014.json")[1]
    assert b"-1" in frame
    assert _vehicle_id_fields(frame) == []
    assert _leaks(frame) == []


def _address(*octets: int) -> int:
    """An address as the device sends it in a number: first octet in the low byte."""
    return int.from_bytes(bytes(octets), "little")


def _command_frame(cmd: tuple[int, int], pdata: bytes, key: int | None) -> bytes:
    """One header naming `cmd`, plain or with `pdata` under the XOR key."""
    if key is None:
        return _plain_header_frame(cmd, pdata)
    header = (
        encode_field_varint(6, 1)
        + encode_field_varint(8, cmd[0])
        + encode_field_varint(9, cmd[1])
        + encode_field_varint(14, key)
        + encode_field_bytes(1, _xor(pdata, key))
    )
    return encode_field_bytes(1, header)


@pytest.mark.parametrize(
    ("value", "size", "key", "where"),
    [
        (_address(10, 0, 0, 1), 4, None, ""),
        (_address(10, 0, 0, 1), 4, 0x41, " under the mask"),
        # A last octet of 128 or more arrives as a negative int32, in ten bytes.
        (_address(10, 0, 0, 200) - 2**32, 10, None, ""),
        # A last octet of 0 under a third octet that is not 0.
        (_address(10, 0, 1, 0), 3, None, ""),
        (_address(192, 168, 1, 0), 3, None, ""),
    ],
)
def test_the_gate_sees_a_numeric_lan_address(
    value: int, size: int, key: int | None, where: str
) -> None:
    """Positive control: a made-up private address at a registered place."""
    frame = _command_frame((2, 1), encode_field_varint(29, value), key)
    expected = f"unmasked numeric address{where}, len {size}"
    assert _lan_address_findings(frame) == [expected]
    assert expected in _leaks(frame)
    assert _leaks(sanitize_frame(frame, [])) == []


@pytest.mark.parametrize(("key", "where"), [(None, ""), (0x41, " under the mask")])
def test_the_gate_sees_a_lan_address_text(key: int | None, where: str) -> None:
    """Positive control: a documentation address in a text field."""
    text = ".".join(("192", "0", "2", "7")).encode()
    pdata = encode_field_bytes(75, encode_field_bytes(2, text))
    frame = _command_frame((254, 39), pdata, key)
    expected = f"unmasked address text{where}, len 9"
    assert _lan_address_findings(frame) == [expected]
    assert expected in _leaks(frame)
    assert _leaks(sanitize_frame(frame, [])) == []


@pytest.mark.parametrize(
    ("cmd", "number", "value"),
    [
        # Third and fourth octet 0: below 65536, where the readings sit.
        ((2, 1), 29, _address(10, 0, 0, 0)),
        ((2, 1), 29, _address(192, 168, 0, 0)),
        ((2, 1), 29, _address(10, 5, 0, 0)),
        # A large value outside every accepted range (a documentation address).
        ((2, 1), 29, _address(192, 0, 2, 7)),
        # A registered path shape under another command.
        ((2, 2), 29, _address(10, 0, 0, 1)),
        ((254, 21), 1641, _address(10, 0, 0, 1)),
    ],
)
def test_the_gate_is_quiet_on_a_number_that_is_no_lan_address(
    cmd: tuple[int, int], number: int, value: int
) -> None:
    """Negative control: the place and the value both have to match."""
    frame = _command_frame(cmd, encode_field_varint(number, value), None)
    assert _lan_address_findings(frame) == []
    assert sanitize_frame(frame, []) == frame


def test_the_gate_is_quiet_on_the_unset_address_text() -> None:
    """Negative control: `0.0.0.0` says the unit had no address and stays."""
    pdata = encode_field_bytes(75, encode_field_bytes(2, b"0.0.0.0"))
    frame = _command_frame((254, 39), pdata, None)
    assert b"0.0.0.0" in frame
    assert _lan_address_findings(frame) == []
    assert sanitize_frame(frame, []) == frame


def test_the_gate_reports_an_address_the_field_pass_would_have_masked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A digit tag after the field hides the address from the shape pass alone."""
    text = ".".join(("192", "0", "2", "99")).encode()
    after = encode_field_varint(6, 1)
    pdata = encode_field_bytes(75, encode_field_bytes(2, text) + after)
    frame = _command_frame((254, 39), pdata, None)
    assert _leaks(sanitize_frame(frame, [])) == []

    monkeypatch.setattr(frame_capture, "_mask_address_fields", lambda raw: raw)
    findings = _leaks(sanitize_frame(frame, []))
    assert [f for f in findings if f.startswith("unmasked address text")]


@pytest.mark.parametrize(
    ("before", "after"),
    [(b"see .", b" now"), (b"host ", b". next")],
    ids=["dot_before", "dot_after"],
)
def test_the_gate_sees_an_address_beside_a_dot(before: bytes, after: bytes) -> None:
    address = ".".join(("192", "0", "2", "7")).encode()
    frame = before + address + after
    assert _lan_address_findings(frame) == ["unmasked address text, len 9"]


@pytest.mark.parametrize(
    "frame",
    [
        # A field holding the unset address, then the tag of field 6, a digit.
        encode_field_bytes(2, b"0.0.0.0") + encode_field_varint(6, 1),
        b"version " + ".".join("12345").encode() + b" ",
    ],
    ids=["unset_before_a_digit_tag", "five_numbers"],
)
def test_the_gate_is_quiet_on_what_the_product_keeps(frame: bytes) -> None:
    assert sanitize_frame(frame, []) == frame
    assert _lan_address_findings(frame) == []


# Built at run time from the documentation range of RFC 7042.
_DOC_MAC = bytes((0x00, 0x00, 0x5E, 0x00, 0x53, 0xA1)).hex()


def _network_json() -> bytes:
    """A made-up JSON status frame."""
    mac = _DOC_MAC
    return json.dumps(
        {
            "src": f"testdev-{mac}",
            "dst": f"testdev-{mac}/rpc",
            "sta": {"ssid": "Test" + "Net"},
            "mac": mac.upper(),
        },
        separators=(",", ":"),
    ).encode()


_SSID_FINDING = "unmasked value under 'ssid', len 7"
_MAC_FINDING = "unmasked value under 'mac', len 12"
_SUFFIX_FINDING = "unmasked 12-hex name suffix, len 12"


@pytest.mark.parametrize(("key", "where"), [(None, ""), (0x41, " under the mask")])
def test_the_gate_sees_network_names_in_json(key: int | None, where: str) -> None:
    """Positive control: every kind of finding, on the wire and under the mask."""
    text = _network_json()
    frame = text if key is None else _command_frame((254, 22), text, key)
    expected = [
        _SSID_FINDING + where,
        _MAC_FINDING + where,
        _SUFFIX_FINDING + where,
        _SUFFIX_FINDING + where,
    ]
    assert _json_network_findings(frame) == expected
    assert set(expected) <= set(_leaks(frame))
    assert _json_network_findings(sanitize_frame(frame, [])) == []


@pytest.mark.parametrize(
    ("name", "replacement", "expected"),
    [
        (
            "_mask_json_network_values",
            lambda raw: raw,
            [_SSID_FINDING, _MAC_FINDING],
        ),
        (
            "_JOINED_MAC_SUFFIX",
            re.compile(rb"(?!)()"),
            [_SUFFIX_FINDING, _SUFFIX_FINDING],
        ),
    ],
    ids=["key_pass_off", "suffix_pass_off"],
)
def test_the_gate_reports_what_a_missing_json_pass_leaves(
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    replacement: object,
    expected: list[str],
) -> None:
    monkeypatch.setattr(frame_capture, name, replacement)
    out = sanitize_frame(_network_json(), [])
    assert _json_network_findings(out) == expected
    assert set(expected) <= set(_leaks(out))


@pytest.mark.parametrize(
    ("frame", "finding"),
    [
        (
            f'{{"bssid":"{_DOC_MAC}"}}'.encode(),
            "unmasked value under 'bssid', len 12",
        ),
        (b'{"wifiMAC": "abc', "unmasked value under 'wifiMAC', len 3"),
        (f"x-{_DOC_MAC.upper()} ".encode(), _SUFFIX_FINDING),
        (b'{"lat":52.5}', "unmasked number under 'lat', len 4"),
        (b'{"Longitude": -7}', "unmasked number under 'Longitude', len 2"),
        (
            b'{"ssid":["XXXX","' + b"Test" + b"Net" + b'"]}',
            "unmasked list value under 'ssid', len 7",
        ),
    ],
    ids=[
        "other_mac_key",
        "cut_value",
        "suffix_before_a_space",
        "lat",
        "longitude",
        "list",
    ],
)
def test_the_json_gate_is_wider_than_the_product(frame: bytes, finding: str) -> None:
    assert sanitize_frame(frame, []) == frame
    assert _json_network_findings(frame) == [finding]


@pytest.mark.parametrize(
    "frame",
    [
        b'{"ssid":"XXXXXXX","mac":"","bssid":null}',
        b'{"lat":0,"lon":0.0,"latency":12,"location":"x"}',
        b'{"id":"t-1700000000000"}',
        b'{"ssid":[],"mac":["XXXX",""]}',
    ],
    ids=["masked_or_empty", "zero_or_other_key", "ms_timestamp", "masked_list"],
)
def test_the_json_gate_stays_quiet(frame: bytes) -> None:
    assert _json_network_findings(frame) == []


def _made_up_uuid() -> bytes:
    return "-".join(("a1b2c3d4", "0000", "4000", "8000", _DOC_MAC)).encode()


@pytest.mark.parametrize("key", [None, 0x41], ids=["plain", "under_the_mask"])
def test_a_uuid_in_a_json_id_is_masked_whole(
    monkeypatch: pytest.MonkeyPatch, key: int | None
) -> None:
    """The pass order carries it: the UUID pass runs ahead of the suffix pass."""
    suffix = re.compile(rb"-([0-9A-Fa-f]{12})(?=[\"/])")
    monkeypatch.setattr(frame_capture, "_JOINED_MAC_SUFFIX", suffix)
    uuid = _made_up_uuid()

    def frame_with(value: bytes) -> bytes:
        text = b'{"id":"' + value + b'"}'
        return text if key is None else _command_frame((254, 22), text, key)

    out = sanitize_frame(frame_with(uuid), [])

    assert out == frame_with(b"X" * len(uuid))
    assert _leaks(out) == []


@pytest.mark.parametrize(("key", "where"), [(None, ""), (0x41, " under the mask")])
def test_the_gate_sees_a_uuid_cut_down_to_its_head(key: int | None, where: str) -> None:
    """Positive control, built by hand: the last group alone is masked."""
    text = b'{"id":"' + _made_up_uuid()[:-12] + b"X" * 12 + b'"}'
    frame = text if key is None else _command_frame((254, 22), text, key)
    assert f"partly masked UUID{where}" in _leaks(frame)


def test_the_json_gate_reads_a_cut_value_up_to_a_control_byte() -> None:
    frame = b'{"ssid":"ab\\' + b"\x10" + b"cd"
    assert _json_network_findings(frame) == ["unmasked value under 'ssid', len 3"]


# A frame shorter than this has no room for a header and an id beside it.
_HEX_LITERAL_FLOOR = 16


def _folded(node: ast.AST) -> str | bytes | None:
    """The value of a str or bytes constant, or of constants joined with `+`."""
    if isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes)):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _folded(node.left), _folded(node.right)
        if isinstance(left, str) and isinstance(right, str):
            return left + right
        if isinstance(left, bytes) and isinstance(right, bytes):
            return left + right
    return None


def _hex_literals_in(source: str, where: str) -> list[tuple[str, bytes]]:
    """Every frame-sized constant in a source: a hex string, or a bytes value.

    A literal split with `+` is folded before it is read, and a `b"\\x.."`
    constant is the frame itself.
    """
    found = []
    for node in ast.walk(ast.parse(source)):
        value = _folded(node)
        if value is None or not isinstance(node, (ast.Constant, ast.BinOp)):
            continue
        if isinstance(value, bytes):
            raw = value
        else:
            text = re.sub(r"\s", "", value)
            if not re.fullmatch(r"(?:[0-9a-fA-F]{2})+", text):
                continue
            raw = bytes.fromhex(text)
        if len(raw) >= _HEX_LITERAL_FLOOR:
            found.append((f"{where}:{node.lineno}", raw))
    return found


def _hex_literals() -> list[tuple[str, bytes]]:
    """Every frame-sized constant in the test sources."""
    found = []
    for path in sorted(Path(__file__).parent.rglob("*.py")):
        found.extend(_hex_literals_in(path.read_text(encoding="utf-8"), path.name))
    return found


def test_the_literal_scan_folds_a_plus_split_hex_string() -> None:
    source = 'FRAME = "0a0b0c0d0e0f1011" + "1213141516171819"\n'
    assert _hex_literals_in(source, "t.py") == [
        ("t.py:1", bytes.fromhex("0a0b0c0d0e0f10111213141516171819"))
    ]
    assert _hex_literals_in('FRAME = "0a0b0c0d" + "0e0f1011"\n', "t.py") == []


def test_the_literal_scan_reads_a_triple_quoted_hex_string_over_two_lines() -> None:
    source = 'FRAME = """0a0b0c0d0e0f1011\n1213141516171819"""\n'
    assert _hex_literals_in(source, "t.py") == [
        ("t.py:1", bytes.fromhex("0a0b0c0d0e0f10111213141516171819"))
    ]


def test_the_literal_scan_decodes_a_bytes_constant() -> None:
    source = 'FRAME = b"' + "\\x0a\\x35" * 8 + '"\n'
    assert _hex_literals_in(source, "t.py") == [("t.py:1", b"\x0a\x35" * 8)]
    assert _hex_literals_in('FRAME = b"\\x0a\\x35"\n', "t.py") == []


def test_the_literal_scan_reaches_down_to_sixteen_bytes() -> None:
    assert len(_hex_literals_in(f'FRAME = "{"0a" * 16}"\n', "t.py")) == 1
    assert _hex_literals_in(f'FRAME = "{"0a" * 15}"\n', "t.py") == []
    assert (
        _hex_literals_in('FRAME = "not a hex literal at all, just words"\n', "t") == []
    )


def test_no_hex_literal_in_a_test_source_carries_a_vehicle_id() -> None:
    """The fixture tree is not the only place real frames sit.

    A frame pasted into a test as a hex literal reached this repo with its
    wallbox vehicle ids unmasked, because only `tests/fixtures` was walked.
    """
    literals = _hex_literals()
    assert len(literals) >= 20, len(literals)
    dirty = {where: f for where, raw in literals if (f := _vehicle_id_findings(raw))}
    assert dirty == {}, dirty


def test_no_hex_literal_in_a_test_source_carries_a_lan_address() -> None:
    literals = _hex_literals()
    assert len(literals) >= 20, len(literals)
    dirty = {where: f for where, raw in literals if (f := _lan_address_findings(raw))}
    assert dirty == {}, dirty


def test_the_lan_address_check_of_the_test_sources_can_fail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Positive control: one made-up dirty frame among the real literals."""
    pdata = encode_field_varint(29, _address(10, 0, 0, 1))
    planted = ("planted literal", _command_frame((2, 1), pdata, None))
    literals = [*_hex_literals(), planted]
    monkeypatch.setitem(globals(), "_hex_literals", lambda: literals)
    with pytest.raises(AssertionError, match="planted literal"):
        test_no_hex_literal_in_a_test_source_carries_a_lan_address()
