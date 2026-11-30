"""PowerPulse 1 schedule task on/off written through a PowerOcean (#789).

Both writes are from the reporter's recording of the app switching schedule
task 2 on and off again (`tests/fixtures/powerpulse/
r372_timer_task_onoff_731_20261114.json`, serial masked as sixteen X). The
builder is checked byte for byte against the writes, only the sequence number
is taken from the frame.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from ecoflow_energy.ecoflow.energy_stream import (
    build_wallbox_timer_task_enable_payload,
)
from ecoflow_energy.ecoflow.proto.decoder import decode_header_message

FIXTURE = (
    Path(__file__).parent
    / "fixtures"
    / "powerpulse"
    / "r372_timer_task_onoff_731_20261114.json"
)
FRAMES: dict[str, dict[str, Any]] = {
    f["label"]: f for f in json.loads(FIXTURE.read_text())["frames"]
}
SERIAL = "X" * 16  # both serials were masked in the download

WRITES: list[tuple[str, bool]] = [("app_enable", True), ("app_disable", False)]


@pytest.mark.parametrize(("label", "enable"), WRITES, ids=[w[0] for w in WRITES])
def test_builder_reproduces_the_app_write(label: str, enable: bool) -> None:
    """Every byte of the app's frame, the envelope included.

    Mutation probes: always send field 3 -> the disable write fails; never
    send it -> the enable write fails.
    """
    wire = bytes.fromhex(FRAMES[label]["hex"])
    (header,), _ = decode_header_message(wire)
    built = build_wallbox_timer_task_enable_payload(
        SERIAL, SERIAL, task_index=2, enable=enable, seq=header["seq"]
    )
    assert built == wire


def test_builder_writes_the_task_index_it_is_given() -> None:
    """Task 1 and task 2 differ only in the index byte of the task config.

    Mutation probe: hard-code task index 2 -> the task 1 frame equals task 2's.
    """
    one = build_wallbox_timer_task_enable_payload(
        SERIAL, SERIAL, task_index=1, enable=True, seq=7
    )
    two = build_wallbox_timer_task_enable_payload(
        SERIAL, SERIAL, task_index=2, enable=True, seq=7
    )
    assert b"\x12\x06\x08\x02\x10\x01\x18\x01" in one
    assert b"\x12\x06\x08\x02\x10\x02\x18\x01" in two


def test_builder_addresses_the_wallbox_and_the_powerocean_apart() -> None:
    """Field 1 of `pdata` is the wallbox serial, the header's device serial the
    PowerOcean's.

    Mutation probe: swapping the two serials in the builder call fails both.
    """
    built = build_wallbox_timer_task_enable_payload(
        "A" * 16, "B" * 16, task_index=1, enable=False, seq=7
    )
    assert built[2:].startswith(b"\x0a\x18\x0a\x10" + b"A" * 16 + b"\x12\x04")
    assert built.endswith(b"\xca\x01\x10" + b"B" * 16)


@pytest.mark.parametrize(
    ("task_index", "enable"),
    [(0, True), (-1, True), (True, True), ("2", True), (1, 1), (1, None)],
)
def test_builder_refuses_bad_arguments(task_index: Any, enable: Any) -> None:
    """Mutation probe: drop the bool check on `enable` -> 1 encodes as on."""
    with pytest.raises(ValueError):
        build_wallbox_timer_task_enable_payload(
            SERIAL, SERIAL, task_index=task_index, enable=enable
        )
