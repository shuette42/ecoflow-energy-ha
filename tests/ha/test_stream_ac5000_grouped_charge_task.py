"""A STREAM slot update keeps the linked units in its repeated charge blocks."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ecoflow_energy.const import DOMAIN
from custom_components.ecoflow_energy.coordinator import EcoFlowDeviceCoordinator
from custom_components.ecoflow_energy.ecoflow.proto_encoding import (
    encode_field_bytes,
    encode_field_varint,
    encode_varint,
)
from custom_components.ecoflow_energy.switch import EcoFlowStreamTaskSwitch

from .test_stream_ac5000_controls import _number, _sender, _sent, _walk
from .test_stream_ac5000_entities import ES22_DEVICE

UNIT_A = "ES21TEST00000001"
UNIT_B = "ES21TEST00000002"
SLOT = 1
DAY = 1037584
MEMBERS = ((UNIT_A, 95, 1500), (UNIT_B, 82, 1700))


def _readback(
    enabled: bool = False,
    members: tuple[tuple[str, int, int], ...] = MEMBERS,
    *,
    start: int = 1320,
    end: int = 360,
    repeat: int = 4,
    seq: int = 1,
) -> bytes:
    charge = encode_field_varint(1, 1)
    for serial, soc, power in members:
        block = encode_field_bytes(1, serial.encode()) + encode_field_varint(2, soc)
        if power:
            block += encode_field_varint(3, power)
        charge += encode_field_bytes(3, block)
    task = (
        encode_field_varint(1, 2)
        + encode_field_varint(2, SLOT)
        + (encode_field_varint(3, 1) if enabled else b"")
        + encode_field_varint(5, repeat)
        + (encode_field_varint(6, DAY) if repeat == 4 else b"")
        + encode_field_bytes(7, encode_varint((end << 16) | start))
        + encode_field_bytes(8, charge)
    )
    return _task_reply(encode_field_bytes(1, task), seq)


def _task_reply(tasks: bytes, seq: int) -> bytes:
    header = (
        encode_field_bytes(1, encode_field_bytes(40, tasks))
        + encode_field_varint(8, 254)
        + encode_field_varint(9, 39)
        + encode_field_varint(14, seq)
    )
    return encode_field_bytes(1, header)


def _apply(coordinator: EcoFlowDeviceCoordinator, payload: bytes) -> None:
    parsed = coordinator._parse_message("/thing/property/get_reply", payload)
    assert parsed is not None
    coordinator._apply_data(parsed)


def _pair(
    hass: HomeAssistant, entry: MockConfigEntry, payload: bytes
) -> tuple[EcoFlowDeviceCoordinator, EcoFlowDeviceCoordinator]:
    entry.add_to_hass(hass)
    lock = asyncio.Lock()
    first, second = (
        EcoFlowDeviceCoordinator(hass, entry, {**ES22_DEVICE, "sn": serial})
        for serial in (UNIT_A, UNIT_B)
    )
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
        unit.device_sn: unit for unit in (first, second)
    }
    for unit in (first, second):
        unit._stream_task_lock = lock
        _apply(unit, payload)
        unit.async_send_proto_set_command = AsyncMock(return_value=True)
    return first, second


def _write(coordinator: EcoFlowDeviceCoordinator) -> tuple[dict, list[dict]]:
    header, data = _sent(coordinator)
    assert (header["cmd_func"], header["cmd_id"]) == (254, 38)
    assert dict(_walk(data))[1] == 39
    container = dict(_walk(data))[39]
    assert isinstance(container, bytes)
    ((field, task),) = _walk(container)
    assert field == 1 and isinstance(task, bytes)
    fields = dict(_walk(task))
    charge = fields.pop(8)
    assert isinstance(charge, bytes)
    assert {n: v for n, v in _walk(charge) if n != 3} == {1: 1, 2: 0}
    members = [
        dict(_walk(v)) for n, v in _walk(charge) if n == 3 and isinstance(v, bytes)
    ]
    return fields, members


def _settings(members: tuple[tuple[str, int, int], ...]) -> list[dict]:
    return [{1: sn.encode(), 2: soc, 3: power} for sn, soc, power in members]


@pytest.mark.parametrize("enabled", [True, False])
async def test_switch_writes_one_update_with_both_members(
    hass: HomeAssistant, enhanced_config_entry: MockConfigEntry, enabled: bool
) -> None:
    first, second = _pair(hass, enhanced_config_entry, _readback(not enabled))
    switch = EcoFlowStreamTaskSwitch(first, SLOT, "charge")
    switch.async_write_ha_state = MagicMock()  # type: ignore[misc]

    if enabled:
        await switch.async_turn_on()
    else:
        await switch.async_turn_off()

    fields, members = _write(first)
    assert fields == {
        1: 2,
        2: SLOT,
        3: int(enabled),
        4: 0,
        5: 4,
        6: DAY,
        7: encode_varint((360 << 16) | 1320),
    }
    assert members == _settings(MEMBERS)
    assert first.data["scheduled_charge_power_w"] == 1500
    assert second.data["scheduled_charge_power_w"] == 1700
    _sender(second).assert_not_awaited()


@pytest.mark.parametrize("member", [0, 1])
async def test_number_preserves_the_other_units_power_and_soc(
    hass: HomeAssistant, enhanced_config_entry: MockConfigEntry, member: int
) -> None:
    pair = _pair(hass, enhanced_config_entry, _readback())
    unit = pair[member]
    await _number(unit, "scheduled_charge_power_w").async_set_native_value(1200)

    fields, blocks = _write(unit)
    assert fields == {
        1: 2,
        2: SLOT,
        3: 0,
        4: 0,
        5: 4,
        6: DAY,
        7: encode_varint((360 << 16) | 1320),
    }
    expected = list(MEMBERS)
    serial, soc, _power = expected[member]
    expected[member] = serial, soc, 1200
    assert blocks == _settings(tuple(expected))


async def test_peer_edit_waits_for_the_first_update_to_be_read_back(
    hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
) -> None:
    first, second = _pair(hass, enhanced_config_entry, _readback())
    publishing, finish = asyncio.Event(), asyncio.Event()

    async def hold_first_publish(*_args, **_kwargs) -> bool:
        publishing.set()
        await finish.wait()
        return True

    _sender(first).side_effect = hold_first_publish
    first_edit = asyncio.create_task(
        first.async_set_stream_ac5000_task_power("charge", 1200)
    )
    await publishing.wait()
    second_edit = asyncio.create_task(
        _number(second, "scheduled_charge_power_w").async_set_native_value(1400)
    )
    await asyncio.sleep(0)
    _sender(second).assert_not_awaited()
    finish.set()
    assert await first_edit
    with pytest.raises(HomeAssistantError) as err:
        await second_edit
    assert err.value.translation_key == "set_command_not_ready"
    _sender(second).assert_not_awaited()

    reported = ((UNIT_A, 95, 1200), MEMBERS[1])
    second._mqtt_client = MagicMock()

    def report_update(seq: int) -> bool:
        # A coincident second copy in this bundle must not replace the answer.
        reply = _readback(members=reported, seq=seq) + _readback(seq=seq + 1)
        hass.loop.call_soon_threadsafe(_apply, second, reply)
        return True

    second._mqtt_client.send_get_all.side_effect = report_update
    await _number(second, "scheduled_charge_power_w").async_set_native_value(1400)
    assert _write(second)[1] == _settings((reported[0], (UNIT_B, 82, 1400)))


async def test_an_uncorrelated_old_report_cannot_settle_a_grouped_write(
    hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
) -> None:
    first, second = _pair(hass, enhanced_config_entry, _readback())
    assert await first.async_set_stream_ac5000_task_power("charge", 1200)
    second._stream_charge_writes[SLOT] = replace(
        second._stream_charge_writes[SLOT], sent_at=0.0
    )
    second._mqtt_client = MagicMock()

    def report_old_copy(seq: int) -> bool:
        hass.loop.call_soon_threadsafe(_apply, second, _readback(seq=seq + 1))
        return True

    second._mqtt_client.send_get_all.side_effect = report_old_copy
    with (
        patch(
            "custom_components.ecoflow_energy.coordinator.set_commands."
            "STREAM_AC5000_TASK_ENABLED_HOLD_S",
            0.1,
        ),
        pytest.raises(HomeAssistantError) as err,
    ):
        await _number(second, "scheduled_charge_power_w").async_set_native_value(1400)
    assert err.value.translation_key == "set_command_not_ready"
    assert SLOT in second._stream_charge_writes
    _sender(second).assert_not_awaited()

    def report_current_schedule(seq: int) -> bool:
        hass.loop.call_soon_threadsafe(_apply, second, _readback(seq=seq))
        return True

    # A fresh answer to our own request can settle a write the device ignored.
    second._mqtt_client.send_get_all.side_effect = report_current_schedule
    await _number(second, "scheduled_charge_power_w").async_set_native_value(1400)
    assert _write(second)[1] == _settings((MEMBERS[0], (UNIT_B, 82, 1400)))


async def test_a_reply_that_lost_a_member_cannot_enable_a_single_member_write(
    hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
) -> None:
    first, second = _pair(hass, enhanced_config_entry, _readback())
    assert await first.async_set_stream_ac5000_task_power("charge", 1200)
    second._stream_charge_writes[SLOT] = replace(
        second._stream_charge_writes[SLOT], sent_at=0.0
    )
    second._mqtt_client = MagicMock()

    def report_reduced_schedule(seq: int) -> bool:
        reply = _readback(members=(MEMBERS[1],), seq=seq)
        hass.loop.call_soon_threadsafe(_apply, second, reply)
        return True

    second._mqtt_client.send_get_all.side_effect = report_reduced_schedule
    with pytest.raises(HomeAssistantError) as err:
        await _number(second, "scheduled_charge_power_w").async_set_native_value(1400)
    assert err.value.translation_key == "set_command_not_ready"
    assert SLOT in second._stream_charge_writes
    _sender(second).assert_not_awaited()


async def test_cached_peer_state_cannot_confirm_a_write_with_new_hours(
    hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
) -> None:
    first, second = _pair(hass, enhanced_config_entry, _readback(enabled=True))
    start, end = 1380, 420
    _apply(first, _readback(enabled=True, start=start, end=end))
    switch = EcoFlowStreamTaskSwitch(first, SLOT, "charge")
    switch.async_write_ha_state = MagicMock()  # type: ignore[misc]
    await switch.async_turn_on()
    second._mqtt_client = MagicMock()

    def report_current_schedule(seq: int) -> bool:
        reply = _readback(enabled=True, start=start, end=end, seq=seq)
        hass.loop.call_soon_threadsafe(_apply, second, reply)
        return True

    second._mqtt_client.send_get_all.side_effect = report_current_schedule
    await _number(second, "scheduled_charge_power_w").async_set_native_value(1400)
    fields, members = _write(second)
    assert fields[7] == encode_varint((end << 16) | start)
    assert members == _settings((MEMBERS[0], (UNIT_B, 82, 1400)))
    second._mqtt_client.send_get_all.assert_called_once()


@pytest.mark.parametrize("push_first", [False, True])
async def test_a_correlated_reply_is_kept_with_its_task_snapshot(
    hass: HomeAssistant, enhanced_config_entry: MockConfigEntry, push_first: bool
) -> None:
    first, second = _pair(hass, enhanced_config_entry, _readback())
    assert await first.async_set_stream_ac5000_task_power("charge", 1200)
    second._stream_charge_writes[SLOT] = replace(
        second._stream_charge_writes[SLOT], sent_at=0.0
    )
    client = MagicMock()
    second._mqtt_client = client
    reported = ((UNIT_A, 95, 1300), MEMBERS[1])
    start, end = 1380, 420

    def deliver_reports(seq: int) -> None:
        if push_first:
            _apply(second, _readback(members=((UNIT_A, 95, 1200), MEMBERS[1])))
        _apply(second, _readback(True, reported, start=start, end=end, seq=seq))
        if not push_first:
            _apply(second, _readback())
        second._apply_data({"batt_w": 100.0})

    def report_current_schedule(seq: int) -> bool:
        if client.send_get_all.call_count > 1:
            return False
        hass.loop.call_soon_threadsafe(deliver_reports, seq)
        return True

    client.send_get_all.side_effect = report_current_schedule
    await _number(second, "scheduled_charge_power_w").async_set_native_value(1400)
    client.send_get_all.assert_called_once()
    fields, members = _write(second)
    assert fields[3] == 1
    assert fields[7] == encode_varint((end << 16) | start)
    assert members == _settings((reported[0], (UNIT_B, 82, 1400)))


async def test_confirmed_deletion_allows_a_replacement_charge_task(
    hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
) -> None:
    first, _second = _pair(hass, enhanced_config_entry, _readback())
    number = _number(first, "scheduled_charge_power_w")
    await number.async_set_native_value(1200)
    _sender(first).reset_mock()
    first._stream_charge_writes[SLOT] = replace(
        first._stream_charge_writes[SLOT], sent_at=0.0
    )
    _apply(first, _readback(members=((UNIT_A, 95, 1200), MEMBERS[1])))
    _apply(first, _task_reply(b"", seq=1))
    first._mqtt_client = MagicMock()

    def report_empty_schedule(seq: int) -> bool:
        hass.loop.call_soon_threadsafe(_apply, first, _task_reply(b"", seq))
        return True

    first._mqtt_client.send_get_all.side_effect = report_empty_schedule
    await number.async_set_native_value(1400)
    first._mqtt_client.send_get_all.assert_called_once()
    assert SLOT not in first._stream_charge_writes
    fields, members = _write(first)
    assert fields[1] == 1  # Add, using the now-empty task list.
    assert members == _settings(((UNIT_A, 100, 1400),))


@pytest.mark.parametrize("members", [(MEMBERS[1],), (MEMBERS[0], MEMBERS[0])])
async def test_incomplete_or_foreign_task_cannot_be_rewritten(
    hass: HomeAssistant,
    enhanced_config_entry: MockConfigEntry,
    members: tuple[tuple[str, int, int], ...],
) -> None:
    first, second = _pair(hass, enhanced_config_entry, _readback(members=members))
    assert first.data["scheduled_charge_power_w"] is None
    switch = EcoFlowStreamTaskSwitch(first, SLOT, "charge")
    with pytest.raises(HomeAssistantError) as toggle:
        await switch.async_turn_on()
    assert toggle.value.translation_key == "set_command_not_ready"
    with pytest.raises(HomeAssistantError) as power:
        await _number(first, "scheduled_charge_power_w").async_set_native_value(1200)
    assert power.value.translation_key == "set_command_not_ready"
    _sender(first).assert_not_awaited()
    _sender(second).assert_not_awaited()


async def test_discharge_number_cannot_remove_a_grouped_whole_day_charge(
    hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
) -> None:
    first, _second = _pair(
        hass, enhanced_config_entry, _readback(start=0, end=1439, repeat=1)
    )
    with pytest.raises(HomeAssistantError) as err:
        await _number(first, "scheduled_discharge_power_w").async_set_native_value(500)
    assert err.value.translation_key == "set_command_schedule_conflict"
    _sender(first).assert_not_awaited()
