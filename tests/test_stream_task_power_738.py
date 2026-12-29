"""Stream Ultra (BK11) discharge task power write, frame side (#738).

The fixture holds the one app edit on record: a weekly discharge task that is
off goes from 300 to 400 W, acknowledged and reported back.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from ecoflow_energy.ecoflow.energy_stream import (
    build_stream_task_enabled_payload,
    build_stream_task_entry,
    build_stream_task_power_payload,
    stream_task_power_upper_w,
)
from ecoflow_energy.ecoflow.parsers.stream_proto import parse_stream_proto_message
from ecoflow_energy.ecoflow.proto.decoder import decode_header_message
from ecoflow_energy.ecoflow.proto_encoding import encode_field_varint

FIXTURES = Path(__file__).parent / "fixtures" / "stream"
CASE = json.loads((FIXTURES / "bk11_task_power_738.json").read_text())["cases"][0]
TOGGLES = json.loads((FIXTURES / "bk11_task_toggle_738.json").read_text())["cases"]


def _build(case: dict[str, Any], **overrides: Any) -> bytes:
    args: dict[str, Any] = {
        "reported_entry": bytes.fromhex(case["reported_entry"]),
        "slot": case["slot"],
        "kind": case["kind"],
        "device_sn": "X" * 16,
        "seq": case["seq"],
        "timestamp": case["timestamp"],
        "power_w": case.get("power_w", 400),
        "upper_w": 790,
    }
    args.update(overrides)
    return build_stream_task_power_payload(**args)


def test_the_frame_is_the_app_power_edit_byte_for_byte() -> None:
    assert _build(CASE).hex() == CASE["write"]


def test_the_edit_was_acknowledged_and_reported_back() -> None:
    ack = decode_header_message(bytes.fromhex(CASE["ack"]["hex"]))[0][0]
    assert (ack["cmd_func"], ack["cmd_id"], ack["seq"]) == (254, 18, CASE["seq"])
    # 300 W (ac 02) became 400 W (90 03), nothing else moved.
    before, after = CASE["reported_entry"], CASE["readback"]["entry"]
    assert before.endswith("60ac02")
    assert after == before.removesuffix("ac02") + "9003"


@pytest.mark.parametrize("power_w", [100, 700, 790])
def test_steps_of_100_and_the_ceiling_are_accepted(power_w: int) -> None:
    _build(CASE, power_w=power_w)


@pytest.mark.parametrize("power_w", [-100, 0, 50, 250, 750, 780, 800, True, 400.0])
def test_any_other_power_is_refused(power_w: Any) -> None:
    with pytest.raises(ValueError, match="neither|whole number"):
        _build(CASE, power_w=power_w)


def test_a_charge_task_takes_no_power() -> None:
    charge = next(case for case in TOGGLES if case["kind"] == "charge")
    with pytest.raises(ValueError, match="no power to set"):
        _build(charge)


@pytest.mark.parametrize(
    ("feed", "safety", "expected"),
    [
        (790, 0, 790),
        (790, 1200, 1200),
        (1200, 800, 1200),
        (3600, None, 3600),
        (None, None, 800),
        (0, 0, 800),
        (3601, 600, 800),
        (790, 3601, 790),
        (None, 1200, 1200),
    ],
)
def test_the_ceiling_is_the_higher_plausible_report(
    feed: int | None, safety: int | None, expected: int
) -> None:
    assert stream_task_power_upper_w(feed, safety) == expected


@pytest.mark.parametrize("enabled", [True, False])
def test_the_entry_keeps_what_is_not_changed(enabled: bool) -> None:
    """The entry sent is itself a base, so two changes can be chained."""
    reported = bytes.fromhex(CASE["reported_entry"])
    switched = build_stream_task_entry(reported, 1, "discharge", enabled=enabled)
    both = build_stream_task_entry(switched, 1, "discharge", power_w=500)
    other_way = build_stream_task_entry(
        build_stream_task_entry(reported, 1, "discharge", power_w=500),
        1,
        "discharge",
        enabled=enabled,
    )
    assert both == other_way
    assert (encode_field_varint(4, 1) in both) is enabled
    assert both.endswith(encode_field_varint(12, 500))


def test_a_charge_entry_can_be_built_on_again() -> None:
    charge = next(case for case in TOGGLES if case["kind"] == "charge")
    base = bytes.fromhex(charge["reported_entry"])
    slot, enabled = charge["slot"], charge["enabled"]
    sent = build_stream_task_entry(base, slot, "charge", enabled=not enabled)
    assert (
        build_stream_task_enabled_payload(
            sent, slot, "charge", enabled, "X" * 16, charge["seq"], charge["timestamp"]
        ).hex()
        == charge["write"]
    )


def test_the_maximum_comes_from_field_727_not_the_set_limit() -> None:
    """One recorded unit has its feed-in limit set below its maximum."""
    raw = json.loads((FIXTURES / "n011_us_20261113.json").read_text())

    def frames(node: Any) -> Any:
        if isinstance(node, dict):
            for value in node.values():
                yield from frames(value)
        elif isinstance(node, list):
            for value in node:
                yield from frames(value)
        elif isinstance(node, str) and len(node) > 200:
            try:
                yield bytes.fromhex(node)
            except ValueError:
                return

    parsed: dict[str, Any] = {}
    for frame in frames(raw):
        parsed.update(parse_stream_proto_message(frame) or {})
    assert parsed["feed_grid_power_limit_w"] == 1080
    assert parsed["feed_grid_power_max_w"] == 1200
