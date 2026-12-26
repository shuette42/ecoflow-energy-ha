"""Stream Ultra (BK11) discharge task power in Home Assistant (#738).

The number follows the task's switch: one per discharge task, on the main unit
only, gone with the task. The report is the same BK11 status frame the switch
tests use: task 1 discharges weekly at 300 W, task 5 has run out at 790 W.
"""

from __future__ import annotations

import time
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.components.number import NumberMode
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    MockEntityPlatform,
)

from custom_components.ecoflow_energy.const import (
    DOMAIN,
    MODE_ENHANCED,
    MODE_STANDARD,
)
from custom_components.ecoflow_energy.coordinator import (
    DeviceValueNotReported,
    EcoFlowDeviceCoordinator,
)
from custom_components.ecoflow_energy.ecoflow.energy_stream import (
    build_stream_task_entry,
)
from custom_components.ecoflow_energy.ecoflow.parsers.stream_proto import (
    STREAM_TASK_ECHO_KEY,
    _decode_task,
    _iter_fields,
)
from custom_components.ecoflow_energy.ecoflow.proto.decoder import (
    decode_header_message,
)
from custom_components.ecoflow_energy.number import EcoFlowStreamTaskPowerNumber
from custom_components.ecoflow_energy.number import (
    async_setup_entry as number_setup,
)

from .test_stream_task_switch_738 import _apply, _device, _entry, _report, _role

CLOCK = "custom_components.ecoflow_energy.number.time.monotonic"
MAX_KEY = "feed_grid_power_max_w"
SAFETY_KEY = "feed_grid_safety_power_max_w"


async def _platform(
    hass: HomeAssistant,
    role: str | None = "main",
    prefix: str = "BK11",
    mode: str = MODE_ENHANCED,
    registered: tuple[int, ...] = (),
    max_w: int | None = 790,
) -> tuple[
    EcoFlowDeviceCoordinator, dict[int, EcoFlowStreamTaskPowerNumber], MockConfigEntry
]:
    device = _device(prefix)
    entry = _entry(device, mode)
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    for slot in registered:
        registry.async_get_or_create(
            "number",
            DOMAIN,
            f"{device['sn']}_scheduled_task_{slot}_discharge_power",
            config_entry=entry,
        )
    coordinator = EcoFlowDeviceCoordinator(hass, entry, device)
    _apply(coordinator, {**_report(role), MAX_KEY: max_w})
    coordinator.async_send_proto_set_command = AsyncMock(return_value=True)
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {device["sn"]: coordinator}
    platform = MockEntityPlatform(hass, domain="number", platform_name=DOMAIN)
    platform.config_entry = entry
    numbers: dict[int, EcoFlowStreamTaskPowerNumber] = {}

    def _add(new_entities: Any, update_before_add: bool = False) -> None:
        batch = [e for e in new_entities if isinstance(e, EcoFlowStreamTaskPowerNumber)]
        numbers.update({e._slot: e for e in batch})
        hass.async_create_task(platform.async_add_entities(batch))

    await number_setup(hass, entry, _add)
    await hass.async_block_till_done()
    return coordinator, numbers, entry


def _mock(coordinator: EcoFlowDeviceCoordinator) -> AsyncMock:
    mock = coordinator.async_send_proto_set_command
    assert isinstance(mock, AsyncMock)
    return mock


def _sent(coordinator: EcoFlowDeviceCoordinator, index: int = -1) -> dict[str, Any]:
    """The task entry of a write, read with the report decoder."""
    payload = _mock(coordinator).call_args_list[index].args[0]
    pdata = bytes.fromhex(decode_header_message(payload)[0][0]["pdata"])
    (container,) = [bytes(v) for n, _w, v in _iter_fields(pdata) if n == 595]
    (entry,) = [bytes(v) for n, _w, v in _iter_fields(container) if n == 1]
    task = _decode_task(entry, None)
    assert task is not None
    return task


def _listed(coordinator: EcoFlowDeviceCoordinator, slot: int) -> dict[str, Any]:
    return next(t for t in coordinator.data["scheduled_tasks"] if t["slot"] == slot)


class TestCreation:
    async def test_one_number_per_discharge_task_none_for_charge(
        self, hass: HomeAssistant
    ) -> None:
        coordinator, numbers, _ = await _platform(hass)
        assert set(numbers) == {1, 5}
        number = numbers[1]
        assert number.unique_id == (
            f"{coordinator.device_sn}_scheduled_task_1_discharge_power"
        )
        assert number.available is True
        assert number.native_value == 300
        assert number.native_unit_of_measurement == "W"
        assert (number.native_min_value, number.native_max_value) == (100, 790)
        assert number.native_step == 100
        assert number.mode is NumberMode.BOX

    async def test_the_maximum_is_800_until_reported_then_reaches_the_state(
        self, hass: HomeAssistant
    ) -> None:
        coordinator, numbers, _ = await _platform(hass, max_w=None)
        state = hass.states.get(numbers[1].entity_id)
        assert state is not None and state.attributes["max"] == 800
        _apply(coordinator, {MAX_KEY: 790})
        await hass.async_block_till_done()
        state = hass.states.get(numbers[1].entity_id)
        assert state is not None and state.attributes["max"] == 790

    async def test_the_safety_ceiling_counts_when_it_is_higher(
        self, hass: HomeAssistant
    ) -> None:
        coordinator, numbers, _ = await _platform(hass)
        _apply(coordinator, {SAFETY_KEY: 1200})
        assert numbers[1].native_max_value == 1200
        await numbers[1].async_set_native_value(1100.0)
        assert _sent(coordinator)["power_w"] == 1100

    @pytest.mark.parametrize("power_w", [0, 250, 1200])
    async def test_a_power_outside_the_steps_is_shown_as_reported(
        self, hass: HomeAssistant, power_w: int
    ) -> None:
        coordinator, numbers, _ = await _platform(hass)
        tasks = [
            {**task, "power_w": power_w} if task["slot"] == 1 else task
            for task in coordinator.data["scheduled_tasks"]
        ]
        _apply(coordinator, {"scheduled_tasks": tasks})
        await hass.async_block_till_done()
        state = hass.states.get(numbers[1].entity_id)
        assert state is not None and float(state.state) == power_w

    @pytest.mark.parametrize("role", ["secondary", None])
    async def test_the_numbers_wait_for_the_main_role(
        self, hass: HomeAssistant, role: str | None
    ) -> None:
        coordinator, numbers, _ = await _platform(hass, role=role)
        assert numbers == {}
        await _role(hass, coordinator, "main")
        assert set(numbers) == {1, 5}
        await _role(hass, coordinator, "secondary")
        assert numbers[1].available is False

    async def test_a_registered_number_comes_back_unavailable(
        self, hass: HomeAssistant
    ) -> None:
        _coordinator, numbers, _ = await _platform(hass, role=None, registered=(1,))
        assert set(numbers) == {1}
        assert numbers[1].available is False

    async def test_a_task_leaving_the_list_removes_only_its_number(
        self, hass: HomeAssistant
    ) -> None:
        coordinator, numbers, entry = await _platform(hass)
        registry = er.async_get(hass)
        # The task's switch belongs to the switch platform.
        switch = registry.async_get_or_create(
            "switch",
            DOMAIN,
            f"{coordinator.device_sn}_scheduled_task_1_discharge_enabled",
            config_entry=entry,
        )
        tasks = [t for t in coordinator.data["scheduled_tasks"] if t["slot"] != 1]
        _apply(coordinator, {"scheduled_tasks": tasks})
        await hass.async_block_till_done()
        assert registry.async_get(numbers[1].entity_id) is None
        assert registry.async_get(numbers[5].entity_id) is not None
        assert registry.async_get(switch.entity_id) is not None

    @pytest.mark.parametrize("prefix", ["BK31", "BK61", "BK12"])
    async def test_other_stream_models_get_none(
        self, hass: HomeAssistant, prefix: str
    ) -> None:
        _coordinator, numbers, _ = await _platform(hass, prefix=prefix)
        assert numbers == {}

    async def test_standard_mode_gets_none(self, hass: HomeAssistant) -> None:
        _coordinator, numbers, _ = await _platform(hass, mode=MODE_STANDARD)
        assert numbers == {}


class TestWrite:
    @pytest.mark.parametrize("power_w", [100, 700, 790])
    async def test_only_the_power_changes(
        self, hass: HomeAssistant, power_w: int
    ) -> None:
        coordinator, numbers, _ = await _platform(hass)
        await numbers[1].async_set_native_value(float(power_w))
        assert _sent(coordinator) == {**_listed(coordinator, 1), "power_w": power_w}
        assert _mock(coordinator).call_args.kwargs["label"] == (
            "stream_discharge_task_power"
        )

    @pytest.mark.parametrize("value", [50.0, 250.0, 300.5, 780.0, 800.0])
    async def test_a_value_between_the_steps_is_refused(
        self, hass: HomeAssistant, value: float
    ) -> None:
        coordinator, numbers, _ = await _platform(hass)
        with pytest.raises(HomeAssistantError) as err:
            await numbers[1].async_set_native_value(value)
        assert err.value.translation_key == "set_value_rejected"
        _mock(coordinator).assert_not_called()

    async def test_the_sent_power_holds_against_the_stale_report(
        self, hass: HomeAssistant
    ) -> None:
        coordinator, numbers, _ = await _platform(hass)
        now = time.monotonic()
        with patch(CLOCK, return_value=now):
            await numbers[1].async_set_native_value(500.0)
            _apply(coordinator, _report("main"))
            assert numbers[1].native_value == 500
        with patch(CLOCK, return_value=now + 6):
            assert numbers[1].native_value == 300

    async def test_a_run_out_task_is_refused(self, hass: HomeAssistant) -> None:
        coordinator, numbers, _ = await _platform(hass)
        with pytest.raises(HomeAssistantError) as err:
            await numbers[5].async_set_native_value(500.0)
        assert err.value.translation_key == "set_value_rejected"
        _mock(coordinator).assert_not_called()

    async def test_a_unit_that_is_not_main_refuses(self, hass: HomeAssistant) -> None:
        coordinator, numbers, _ = await _platform(hass)
        await _role(hass, coordinator, "secondary")
        with pytest.raises(HomeAssistantError) as err:
            await numbers[1].async_set_native_value(500.0)
        assert err.value.translation_key == "set_command_not_main_unit"
        _mock(coordinator).assert_not_called()

    async def test_a_failed_send_keeps_the_reported_power(
        self, hass: HomeAssistant
    ) -> None:
        coordinator, numbers, _ = await _platform(hass)
        _mock(coordinator).return_value = False
        with pytest.raises(HomeAssistantError) as err:
            await numbers[1].async_set_native_value(500.0)
        assert err.value.translation_key == "set_command_failed"
        assert numbers[1].native_value == 300
        # Nothing went out, so the next write must not carry the 500 W.
        _mock(coordinator).return_value = True
        await coordinator.async_set_stream_task_enabled(1, "discharge", False)
        assert _sent(coordinator)["power_w"] == 300

    @pytest.mark.parametrize(
        ("missing", "key"),
        [("task", "set_command_gone"), ("entry", "set_command_not_ready")],
    )
    async def test_a_missing_task_or_entry_is_named(
        self, hass: HomeAssistant, missing: str, key: str
    ) -> None:
        coordinator, numbers, _ = await _platform(hass)
        if missing == "task":
            coordinator.data["scheduled_tasks"] = []
        else:
            coordinator.data[STREAM_TASK_ECHO_KEY] = {}
        with pytest.raises(HomeAssistantError) as err:
            await numbers[1].async_set_native_value(500.0)
        assert err.value.translation_key == key


def _reported(
    coordinator: EcoFlowDeviceCoordinator, slot: int, kind: str, **changes: Any
) -> None:
    """Deliver a report in which one task has changed."""
    echoes = dict(coordinator.data[STREAM_TASK_ECHO_KEY])
    entry = build_stream_task_entry(bytes.fromhex(echoes[slot]), slot, kind, **changes)
    echoes[slot] = entry.hex()
    task = _decode_task(entry, None)
    assert task is not None
    tasks = [
        task if t["slot"] == slot else t for t in coordinator.data["scheduled_tasks"]
    ]
    _apply(coordinator, {"scheduled_tasks": tasks, STREAM_TASK_ECHO_KEY: echoes})


class TestPowerAndSwitchTogether:
    """Two writes to one task before the unit has reported the first (#864)."""

    async def test_a_switch_after_a_power_change_keeps_the_power(
        self, hass: HomeAssistant
    ) -> None:
        coordinator, numbers, _ = await _platform(hass)
        flipped = not _listed(coordinator, 1)["enabled"]
        await numbers[1].async_set_native_value(500.0)
        await coordinator.async_set_stream_task_enabled(1, "discharge", flipped)
        sent = _sent(coordinator)
        assert (sent["enabled"], sent["power_w"]) == (flipped, 500)

    async def test_a_power_change_after_a_switch_keeps_the_state(
        self, hass: HomeAssistant
    ) -> None:
        coordinator, numbers, _ = await _platform(hass)
        flipped = not _listed(coordinator, 1)["enabled"]
        await coordinator.async_set_stream_task_enabled(1, "discharge", flipped)
        await numbers[1].async_set_native_value(500.0)
        sent = _sent(coordinator)
        assert (sent["enabled"], sent["power_w"]) == (flipped, 500)

    async def test_three_writes_in_a_row_keep_the_last_of_each(
        self, hass: HomeAssistant
    ) -> None:
        coordinator, numbers, _ = await _platform(hass)
        flipped = not _listed(coordinator, 1)["enabled"]
        await numbers[1].async_set_native_value(500.0)
        await coordinator.async_set_stream_task_enabled(1, "discharge", flipped)
        await numbers[1].async_set_native_value(600.0)
        sent = _sent(coordinator)
        assert (sent["enabled"], sent["power_w"]) == (flipped, 600)

    async def test_the_same_report_again_does_not_end_the_carry(
        self, hass: HomeAssistant
    ) -> None:
        coordinator, numbers, _ = await _platform(hass)
        await numbers[1].async_set_native_value(500.0)
        _apply(coordinator, _report("main"))
        await coordinator.async_set_stream_task_enabled(1, "discharge", False)
        assert _sent(coordinator)["power_w"] == 500

    async def test_a_newer_report_wins_over_what_was_sent(
        self, hass: HomeAssistant
    ) -> None:
        coordinator, numbers, _ = await _platform(hass)
        await numbers[1].async_set_native_value(500.0)
        # The app set 200 W right after.
        _reported(coordinator, 1, "discharge", power_w=200)
        await coordinator.async_set_stream_task_enabled(1, "discharge", False)
        assert _sent(coordinator)["power_w"] == 200

    @pytest.mark.parametrize(("later", "power_w"), [(9, 500), (11, 300)])
    async def test_the_carry_ends_after_10_seconds(
        self, hass: HomeAssistant, later: int, power_w: int
    ) -> None:
        coordinator, numbers, _ = await _platform(hass)
        now = time.monotonic()
        with patch(CLOCK, return_value=now):
            await numbers[1].async_set_native_value(500.0)
        with patch(CLOCK, return_value=now + later):
            await coordinator.async_set_stream_task_enabled(1, "discharge", False)
        assert _sent(coordinator)["power_w"] == power_w

    async def test_another_task_does_not_get_the_carried_power(
        self, hass: HomeAssistant
    ) -> None:
        coordinator, numbers, _ = await _platform(hass)
        await numbers[1].async_set_native_value(500.0)
        await coordinator.async_set_stream_task_enabled(3, "charge", False)
        assert _sent(coordinator)["kind"] == "charge"
        with pytest.raises(DeviceValueNotReported):
            await coordinator.async_set_stream_task_power(3, 500)
