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
from unittest.mock import AsyncMock, patch

from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    mock_restore_cache_with_extra_data,
)

from custom_components.ecoflow_energy.const import DOMAIN
from custom_components.ecoflow_energy.coordinator import EcoFlowDeviceCoordinator
from custom_components.ecoflow_energy.ecoflow.parsers.stream_ac5000_proto import (
    parse_stream_ac5000_message,
)
from custom_components.ecoflow_energy.sensor import async_setup_entry as sensor_setup

from .conftest import add_entities_collector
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

    async def test_the_first_total_is_never_zero(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        frames = [
            # 100 W for 2 s is 0.000056 kWh, which rounds to 0.0.
            (1000.0, {CLAMP: 100.0}),
            (1002.0, {CLAMP: 100.0}),
            # A gap past seven minutes reseeds at the same 0.0.
            (1500.0, {CLAMP: 100.0}),
            # The mean of 100 W and 3600 W for 60 s takes it to 0.03.
            (1560.0, {CLAMP: 3600.0}),
        ]
        _, totals = _run(hass, enhanced_config_entry, frames)
        assert totals == [None, None, None, 0.03]

    async def test_another_counter_still_publishes_its_zero_total(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        # Grid export on a unit that never exports: restored at 0.00 kWh, then
        # 0 W. It shows 0.0 as before; only the clamp counter holds it back.
        frames = [
            (1000.0, {"grid_export_power_w": 0.0, CLAMP: 100.0}),
            (1002.0, {"grid_export_power_w": 0.0, CLAMP: 100.0}),
        ]
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(hass, enhanced_config_entry, ES22_DEVICE)
        coordinator.seed_energy_total("grid_export_energy_kwh", 0.0)
        exports = []
        clock = [0.0]
        with patch(INTEGRATOR_CLOCK, side_effect=lambda: clock[0]):
            for at, parsed in frames:
                clock[0] = at
                coordinator._apply_data(dict(parsed))
                exports.append(coordinator._device_data.get("grid_export_energy_kwh"))
        assert exports[-1] == 0.0
        assert COUNTER not in coordinator._device_data

    async def test_a_restart_at_night_brings_the_counter_back(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        after, created = await _restart_at_night(hass, enhanced_config_entry)
        assert after._device_data[COUNTER] == 0.06
        assert after._device_data[CLAMP] == 0.0
        assert _counters(created)

    async def test_a_restart_never_publishes_below_the_restored_total(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        # The file holds 0.06 (written before the last flush), Home Assistant
        # restores 0.10: the first state written must not dip to 0.06.
        entity_id = "sensor.es22_third_party_solar_energy"
        mock_restore_cache_with_extra_data(
            hass,
            [
                (
                    State(entity_id, "0.1"),
                    {"native_value": 0.1, "native_unit_of_measurement": "kWh"},
                )
            ],
        )
        after, created = await _restart_at_night(hass, enhanced_config_entry)
        (sensor,) = _counters(created)
        sensor.hass = hass
        sensor.entity_id = entity_id
        await sensor.async_added_to_hass()
        assert sensor.native_value == 0.1
        assert after._device_data[COUNTER] == 0.1


def _counters(created: list[Any]) -> list[Any]:
    """The solar counter sensors among the created entities."""
    return [
        e
        for e in created
        if getattr(getattr(e, "_definition", None), "key", None) == COUNTER
    ]


async def _restart_at_night(
    hass: HomeAssistant, entry: MockConfigEntry
) -> tuple[EcoFlowDeviceCoordinator, list[Any]]:
    """Count 0.06 kWh by day, then restart through setup into a night frame."""
    day = [(1000.0, {CLAMP: 3600.0}), (1060.0, {CLAMP: 3600.0})]
    before, _ = _run(hass, entry, day)
    # The coordinator's own background save runs in a thread while the frames
    # are applied and can write the seed-only state: wait for it, then write
    # the final state, whatever the throttle or the dirty flag say.
    await hass.async_block_till_done()
    await hass.async_add_executor_job(before._energy_integrator._save_state)

    after, created = await _start(hass, entry)
    # No reading yet, so the accessory counter waits for one.
    assert not _counters(created)

    with patch(INTEGRATOR_CLOCK, return_value=5000.0):
        after._apply_data({CLAMP: 0.0, "solar_w": 0.0})
    return after, created


async def _start(
    hass: HomeAssistant, entry: MockConfigEntry
) -> tuple[EcoFlowDeviceCoordinator, list[Any]]:
    """Set up a coordinator and the sensor platform, before any frame."""
    coordinator = EcoFlowDeviceCoordinator(hass, entry, ES22_DEVICE)
    # Only the transport is stubbed: the state file preload runs for real.
    with patch.object(coordinator, "_setup_app_auth", AsyncMock()):
        await coordinator.async_setup()
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {ES22_DEVICE["sn"]: coordinator}
    created: list[Any] = []
    await sensor_setup(hass, entry, add_entities_collector(created))
    return coordinator, created


def _register_counter(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    disabled_by: er.RegistryEntryDisabler | None = None,
) -> None:
    """The registry entry an earlier run on a clamp unit left behind."""
    er.async_get(hass).async_get_or_create(
        "sensor",
        DOMAIN,
        f"{ES22_DEVICE['sn']}_{COUNTER}",
        config_entry=entry,
        disabled_by=disabled_by,
    )


def _night(coordinator: EcoFlowDeviceCoordinator, at: float) -> None:
    """Apply one frame with the clamp at 0 W at the given clock second."""
    with patch(INTEGRATOR_CLOCK, return_value=at):
        coordinator._apply_data({CLAMP: 0.0, "solar_w": 0.0})


class TestLostStateFile:
    async def test_the_restored_total_shows_and_holds_through_the_night(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        entity_id = "sensor.es22_third_party_solar_energy"
        mock_restore_cache_with_extra_data(
            hass,
            [
                (
                    State(entity_id, "52.4"),
                    {"native_value": 52.4, "native_unit_of_measurement": "kWh"},
                )
            ],
        )
        enhanced_config_entry.add_to_hass(hass)
        _register_counter(hass, enhanced_config_entry)
        coordinator, created = await _start(hass, enhanced_config_entry)
        # Added at setup, before the device has reported anything.
        (sensor,) = _counters(created)
        sensor.hass = hass
        sensor.entity_id = entity_id
        await sensor.async_added_to_hass()
        assert sensor.native_value == 52.4

        shown = []
        for i in range(5):
            _night(coordinator, 5000.0 + 60.0 * i)
            shown.append(sensor.native_value)
        assert shown == [52.4] * 5
        assert coordinator._device_data[COUNTER] == 52.4
        assert len(_counters(created)) == 1

    async def test_no_registry_entry_means_no_counter_at_night(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        enhanced_config_entry.add_to_hass(hass)
        coordinator, created = await _start(hass, enhanced_config_entry)
        for i in range(2):
            _night(coordinator, 5000.0 + 60.0 * i)
        assert not _counters(created)

    async def test_an_entry_disabled_by_the_integration_stays_absent(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        enhanced_config_entry.add_to_hass(hass)
        _register_counter(
            hass, enhanced_config_entry, er.RegistryEntryDisabler.INTEGRATION
        )
        coordinator, created = await _start(hass, enhanced_config_entry)
        for i in range(2):
            _night(coordinator, 5000.0 + 60.0 * i)
        assert not _counters(created)

    async def test_the_first_ever_reading_still_creates_the_counter(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        enhanced_config_entry.add_to_hass(hass)
        coordinator, created = await _start(hass, enhanced_config_entry)
        with patch(INTEGRATOR_CLOCK, return_value=5000.0):
            coordinator._apply_data({CLAMP: 3600.0})
        assert not _counters(created)
        with patch(INTEGRATOR_CLOCK, return_value=5060.0):
            coordinator._apply_data({CLAMP: 3600.0})
        assert len(_counters(created)) == 1
        assert coordinator._device_data[COUNTER] == 0.06
