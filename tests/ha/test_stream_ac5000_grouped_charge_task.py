"""A STREAM slot update keeps the linked units in its repeated charge blocks."""

from __future__ import annotations

import asyncio
import struct
from collections.abc import Callable
from dataclasses import replace
from threading import Event
from unittest.mock import AsyncMock, MagicMock, patch

import paho.mqtt.client as mqtt
import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from paho.mqtt.client import MQTT_ERR_NO_CONN, MQTT_ERR_QUEUE_SIZE, MQTT_ERR_SUCCESS
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ecoflow_energy.const import DOMAIN
from custom_components.ecoflow_energy.coordinator import EcoFlowDeviceCoordinator
from custom_components.ecoflow_energy.ecoflow.cloud_mqtt import EcoFlowMQTTClient
from custom_components.ecoflow_energy.ecoflow.proto_encoding import (
    encode_field_bytes,
    encode_field_varint,
    encode_varint,
)
from custom_components.ecoflow_energy.switch import EcoFlowStreamTaskSwitch

from .test_stream_ac5000_controls import _number, _pdata_of, _sender, _sent, _walk
from .test_stream_ac5000_entities import ES22_DEVICE

UNIT_A = "ES21TEST00000001"
UNIT_B = "ES21TEST00000002"
UNIT_C = "ES21TEST00000003"
SLOT = 1
DAY = 1037584
MEMBERS = ((UNIT_A, 95, 1500), (UNIT_B, 82, 1700))


def _readback(
    enabled: bool = False,
    members: tuple[tuple[str, int | None, int], ...] = MEMBERS,
    *,
    start: int = 1320,
    end: int = 360,
    repeat: int = 4,
    seq: int = 1,
    slot: int | None = SLOT,
    discharge_slot: int | None = None,
    source_field: bytes = encode_field_varint(1, 1),
) -> bytes:
    charge = source_field
    for serial, soc, power in members:
        block = encode_field_bytes(1, serial.encode())
        if soc is not None:
            block += encode_field_varint(2, soc)
        if power:
            block += encode_field_varint(3, power)
        charge += encode_field_bytes(3, block)
    task = (
        encode_field_varint(1, 2)
        + (encode_field_varint(2, slot) if slot is not None else b"")
        + (encode_field_varint(3, 1) if enabled else b"")
        + encode_field_varint(5, repeat)
        + (encode_field_varint(6, DAY) if repeat == 4 else b"")
        + encode_field_bytes(7, encode_varint((end << 16) | start))
        + encode_field_bytes(8, charge)
    )
    tasks = encode_field_bytes(1, task)
    if discharge_slot is not None:
        tasks += _discharge_task(discharge_slot)
    return _task_reply(tasks, seq)


def _discharge_task(slot: int, repeat: int = 1) -> bytes:
    return encode_field_bytes(
        1,
        encode_field_varint(1, 2)
        + encode_field_varint(2, slot)
        + encode_field_varint(3, 1)
        + encode_field_varint(5, repeat)
        + encode_field_bytes(7, encode_varint(1439 << 16))
        + encode_field_bytes(9, encode_field_varint(1, 600)),
    )


def _task_reply(tasks: bytes, seq: int) -> bytes:
    header = (
        encode_field_bytes(1, encode_field_bytes(40, tasks))
        + encode_field_varint(8, 254)
        + encode_field_varint(9, 39)
        + encode_field_varint(14, seq)
    )
    return encode_field_bytes(1, header)


def _apply(
    coordinator: EcoFlowDeviceCoordinator,
    payload: bytes,
    topic: str = "/thing/property/get_reply",
) -> None:
    parsed = coordinator._parse_message(topic, payload)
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
        sender = AsyncMock(return_value=True)
        unit.async_send_proto_set_command = sender
        unit._async_publish_proto_set_command = sender
    return first, second


def _task_set_fields(data: bytes) -> dict:
    assert dict(_walk(data))[1] == 39
    container = dict(_walk(data))[39]
    assert isinstance(container, bytes)
    ((field, task),) = _walk(container)
    assert field == 1 and isinstance(task, bytes)
    return dict(_walk(task))


def _write(coordinator: EcoFlowDeviceCoordinator) -> tuple[dict, list[dict]]:
    header, data = _sent(coordinator)
    assert (header["cmd_func"], header["cmd_id"]) == (254, 38)
    fields = _task_set_fields(data)
    charge = fields.pop(8)
    assert isinstance(charge, bytes)
    assert {n: v for n, v in _walk(charge) if n != 3} == {1: 1, 2: 0}
    members = [
        dict(_walk(v)) for n, v in _walk(charge) if n == 3 and isinstance(v, bytes)
    ]
    return fields, members


def _settings(members: tuple[tuple[str, int, int], ...]) -> list[dict]:
    return [{1: sn.encode(), 2: soc, 3: power} for sn, soc, power in members]


def _get_reports(
    coordinator: EcoFlowDeviceCoordinator, response: Callable[[int], bytes]
) -> MagicMock:
    client = MagicMock()
    coordinator._mqtt_client = client

    def send(seq: int) -> bool:
        coordinator.hass.loop.call_soon_threadsafe(_apply, coordinator, response(seq))
        return True

    client.send_get_all.side_effect = send
    return client


def _age_write(*coordinators: EcoFlowDeviceCoordinator, slot: int = SLOT) -> None:
    first, *peers = coordinators
    write = first._stream_charge_writes[slot]
    aged = replace(write, sent_at=0.0)
    first._stream_charge_writes[slot] = aged
    for peer in peers:
        assert peer._stream_charge_writes[slot] is write
        peer._stream_charge_writes[slot] = aged


def _task_blocks(report: bytes) -> bytes:
    header = dict(_walk(report))[1]
    pdata = dict(_walk(header))[1]
    return dict(_walk(pdata))[40]


def _assert_discharge(fields: dict, operation: int, slot: int, power: int) -> None:
    assert fields == {
        1: operation,
        2: slot,
        3: 1,
        4: 0,
        5: 1,
        7: encode_varint(1439 << 16),
        9: encode_field_varint(1, power),
    }


@pytest.mark.parametrize("existing_discharge", [False, True])
async def test_whole_day_group_replaced_with_local_task_allows_discharge_edit(
    hass: HomeAssistant,
    enhanced_config_entry: MockConfigEntry,
    existing_discharge: bool,
) -> None:
    first, second = _pair(
        hass, enhanced_config_entry, _readback(start=0, end=1439, repeat=1)
    )
    assert await first.async_set_stream_ac5000_task_power("charge", 1200)
    _age_write(first, second)
    _sender(first).reset_mock()
    discharge_slot = SLOT + 1

    def replacement(seq: int) -> bytes:
        removed = any(
            call.kwargs["label"] == "stream_ac5000_charge_task_remove"
            for call in _sender(first).await_args_list
        )
        if removed:
            return _task_reply(
                _discharge_task(discharge_slot) if existing_discharge else b"", seq
            )
        return _readback(
            members=((UNIT_A, 95, 1200),),
            start=0,
            end=1439,
            repeat=1,
            seq=seq,
            discharge_slot=discharge_slot if existing_discharge else None,
        )

    _apply(first, replacement(1))
    client = _get_reports(first, replacement)
    number = _number(first, "scheduled_discharge_power_w")
    with pytest.raises(HomeAssistantError) as err:
        await number.async_set_native_value(500)
    assert err.value.translation_key == "set_command_not_ready"
    _sender(first).assert_not_awaited()
    client.send_get_all.assert_called_once()

    await number.async_set_native_value(500)
    removed, written = _sender(first).await_args_list
    removal = _task_set_fields(_pdata_of(removed))
    assert (removal[1], removal[2]) == (3, SLOT)
    charge = dict(_walk(removal[8]))
    assert dict(_walk(charge[3])) == {1: UNIT_A.encode(), 2: 100, 3: 0}
    assert client.send_get_all.call_count >= 2
    _assert_discharge(
        _task_set_fields(_pdata_of(written)),
        2 if existing_discharge else 1,
        discharge_slot,
        500,
    )


async def test_complete_empty_reply_invalidates_two_slots_before_the_peer_edits(
    hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
) -> None:
    second_slot = SLOT + 1

    def two_slots(enabled: bool) -> bytes:
        blocks = _task_blocks(_readback(enabled))
        blocks += _task_blocks(_readback(enabled, slot=second_slot))
        return _task_reply(blocks, 1)

    first, second = _pair(hass, enhanced_config_entry, two_slots(False))
    for slot in (SLOT, second_slot):
        assert await first.async_set_stream_ac5000_task_enabled(slot, "charge", True)
        _age_write(first, second, slot=slot)
    _apply(second, two_slots(True))

    _sender(first).return_value = False
    first_client = _get_reports(first, lambda seq: _task_reply(b"", seq))
    assert not await first.async_set_stream_ac5000_task_power("charge", 1500)
    first_client.send_get_all.assert_called_once()

    replacement = False

    def reply(seq: int) -> bytes:
        return (
            _readback(
                True,
                ((UNIT_A, 91, 1100), (UNIT_B, 79, 1600)),
                seq=seq,
                slot=second_slot,
            )
            if replacement
            else _task_reply(b"", seq)
        )

    peer = _get_reports(second, reply)
    switch = EcoFlowStreamTaskSwitch(second, second_slot, "charge")
    switch.async_write_ha_state = MagicMock()  # type: ignore[misc]
    with pytest.raises(HomeAssistantError) as err:
        await switch.async_turn_off()
    assert err.value.translation_key == "set_command_gone"
    _sender(second).assert_not_awaited()
    peer.send_get_all.assert_called_once()

    # Even if the removed snapshot reappears, read the newly created task.
    _apply(second, two_slots(True))
    replacement = True
    with pytest.raises(HomeAssistantError):
        await switch.async_turn_off()
    _sender(second).assert_not_awaited()
    await switch.async_turn_off()
    fields, members = _write(second)
    assert (fields[1], fields[2], fields[3]) == (2, second_slot, 0)
    assert members == _settings(((UNIT_A, 91, 1100), (UNIT_B, 79, 1600)))
    assert peer.send_get_all.call_count == 3


async def test_replacement_requires_a_fresh_list_from_the_new_members_coordinator(
    hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
) -> None:
    first, second = _pair(hass, enhanced_config_entry, _readback())
    third = EcoFlowDeviceCoordinator(
        hass,
        enhanced_config_entry,
        {**ES22_DEVICE, "sn": UNIT_C},
        stream_task_lock=second._stream_task_lock,
    )
    hass.data[DOMAIN][enhanced_config_entry.entry_id][third.device_sn] = third
    third_sender = AsyncMock(return_value=True)
    third.async_send_proto_set_command = third_sender
    third._async_publish_proto_set_command = third_sender
    _apply(third, _readback(members=((UNIT_C, 88, 600),)))
    assert await first.async_set_stream_ac5000_task_power("charge", 1200)
    _age_write(first, second)
    replacement = (MEMBERS[1], (UNIT_C, 88, 600))

    def reply(seq: int) -> bytes:
        return _readback(members=replacement, seq=seq)

    _get_reports(second, reply)
    with pytest.raises(HomeAssistantError) as err:
        await _number(second, "scheduled_charge_power_w").async_set_native_value(1400)
    assert err.value.translation_key == "set_command_not_ready"
    _sender(second).assert_not_awaited()

    client = _get_reports(third, reply)
    await _number(third, "scheduled_charge_power_w").async_set_native_value(650)
    client.send_get_all.assert_called_once()
    fields, members = _write(third)
    assert (fields[1], fields[2]) == (2, SLOT)
    assert members == _settings((MEMBERS[1], (UNIT_C, 88, 650)))


async def test_new_member_with_its_own_guard_revalidates_the_replacement(
    hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
) -> None:
    first, second = _pair(hass, enhanced_config_entry, _readback())
    third = EcoFlowDeviceCoordinator(
        hass,
        enhanced_config_entry,
        {**ES22_DEVICE, "sn": UNIT_C},
        stream_task_lock=second._stream_task_lock,
    )
    hass.data[DOMAIN][enhanced_config_entry.entry_id][third.device_sn] = third
    third_sender = AsyncMock(return_value=True)
    third.async_send_proto_set_command = third_sender
    third._async_publish_proto_set_command = third_sender
    assert await first.async_set_stream_ac5000_task_power("charge", 1200)
    _age_write(first, second)

    previous_members = ((UNIT_C, 88, 600), ("ES21TEST00000004", 93, 700))
    _apply(third, _readback(members=previous_members))
    assert await third.async_set_stream_ac5000_task_power("charge", 625)
    _sender(third).reset_mock()
    _apply(third, _readback(members=((UNIT_C, 88, 625), previous_members[1])))

    replacement = (MEMBERS[1], (UNIT_C, 88, 625))
    _get_reports(second, lambda seq: _readback(members=replacement, seq=seq))
    with pytest.raises(HomeAssistantError) as err:
        await _number(second, "scheduled_charge_power_w").async_set_native_value(1400)
    assert err.value.translation_key == "set_command_not_ready"
    _sender(second).assert_not_awaited()

    client = _get_reports(third, lambda seq: _readback(members=replacement, seq=seq))
    number = _number(third, "scheduled_charge_power_w")
    # Keep C's newer guard until its stale window ends, without using its
    # matching cached report to authorize a write to its former group.
    _age_write(third)
    with pytest.raises(HomeAssistantError) as err:
        await number.async_set_native_value(650)
    assert err.value.translation_key == "set_command_not_ready"
    _sender(third).assert_not_awaited()
    client.send_get_all.assert_called_once()

    await number.async_set_native_value(650)
    assert client.send_get_all.call_count == 2
    assert _write(third)[1] == _settings((MEMBERS[1], (UNIT_C, 88, 650)))


async def test_add_from_a_full_empty_reply_cannot_reuse_a_slot_with_a_queued_set(
    hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
) -> None:
    blocks = _task_blocks(_readback(slot=SLOT + 1)) + _task_blocks(_readback())
    first, second = _pair(hass, enhanced_config_entry, _task_reply(blocks, 1))
    assert await first.async_set_stream_ac5000_task_enabled(SLOT + 1, "charge", True)
    _age_write(first, second, slot=SLOT + 1)

    pending = True

    async def publish_and_time_out(
        _payload: bytes, *, label: str, on_queued: Callable[[Callable[[], bool]], None]
    ) -> bool:
        on_queued(lambda: pending)
        return False

    _sender(first).reset_mock()
    _sender(first).side_effect = publish_and_time_out
    assert not await first.async_set_stream_ac5000_task_enabled(SLOT, "charge", True)
    assert _write(first)[0][2] == SLOT
    _age_write(first, second)

    _apply(second, _task_reply(b"", 1))
    client = _get_reports(second, lambda seq: _task_reply(b"", seq))
    number = _number(second, "scheduled_charge_power_w")
    with pytest.raises(HomeAssistantError) as err:
        await number.async_set_native_value(1400)
    assert err.value.translation_key == "set_command_not_ready"
    _sender(second).assert_not_awaited()

    pending = False
    publication = second._stream_charge_writes[SLOT].unsettled_publish
    assert publication is not None
    publication.settled_at = 0.0
    await number.async_set_native_value(1400)
    assert client.send_get_all.call_count == 2
    fields, members = _write(second)
    assert (fields[1], fields[2]) == (1, SLOT)
    assert members == _settings(((UNIT_B, 100, 1400),))


async def test_charge_is_preserved_if_another_queued_set_would_block_discharge_add(
    hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
) -> None:
    first, second = _pair(hass, enhanced_config_entry, _readback())
    pending = True

    async def publish_and_time_out(
        _payload: bytes, *, label: str, on_queued: Callable[[Callable[[], bool]], None]
    ) -> bool:
        on_queued(lambda: pending)
        return False

    _sender(first).side_effect = publish_and_time_out
    assert not await first.async_set_stream_ac5000_task_enabled(SLOT, "charge", True)
    local_slot = SLOT + 1

    def reply(seq: int) -> bytes:
        if _sender(second).await_count:
            return _task_reply(b"", seq)
        return _readback(
            members=(MEMBERS[1],),
            start=0,
            end=1439,
            repeat=1,
            seq=seq,
            slot=local_slot,
        )

    _apply(second, reply(1))
    client = _get_reports(second, reply)
    number = _number(second, "scheduled_discharge_power_w")
    with pytest.raises(HomeAssistantError) as err:
        await number.async_set_native_value(500)
    assert err.value.translation_key == "set_command_not_ready"
    _sender(second).assert_not_awaited()
    client.send_get_all.assert_called_once()

    pending = False
    publication = second._stream_charge_writes[SLOT].unsettled_publish
    assert publication is not None
    publication.settled_at = 0.0
    await number.async_set_native_value(500)
    assert client.send_get_all.call_count == 3
    removed, added = (
        _task_set_fields(_pdata_of(call)) for call in _sender(second).await_args_list
    )
    assert (removed[1], removed[2]) == (3, local_slot)
    _assert_discharge(added, 1, local_slot + 1, 500)


async def test_malformed_nonempty_reply_cannot_authorize_discharge_until_valid_readback(
    hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
) -> None:
    first, second = _pair(
        hass, enhanced_config_entry, _readback(start=0, end=1439, repeat=1)
    )
    assert await first.async_set_stream_ac5000_task_power("charge", 1200)
    _age_write(first, second)
    _apply(second, _task_reply(b"", 1))
    valid = False

    def reply(seq: int) -> bytes:
        return _task_reply(b"" if valid else encode_field_varint(1, 1), seq)

    client = _get_reports(second, reply)
    number = _number(second, "scheduled_discharge_power_w")
    # The malformed reply cannot complete the receiver's wait for a usable list.
    with (
        patch(
            "custom_components.ecoflow_energy.coordinator.set_commands.STREAM_AC5000_TASK_ENABLED_HOLD_S",
            0.01,
        ),
        pytest.raises(HomeAssistantError) as err,
    ):
        await number.async_set_native_value(500)
    assert err.value.translation_key == "set_command_not_ready"
    _sender(second).assert_not_awaited()

    valid = True
    _apply(second, _task_reply(b"", 1))
    await number.async_set_native_value(500)
    assert client.send_get_all.call_count == 2
    _assert_discharge(
        _task_set_fields(_pdata_of(_sender(second).await_args)), 1, SLOT, 500
    )


async def test_corrupt_member_cannot_be_sent_as_a_singleton_then_recovers(
    hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
) -> None:
    local = (
        encode_field_bytes(1, UNIT_A.encode())
        + encode_field_varint(2, 95)
        + encode_field_varint(3, 1500)
    )
    charge = (
        encode_field_varint(1, 1)
        + encode_field_bytes(3, local)
        + encode_field_varint(3, 1)
    )
    task = (
        encode_field_varint(1, 2)
        + encode_field_varint(2, SLOT)
        + encode_field_varint(5, 1)
        + encode_field_bytes(7, encode_varint(1439 << 16))
        + encode_field_bytes(8, charge)
    )
    first, _ = _pair(
        hass, enhanced_config_entry, _task_reply(encode_field_bytes(1, task), 1)
    )
    number = _number(first, "scheduled_charge_power_w")
    with pytest.raises(HomeAssistantError) as err:
        await number.async_set_native_value(1200)
    assert err.value.translation_key == "set_command_not_ready"
    _sender(first).assert_not_awaited()

    _apply(first, _readback(start=0, end=1439, repeat=1))
    await number.async_set_native_value(1200)
    fields, members = _write(first)
    assert (fields[1], fields[2]) == (2, SLOT)
    assert members == _settings(((UNIT_A, 95, 1200), MEMBERS[1]))


async def test_wrong_wire_charge_source_blocks_group_toggle_until_a_valid_report(
    hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
) -> None:
    first, _ = _pair(
        hass,
        enhanced_config_entry,
        _readback(source_field=encode_field_bytes(1, b"\x01")),
    )
    switch = EcoFlowStreamTaskSwitch(first, SLOT, "charge")
    switch.async_write_ha_state = MagicMock()  # type: ignore[misc]
    with pytest.raises(HomeAssistantError) as err:
        await switch.async_turn_on()
    assert err.value.translation_key == "set_value_rejected"
    _sender(first).assert_not_awaited()

    _apply(first, _readback())
    await switch.async_turn_on()
    fields, members = _write(first)
    assert (fields[1], fields[2], fields[3], fields[5], fields[7]) == (
        2,
        SLOT,
        1,
        4,
        encode_varint((360 << 16) | 1320),
    )
    assert members == _settings(MEMBERS)


async def _prepare_charge_removal(
    hass: HomeAssistant, entry: MockConfigEntry
) -> tuple[EcoFlowDeviceCoordinator, EcoFlowDeviceCoordinator, MagicMock]:
    first, second = _pair(hass, entry, _readback(start=0, end=1439, repeat=1))
    assert await first.async_set_stream_ac5000_task_power("charge", 1200)
    _age_write(first, second)
    member = MEMBERS[0]

    def local_charge(seq: int) -> bytes:
        return _readback(members=(member,), start=0, end=1439, repeat=1, seq=seq)

    client = _get_reports(first, local_charge)
    number = _number(first, "scheduled_charge_power_w")
    with pytest.raises(HomeAssistantError) as err:
        await number.async_set_native_value(1450)
    assert err.value.translation_key == "set_command_not_ready"
    await number.async_set_native_value(1450)
    member = (UNIT_A, 95, 1450)
    _apply(first, local_charge(1))
    _sender(first).reset_mock()
    return first, second, client


def _acknowledge(paho: mqtt.Client, mid: int) -> None:
    paho._in_packet["remaining_length"] = 2
    paho._in_packet["packet"] = bytearray(struct.pack("!H", mid))
    assert paho._handle_pubackcomp("PUBACK") == MQTT_ERR_SUCCESS


@pytest.mark.parametrize("disconnected", [False, True], ids=["ack-timeout", "no-conn"])
async def test_unsettled_remove_blocks_a_regrouped_peers_write_until_puback(
    hass: HomeAssistant, enhanced_config_entry: MockConfigEntry, disconnected: bool
) -> None:
    first, second, first_reports = await _prepare_charge_removal(
        hass, enhanced_config_entry
    )
    broker = EcoFlowMQTTClient(
        "account", "password", UNIT_A, MagicMock(), user_id="uid"
    )
    paho = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    broker.client, broker.connected = paho, True
    first._mqtt_client = broker
    _sender(
        first
    ).side_effect = EcoFlowDeviceCoordinator._async_publish_proto_set_command.__get__(
        first
    )
    filler_mid = None
    if not disconnected:
        paho.max_inflight_messages_set(1)
        with patch.object(paho, "_send_publish", return_value=MQTT_ERR_SUCCESS):
            filler_mid = paho.publish("/test/filler", b"test", qos=1).mid

    with (
        patch.object(
            broker, "send_get_all", side_effect=first_reports.send_get_all.side_effect
        ),
        patch.object(paho, "is_connected", return_value=True),
        patch(
            "custom_components.ecoflow_energy.ecoflow.cloud_mqtt.PUBLISH_ACK_TIMEOUT_S",
            0.001,
        ),
    ):
        assert not await first.async_set_stream_ac5000_task_power("discharge", 500)
    (remove,) = _sender(first).await_args_list
    removal = _task_set_fields(_pdata_of(remove))
    assert (removal[1], removal[2]) == (3, SLOT)
    (pending,) = (
        message for mid, message in paho._out_messages.items() if mid != filler_mid
    )
    assert pending.payload == remove.args[0]
    assert pending.info.rc == (MQTT_ERR_NO_CONN if disconnected else MQTT_ERR_SUCCESS)

    # A peer knows the group again, but the earlier REMOVE can still reach it.
    regrouped = ((UNIT_A, 93, 1300), MEMBERS[1])

    def report(seq: int) -> bytes:
        return _readback(members=regrouped, start=0, end=1439, repeat=1, seq=seq)

    _apply(second, report(1))
    peer = _get_reports(second, report)
    number = _number(second, "scheduled_charge_power_w")
    with pytest.raises(HomeAssistantError) as err:
        await number.async_set_native_value(1600)
    assert err.value.translation_key == "set_command_not_ready"
    _sender(second).assert_not_awaited()

    with patch.object(
        paho, "_send_publish", return_value=MQTT_ERR_SUCCESS
    ) as socket_send:
        if filler_mid is None:
            paho._in_packet["remaining_length"] = 2
            paho._in_packet["packet"] = bytearray(2)
            assert paho._handle_connack() == MQTT_ERR_SUCCESS
        else:
            _acknowledge(paho, filler_mid)
        assert any(
            call.args[2] == pending.payload for call in socket_send.call_args_list
        )
        with pytest.raises(HomeAssistantError) as err:
            await number.async_set_native_value(1600)
        assert err.value.translation_key == "set_command_not_ready"
        _sender(second).assert_not_awaited()
        _acknowledge(paho, pending.mid)
    assert not paho._out_messages

    # The app's replacement remains; the complete reply can now authorize it.
    peer.send_get_all.reset_mock()
    with patch(
        "custom_components.ecoflow_energy.coordinator.set_commands.STREAM_AC5000_TASK_ENABLED_HOLD_S",
        0.05,
    ):
        await number.async_set_native_value(1600)
    assert peer.send_get_all.called
    fields, members = _write(second)
    assert (fields[1], fields[2], fields[5], fields[7]) == (
        2,
        SLOT,
        1,
        encode_varint(1439 << 16),
    )
    assert members == _settings((regrouped[0], (UNIT_B, 82, 1600)))


@pytest.mark.parametrize("removed", [False, True], ids=["retained", "removed"])
async def test_cancelled_remove_blocks_the_next_edit_until_publication_finishes(
    hass: HomeAssistant, enhanced_config_entry: MockConfigEntry, removed: bool
) -> None:
    first, _, client = await _prepare_charge_removal(hass, enhanced_config_entry)
    _sender(
        first
    ).side_effect = EcoFlowDeviceCoordinator._async_publish_proto_set_command.__get__(
        first
    )
    worker_ready = asyncio.Event()
    release = Event()
    frames: list[bytes] = []
    publish_job: asyncio.Task[bool] | None = None

    def send(
        payload: bytes,
        *,
        wait: bool,
        on_queued: Callable[[Callable[[], bool]], None] | None = None,
    ) -> bool:
        if not worker_ready.is_set():
            hass.loop.call_soon_threadsafe(worker_ready.set)
            if not release.wait(timeout=5):
                return False
        if on_queued is not None:
            on_queued(lambda: False)
        frames.append(payload)
        return True

    def run_in_worker(target, *args):
        nonlocal publish_job
        # The first executor call reads the schedule. The blocked worker
        # belongs to the removal's publication task.
        if (
            publish_job is None
            and getattr(target, "func", None) is client.send_proto_set
        ):
            publish_job = asyncio.current_task()
        return hass.loop.run_in_executor(None, target, *args)

    client.send_proto_set.side_effect = send
    switch = EcoFlowStreamTaskSwitch(first, SLOT, "charge")
    switch.async_write_ha_state = MagicMock()  # type: ignore[misc]
    with patch.object(hass, "async_add_executor_job", side_effect=run_in_worker):
        removal = asyncio.create_task(
            first.async_set_stream_ac5000_task_power("discharge", 500)
        )
        try:
            await asyncio.wait_for(worker_ready.wait(), timeout=2)
            removal.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(removal, timeout=2)
            with pytest.raises(HomeAssistantError) as err:
                await switch.async_turn_on()
            assert err.value.translation_key == "set_command_not_ready"
            assert not frames
        finally:
            release.set()
            assert publish_job is not None
            assert await asyncio.wait_for(asyncio.shield(publish_job), timeout=2)

        (remove,) = _sender(first).await_args_list
        assert frames == [remove.args[0]]
        fields = _task_set_fields(_pdata_of(remove))
        assert (fields[1], fields[2]) == (3, SLOT)

        _sender(first).reset_mock()
        if removed:

            def empty_after_remove(seq: int) -> bool:
                hass.loop.call_soon_threadsafe(_apply, first, _task_reply(b"", seq))
                return True

            client.send_get_all.side_effect = empty_after_remove

        with patch(
            "custom_components.ecoflow_energy.coordinator.set_commands.STREAM_AC5000_TASK_ENABLED_HOLD_S",
            0.05,
        ):
            if removed:
                with pytest.raises(HomeAssistantError) as err:
                    await switch.async_turn_on()
                assert err.value.translation_key == "set_command_gone"
                _sender(first).assert_not_awaited()
                await _number(first, "scheduled_charge_power_w").async_set_native_value(
                    1350
                )
            else:
                await switch.async_turn_on()

    assert len(frames) == 2
    fields, members = _write(first)
    assert (fields[1], fields[2], fields[3]) == (1 if removed else 2, SLOT, 1)
    expected = (UNIT_A, 100, 1350) if removed else (UNIT_A, 95, 1450)
    assert members == _settings((expected,))


async def test_peer_receiving_an_old_group_during_remove_reads_before_its_next_edit(
    hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
) -> None:
    local = _readback(members=(MEMBERS[0],), start=0, end=1439, repeat=1)
    first, second = _pair(hass, enhanced_config_entry, local)
    _apply(second, _task_reply(b"", 1))
    removed = False

    def first_reply(seq: int) -> bytes:
        return _task_reply(b"" if removed else _task_blocks(local), seq)

    async def publish(
        _payload: bytes,
        *,
        label: str,
        on_queued: Callable[[Callable[[], bool]], None] | None = None,
    ) -> bool:
        nonlocal removed
        if label == "stream_ac5000_charge_task_remove":
            removed = True
            _apply(second, _readback(start=0, end=1439, repeat=1))
        return True

    _get_reports(first, first_reply)
    _sender(first).side_effect = publish
    await _number(first, "scheduled_discharge_power_w").async_set_native_value(500)
    removed_call, added_call = _sender(first).await_args_list
    removal = _task_set_fields(_pdata_of(removed_call))
    assert (removal[1], removal[2]) == (3, SLOT)
    _assert_discharge(_task_set_fields(_pdata_of(added_call)), 1, SLOT + 1, 500)

    peer = _get_reports(second, lambda seq: _task_reply(b"", seq))
    switch = EcoFlowStreamTaskSwitch(second, SLOT, "charge")
    switch.async_write_ha_state = MagicMock()  # type: ignore[misc]
    with pytest.raises(HomeAssistantError) as err:
        await switch.async_turn_on()
    assert err.value.translation_key == "set_command_gone"
    _sender(second).assert_not_awaited()
    peer.send_get_all.assert_called_once()

    # A different valid task can still be edited on the peer after the GET.
    new_slot = SLOT + 2
    new_members = ((UNIT_A, 92, 1300), (UNIT_B, 79, 1600))
    _apply(second, _readback(members=new_members, slot=new_slot))
    await _number(second, "scheduled_charge_power_w").async_set_native_value(1400)
    fields, members = _write(second)
    assert (fields[1], fields[2]) == (2, new_slot)
    assert members == _settings((new_members[0], (UNIT_B, 79, 1400)))


async def test_timed_out_inflight_set_cannot_overtake_a_peers_next_edit(
    hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
) -> None:
    first, second = _pair(hass, enhanced_config_entry, _readback())
    broker = EcoFlowMQTTClient(
        "account", "password", UNIT_A, MagicMock(), user_id="uid"
    )
    paho = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    paho.max_inflight_messages_set(1)
    broker.client, broker.connected = paho, True
    first._mqtt_client = broker
    _sender(
        first
    ).side_effect = EcoFlowDeviceCoordinator._async_publish_proto_set_command.__get__(
        first
    )
    reported = MEMBERS
    client = _get_reports(second, lambda seq: _readback(members=reported, seq=seq))
    number = _number(second, "scheduled_charge_power_w")

    def acknowledge(mid: int) -> None:
        paho._in_packet["remaining_length"] = 2
        paho._in_packet["packet"] = bytearray(struct.pack("!H", mid))
        assert paho._handle_pubackcomp("PUBACK") == MQTT_ERR_SUCCESS

    with (
        patch.object(
            paho, "_send_publish", return_value=MQTT_ERR_SUCCESS
        ) as socket_send,
        patch.object(paho, "is_connected", return_value=True),
        patch(
            "custom_components.ecoflow_energy.ecoflow.cloud_mqtt.PUBLISH_ACK_TIMEOUT_S",
            0.001,
        ),
    ):
        filler = paho.publish("/test/filler", b"test", qos=1)
        assert filler.rc == MQTT_ERR_SUCCESS
        assert not await first.async_set_stream_ac5000_task_power("charge", 1200)
        pending = next(
            message for mid, message in paho._out_messages.items() if mid != filler.mid
        )
        assert pending.state == mqtt.mqtt_ms_queued
        (sent,) = _sender(first).await_args_list
        assert pending.payload == sent.args[0]
        socket_send.assert_called_once()
        _age_write(first, second)
        with pytest.raises(HomeAssistantError) as err:
            await number.async_set_native_value(1400)
        assert err.value.translation_key == "set_command_not_ready"
        _sender(second).assert_not_awaited()
        client.send_get_all.assert_not_called()

        acknowledge(filler.mid)
        assert socket_send.call_count == 2
        assert socket_send.call_args.args[2] == pending.payload
        assert _write(first)[1] == _settings(((UNIT_A, 95, 1200), MEMBERS[1]))
        # Even a matching device report cannot drain Paho's in-flight packet.
        expected = ((UNIT_A, 95, 1200), MEMBERS[1])
        _apply(second, _readback(members=expected), f"/app/device/property/{UNIT_B}")
        with pytest.raises(HomeAssistantError) as err:
            await number.async_set_native_value(1400)
        assert err.value.translation_key == "set_command_not_ready"
        _sender(second).assert_not_awaited()
        client.send_get_all.assert_not_called()

        acknowledge(pending.mid)
        reported = expected
        await number.async_set_native_value(1400)

    client.send_get_all.assert_called_once()
    assert _write(second)[1] == _settings((reported[0], (UNIT_B, 82, 1400)))
    assert not paho._out_messages


@pytest.mark.parametrize("first_power", [1200, 1500], ids=["change", "no-op"])
async def test_disconnected_queued_set_blocks_peer_until_old_client_is_retired(
    hass: HomeAssistant, enhanced_config_entry: MockConfigEntry, first_power: int
) -> None:
    first, second = _pair(hass, enhanced_config_entry, _readback())
    broker = EcoFlowMQTTClient(
        "account", "password", UNIT_A, MagicMock(), user_id="uid"
    )
    paho = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    broker.client, broker.connected = paho, True
    first._mqtt_client = broker
    _sender(
        first
    ).side_effect = EcoFlowDeviceCoordinator._async_publish_proto_set_command.__get__(
        first
    )
    number = _number(second, "scheduled_charge_power_w")
    # Disconnection after the client's readiness check leaves QoS 1 queued.
    with patch.object(paho, "is_connected", return_value=True):
        assert not await first.async_set_stream_ac5000_task_power("charge", first_power)
    (pending,) = paho._out_messages.values()
    assert pending.info.rc == MQTT_ERR_NO_CONN
    assert _write(first)[1] == _settings(((UNIT_A, 95, first_power), MEMBERS[1]))

    client = _get_reports(second, lambda seq: _readback(seq=seq))
    _age_write(first, second)
    _apply(second, _readback())
    with pytest.raises(HomeAssistantError) as err:
        await number.async_set_native_value(1400)
    assert err.value.translation_key == "set_command_not_ready"
    _sender(second).assert_not_awaited()
    client.send_get_all.assert_not_called()
    assert paho._out_messages[pending.mid] is pending

    replacement = MagicMock()

    def create_client() -> bool:
        broker.client = replacement
        return True

    with patch.object(broker, "_create_client_unlocked", side_effect=create_client):
        assert broker.force_reconnect()
    assert broker.client is replacement
    # The retired client cannot replay the packet. When the original change
    # was never applied, a fresh reply settles the old settings after the hold.
    with patch(
        "custom_components.ecoflow_energy.coordinator.set_commands.STREAM_AC5000_TASK_ENABLED_HOLD_S",
        0.05,
    ):
        await number.async_set_native_value(1400)
    assert client.send_get_all.called
    assert _write(second)[1] == _settings((MEMBERS[0], (UNIT_B, 82, 1400)))


async def test_cancelled_set_still_protects_the_next_edit_until_its_worker_finishes(
    hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
) -> None:
    first, second = _pair(hass, enhanced_config_entry, _readback())
    worker_ready = asyncio.Event()
    release = Event()
    frames: list[bytes] = []
    first_client = MagicMock()
    first._mqtt_client = first_client

    def send(
        payload: bytes, *, wait: bool, on_queued: Callable[[Callable[[], bool]], None]
    ) -> bool:
        hass.loop.call_soon_threadsafe(worker_ready.set)
        if not release.wait(timeout=5):
            return False
        on_queued(lambda: False)
        frames.append(payload)
        return True

    first_client.send_proto_set.side_effect = send
    _sender(
        first
    ).side_effect = EcoFlowDeviceCoordinator._async_publish_proto_set_command.__get__(
        first
    )
    reported = MEMBERS
    client = _get_reports(second, lambda seq: _readback(members=reported, seq=seq))
    number = _number(second, "scheduled_charge_power_w")

    # The Home Assistant fixture normally runs executor jobs synchronously.
    publish_job: asyncio.Task[bool] | None = None

    def run_in_worker(target, *args):
        nonlocal publish_job
        if publish_job is None:
            publish_job = asyncio.current_task()
        return hass.loop.run_in_executor(None, target, *args)

    with patch.object(hass, "async_add_executor_job", side_effect=run_in_worker):
        first_edit = asyncio.create_task(
            first.async_set_stream_ac5000_task_power("charge", 1200)
        )
        try:
            await asyncio.wait_for(worker_ready.wait(), timeout=2)
            first_edit.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(first_edit, timeout=2)
            with pytest.raises(HomeAssistantError) as err:
                await number.async_set_native_value(1400)
            assert err.value.translation_key == "set_command_not_ready"
            assert not frames
            _sender(second).assert_not_awaited()
            client.send_get_all.assert_not_called()
        finally:
            release.set()
            # The worker may return before asyncio delivers its result to the
            # shielded publication task. Wait for the task that owns the write.
            assert publish_job is not None
            assert await asyncio.wait_for(asyncio.shield(publish_job), timeout=2)

        (sent,) = _sender(first).await_args_list
        assert frames == [sent.args[0]]
        assert _write(first)[1] == _settings(((UNIT_A, 95, 1200), MEMBERS[1]))
        reported = ((UNIT_A, 95, 1200), MEMBERS[1])
        await number.async_set_native_value(1400)

    client.send_get_all.assert_called_once()
    assert _write(second)[1] == _settings((reported[0], (UNIT_B, 82, 1400)))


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
    client = MagicMock()
    client.is_connected.return_value = True
    second._mqtt_client = client
    reported = ((UNIT_A, 95, 1200), MEMBERS[1])

    async def hold_first_publish(*_args, **_kwargs) -> bool:
        publishing.set()
        await finish.wait()
        return True

    def report_update(seq: int) -> bool:
        # A coincident second copy in this bundle must not replace the answer.
        reply = _readback(members=reported, seq=seq) + _readback(seq=seq + 1)
        hass.loop.call_soon_threadsafe(_apply, second, reply)
        return True

    async def publish(func: Callable[[int], bool], seq: int) -> bool:
        return func(seq)

    client.send_get_all.side_effect = report_update
    _sender(first).side_effect = hold_first_publish
    with patch.object(hass, "async_add_executor_job", side_effect=publish):
        first_edit = asyncio.create_task(
            first.async_set_stream_ac5000_task_power("charge", 1200)
        )
        await publishing.wait()
        second_edit = asyncio.create_task(
            _number(second, "scheduled_charge_power_w").async_set_native_value(1400)
        )
        await asyncio.sleep(0)
        requested_early = client.send_get_all.call_count
        published_early = _sender(second).await_count
        finish.set()
        assert await first_edit
        await second_edit

    assert requested_early == published_early == 0
    client.send_get_all.assert_called_once()
    assert _write(second)[1] == _settings((reported[0], (UNIT_B, 82, 1400)))


@pytest.mark.parametrize("stale_report", [False, True])
async def test_failed_group_publish_does_not_make_the_peer_wait_for_readback(
    hass: HomeAssistant, enhanced_config_entry: MockConfigEntry, stale_report: bool
) -> None:
    first, second = _pair(hass, enhanced_config_entry, _readback())

    async def publish_rejected(
        _payload: bytes, *, label: str, on_queued: Callable[[Callable[[], bool]], None]
    ) -> bool:
        if stale_report:
            _apply(first, _readback(), f"/app/device/property/{UNIT_A}")
        return False

    _sender(first).side_effect = publish_rejected
    assert not await first.async_set_stream_ac5000_task_power("charge", 1200)
    assert SLOT not in first._stream_charge_writes
    assert SLOT not in second._stream_charge_writes

    await _number(second, "scheduled_charge_power_w").async_set_native_value(1400)
    assert _write(second)[1] == _settings((MEMBERS[0], (UNIT_B, 82, 1400)))


@pytest.mark.parametrize("edit", ["power", "toggle"])
async def test_device_confirmed_group_edit_survives_publish_timeout(
    hass: HomeAssistant, enhanced_config_entry: MockConfigEntry, edit: str
) -> None:
    old_group = _readback()
    first, second = _pair(hass, enhanced_config_entry, old_group)
    enabled = edit == "toggle"
    confirmed_members = MEMBERS if enabled else ((UNIT_A, 95, 1200), MEMBERS[1])

    async def publish_and_time_out(
        _payload: bytes, *, label: str, on_queued: Callable[[Callable[[], bool]], None]
    ) -> bool:
        on_queued(lambda: False)
        _apply(
            first,
            _readback(enabled, confirmed_members),
            f"/app/device/property/{UNIT_A}",
        )
        # A delayed report during the same wait must not erase the confirmation.
        _apply(first, old_group, f"/app/device/property/{UNIT_A}")
        return False

    _sender(first).side_effect = publish_and_time_out
    if enabled:
        accepted = await first.async_set_stream_ac5000_task_enabled(
            SLOT, "charge", True
        )
    else:
        accepted = await first.async_set_stream_ac5000_task_power("charge", 1200)

    client = MagicMock()
    second._mqtt_client = client

    def report_confirmed_group(seq: int) -> bool:
        reply = _readback(enabled, confirmed_members, seq=seq)
        hass.loop.call_soon_threadsafe(_apply, second, reply)
        return True

    client.send_get_all.side_effect = report_confirmed_group
    await _number(second, "scheduled_charge_power_w").async_set_native_value(1400)
    fields, members = _write(second)
    assert members == _settings((confirmed_members[0], (UNIT_B, 82, 1400)))
    assert fields[3] == int(enabled)
    assert accepted
    client.send_get_all.assert_called_once()


@pytest.mark.parametrize(
    ("publish_rc", "applied_late"),
    [
        (MQTT_ERR_SUCCESS, True),
        (MQTT_ERR_NO_CONN, True),
        (MQTT_ERR_QUEUE_SIZE, False),
    ],
    ids=["ack-timeout", "queued-on-reconnect", "queue-full"],
)
async def test_peer_edit_after_an_unacknowledged_group_write(
    hass: HomeAssistant,
    enhanced_config_entry: MockConfigEntry,
    publish_rc: int,
    applied_late: bool,
) -> None:
    first, second = _pair(hass, enhanced_config_entry, _readback())
    broker = EcoFlowMQTTClient(
        "account", "password", UNIT_A, MagicMock(), user_id="uid"
    )
    paho = MagicMock()
    broker.client = paho
    broker.connected = True
    paho.is_connected.return_value = True
    info = paho.publish.return_value
    info.rc = publish_rc
    info.is_published.return_value = False
    first._mqtt_client = broker
    _sender(
        first
    ).side_effect = EcoFlowDeviceCoordinator._async_publish_proto_set_command.__get__(
        first
    )

    assert not await first.async_set_stream_ac5000_task_power("charge", 1200)
    assert info.wait_for_publish.call_count == int(publish_rc == MQTT_ERR_SUCCESS)
    confirmed_members = ((UNIT_A, 95, 1200), MEMBERS[1]) if applied_late else MEMBERS
    if applied_late:
        _apply(
            first,
            _readback(members=confirmed_members),
            f"/app/device/property/{UNIT_A}",
        )
    assert second.data["scheduled_charge_power_w"] == 1700

    client = MagicMock()
    second._mqtt_client = client

    def report_confirmed_group(seq: int) -> bool:
        reply = _readback(members=confirmed_members, seq=seq)
        hass.loop.call_soon_threadsafe(_apply, second, reply)
        return True

    client.send_get_all.side_effect = report_confirmed_group
    if publish_rc == MQTT_ERR_SUCCESS:
        info.is_published.return_value = True
    elif publish_rc == MQTT_ERR_NO_CONN:
        broker.client = MagicMock()

    await _number(second, "scheduled_charge_power_w").async_set_native_value(1400)
    assert _write(second)[1] == _settings((confirmed_members[0], (UNIT_B, 82, 1400)))
    assert client.send_get_all.call_count == int(applied_late)


@pytest.mark.parametrize("confirmation", ["cached", "requested", "newer-settings"])
@pytest.mark.parametrize("failed_edit", ["power", "toggle"])
async def test_failed_group_edit_preserves_the_previous_peer_write_on_retry(
    hass: HomeAssistant,
    enhanced_config_entry: MockConfigEntry,
    confirmation: str,
    failed_edit: str,
) -> None:
    old_group = _readback()
    first, second = _pair(hass, enhanced_config_entry, old_group)
    assert await second.async_set_stream_ac5000_task_power("charge", 1400)
    confirmed_members = (MEMBERS[0], (UNIT_B, 82, 1400))
    if confirmation == "newer-settings":
        # A requested list can settle a later edit with the same membership.
        old_group = _readback(members=confirmed_members)
        confirmed_members = (MEMBERS[0], (UNIT_B, 82, 1450))
        pending = replace(first._stream_charge_writes[SLOT], sent_at=0.0)
        first._stream_charge_writes[SLOT] = second._stream_charge_writes[SLOT] = pending
    client = MagicMock()
    first._mqtt_client = client

    def report_confirmed_group(seq: int) -> bool:
        reply = _readback(members=confirmed_members, seq=seq)
        hass.loop.call_soon_threadsafe(_apply, first, reply)
        return True

    client.send_get_all.side_effect = report_confirmed_group
    if confirmation == "cached":
        _apply(first, _readback(members=confirmed_members))
    _sender(first).return_value = False
    if failed_edit == "toggle":
        assert not await first.async_set_stream_ac5000_task_enabled(
            SLOT, "charge", True
        )
        assert _write(first)[1] == _settings(confirmed_members)
    else:
        assert not await first.async_set_stream_ac5000_task_power("charge", 1200)
        assert _write(first)[1] == _settings(((UNIT_A, 95, 1200), confirmed_members[1]))
    assert client.send_get_all.call_count == (0 if confirmation == "cached" else 1)

    client.send_get_all.reset_mock()
    _sender(first).reset_mock()
    _sender(first).return_value = True
    _apply(first, old_group)
    assert await first.async_set_stream_ac5000_task_power("charge", 1300)
    assert _write(first)[1] == _settings(((UNIT_A, 95, 1300), confirmed_members[1]))
    client.send_get_all.assert_called_once()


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


@pytest.mark.parametrize("peer_members", [(), ((UNIT_C, 88, 600),)])
async def test_a_replacement_at_the_same_slot_can_be_edited_on_retry(
    hass: HomeAssistant,
    enhanced_config_entry: MockConfigEntry,
    peer_members: tuple[tuple[str, int, int], ...],
) -> None:
    first, second = _pair(hass, enhanced_config_entry, _readback())
    assert await first.async_set_stream_ac5000_task_power("charge", 1200)
    second._stream_charge_writes[SLOT] = replace(
        second._stream_charge_writes[SLOT], sent_at=0.0
    )
    client = MagicMock()
    second._mqtt_client = client
    replacement = (MEMBERS[1], *peer_members)

    def report_replacement(seq: int) -> bool:
        reply = _readback(members=replacement, seq=seq)
        hass.loop.call_soon_threadsafe(_apply, second, reply)
        return True

    client.send_get_all.side_effect = report_replacement
    number = _number(second, "scheduled_charge_power_w")
    with pytest.raises(HomeAssistantError) as err:
        await number.async_set_native_value(1400)
    assert err.value.translation_key == "set_command_not_ready"
    _sender(second).assert_not_awaited()

    # A delayed report for the old group must not become the base of the retry.
    _apply(second, _readback(members=((UNIT_A, 95, 1200), MEMBERS[1])))
    await number.async_set_native_value(1400)
    assert client.send_get_all.call_count == 2
    assert _write(second)[1] == _settings(((UNIT_B, 82, 1400), *peer_members))


@pytest.mark.parametrize(("slot", "resolved_slot"), [(SLOT, SLOT), (None, SLOT + 1)])
async def test_ambiguous_replacement_waits_for_complete_identified_task(
    hass: HomeAssistant,
    enhanced_config_entry: MockConfigEntry,
    slot: int | None,
    resolved_slot: int,
) -> None:
    first, second = _pair(hass, enhanced_config_entry, _readback())
    assert await first.async_set_stream_ac5000_task_power("charge", 1200)
    second._stream_charge_writes[SLOT] = replace(
        second._stream_charge_writes[SLOT], sent_at=0.0
    )
    client = MagicMock()
    second._mqtt_client = client
    replacement: tuple[tuple[str, int | None, int], ...] = (
        (UNIT_B, None if slot == SLOT else 82, 1700),
    )

    def report_incomplete(seq: int) -> bool:
        reply = _readback(members=replacement, slot=slot, seq=seq)
        hass.loop.call_soon_threadsafe(_apply, second, reply)
        return True

    client.send_get_all.side_effect = report_incomplete
    number = _number(second, "scheduled_charge_power_w")
    for _ in range(2):
        with pytest.raises(HomeAssistantError) as err:
            await number.async_set_native_value(1400)
        assert err.value.translation_key == "set_command_not_ready"
    _sender(second).assert_not_awaited()

    # A complete answer can recover, even after a delayed old-group report.
    # The unnumbered report does not prove that the old slot was deleted.
    _apply(second, _readback(members=((UNIT_A, 95, 1200), MEMBERS[1])))
    slot = resolved_slot
    replacement = (MEMBERS[1],)
    await number.async_set_native_value(1400)
    assert client.send_get_all.call_count == 3
    fields, members = _write(second)
    assert fields[2] == resolved_slot
    assert members == _settings(((UNIT_B, 82, 1400),))


@pytest.mark.parametrize("ambiguous_first", [False, True])
async def test_disjoint_replacement_invalidates_the_old_group(
    hass: HomeAssistant, enhanced_config_entry: MockConfigEntry, ambiguous_first: bool
) -> None:
    first, second = _pair(hass, enhanced_config_entry, _readback())
    assert await first.async_set_stream_ac5000_task_power("charge", 1200)
    pending = replace(first._stream_charge_writes[SLOT], sent_at=0.0)
    first._stream_charge_writes[SLOT] = second._stream_charge_writes[SLOT] = pending
    _sender(first).reset_mock()
    _apply(first, _readback(members=((UNIT_A, 95, 1200), MEMBERS[1])))
    client = MagicMock()
    first._mqtt_client = second._mqtt_client = client
    coordinator = second
    replacement: tuple[tuple[str, int | None, int], ...] = ((UNIT_C, 88, 600),)

    def report_replacement(seq: int) -> bool:
        reply = _readback(members=replacement, seq=seq)
        hass.loop.call_soon_threadsafe(_apply, coordinator, reply)
        return True

    client.send_get_all.side_effect = report_replacement
    second_number = _number(second, "scheduled_charge_power_w")
    if ambiguous_first:
        replacement = ((UNIT_C, None, 600),)
        with pytest.raises(HomeAssistantError) as err:
            await second_number.async_set_native_value(1400)
        assert err.value.translation_key == "set_command_not_ready"
        assert first._stream_charge_writes[SLOT].replacement_members == frozenset()
        replacement = ((UNIT_C, 88, 600),)

    with pytest.raises(HomeAssistantError) as err:
        await second_number.async_set_native_value(1400)
    assert err.value.translation_key == "set_command_not_ready"
    assert first._stream_charge_writes[SLOT].replacement_members == frozenset({UNIT_C})

    coordinator = first
    number = _number(first, "scheduled_charge_power_w")
    with pytest.raises(HomeAssistantError) as err:
        await number.async_set_native_value(1400)
    assert err.value.translation_key == "set_command_not_ready"
    assert client.send_get_all.call_count == (3 if ambiguous_first else 2)
    _sender(first).assert_not_awaited()
    _sender(second).assert_not_awaited()

    replacement = (MEMBERS[0],)
    with pytest.raises(HomeAssistantError) as err:
        await number.async_set_native_value(1400)
    assert err.value.translation_key == "set_command_not_ready"
    await number.async_set_native_value(1400)
    assert _write(first)[1] == _settings(((UNIT_A, 95, 1400),))


@pytest.mark.parametrize("cached_confirmation", [False, True])
async def test_old_group_cannot_return_after_editing_a_singleton_replacement(
    hass: HomeAssistant,
    enhanced_config_entry: MockConfigEntry,
    cached_confirmation: bool,
) -> None:
    first, second = _pair(hass, enhanced_config_entry, _readback())
    assert await first.async_set_stream_ac5000_task_power("charge", 1200)
    second._stream_charge_writes[SLOT] = replace(
        second._stream_charge_writes[SLOT], sent_at=0.0
    )
    client = MagicMock()
    second._mqtt_client = client
    power = 1700
    delayed_group = _readback(members=((UNIT_A, 95, 1200), MEMBERS[1]))

    def deliver(seq: int) -> None:
        _apply(second, _readback(members=((UNIT_B, 82, power),), seq=seq))
        _apply(second, delayed_group)

    def report_replacement(seq: int) -> bool:
        hass.loop.call_soon_threadsafe(deliver, seq)
        return True

    client.send_get_all.side_effect = report_replacement
    number = _number(second, "scheduled_charge_power_w")
    with pytest.raises(HomeAssistantError) as err:
        await number.async_set_native_value(1400)
    assert err.value.translation_key == "set_command_not_ready"
    await number.async_set_native_value(1400)
    assert _write(second)[1] == _settings(((UNIT_B, 82, 1400),))

    _sender(second).reset_mock()
    power = 1400
    if cached_confirmation:
        _apply(second, _readback(members=((UNIT_B, 82, power),)))
    await number.async_set_native_value(1300)
    assert _write(second)[1] == _settings(((UNIT_B, 82, 1300),))

    if cached_confirmation:
        assert client.send_get_all.call_count == 2
        _sender(second).reset_mock()
        power = 1300
        _apply(second, delayed_group)
        await number.async_set_native_value(1500)
        assert _write(second)[1] == _settings(((UNIT_B, 82, 1500),))

    assert client.send_get_all.call_count == 3


@pytest.mark.parametrize("peer_members", [(), ((UNIT_C, 88, 600),)])
@pytest.mark.parametrize("observer_survives", [True, False])
async def test_a_replacement_invalidates_the_old_members_cached_confirmation(
    hass: HomeAssistant,
    enhanced_config_entry: MockConfigEntry,
    observer_survives: bool,
    peer_members: tuple[tuple[str, int, int], ...],
) -> None:
    first, second = _pair(hass, enhanced_config_entry, _readback())
    assert await first.async_set_stream_ac5000_task_power("charge", 1200)
    pending = replace(first._stream_charge_writes[SLOT], sent_at=0.0)
    first._stream_charge_writes[SLOT] = second._stream_charge_writes[SLOT] = pending
    _sender(first).reset_mock()
    observer, peer = (second, first) if observer_survives else (first, second)
    _apply(peer, _readback(members=((UNIT_A, 95, 1200), MEMBERS[1])))

    client = MagicMock()
    first._mqtt_client = second._mqtt_client = client
    coordinator = observer

    def report_replacement(seq: int) -> bool:
        reply = _readback(members=(MEMBERS[1], *peer_members), seq=seq)
        hass.loop.call_soon_threadsafe(_apply, coordinator, reply)
        return True

    client.send_get_all.side_effect = report_replacement
    with pytest.raises(HomeAssistantError) as err:
        await _number(observer, "scheduled_charge_power_w").async_set_native_value(1400)
    assert err.value.translation_key == "set_command_not_ready"
    _sender(observer).assert_not_awaited()

    coordinator = peer
    number = _number(peer, "scheduled_charge_power_w")
    if observer_survives:
        with pytest.raises(HomeAssistantError) as err:
            await number.async_set_native_value(1400)
        assert err.value.translation_key == "set_command_not_ready"
        _sender(peer).assert_not_awaited()
    else:
        await number.async_set_native_value(1400)
        assert _write(peer)[1] == _settings(((UNIT_B, 82, 1400), *peer_members))
    assert client.send_get_all.call_count == 2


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


async def test_matching_push_cannot_finish_an_explicit_read(
    hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
) -> None:
    first, second = _pair(hass, enhanced_config_entry, _readback())
    assert await first.async_set_stream_ac5000_task_power("charge", 1200)
    second._stream_charge_writes[SLOT] = replace(
        second._stream_charge_writes[SLOT], sent_at=0.0
    )
    client = MagicMock()
    client.send_get_all.return_value = True
    second._mqtt_client = client
    requested: asyncio.Future[int] = hass.loop.create_future()

    async def publish(func: Callable[[int], bool], seq: int) -> bool:
        assert func(seq)
        requested.set_result(seq)
        return True

    members = ((UNIT_A, 95, 1200), MEMBERS[1])
    start, end = 1380, 420
    with patch.object(hass, "async_add_executor_job", side_effect=publish):
        edit = asyncio.create_task(
            _number(second, "scheduled_charge_power_w").async_set_native_value(1400)
        )
        seq = await requested
        _apply(second, _readback(members=members), f"/app/device/property/{UNIT_B}")
        await asyncio.sleep(0)
        published_early = _sender(second).await_count
        _apply(second, _readback(members=members, start=start, end=end, seq=seq))
        await edit

    fields, blocks = _write(second)
    assert fields[7] == encode_varint((end << 16) | start)
    assert blocks == _settings((members[0], (UNIT_B, 82, 1400)))
    assert published_early == 0
    client.send_get_all.assert_called_once()


@pytest.mark.parametrize(
    ("reported_slot", "first_reply"),
    [
        (SLOT, "matching"),
        (SLOT, "empty"),
        (SLOT + 1, "matching"),
        (SLOT + 1, "empty"),
        (SLOT + 1, "unnumbered"),
        (SLOT + 1, "incomplete"),
        (SLOT + 1, "publish-timeout"),
    ],
)
async def test_confirmed_deletion_allows_a_replacement_charge_task(
    hass: HomeAssistant,
    enhanced_config_entry: MockConfigEntry,
    reported_slot: int,
    first_reply: str,
) -> None:
    first, _second = _pair(hass, enhanced_config_entry, _readback())
    number = _number(first, "scheduled_charge_power_w")
    await number.async_set_native_value(1200)
    _sender(first).reset_mock()
    first._stream_charge_writes[SLOT] = replace(
        first._stream_charge_writes[SLOT], sent_at=0.0
    )
    old_group = _readback(members=((UNIT_A, 95, 1200), MEMBERS[1]))
    _apply(first, old_group)
    _apply(first, _task_reply(b"", seq=1))
    client = MagicMock()
    first._mqtt_client = client

    def report_empty_schedule(seq: int) -> bool:
        hass.loop.call_soon_threadsafe(_apply, first, _task_reply(b"", seq))
        return True

    def replacement(seq: int, power: int) -> bytes:
        return _readback(
            True,
            ((UNIT_A, 100, power),),
            start=0,
            end=1439,
            repeat=1,
            seq=seq,
            slot=reported_slot,
        )

    if first_reply == "publish-timeout":

        async def confirm_add_then_time_out(
            _payload: bytes,
            *,
            label: str,
            on_queued: Callable[[Callable[[], bool]], None],
        ) -> bool:
            on_queued(lambda: False)
            topic = f"/app/device/property/{UNIT_A}"
            _apply(first, replacement(1, 1400), topic)
            _apply(first, old_group, topic)
            return False

        _sender(first).side_effect = confirm_add_then_time_out

    client.send_get_all.side_effect = report_empty_schedule
    await number.async_set_native_value(1400)
    _sender(first).side_effect = None
    client.send_get_all.assert_called_once()
    fields, members = _write(first)
    assert fields[1] == 1  # Add, using the now-empty task list.
    assert members == _settings(((UNIT_A, 100, 1400),))

    replacement_power = 1450 if first_reply == "incomplete" else 1400

    if first_reply in ("unnumbered", "incomplete"):
        first._stream_charge_writes[SLOT] = replace(
            first._stream_charge_writes[SLOT], sent_at=0.0
        )

        def report_uncertain_task(seq: int) -> bool:
            reply = _readback(
                True,
                ((UNIT_A, None if first_reply == "incomplete" else 100, 1400),),
                start=0,
                end=1439,
                repeat=1,
                seq=seq,
                slot=None if first_reply == "unnumbered" else SLOT,
            )
            hass.loop.call_soon_threadsafe(_apply, first, reply)
            return True

        _sender(first).reset_mock()
        client.send_get_all.side_effect = report_uncertain_task
        with pytest.raises(HomeAssistantError) as err:
            await number.async_set_native_value(1550)
        assert err.value.translation_key == "set_command_not_ready"
        _sender(first).assert_not_awaited()

    def report_replacement(seq: int) -> bool:
        reply = replacement(seq, replacement_power)
        if (
            first_reply == "empty"
            and replacement_power == 1400
            and client.send_get_all.call_count == 1
        ):
            reply = _task_reply(b"", seq)
        hass.loop.call_soon_threadsafe(_apply, first, reply)
        return True

    _sender(first).reset_mock()
    client.send_get_all.reset_mock()
    client.send_get_all.side_effect = report_replacement
    _apply(first, old_group)
    with patch(
        "custom_components.ecoflow_energy.coordinator.set_commands.asyncio.sleep"
    ):
        await number.async_set_native_value(1550)
    fields, members = _write(first)
    assert members == _settings(((UNIT_A, 100, 1550),))
    assert (fields[1], fields[2], fields[5], fields[7]) == (
        2,
        reported_slot,
        1,
        encode_varint(1439 << 16),
    )
    assert client.send_get_all.call_count == (2 if first_reply == "empty" else 1)

    # A second delayed report, including one for the former slot, must not
    # redirect a later edit after the replacement has been confirmed.
    if reported_slot != SLOT:
        first._stream_charge_writes[SLOT] = replace(
            first._stream_charge_writes[SLOT], sent_at=0.0
        )
    replacement_power = 1550
    client.send_get_all.reset_mock()
    _sender(first).reset_mock()
    _apply(first, old_group)
    await number.async_set_native_value(1600)
    fields, members = _write(first)
    assert (fields[1], fields[2]) == (2, reported_slot)
    assert members == _settings(((UNIT_A, 100, 1600),))
    client.send_get_all.assert_called_once()

    if reported_slot != SLOT:
        # The move must protect the assigned slot too. A pre-edit report for
        # that slot requires a new read even if there is only one device.
        _apply(
            first,
            _readback(
                True,
                ((UNIT_A, 100, 1400),),
                start=0,
                end=1439,
                repeat=1,
                slot=reported_slot,
            ),
        )
        replacement_power = 1600
        client.send_get_all.reset_mock()
        _sender(first).reset_mock()
        await number.async_set_native_value(1650)
        assert _write(first)[1] == _settings(((UNIT_A, 100, 1650),))
        client.send_get_all.assert_called_once()


@pytest.mark.parametrize(
    "delivery", ["current", "stale-peer-reply", "stale-observer-push"]
)
async def test_confirmed_deletion_invalidates_the_peers_cached_confirmation(
    hass: HomeAssistant, enhanced_config_entry: MockConfigEntry, delivery: str
) -> None:
    first, second = _pair(hass, enhanced_config_entry, _readback())
    assert await first.async_set_stream_ac5000_task_power("charge", 1200)
    pending = replace(first._stream_charge_writes[SLOT], sent_at=0.0)
    first._stream_charge_writes[SLOT] = second._stream_charge_writes[SLOT] = pending
    _sender(first).reset_mock()
    old_group = _readback(members=((UNIT_A, 95, 1200), MEMBERS[1]))
    _apply(first, _task_reply(b"", seq=1))
    _apply(second, old_group)
    first_client, second_client = MagicMock(), MagicMock()
    first._mqtt_client, second._mqtt_client = first_client, second_client

    def deliver_empty_schedule(seq: int) -> None:
        _apply(first, _task_reply(b"", seq))
        if delivery == "stale-observer-push":
            _apply(first, old_group)

    def report_empty_schedule(seq: int) -> bool:
        hass.loop.call_soon_threadsafe(deliver_empty_schedule, seq)
        return True

    def replacement(seq: int) -> bytes:
        return _readback(
            True, ((UNIT_A, 100, 1400),), start=0, end=1439, repeat=1, seq=seq
        )

    def report_replacement(seq: int) -> bool:
        reply = replacement(seq)
        if (
            delivery == "stale-peer-reply"
            and second_client.send_get_all.call_count == 1
        ):
            reply = _readback(members=((UNIT_A, 95, 1200), MEMBERS[1]), seq=seq)
        hass.loop.call_soon_threadsafe(_apply, second, reply)
        return True

    first_client.send_get_all.side_effect = report_empty_schedule
    second_client.send_get_all.side_effect = report_replacement
    await _number(first, "scheduled_charge_power_w").async_set_native_value(1400)
    fields, members = _write(first)
    assert (fields[1], fields[2]) == (1, SLOT)
    assert members == _settings(((UNIT_A, 100, 1400),))

    if delivery == "stale-observer-push":

        def report_local_replacement(seq: int) -> bool:
            hass.loop.call_soon_threadsafe(_apply, first, replacement(seq))
            return True

        first_client.send_get_all.side_effect = report_local_replacement
        _sender(first).reset_mock()
        number = _number(first, "scheduled_charge_power_w")
        await number.async_set_native_value(1550)
        assert _write(first)[1] == _settings(((UNIT_A, 100, 1550),))
        assert first_client.send_get_all.call_count == 2

    peer_attempts = 2 if delivery == "stale-peer-reply" else 1
    for _ in range(peer_attempts):
        with pytest.raises(HomeAssistantError) as err:
            await _number(second, "scheduled_charge_power_w").async_set_native_value(
                1500
            )
        assert err.value.translation_key == "set_command_not_ready"
    assert second_client.send_get_all.call_count == peer_attempts
    _sender(second).assert_not_awaited()


@pytest.mark.parametrize(
    ("confirmation", "existing_discharge"),
    [
        ("cached", False),
        ("requested", False),
        ("group", False),
        ("empty-cache", False),
        ("cached", True),
        ("requested", True),
        ("group", True),
        ("cached-regrouped", True),
    ],
)
async def test_discharge_revalidates_a_pending_singleton_before_removal(
    hass: HomeAssistant,
    enhanced_config_entry: MockConfigEntry,
    confirmation: str,
    existing_discharge: bool,
) -> None:
    group = _readback(start=0, end=1439, repeat=1)
    first, second = _pair(hass, enhanced_config_entry, group)
    assert await first.async_set_stream_ac5000_task_power("charge", 1200)
    second._stream_charge_writes[SLOT] = replace(
        second._stream_charge_writes[SLOT], sent_at=0.0
    )
    client = MagicMock()
    second._mqtt_client = client
    members: tuple[tuple[str, int, int], ...] = (MEMBERS[1],)
    discharge_slot = None

    def report_task(seq: int) -> bool:
        sent = _sender(second).call_args_list
        if not existing_discharge and any(
            call.kwargs["label"] == "stream_ac5000_charge_task_remove" for call in sent
        ):
            reply = _task_reply(b"", seq)
        else:
            reply = _readback(
                members=members,
                start=0,
                end=1439,
                repeat=1,
                seq=seq,
                discharge_slot=discharge_slot,
            )
        hass.loop.call_soon_threadsafe(_apply, second, reply)
        return True

    client.send_get_all.side_effect = report_task
    number = _number(second, "scheduled_charge_power_w")
    with pytest.raises(HomeAssistantError) as err:
        await number.async_set_native_value(1400)
    assert err.value.translation_key == "set_command_not_ready"
    await number.async_set_native_value(1400)
    assert _write(second)[1] == _settings(((UNIT_B, 82, 1400),))
    assert SLOT in second._stream_charge_writes
    _sender(second).reset_mock()
    client.send_get_all.reset_mock()

    members = ((UNIT_B, 82, 1400),)
    discharge_slot = SLOT + 1 if existing_discharge else None
    if confirmation in ("cached", "cached-regrouped"):
        _apply(
            second,
            _readback(
                members=members,
                start=0,
                end=1439,
                repeat=1,
                discharge_slot=discharge_slot,
            ),
        )
    elif confirmation == "empty-cache":
        _apply(second, _task_reply(b"", seq=1))
    else:
        _apply(
            second,
            _readback(start=0, end=1439, repeat=1, discharge_slot=discharge_slot),
        )
    discharge = _number(second, "scheduled_discharge_power_w")
    if confirmation in ("group", "cached-regrouped"):
        members = MEMBERS
        second._stream_charge_writes[SLOT] = replace(
            second._stream_charge_writes[SLOT], sent_at=0.0
        )
        with pytest.raises(HomeAssistantError) as err:
            await discharge.async_set_native_value(500)
        assert err.value.translation_key == "set_command_not_ready"
        client.send_get_all.assert_called_once()
        _sender(second).assert_not_awaited()
        if confirmation == "cached-regrouped":
            # The next attempt can update the existing discharge task without
            # removing the slot that the device now reports as grouped.
            await discharge.async_set_native_value(500)
            _sender(second).assert_awaited_once()
            _assert_discharge(
                _task_set_fields(_pdata_of(_sender(second).await_args)),
                2,
                SLOT + 1,
                500,
            )
        return

    await discharge.async_set_native_value(500)
    expected_reads = 1 if existing_discharge else 2
    assert client.send_get_all.call_count == expected_reads
    removed, written = _sender(second).call_args_list
    assert bytes([0x08, 3, 0x10, SLOT]) in _pdata_of(removed)
    operation = 2 if existing_discharge else 1
    assert bytes([0x08, operation, 0x10, SLOT + 1]) in _pdata_of(written)

    # The pre-remove singleton must not authorize a subsequent charge toggle.
    _apply(second, _readback(members=members, start=0, end=1439, repeat=1))
    _sender(second).reset_mock()
    client.send_get_all.reset_mock()
    second._stream_charge_writes[SLOT] = replace(
        second._stream_charge_writes[SLOT], sent_at=0.0
    )

    def report_empty_schedule(seq: int) -> bool:
        hass.loop.call_soon_threadsafe(_apply, second, _task_reply(b"", seq))
        return True

    client.send_get_all.side_effect = report_empty_schedule
    with pytest.raises(HomeAssistantError) as err:
        await EcoFlowStreamTaskSwitch(second, SLOT, "charge").async_turn_on()
    assert err.value.translation_key == "set_command_gone"
    client.send_get_all.assert_called_once()
    _sender(second).assert_not_awaited()


async def test_discharge_update_removes_a_guarded_charge_at_its_reported_slot(
    hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
) -> None:
    group = _readback(start=0, end=1439, repeat=1)
    first, _second = _pair(hass, enhanced_config_entry, group)
    assert await first.async_set_stream_ac5000_task_power("charge", 1200)
    first._stream_charge_writes[SLOT] = replace(
        first._stream_charge_writes[SLOT], sent_at=0.0
    )
    client = MagicMock()
    first._mqtt_client = client
    _apply(first, _task_reply(b"", seq=1))
    _sender(first).reset_mock()

    def report_empty_schedule(seq: int) -> bool:
        hass.loop.call_soon_threadsafe(_apply, first, _task_reply(b"", seq))
        return True

    client.send_get_all.side_effect = report_empty_schedule
    assert await first.async_set_stream_ac5000_task_power("charge", 1400)
    assert _write(first)[0][1] == 1
    charge_slot, discharge_slot = SLOT + 1, SLOT + 2
    _apply(first, _readback(start=0, end=1439, repeat=1, discharge_slot=discharge_slot))
    client.send_get_all.reset_mock()
    _sender(first).reset_mock()

    def report_assigned_charge_slot(seq: int) -> bool:
        reply = _readback(
            True,
            ((UNIT_A, 100, 1400),),
            start=0,
            end=1439,
            repeat=1,
            seq=seq,
            slot=charge_slot,
            discharge_slot=discharge_slot,
        )
        hass.loop.call_soon_threadsafe(_apply, first, reply)
        return True

    client.send_get_all.side_effect = report_assigned_charge_slot
    assert await first.async_set_stream_ac5000_task_power("discharge", 500)
    # Check the tentative slot, then confirm the assigned slot before removing it.
    assert client.send_get_all.call_count == 2
    removed, updated = _sender(first).call_args_list
    assert bytes([0x08, 3, 0x10, charge_slot]) in _pdata_of(removed)
    assert bytes([0x08, 2, 0x10, discharge_slot]) in _pdata_of(updated)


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
    client = MagicMock()
    first._mqtt_client = client

    def report_group(seq: int) -> bool:
        reply = _readback(start=0, end=1439, repeat=1, seq=seq)
        hass.loop.call_soon_threadsafe(_apply, first, reply)
        return True

    client.send_get_all.side_effect = report_group
    with pytest.raises(HomeAssistantError) as err:
        await _number(first, "scheduled_discharge_power_w").async_set_native_value(500)
    assert err.value.translation_key == "set_command_schedule_conflict"
    _sender(first).assert_not_awaited()


@pytest.mark.parametrize("fresh_list", ["group", "empty", "unavailable"])
async def test_empty_cache_requires_a_fresh_list_before_adding_discharge(
    hass: HomeAssistant, enhanced_config_entry: MockConfigEntry, fresh_list: str
) -> None:
    charge_slot = 2
    group = _readback(start=0, end=1439, repeat=1, slot=charge_slot)
    first, second = _pair(hass, enhanced_config_entry, group)
    assert await first.async_set_stream_ac5000_task_power("charge", 1200)
    pending = replace(first._stream_charge_writes[charge_slot], sent_at=0.0)
    first._stream_charge_writes[charge_slot] = second._stream_charge_writes[
        charge_slot
    ] = pending
    _apply(second, _task_reply(b"", seq=1))
    client = MagicMock()
    second._mqtt_client = client
    command_sent_before_read = False

    def report_schedule(seq: int) -> bool:
        nonlocal command_sent_before_read
        command_sent_before_read = _sender(second).await_count != 0
        if fresh_list == "unavailable":
            return False
        reply = (
            _readback(
                members=((UNIT_A, 95, 1200), MEMBERS[1]),
                start=0,
                end=1439,
                repeat=1,
                slot=charge_slot,
                seq=seq,
            )
            if fresh_list == "group"
            else _task_reply(b"", seq)
        )
        hass.loop.call_soon_threadsafe(_apply, second, reply)
        return True

    client.send_get_all.side_effect = report_schedule
    discharge = _number(second, "scheduled_discharge_power_w")
    if fresh_list == "empty":
        await discharge.async_set_native_value(500)
        _sender(second).assert_awaited_once()
        assert bytes([0x08, 1, 0x10, 1]) in _pdata_of(_sender(second).await_args)
    else:
        with pytest.raises(HomeAssistantError) as err:
            await discharge.async_set_native_value(500)
        translation_key = (
            "set_command_schedule_conflict"
            if fresh_list == "group"
            else "set_command_not_ready"
        )
        assert err.value.translation_key == translation_key
        _sender(second).assert_not_awaited()
    client.send_get_all.assert_called_once()
    assert not command_sent_before_read


@pytest.mark.parametrize(
    "after_remove",
    ["group", "unavailable", "add-rejected", "existing-discharge", "changed-echo"],
)
async def test_discharge_add_rechecks_tasks_after_removal_and_on_retry(
    hass: HomeAssistant, enhanced_config_entry: MockConfigEntry, after_remove: str
) -> None:
    first, second = _pair(
        hass, enhanced_config_entry, _readback(start=0, end=1439, repeat=1)
    )
    assert await first.async_set_stream_ac5000_task_power("charge", 1200)
    singleton_slot = SLOT + 1
    discharge_slot = SLOT + 3
    updated_group = ((UNIT_A, 95, 1200), MEMBERS[1])
    client = MagicMock()
    second._mqtt_client = client
    operations: list[str] = []
    removed = False
    retry = False

    def report_schedule(seq: int) -> bool:
        operations.append("GET")
        if retry or (removed and after_remove == "group"):
            reply = _readback(
                members=updated_group, start=0, end=1439, repeat=1, seq=seq
            )
        elif removed and after_remove == "unavailable":
            return False
        elif removed and after_remove in ("existing-discharge", "changed-echo"):
            reply = _task_reply(_discharge_task(discharge_slot), seq)
        elif removed:
            reply = _task_reply(b"", seq)
        else:
            reply = _readback(
                members=(MEMBERS[1],),
                start=0,
                end=1439,
                repeat=1,
                seq=seq,
                slot=singleton_slot,
            )

        def deliver() -> None:
            _apply(second, reply)
            if removed and not retry and after_remove == "changed-echo":
                # The public task row stays the same, but its repeat changes.
                _apply(
                    second, _task_reply(_discharge_task(discharge_slot, repeat=4), 1)
                )

        hass.loop.call_soon_threadsafe(deliver)
        return True

    async def write(
        _payload: bytes,
        *,
        label: str,
        on_queued: Callable[[Callable[[], bool]], None] | None = None,
    ) -> bool:
        nonlocal removed
        if label == "stream_ac5000_charge_task_remove":
            removed = True
            operations.append("REMOVE")
            # The full replacement list arrives before the REMOVE returns.
            _apply(
                second, _readback(members=updated_group, start=0, end=1439, repeat=1)
            )
            return True
        if after_remove == "existing-discharge":
            operations.append("UPDATE")
            return True
        operations.append("ADD")
        return False

    _apply(
        second,
        _readback(
            members=(MEMBERS[1],), start=0, end=1439, repeat=1, slot=singleton_slot
        ),
    )
    client.send_get_all.side_effect = report_schedule
    _sender(second).side_effect = write
    discharge = _number(second, "scheduled_discharge_power_w")
    if after_remove == "existing-discharge":
        await discharge.async_set_native_value(500)
        assert operations[operations.index("REMOVE") :] == ["REMOVE", "GET", "UPDATE"]
        assert bytes([0x08, 2, 0x10, discharge_slot]) in _pdata_of(
            _sender(second).await_args
        )
        return

    with pytest.raises(HomeAssistantError) as err:
        await discharge.async_set_native_value(500)
    after_remove_ops = operations[operations.index("REMOVE") :]
    expected_ops = ["REMOVE", "GET"]
    if after_remove == "add-rejected":
        expected_ops.append("ADD")
    assert after_remove_ops == expected_ops
    explicitly_present = after_remove in ("group", "unavailable")
    assert second.data["scheduled_charge_task_count"] == int(explicitly_present)
    expected_slots = [SLOT] if explicitly_present else []
    if after_remove == "changed-echo":
        expected_slots = [discharge_slot]
    assert [task["slot"] for task in second.data["scheduled_tasks"]] == expected_slots
    if after_remove == "group":
        assert err.value.translation_key == "set_command_schedule_conflict"
    elif after_remove in ("unavailable", "changed-echo"):
        assert err.value.translation_key == "set_command_not_ready"

    retry = True
    operations.clear()
    _sender(second).reset_mock()
    if after_remove == "changed-echo":
        # A retry for ADD begins once this externally changed task is removed.
        _apply(second, _task_reply(b"", 1))
    with pytest.raises(HomeAssistantError) as err:
        await discharge.async_set_native_value(500)
    assert err.value.translation_key == "set_command_schedule_conflict"
    assert operations == ["GET"]
    _sender(second).assert_not_awaited()
