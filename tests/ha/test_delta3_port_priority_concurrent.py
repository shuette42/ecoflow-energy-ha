"""Two edits on one Delta 3 port that overlap must both reach the unit.

The wire item holds the non-essential flag and the cutoff together. A switch
call and a number call on the same port (a scene, a `parallel:` automation)
used to read the other half before awaiting their own publish, so the second
frame carried the first call's stale half and undid it. The read, the send and
the seeding are one operation under the device config lock.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .test_delta3_port_priority_entities import (
    DELTA3_MAX_PLUS,
    REPORTED,
    _coordinator,
    _number,
    _switch,
)


def _recording_sender(coordinator: Any, gate: asyncio.Event) -> list[dict[str, Any]]:
    """Replace the publish: record each item, hold the first one at the gate."""
    sent: list[dict[str, Any]] = []

    async def send(command: dict[str, Any]) -> bool:
        item = command["params"]["cfgPowerOutagesList"]
        sent.append({"limited": item["limited"], "cutoffSoc": item["cutoffSoc"]})
        if len(sent) == 1:
            await gate.wait()
        return True

    coordinator.async_send_delta3_set = send
    return sent


async def _settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


@pytest.mark.parametrize(
    ("first", "expected"),
    [
        # Switch publish held, cutoff started: the second frame keeps the flag.
        ("switch", [(True, 40), (True, 25)]),
        # Cutoff publish held, switch started: the second frame keeps the cutoff.
        ("number", [(False, 25), (True, 25)]),
    ],
)
async def test_overlapping_port_edits_both_reach_the_unit(
    hass: HomeAssistant, first: str, expected: list[tuple[bool, int]]
) -> None:
    coordinator, _ = _coordinator(hass, DELTA3_MAX_PLUS, REPORTED)
    gate = asyncio.Event()
    sent = _recording_sender(coordinator, gate)
    switch = _switch(coordinator, "port_priority_ac1_switch")
    number = _number(coordinator, "port_priority_ac1_soc")

    if first == "switch":
        started = [
            asyncio.create_task(switch.async_turn_on()),
            asyncio.create_task(number.async_set_native_value(25)),
        ]
    else:
        started = [
            asyncio.create_task(number.async_set_native_value(25)),
            asyncio.create_task(switch.async_turn_on()),
        ]
    await _settle()
    gate.set()
    await asyncio.gather(*started)

    assert [(s["limited"], s["cutoffSoc"]) for s in sent] == expected
    # Both halves are what the store holds afterwards, whichever call ran last.
    assert coordinator.data["port_priority_ac1_limited"] is True
    assert coordinator.data["port_priority_ac1_cutoff_soc"] == 25


async def test_failed_publish_seeds_neither_half(hass: HomeAssistant) -> None:
    coordinator, _ = _coordinator(hass, DELTA3_MAX_PLUS, REPORTED)

    async def refuse(command: dict[str, Any]) -> bool:
        return False

    coordinator.async_send_delta3_set = refuse
    switch = _switch(coordinator, "port_priority_ac1_switch")

    with pytest.raises(HomeAssistantError):
        await switch.async_turn_on()

    assert coordinator.data["port_priority_ac1_limited"] is False
    assert coordinator.data["port_priority_ac1_cutoff_soc"] == 40


async def test_partner_report_during_the_publish_survives(
    hass: HomeAssistant,
) -> None:
    """The switch seeds the flag only. A cutoff the unit reports while the
    publish is on its way (the app moved it) is newer than the cutoff this
    write carried, so it stays."""
    coordinator, _ = _coordinator(hass, DELTA3_MAX_PLUS, REPORTED)
    switch = _switch(coordinator, "port_priority_ac1_switch")

    async def publish(command: dict[str, Any]) -> bool:
        coordinator._apply_data({"port_priority_ac1_cutoff_soc": 30})
        return True

    coordinator.async_send_delta3_set = publish

    await switch.async_turn_on()

    assert coordinator.data["port_priority_ac1_limited"] is True
    assert coordinator.data["port_priority_ac1_cutoff_soc"] == 30


@pytest.mark.parametrize("asked", [25.4, 999.0])
async def test_fractional_cutoff_is_stored_as_sent(
    hass: HomeAssistant, asked: float
) -> None:
    """A cutoff with decimals or beyond the battery limits is clamped before
    it goes out. The store and the entity show the value that was sent, not the
    one that was asked for."""
    coordinator, _ = _coordinator(hass, DELTA3_MAX_PLUS, REPORTED)
    sent: list[int] = []

    async def publish(command: dict[str, Any]) -> bool:
        sent.append(command["params"]["cfgPowerOutagesList"]["cutoffSoc"])
        return True

    coordinator.async_send_delta3_set = publish
    number = _number(coordinator, "port_priority_ac1_soc")

    await number.async_set_native_value(asked)

    assert len(sent) == 1
    assert sent[0] != asked
    assert coordinator.data["port_priority_ac1_cutoff_soc"] == sent[0]
    assert number.native_value == sent[0]


async def test_a_cutoff_write_stores_the_cutoff_and_keeps_a_fresh_flag(
    hass: HomeAssistant,
) -> None:
    """The coordinator itself stores the cutoff, so a switch call queued behind
    it reads the new value. A flag the unit reports during the publish stays."""
    coordinator, _ = _coordinator(hass, DELTA3_MAX_PLUS, REPORTED)

    async def publish(command: dict[str, Any]) -> bool:
        coordinator._apply_data({"port_priority_ac1_limited": True})
        return True

    coordinator.async_send_delta3_set = publish

    assert await coordinator.async_set_delta3_port_priority("ac1", cutoff_soc=25)

    assert coordinator.data["port_priority_ac1_cutoff_soc"] == 25
    assert coordinator.data["port_priority_ac1_limited"] is True
