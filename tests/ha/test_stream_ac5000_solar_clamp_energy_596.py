"""Tests for the STREAM AC 5000 Third-Party Solar Energy counter (#596).

The counter integrates the Smart Meter Dual CT solar clamp node (`f11.8`)
only. The parser fills that node with 0 W whenever `f11` arrives, so the
coordinator has to keep that zero on a unit with a clamp (the night reading)
and drop it on a unit without one (no key, no counter).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ecoflow_energy.coordinator import EcoFlowDeviceCoordinator
from custom_components.ecoflow_energy.ecoflow.parsers.stream_ac5000_proto import (
    parse_stream_ac5000_message,
)

from .test_stream_ac5000_entities import ES22_DEVICE

FIXTURES = Path(__file__).parent.parent / "fixtures" / "stream_ac5000"
# Recordings of units with no solar clamp: `f11` without `.8` in every frame.
CLAMPLESS = ("es22_get_reply_masked.json", "es21_pv_masked.json")

COUNTER = "third_party_solar_energy_kwh"
CLAMP = "solar_clamp_w"
INTEGRATOR_CLOCK = (
    "custom_components.ecoflow_energy.ecoflow.energy_integrator.time.monotonic"
)


def _fixture_frames(name: str) -> list[dict[str, Any]]:
    data = json.loads((FIXTURES / name).read_text())
    frames = data["frames"] if isinstance(data, dict) else data
    out = []
    for frame in frames:
        parsed = parse_stream_ac5000_message(bytes.fromhex(frame["hex"]))
        if parsed is not None:
            out.append(parsed)
    return out


def _run(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    frames: list[tuple[float, dict[str, Any]]],
    *,
    added: bool = False,
) -> tuple[EcoFlowDeviceCoordinator, list[float | None]]:
    """Apply each frame at its clock second; return the counter after each."""
    if not added:
        entry.add_to_hass(hass)
    coordinator = EcoFlowDeviceCoordinator(hass, entry, ES22_DEVICE)
    totals: list[float | None] = []
    clock = [0.0]
    with patch(INTEGRATOR_CLOCK, side_effect=lambda: clock[0]):
        for at, parsed in frames:
            clock[0] = at
            coordinator._apply_data(dict(parsed))
            totals.append(coordinator._device_data.get(COUNTER))
    return coordinator, totals


class TestSolarClampEnergy:
    async def test_the_clamp_watts_are_integrated(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        # 3600 W for 60 s is 0.06 kWh. `solar_w` reads differently on purpose:
        # it must never be what is counted.
        frames = [
            (1000.0, {CLAMP: 3600.0, "solar_w": 9000.0}),
            (1060.0, {CLAMP: 3600.0, "solar_w": 9000.0}),
        ]
        _, totals = _run(hass, enhanced_config_entry, frames)
        # The seed reading publishes nothing rather than 0.0.
        assert totals[0] is None
        assert totals[1] == 0.06

    async def test_a_night_frame_stops_the_counting(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        frames = [
            (1000.0, {CLAMP: 3600.0, "solar_w": 3600.0}),
            # `f11` without `.8`: the parser's 0 W fill.
            (1060.0, {CLAMP: 0.0, "solar_w": 0.0}),
            (1120.0, {CLAMP: 0.0, "solar_w": 0.0}),
            (1180.0, {CLAMP: 0.0, "solar_w": 0.0}),
        ]
        coordinator, totals = _run(hass, enhanced_config_entry, frames)
        # Only the trapezoid down to the first zero: 1800 W for 60 s.
        assert totals[1:] == [0.03, 0.03, 0.03]
        assert coordinator._device_data[CLAMP] == 0.0

    async def test_an_f12_only_frame_changes_nothing(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        frames = [
            (1000.0, {CLAMP: 3600.0}),
            (1060.0, {CLAMP: 3600.0}),
            # No `f11`, so no reading at all: the clamp stays at 3600 W and
            # the counter does not move.
            (1090.0, {"batt_w": -120.0}),
        ]
        coordinator, totals = _run(hass, enhanced_config_entry, frames)
        assert totals[1:] == [0.06, 0.06]
        assert coordinator._device_data[CLAMP] == 3600.0

    async def test_a_unit_without_a_clamp_gets_no_key(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        frames = [(1000.0 + 60.0 * i, {CLAMP: 0.0, "solar_w": 81.0}) for i in range(4)]
        coordinator, totals = _run(hass, enhanced_config_entry, frames)
        assert totals == [None, None, None, None]
        assert CLAMP not in coordinator._device_data
        assert COUNTER not in coordinator._device_data

    async def test_recorded_units_without_a_clamp_get_no_key(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        parsed = [p for name in CLAMPLESS for p in _fixture_frames(name)]
        # The fill did reach these frames, so the drop is what is tested.
        assert any(p.get(CLAMP) == 0.0 for p in parsed)
        frames = [(1000.0 + 30.0 * i, p) for i, p in enumerate(parsed)]
        coordinator, totals = _run(hass, enhanced_config_entry, frames)
        assert set(totals) == {None}
        assert CLAMP not in coordinator._device_data
        assert COUNTER not in coordinator._device_data

    async def test_a_restart_at_night_brings_the_counter_back(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        day = [(1000.0, {CLAMP: 3600.0}), (1060.0, {CLAMP: 3600.0})]
        before, _ = _run(hass, enhanced_config_entry, day)
        await hass.async_add_executor_job(before._energy_integrator.flush)

        # A fresh coordinator whose first frame is the night zero.
        night = [(5000.0, {CLAMP: 0.0, "solar_w": 0.0})]
        after, totals = _run(hass, enhanced_config_entry, night, added=True)
        assert totals == [0.06]
        assert after._device_data[CLAMP] == 0.0
