"""PowerOcean reserve and surplus sliders: each remembers only its own edit.

The two sliders travel as one pair. An edit of one carries the other half, and
that half must be a value somebody chose: the other slider's own edit while the
unit has not confirmed it (or for five seconds), otherwise what the unit
reports. Nothing that was clamped or carried along is ever remembered, so no
frame holds a value the owner did not set and the unit did not report.

The table test replays eight sequences against the frames that leave the
coordinator. Failure, an open cycle past five seconds and the refusal for an
unknown partner (ADR-011, #631) follow as tests of their own.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from custom_components.ecoflow_energy.const import POWEROCEAN_NUMBERS
from custom_components.ecoflow_energy.number import EcoFlowNumber

from . import test_powerocean_schedule_controls as P

MONOTONIC = "custom_components.ecoflow_energy.coordinator.set_commands.time.monotonic"

REPORTED = {"ems_discharge_lower_limit_pct": 20, "ems_app_surplus_pct": 80}


class Rig:
    """A coordinator with both sliders and a send that records its frames."""

    def __init__(self, coordinator: Any, reserve: Any, surplus: Any) -> None:
        self.coordinator = coordinator
        self.reserve = reserve
        self.surplus = surplus
        self.sent: list[tuple[int, int]] = []
        # Result per call index (default True) and a gate per call index that
        # holds the publish open until the test releases it.
        self.outcomes: dict[int, bool] = {}
        self.gates: dict[int, asyncio.Event] = {}
        coordinator.async_set_powerocean_soc = self._send

    async def _send(self, backup: int, solar: int) -> bool:
        index = len(self.sent)
        self.sent.append((backup, solar))
        gate = self.gates.get(index)
        if gate is not None:
            await gate.wait()
        return self.outcomes.get(index, True)

    async def flush(self) -> None:
        await self.coordinator._flush_powerocean_soc()

    def report(self, **values: int | None) -> None:
        """The unit reports (part of) the pair, as an MQTT frame would."""
        self.coordinator._apply_data(dict(values))


async def _rig(hass: HomeAssistant) -> Rig:
    coordinator, _, _, _ = await P._setup(hass)
    coordinator._apply_data(dict(REPORTED))
    defs = {d.key: d for d in POWEROCEAN_NUMBERS}
    reserve = P._prepare(EcoFlowNumber(coordinator, defs["backup_reserve"]), hass)
    surplus = P._prepare(
        EcoFlowNumber(coordinator, defs["solar_surplus_threshold"]), hass
    )
    return Rig(coordinator, reserve, surplus)


async def _p1_reserve_dragged(rig: Rig) -> None:
    for value in (50, 90, 60, 40):
        await rig.reserve.async_set_native_value(value)
    await rig.flush()


async def _p2_surplus_dragged(rig: Rig) -> None:
    for value in (40, 10, 50, 80):
        await rig.surplus.async_set_native_value(value)
    await rig.flush()


async def _p2b_surplus_sent_twice(rig: Rig) -> None:
    for value in (10, 80):
        await rig.surplus.async_set_native_value(value)
        await rig.flush()


async def _p3_untouched_partner_follows_the_report(rig: Rig) -> None:
    await rig.reserve.async_set_native_value(40)
    await rig.flush()
    # The app sets the surplus to 60; the unit reports both halves.
    rig.report(ems_app_surplus_pct=60, ems_discharge_lower_limit_pct=40)
    await rig.reserve.async_set_native_value(45)
    await rig.flush()


async def _q1_old_report_between_two_edits(rig: Rig) -> None:
    await rig.reserve.async_set_native_value(40)
    rig.report(ems_discharge_lower_limit_pct=20)
    await rig.surplus.async_set_native_value(90)
    await rig.flush()


async def _q2_failed_latest_edit_with_an_older_write_open(rig: Rig) -> None:
    rig.gates[0] = asyncio.Event()
    rig.outcomes[1] = False
    await rig.reserve.async_set_native_value(40)
    first = asyncio.create_task(rig.flush())
    await asyncio.sleep(0)
    await rig.reserve.async_set_native_value(50)
    await rig.flush()
    rig.report(ems_discharge_lower_limit_pct=20)
    await rig.surplus.async_set_native_value(90)
    await rig.flush()
    rig.gates[0].set()
    await first


async def _q3_confirmed_edit_survives_the_other_failing(rig: Rig) -> None:
    rig.outcomes[1] = False
    await rig.reserve.async_set_native_value(40)
    await rig.flush()
    rig.report(ems_discharge_lower_limit_pct=20)
    await rig.surplus.async_set_native_value(90)
    await rig.flush()
    await rig.surplus.async_set_native_value(95)
    await rig.flush()


async def _q4_open_write_past_five_seconds(rig: Rig) -> None:
    rig.gates[0] = asyncio.Event()
    with patch(MONOTONIC, return_value=1000.0):
        await rig.reserve.async_set_native_value(40)
    first = asyncio.create_task(rig.flush())
    await asyncio.sleep(0)
    rig.report(ems_discharge_lower_limit_pct=20)
    with patch(MONOTONIC, return_value=1006.0):
        await rig.surplus.async_set_native_value(90)
    await rig.flush()
    rig.gates[0].set()
    await first


SEQUENCES: dict[str, tuple[Callable[[Rig], Awaitable[None]], list[tuple[int, int]]]] = {
    "P1 reserve dragged 50, 90, 60, 40": (_p1_reserve_dragged, [(40, 80)]),
    "P2 surplus dragged 40, 10, 50, 80": (_p2_surplus_dragged, [(20, 80)]),
    "P2b surplus 10 sent, then 80": (_p2b_surplus_sent_twice, [(10, 10), (20, 80)]),
    "P3 app sets the surplus, reserve 45": (
        _p3_untouched_partner_follows_the_report,
        [(40, 80), (45, 60)],
    ),
    "Q1 reserve 40, old report, surplus 90": (
        _q1_old_report_between_two_edits,
        [(40, 90)],
    ),
    "Q2 latest edit fails while an older write is open": (
        _q2_failed_latest_edit_with_an_older_write_open,
        [(40, 80), (50, 80), (20, 90)],
    ),
    "Q3 reserve confirmed, surplus 90 fails, surplus 95": (
        _q3_confirmed_edit_survives_the_other_failing,
        [(40, 80), (40, 90), (40, 95)],
    ),
    "Q4 reserve write open for 6 s, old report, surplus 90": (
        _q4_open_write_past_five_seconds,
        [(40, 80), (40, 90)],
    ),
}


@pytest.mark.parametrize("name", list(SEQUENCES))
async def test_the_frames_of_each_sequence(hass: HomeAssistant, name: str) -> None:
    sequence, expected = SEQUENCES[name]
    rig = await _rig(hass)

    await sequence(rig)

    assert rig.sent == expected


async def test_clamped_partner_is_not_remembered(hass: HomeAssistant) -> None:
    """A half that was only carried along or clamped is nobody's edit."""
    rig = await _rig(hass)

    await rig.surplus.async_set_native_value(10)
    await rig.flush()
    assert rig.sent == [(10, 10)]
    # The unit still reports the reserve 20 the clamp took down to 10.
    await rig.surplus.async_set_native_value(80)
    await rig.flush()

    assert rig.sent[-1] == (20, 80)
    assert rig.coordinator._powerocean_soc_edits.keys() == {1}


async def test_failed_latest_edit_is_forgotten_with_its_older_open_write(
    hass: HomeAssistant,
) -> None:
    rig = await _rig(hass)
    rig.gates[0] = asyncio.Event()
    rig.outcomes[1] = False

    await rig.reserve.async_set_native_value(40)
    first = asyncio.create_task(rig.flush())
    await asyncio.sleep(0)
    await rig.reserve.async_set_native_value(50)
    await rig.flush()

    assert rig.coordinator._powerocean_soc_edits == {}
    rig.gates[0].set()
    await first


async def test_confirmed_edit_survives_a_failure_of_the_other(
    hass: HomeAssistant,
) -> None:
    rig = await _rig(hass)
    rig.outcomes[1] = False

    await rig.reserve.async_set_native_value(40)
    await rig.flush()
    await rig.surplus.async_set_native_value(90)
    await rig.flush()

    assert rig.coordinator._powerocean_soc_edits.keys() == {0}
    assert rig.coordinator._powerocean_soc_edits[0][0] == 40


async def test_unconfirmed_edit_counts_past_five_seconds(hass: HomeAssistant) -> None:
    """While its write is open the edit counts however long that takes."""
    rig = await _rig(hass)
    rig.gates[0] = asyncio.Event()
    with patch(MONOTONIC, return_value=2000.0):
        await rig.reserve.async_set_native_value(40)
    first = asyncio.create_task(rig.flush())
    await asyncio.sleep(0)

    with patch(MONOTONIC, return_value=2000.0 + 60):
        assert rig.coordinator.powerocean_soc_partner(0, 20) == 40

    rig.gates[0].set()
    await first
    # Confirmed, and past the five seconds: the report counts again.
    with patch(MONOTONIC, return_value=2000.0 + 60):
        assert rig.coordinator.powerocean_soc_partner(0, 20) == 20
    with patch(MONOTONIC, return_value=2000.0 + 4.9):
        assert rig.coordinator.powerocean_soc_partner(0, 20) == 40


async def test_report_counts_again_after_five_seconds(hass: HomeAssistant) -> None:
    rig = await _rig(hass)
    with patch(MONOTONIC, return_value=3000.0):
        await rig.reserve.async_set_native_value(40)
    await rig.flush()
    # The app changed the reserve meanwhile and the unit reports it.
    rig.report(ems_discharge_lower_limit_pct=30)

    with patch(MONOTONIC, return_value=3005.1):
        await rig.surplus.async_set_native_value(90)
    await rig.flush()

    assert rig.sent[-1] == (30, 90)


async def test_unknown_partner_is_refused_before_any_remembered_edit(
    hass: HomeAssistant,
) -> None:
    """The refusal runs first (ADR-011, #631): a unit that never reports the
    surplus is refused even when the other slider was edited a moment ago."""
    rig = await _rig(hass)
    await rig.surplus.async_set_native_value(70)
    rig.coordinator._apply_data({"ems_discharge_lower_limit_pct": None})
    rig.coordinator.data["ems_discharge_lower_limit_pct"] = None

    with pytest.raises(HomeAssistantError) as err:
        await rig.surplus.async_set_native_value(75)
    assert err.value.translation_key == "set_command_backup_unreported"

    rig.coordinator._apply_data({"ems_app_surplus_pct": None})
    rig.coordinator.data["ems_app_surplus_pct"] = None
    with pytest.raises(HomeAssistantError) as err:
        await rig.reserve.async_set_native_value(50)
    assert err.value.translation_key == "set_command_surplus_unreported"
    await rig.flush()
    assert rig.sent == [(20, 70)]
