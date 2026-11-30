"""On/off switch per PowerPulse 1 schedule task on a PowerOcean (#789).

Reports are the reporter's real 209/2 frames: recording 1
(`r372_timer_task_731_20261112.json`, task 1 switched on) and recording 3
(`r372_timer_task_onoff_731_20261114.json`, task 2 switched off). The
recordings masked the wallbox serial as sixteen X; `_frame` swaps it for the
dummy PowerPulse 1 serial the coordinator holds after parsing. The switch
writes the app's `209/101` on the PowerOcean topic and returns only once the
wallbox's own list reports the new state.
"""

from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from custom_components.ecoflow_energy.const import (
    DOMAIN,
    WALLBOX_TASK_WRITE_WINDOW_S,
)
from custom_components.ecoflow_energy.coordinator import EcoFlowDeviceCoordinator
from custom_components.ecoflow_energy.coordinator.set_commands import (
    DeviceValueNotReported,
)
from custom_components.ecoflow_energy.ecoflow.energy_stream import (
    build_wallbox_timer_task_enable_payload,
)
from custom_components.ecoflow_energy.ecoflow.parsers.powerocean_proto import (
    ev_task_switchable_entry,
    remap_ev_timer_task_keys,
)
from custom_components.ecoflow_energy.ecoflow.proto.decoder import (
    decode_header_message,
)
from custom_components.ecoflow_energy.switch import (
    EcoFlowWallboxTaskSwitch,
)
from custom_components.ecoflow_energy.switch import (
    async_setup_entry as switch_setup,
)
from tests.ha.conftest import add_entities_collector
from tests.ha.test_powerpulse2_charge_action import _mqtt
from tests.ha.test_wallbox_powerpulse1_controls import (
    OTHER_PP1_SN,
    PP1_SN,
    PP2_SN,
    WINDOW,
    _ocean,
)

FIXTURES = Path(__file__).parent.parent / "fixtures" / "powerpulse"
FRAMES = {
    f["label"]: f
    for name in (
        "r372_timer_task_731_20261112.json",
        "r372_timer_task_onoff_731_20261114.json",
    )
    for f in json.loads((FIXTURES / name).read_text())["frames"]
}
MASK = "X" * 16
TASK_WINDOW = (
    "custom_components.ecoflow_energy.coordinator.set_commands."
    "WALLBOX_TASK_WRITE_WINDOW_S"
)
TASK_ON_1 = "daily_again"  # recording 1: task 1, field 3 = 1
TASK_OFF_2 = "report_after_enable_off"  # recording 3, #110: task 2, field 3 absent


def _frame(ocean: EcoFlowDeviceCoordinator, label: str) -> dict[str, Any]:
    """A recorded 209/2 as the coordinator parses it, the masked serial swapped."""
    topic = f"/app/user123/{ocean.device_sn}/thing/property"
    parsed = ocean._parse_message(topic, bytes.fromhex(FRAMES[label]["hex"]))
    assert parsed is not None
    assert parsed["_ev_task_sn"] == MASK
    parsed["_ev_task_sn"] = PP1_SN
    return parsed


def _flipped(parsed: dict[str, Any], index: int) -> dict[str, Any]:
    """The same report with task `index` in the opposite state: the store an
    earlier report would have left, so the real frame is the transition."""
    out = copy.deepcopy(parsed)
    for task in out["ev_scheduled_tasks"]:
        if task["task"] == index:
            task["enabled"] = not task["enabled"]
    return out


def _ocean_with(
    hass: HomeAssistant, parsed: dict[str, Any], wallbox: str = PP1_SN
) -> EcoFlowDeviceCoordinator:
    ocean = _ocean(hass)
    ocean.set_device_value("ev_charger_sn", wallbox)
    ocean._apply_data(parsed)
    return ocean


async def _switches(
    hass: HomeAssistant, ocean: EcoFlowDeviceCoordinator
) -> list[EcoFlowWallboxTaskSwitch]:
    entry = hass.config_entries.async_entries(DOMAIN)[-1]
    found: list[Any] = []
    await switch_setup(hass, entry, add_entities_collector(found))
    await hass.async_block_till_done()
    switches = [e for e in found if isinstance(e, EcoFlowWallboxTaskSwitch)]
    for number, switch in enumerate(switches):
        # The collector does not add the entity to a platform; a state write
        # after a confirmed write needs both.
        switch.hass = hass
        switch.entity_id = f"switch.wallbox_schedule_{number}"
    return switches


def _sent(ocean: EcoFlowDeviceCoordinator, index: int, enable: bool) -> None:
    """Exactly one publish, the builder's 209/101 for this task and target."""
    assert _mqtt(ocean).send_proto_set.call_count == 1
    sent = _mqtt(ocean).send_proto_set.call_args.args[0]
    (header,), _ = decode_header_message(sent)
    assert sent == build_wallbox_timer_task_enable_payload(
        PP1_SN, ocean.device_sn, task_index=index, enable=enable, seq=header["seq"]
    )


# --- creation ---


@pytest.mark.parametrize(
    ("label", "index", "on"), [(TASK_ON_1, 1, True), (TASK_OFF_2, 2, False)]
)
async def test_one_switch_per_reported_task_with_its_state(
    hass: HomeAssistant, label: str, index: int, on: bool
) -> None:
    """The task number comes from the report: 1 in one recording, 2 in the other.

    Mutation probe: hard-coding index 1 in `_wallbox_task_ids` fails the task 2
    case; reading `not enabled` in `is_on` fails both.
    """
    ocean = _ocean_with(hass, _frame(_ocean(hass), label))
    (switch,) = await _switches(hass, ocean)
    assert switch.unique_id == f"{ocean.device_sn}_ev_schedule_{index}_enabled"
    assert switch.translation_placeholders == {"index": str(index)}
    assert switch.entity_category is EntityCategory.CONFIG
    assert switch.is_on is on
    assert switch.available


async def test_no_switch_for_a_powerpulse2(hass: HomeAssistant) -> None:
    """Mutation probe: dropping the withheld check in `_wallbox_task_ids`."""
    ocean = _ocean_with(hass, _frame(_ocean(hass), TASK_ON_1), wallbox=PP2_SN)
    assert await _switches(hass, ocean) == []


async def test_no_switch_for_another_task_type(hass: HomeAssistant) -> None:
    """Mutation probe: dropping the type check in `_wallbox_task_ids`."""
    parsed = _frame(_ocean(hass), TASK_ON_1)
    parsed["_ev_task_types"] = {1: 2}
    ocean = _ocean_with(hass, parsed)
    assert await _switches(hass, ocean) == []


async def test_the_list_sensor_entry_is_unchanged(hass: HomeAssistant) -> None:
    """The private keys stay out of the list the sensor shows.

    Mutation probe: putting the type into `_ev_task_entry` adds a key.
    """
    parsed = _frame(_ocean(hass), TASK_OFF_2)
    (entry,) = parsed["ev_scheduled_tasks"]
    assert set(entry) == {
        "task",
        "enabled",
        "current_a",
        "window",
        "repeat",
        "weekdays",
    }
    assert parsed["_ev_task_types"] == {2: 1}


# --- writes ---


@pytest.mark.parametrize(
    ("label", "index", "enable"), [(TASK_ON_1, 1, True), (TASK_OFF_2, 2, False)]
)
async def test_a_write_returns_on_the_wallbox_list(
    hass: HomeAssistant, label: str, index: int, enable: bool
) -> None:
    """Sent once, confirmed only by the real report carrying the target.

    Mutation probe: confirming on `enabled is not target` in the resolver
    resolves on the stale store frame and the `not task.done()` check fails.
    """
    real = _frame(_ocean(hass), label)
    ocean = _ocean_with(hass, _flipped(real, index))
    (switch,) = await _switches(hass, ocean)
    assert switch.is_on is (not enable)
    task = asyncio.create_task(switch._send_command(enable))
    await asyncio.sleep(0.05)
    _sent(ocean, index, enable)
    ocean._apply_data(_flipped(real, index))
    await asyncio.sleep(0.05)
    assert not task.done()
    ocean._apply_data(real)
    await task
    assert switch.is_on is enable
    assert ocean._pending_write is None


async def test_no_report_inside_the_window_is_not_confirmed(
    hass: HomeAssistant,
) -> None:
    real = _frame(_ocean(hass), TASK_OFF_2)
    ocean = _ocean_with(hass, _flipped(real, 2))
    (switch,) = await _switches(hass, ocean)
    with patch(TASK_WINDOW, 0.05), pytest.raises(HomeAssistantError) as err:
        await switch._send_command(False)
    assert err.value.translation_key == "wallbox_not_confirmed"


async def test_a_list_of_another_wallbox_does_not_confirm(hass: HomeAssistant) -> None:
    """Mutation probe: tying `require` to `ev_charger_sn`, which a 209/2 does
    not carry, confirms nothing; with `require` dropped the other wallbox's
    list confirms."""
    real = _frame(_ocean(hass), TASK_OFF_2)
    ocean = _ocean_with(hass, _flipped(real, 2))
    (switch,) = await _switches(hass, ocean)
    with patch(TASK_WINDOW, 0.3):
        task = asyncio.create_task(switch._send_command(False))
        await asyncio.sleep(0.05)
        other = copy.deepcopy(real)
        other["_ev_task_sn"] = OTHER_PP1_SN
        ocean._apply_data(other)
        await asyncio.sleep(0.05)
        assert not task.done()
        with pytest.raises(HomeAssistantError):
            await task


async def test_a_task_gone_from_the_list_is_refused_unsent(hass: HomeAssistant) -> None:
    """Mutation probe: dropping the `missing` refusal publishes a write."""
    real = _frame(_ocean(hass), TASK_OFF_2)
    ocean = _ocean_with(hass, real)
    (switch,) = await _switches(hass, ocean)
    empty = copy.deepcopy(real)
    empty["ev_scheduled_tasks"] = []
    empty["_ev_task_types"] = {}
    ocean._apply_data(empty)
    assert not switch.available
    with pytest.raises(HomeAssistantError) as err:
        await switch._send_command(True)
    assert err.value.translation_key == "set_command_gone"
    assert _mqtt(ocean).send_proto_set.call_count == 0


async def test_the_reported_state_sends_nothing(hass: HomeAssistant) -> None:
    """Mutation probe: dropping the `unchanged` return publishes a write."""
    ocean = _ocean_with(hass, _frame(_ocean(hass), TASK_OFF_2))
    (switch,) = await _switches(hass, ocean)
    await switch._send_command(False)
    assert _mqtt(ocean).send_proto_set.call_count == 0


# --- safety: checks under the lock, owner, freshness, type, index ---


# What the coordinator raises for a refused schedule write; the switch turns
# `DeviceValueNotReported` into its own error.
REFUSED = (HomeAssistantError, DeviceValueNotReported)


def _apply_list(ocean: EcoFlowDeviceCoordinator, parsed: dict[str, Any]) -> None:
    """Apply a 209/2 as a later push: a fresh copy, so the store changes."""
    ocean._apply_data(copy.deepcopy(parsed))


async def test_an_enable_in_flight_refuses_an_off_the_list_still_shows(
    hass: HomeAssistant,
) -> None:
    """The list says off and an enable is waiting: off must not return quietly.

    Mutation probe: moving the `unchanged` return above the in-flight check
    lets the off return as done while the enable still arms the task.
    """
    real = _frame(_ocean(hass), TASK_OFF_2)
    ocean = _ocean_with(hass, real)
    (switch,) = await _switches(hass, ocean)
    with patch(TASK_WINDOW, 0.3):
        enable = asyncio.create_task(switch._send_command(True))
        await asyncio.sleep(0.05)
        with pytest.raises(HomeAssistantError) as err:
            await switch._send_command(False)
        assert err.value.translation_key == "accessory_write_in_progress"
        with pytest.raises(HomeAssistantError):
            await enable
    assert _mqtt(ocean).send_proto_set.call_count == 1


async def test_a_task_deleted_while_waiting_for_the_lock_is_not_sent(
    hass: HomeAssistant,
) -> None:
    """The task check runs under the lock, after the wait for it.

    Mutation probe: deleting the refusal call in `_async_powerglow_write`
    publishes the write for the deleted task.
    """
    real = _frame(_ocean(hass), TASK_OFF_2)
    ocean = _ocean_with(hass, _flipped(real, 2))
    (switch,) = await _switches(hass, ocean)
    await ocean._pending_write_lock.acquire()
    write = asyncio.create_task(switch._send_command(False))
    await asyncio.sleep(0.05)
    empty = copy.deepcopy(real)
    empty["ev_scheduled_tasks"] = []
    empty["_ev_task_types"] = {}
    _apply_list(ocean, empty)
    ocean._pending_write_lock.release()
    with pytest.raises(HomeAssistantError):
        await write
    assert _mqtt(ocean).send_proto_set.call_count == 0


async def test_a_list_of_another_wallbox_gives_no_switch_and_no_write(
    hass: HomeAssistant,
) -> None:
    """Mutation probe: dropping the owner comparison in
    `ev_task_switchable_entry` creates the switch and publishes."""
    other = _frame(_ocean(hass), TASK_OFF_2)
    other["_ev_task_sn"] = OTHER_PP1_SN
    ocean = _ocean_with(hass, _flipped(other, 2))
    assert await _switches(hass, ocean) == []
    with pytest.raises(REFUSED):
        await ocean.async_set_wallbox_schedule_task_enabled(2, False)
    assert _mqtt(ocean).send_proto_set.call_count == 0


async def test_a_wallbox_changed_to_a_powerpulse2_refuses_the_cached_list(
    hass: HomeAssistant,
) -> None:
    """Even a list naming the new PowerPulse 2 as its owner sends nothing.

    Mutation probe: dropping the PowerPulse 1 `validate` publishes.
    """
    real = _frame(_ocean(hass), TASK_OFF_2)
    ocean = _ocean_with(hass, _flipped(real, 2))
    (switch,) = await _switches(hass, ocean)
    ocean.set_device_value("ev_charger_sn", PP2_SN)
    ocean._apply_data({"ev_charger_sn": PP2_SN})
    pp2_list = _flipped(real, 2)
    pp2_list["_ev_task_sn"] = PP2_SN
    _apply_list(ocean, pp2_list)
    assert not switch.available
    with pytest.raises(REFUSED):
        await ocean.async_set_wallbox_schedule_task_enabled(2, False)
    assert _mqtt(ocean).send_proto_set.call_count == 0


def test_every_list_replaces_the_owner() -> None:
    """A list without a valid wallbox serial sets the owner to None.

    Mutation probe: setting `_ev_task_sn` only when `ev_sn` is a string keeps
    the earlier wallbox's serial next to these tasks.
    """
    task = {"task_index": 2, "type": 1}
    assert remap_ev_timer_task_keys({"ev_time_task_cfg": [task]})["_ev_task_sn"] is None
    short = {"ev_sn": "AC31", "ev_time_task_cfg": [task]}
    assert remap_ev_timer_task_keys(short)["_ev_task_sn"] is None


async def test_a_disconnect_withholds_the_switch_until_a_fresh_list(
    hass: HomeAssistant,
) -> None:
    """Mutation probe: removing the owner key from `CONNECTION_BOUND_KEYS`
    keeps the cached list switchable across the reconnect."""
    real = _frame(_ocean(hass), TASK_OFF_2)
    ocean = _ocean_with(hass, _flipped(real, 2))
    (switch,) = await _switches(hass, ocean)
    assert switch.available
    ocean._drop_connection_bound_values()
    assert not switch.available
    with pytest.raises(REFUSED):
        await ocean.async_set_wallbox_schedule_task_enabled(2, False)
    assert _mqtt(ocean).send_proto_set.call_count == 0
    _apply_list(ocean, real)
    assert switch.available


async def test_an_index_reused_for_another_type_is_unavailable_and_unconfirmed(
    hass: HomeAssistant,
) -> None:
    """Mutation probe: dropping the type check in `ev_task_switchable_entry`
    keeps the switch available and lets the type 2 entry confirm."""
    real = _frame(_ocean(hass), TASK_OFF_2)
    ocean = _ocean_with(hass, _flipped(real, 2))
    (switch,) = await _switches(hass, ocean)
    retyped = copy.deepcopy(real)
    retyped["_ev_task_types"] = {2: 2}
    with patch(TASK_WINDOW, 0.3):
        write = asyncio.create_task(switch._send_command(False))
        await asyncio.sleep(0.05)
        _apply_list(ocean, retyped)
        await asyncio.sleep(0.05)
        assert not write.done()
        assert not switch.available
        assert switch.is_on is None
        with pytest.raises(HomeAssistantError):
            await write


def test_duplicate_and_invalid_indexes_are_not_switchable() -> None:
    """Mutation probe: dropping the `indexes.count(...) == 1` condition keeps
    the duplicated index's type, and dropping `index >= 1` keeps index 0."""
    raw = {
        "ev_sn": PP1_SN,
        "ev_time_task_cfg": [
            {"task_index": 2, "type": 1},
            {"task_index": 2, "type": 1, "is_enable": True},
            {"task_index": 0, "type": 1},
            {"task_index": 3, "type": 1},
        ],
    }
    parsed = remap_ev_timer_task_keys(raw)
    assert parsed["_ev_task_types"] == {2: None, 3: 1}
    assert ev_task_switchable_entry(parsed, 2, PP1_SN) is None
    assert ev_task_switchable_entry(parsed, 3, PP1_SN) is not None
    assert ev_task_switchable_entry(parsed, True, PP1_SN) is None


async def test_a_bool_task_index_is_refused(hass: HomeAssistant) -> None:
    """Mutation probe: `isinstance(task_index, int)` lets True through as 1."""
    ocean = _ocean_with(hass, _frame(_ocean(hass), TASK_ON_1))
    with pytest.raises(ValueError):
        await ocean.async_set_wallbox_schedule_task_enabled(True, False)
    assert _mqtt(ocean).send_proto_set.call_count == 0


async def test_the_schedule_write_waits_on_its_own_deadline(
    hass: HomeAssistant,
) -> None:
    """The list that confirmed the recorded disable came 187.7 s later.

    Mutation probe: waiting on `POWERGLOW_WRITE_WINDOW_S` for a schedule write
    times out here before the list arrives.
    """
    assert WALLBOX_TASK_WRITE_WINDOW_S > 187.7
    real = _frame(_ocean(hass), TASK_OFF_2)
    ocean = _ocean_with(hass, _flipped(real, 2))
    (switch,) = await _switches(hass, ocean)
    with patch(WINDOW, 0.01), patch(TASK_WINDOW, 1.0):
        write = asyncio.create_task(switch._send_command(False))
        await asyncio.sleep(0.1)
        _apply_list(ocean, real)
        await write
    assert switch.is_on is False
