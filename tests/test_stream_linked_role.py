"""Role of a Stream unit in a linked system, protobuf field 990 (#753, #776).

The fixture holds one real report per value, from one diagnostics download of
a linked group: the Stream Ultra reports 1, a Stream Ultra X reports 2 and the
chained Stream AC Pro reports 0.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from ecoflow_energy.ecoflow.frame_capture import sanitize_frame
from ecoflow_energy.ecoflow.parsers.stream_proto import (
    _finalize_stream_state,
    parse_stream_proto_message,
)

FIXTURES = Path(__file__).parent / "fixtures" / "stream"
KEY = "linked_system_role"


def _parse(fixture: str, label: str) -> dict[str, Any]:
    frames = json.loads((FIXTURES / fixture).read_text())["frames"]
    frame = next(f for f in frames if f["label"] == label)
    parsed = parse_stream_proto_message(bytes.fromhex(frame["hex"]))
    assert parsed is not None
    return parsed


@pytest.mark.parametrize("role", ["main", "secondary", "not_leading"])
def test_recorded_report_names_the_role(role: str) -> None:
    parsed = _parse("bk_linked_system_role_753.json", role)

    assert parsed[KEY] == role
    assert not [key for key in parsed if key.startswith("_linked")]


def test_a_value_outside_the_enum_is_unknown() -> None:
    assert _finalize_stream_state({"_linked_system_role_raw": 3})[KEY] is None


def test_a_report_without_the_field_does_not_update_the_role() -> None:
    parsed = _parse("bk11_outlet_toggle_677.json", "readback_outlet_1_off")

    assert "ac_outlet_1_enabled" in parsed
    assert KEY not in parsed


def test_every_unit_of_the_group_reports_the_same_group_id() -> None:
    """Field 984 tells which units form one group: equal on all of them."""
    ids = {
        _parse("bk_linked_system_role_753.json", role).get("linked_group_id")
        for role in ("main", "secondary", "not_leading")
    }

    assert len(ids) == 1
    (group_id,) = ids
    assert isinstance(group_id, int)
    assert not isinstance(group_id, bool)


@pytest.mark.parametrize(
    "report",
    [
        pytest.param({"_linked_system_role_raw": 2}, id="role_alone"),
        pytest.param({"linked_group_id": 5}, id="group_alone"),
    ],
)
def test_a_report_with_one_half_of_the_identity_drops_the_group_id(
    report: dict[str, Any],
) -> None:
    """A stored group id always comes from the report of the stored role."""
    assert _finalize_stream_state(dict(report))["linked_group_id"] is None


def test_a_report_with_role_and_group_keeps_both() -> None:
    finalized = _finalize_stream_state(
        {"_linked_system_role_raw": 1, "linked_group_id": 5}
    )

    assert (finalized[KEY], finalized["linked_group_id"]) == ("main", 5)


# Field 984 as a varint tag, then the zero the fixture mask left (5 bytes).
_MASKED_GROUP_ID = bytes.fromhex("c03d8080808000")
_DUMMY_GROUP_ID = 0x12345678  # five varint bytes, like the masked one


def _with_group_id(raw: bytes, value: int) -> bytes:
    encoded = bytearray()
    while value > 0x7F:
        encoded.append(value & 0x7F | 0x80)
        value >>= 7
    encoded.append(value)
    assert raw.count(_MASKED_GROUP_ID) == 1
    return raw.replace(_MASKED_GROUP_ID, _MASKED_GROUP_ID[:2] + bytes(encoded))


@pytest.mark.parametrize("role", ["main", "secondary", "not_leading"])
def test_a_captured_frame_keeps_the_role_and_hides_the_group_id(role: str) -> None:
    frames = json.loads((FIXTURES / "bk_linked_system_role_753.json").read_text())
    frame = next(f for f in frames["frames"] if f["label"] == role)
    raw = _with_group_id(bytes.fromhex(frame["hex"]), _DUMMY_GROUP_ID)
    assert parse_stream_proto_message(raw)["linked_group_id"] == _DUMMY_GROUP_ID

    masked = sanitize_frame(raw, [])

    assert len(masked) == len(raw)
    parsed = parse_stream_proto_message(masked)
    assert parsed is not None
    assert (parsed[KEY], parsed["linked_group_id"]) == (role, 0)
