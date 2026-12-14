"""STREAM grouped task writes preserve the schedule and each member's settings."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from functools import partial
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.config_entries import ConfigEntries
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ecoflow_energy.const import DOMAIN
from custom_components.ecoflow_energy.coordinator import EcoFlowDeviceCoordinator
from custom_components.ecoflow_energy.coordinator.set_commands import (
    STREAM_GROUPED_CHARGE_HOLD_S,
    _GroupedChargeWrites,
    _PendingGroupedChargeWrite,
)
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
GROUP_KEY = (SLOT, frozenset((UNIT_A, UNIT_B)))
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


def _discharge_task(slot: int, repeat: int = 1, *, enabled: bool = True) -> bytes:
    return encode_field_bytes(
        1,
        encode_field_varint(1, 2)
        + encode_field_varint(2, slot)
        + encode_field_varint(3, int(enabled))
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


async def _push(coordinator: EcoFlowDeviceCoordinator, payload: bytes) -> None:
    coordinator._on_mqtt_message(
        f"/app/device/property/{coordinator.device_sn}", payload
    )
    await asyncio.sleep(0)  # Apply the MQTT callback queued on the HA event loop.


def _unit(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    serial: str,
    payload: bytes,
    lock: asyncio.Lock,
    writes: _GroupedChargeWrites,
) -> EcoFlowDeviceCoordinator:
    unit = EcoFlowDeviceCoordinator(
        hass,
        entry,
        {**ES22_DEVICE, "sn": serial},
        stream_task_lock=lock,
        stream_charge_writes=writes,
    )
    hass.data.setdefault(DOMAIN, {}).setdefault(entry.entry_id, {})[serial] = unit
    unit._mqtt_client = MagicMock()
    unit.async_send_proto_set_command = AsyncMock(return_value=True)
    _apply(unit, payload)
    return unit


def _pair(
    hass: HomeAssistant, entry: MockConfigEntry, payload: bytes
) -> tuple[EcoFlowDeviceCoordinator, EcoFlowDeviceCoordinator]:
    entry.add_to_hass(hass)
    lock = asyncio.Lock()
    writes: _GroupedChargeWrites = {}
    return (
        _unit(hass, entry, UNIT_A, payload, lock, writes),
        _unit(hass, entry, UNIT_B, payload, lock, writes),
    )


def _switch(
    unit: EcoFlowDeviceCoordinator, slot: int = SLOT
) -> EcoFlowStreamTaskSwitch:
    switch = EcoFlowStreamTaskSwitch(unit, slot, "charge")
    switch.async_write_ha_state = MagicMock()  # type: ignore[misc]
    return switch


def _assert_no_get(*coordinators: EcoFlowDeviceCoordinator) -> None:
    for unit in coordinators:
        assert isinstance(unit._mqtt_client, MagicMock)
        unit._mqtt_client.send_get_all.assert_not_called()


def _task_blocks(report: bytes) -> bytes:
    header = dict(_walk(report))[1]
    pdata = dict(_walk(header))[1]
    return dict(_walk(pdata))[40]


@pytest.fixture
def stream_clock(monkeypatch: pytest.MonkeyPatch) -> Callable[[float], None]:
    now = 100.0
    clock = SimpleNamespace(monotonic=lambda: now)
    for module in ("set_commands", "state_apply"):
        monkeypatch.setattr(
            f"custom_components.ecoflow_energy.coordinator.{module}.time", clock
        )

    def set_time(timestamp: float) -> None:
        nonlocal now
        now = timestamp

    return set_time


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


async def test_matching_report_allows_only_the_unit_that_received_it(
    hass: HomeAssistant,
    enhanced_config_entry: MockConfigEntry,
    stream_clock: Callable[[float], None],
) -> None:
    first, second = _pair(hass, enhanced_config_entry, _readback())
    first_number = _number(first, "scheduled_charge_power_w")
    second_number = _number(second, "scheduled_charge_power_w")
    first_members = ((UNIT_A, 95, 1200), MEMBERS[1])

    async def slow_publish(_payload: bytes, *, label: str) -> bool:
        assert not first._stream_charge_writes
        # A long wait to publish must not consume the peer's protection.
        stream_clock(111.0)
        return True

    _sender(first).side_effect = slow_publish
    await first_number.async_set_native_value(1200)
    assert first._stream_charge_writes is second._stream_charge_writes
    assert isinstance(
        first._stream_charge_writes[GROUP_KEY], _PendingGroupedChargeWrite
    )

    with pytest.raises(HomeAssistantError) as err:
        await second_number.async_set_native_value(1400)
    assert err.value.translation_key == "set_command_not_ready"
    _sender(second).assert_not_awaited()

    _sender(first).reset_mock(side_effect=True)
    stream_clock(112.0)
    _apply(first, _readback(members=first_members))
    await first_number.async_set_native_value(1300)
    update, members = _write(first)
    assert (update[1], update[2]) == (2, SLOT)
    latest_members = ((UNIT_A, 95, 1300), MEMBERS[1])
    assert members == _settings(latest_members)

    stream_clock(113.0)
    _apply(second, _readback(members=first_members))
    with pytest.raises(HomeAssistantError) as stale:
        await second_number.async_set_native_value(1400)
    assert stale.value.translation_key == "set_command_not_ready"
    _sender(second).assert_not_awaited()

    stream_clock(114.0)
    _apply(second, _readback(members=latest_members))
    await second_number.async_set_native_value(1400)
    update, members = _write(second)
    assert (update[1], update[2]) == (2, SLOT)
    assert members == _settings((latest_members[0], (UNIT_B, 82, 1400)))
    _assert_no_get(first, second)


def _assert_not_ready(error: pytest.ExceptionInfo[HomeAssistantError]) -> None:
    assert error.value.translation_key == "set_command_not_ready"


@pytest.mark.parametrize("mismatch", ["before-send", "different-window"])
async def test_only_a_new_exact_report_matches_before_the_hold_expires(
    hass: HomeAssistant,
    enhanced_config_entry: MockConfigEntry,
    stream_clock: Callable[[float], None],
    mismatch: str,
) -> None:
    first, second = _pair(hass, enhanced_config_entry, _readback(enabled=True))
    stream_clock(101.0)
    await _switch(first).async_turn_on()
    if mismatch == "different-window":
        stream_clock(102.0)
        _apply(second, _readback(enabled=True, start=1380, end=420))

    switch = _switch(second)
    with pytest.raises(HomeAssistantError) as err:
        await switch.async_turn_off()
    _assert_not_ready(err)
    _sender(second).assert_not_awaited()

    stream_clock(103.0)
    _apply(second, _readback(enabled=True))
    await switch.async_turn_off()
    fields, members = _write(second)
    assert (fields[1], fields[2], fields[3], fields[7]) == (
        2,
        SLOT,
        0,
        encode_varint((360 << 16) | 1320),
    )
    assert members == _settings(MEMBERS)
    _assert_no_get(first, second)


async def test_pending_write_expires_after_ten_seconds_using_current_members(
    hass: HomeAssistant,
    enhanced_config_entry: MockConfigEntry,
    stream_clock: Callable[[float], None],
) -> None:
    first, second = _pair(hass, enhanced_config_entry, _readback())
    assert STREAM_GROUPED_CHARGE_HOLD_S == 10.0
    await _number(first, "scheduled_charge_power_w").async_set_native_value(1200)
    current = (MEMBERS[1], (UNIT_C, 88, 600))
    _apply(second, _readback(members=current, start=1380, end=420))
    number = _number(second, "scheduled_charge_power_w")

    stream_clock(109.99)
    with pytest.raises(HomeAssistantError) as err:
        await number.async_set_native_value(1400)
    _assert_not_ready(err)
    _sender(second).assert_not_awaited()

    stream_clock(110.0)
    await number.async_set_native_value(1400)
    fields, members = _write(second)
    assert (fields[1], fields[2], fields[7]) == (
        2,
        SLOT,
        encode_varint((420 << 16) | 1380),
    )
    assert members == _settings(((UNIT_B, 82, 1400), current[1]))
    _assert_no_get(first, second)


async def test_a_failed_publish_does_not_register_an_initial_group_guard(
    hass: HomeAssistant,
    enhanced_config_entry: MockConfigEntry,
    stream_clock: Callable[[float], None],
) -> None:
    first, second = _pair(hass, enhanced_config_entry, _readback())

    async def report_then_fail(_payload: bytes, *, label: str) -> bool:
        stream_clock(101.0)
        _apply(first, _readback(members=((UNIT_A, 95, 1200), MEMBERS[1])))
        return False

    _sender(first).side_effect = report_then_fail
    assert not await first.async_set_stream_ac5000_task_power("charge", 1200)
    assert not first._stream_charge_writes

    await _number(second, "scheduled_charge_power_w").async_set_native_value(1400)
    assert _write(second)[1] == _settings((MEMBERS[0], (UNIT_B, 82, 1400)))
    _assert_no_get(first, second)


async def test_a_failed_follow_up_keeps_the_previous_peer_guard(
    hass: HomeAssistant,
    enhanced_config_entry: MockConfigEntry,
    stream_clock: Callable[[float], None],
) -> None:
    first, second = _pair(hass, enhanced_config_entry, _readback())
    await _switch(first).async_turn_on()
    pending = first._stream_charge_writes[GROUP_KEY]

    stream_clock(101.0)
    _apply(first, _readback(enabled=True))
    _sender(first).reset_mock()
    _sender(first).return_value = False
    assert not await first.async_set_stream_ac5000_task_power("charge", 1200)
    assert _write(first)[1] == _settings(((UNIT_A, 95, 1200), MEMBERS[1]))
    assert second._stream_charge_writes[GROUP_KEY] is pending

    number = _number(second, "scheduled_charge_power_w")
    with pytest.raises(HomeAssistantError) as err:
        await number.async_set_native_value(1400)
    _assert_not_ready(err)
    _sender(second).assert_not_awaited()

    stream_clock(102.0)
    _apply(second, _readback(enabled=True))
    await number.async_set_native_value(1400)
    fields, members = _write(second)
    assert (fields[1], fields[2], fields[3]) == (2, SLOT, 1)
    assert members == _settings((MEMBERS[0], (UNIT_B, 82, 1400)))
    _assert_no_get(first, second)


@pytest.mark.parametrize("acknowledged", [True, False], ids=["success", "failure"])
@pytest.mark.parametrize("edit", ["power", "toggle"])
async def test_cancelled_group_edit_settles_publication_before_peer_can_write(
    hass: HomeAssistant,
    enhanced_config_entry: MockConfigEntry,
    monkeypatch: pytest.MonkeyPatch,
    stream_clock: Callable[[float], None],
    acknowledged: bool,
    edit: str,
) -> None:
    first, second = _pair(hass, enhanced_config_entry, _readback())
    worker_started = asyncio.Event()
    release_worker = Event()
    peer_started = asyncio.Event()
    stream_clock(101.0)
    client = first._mqtt_client
    assert isinstance(client, MagicMock)

    def publish(_payload: bytes, *, wait: bool) -> bool:
        assert wait
        hass.loop.call_soon_threadsafe(worker_started.set)
        assert release_worker.wait(timeout=5)
        return acknowledged

    def run_in_worker(target: Callable[[], bool]) -> asyncio.Future[bool]:
        # HA's test fixture runs executor jobs inline unless overridden.
        return hass.loop.run_in_executor(None, target)

    client.send_proto_set.side_effect = publish
    first.async_send_proto_set_command = AsyncMock(
        wraps=EcoFlowDeviceCoordinator.async_send_proto_set_command.__get__(first)
    )
    monkeypatch.setattr(hass, "async_add_executor_job", run_in_worker)
    peer_number = _number(second, "scheduled_charge_power_w")

    async def edit_peer() -> None:
        peer_started.set()
        await peer_number.async_set_native_value(1400)

    async def send_peer(_payload: bytes, *, label: str) -> bool:
        if not acknowledged:
            assert not second._stream_charge_writes
        return True

    _sender(second).side_effect = send_peer
    first_number = _number(first, "scheduled_charge_power_w")
    first_switch = _switch(first)
    first_edit = asyncio.create_task(
        first_number.async_set_native_value(1200)
        if edit == "power"
        else first_switch.async_turn_on()
    )
    tasks = [first_edit]
    try:
        await asyncio.wait_for(worker_started.wait(), timeout=2)
        first_edit.cancel()
        await asyncio.sleep(0)
        first_edit.cancel()
        peer_edit = asyncio.create_task(edit_peer())
        tasks.append(peer_edit)
        await asyncio.wait_for(peer_started.wait(), timeout=2)
        _sender(second).assert_not_awaited()
        assert not peer_edit.done()
        assert not second._stream_charge_writes

        release_worker.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(first_edit, timeout=2)

        assert first_number.native_value == (
            1200 if acknowledged and edit == "power" else 1500
        )
        assert first_switch.is_on is (acknowledged and edit == "toggle")
        members = ((UNIT_A, 95, 1200), MEMBERS[1]) if edit == "power" else MEMBERS
        enabled = edit == "toggle"
        fields, wire_members = _write(first)
        assert (fields[1], fields[2], fields[3]) == (2, SLOT, int(enabled))
        assert wire_members == _settings(members)
        client.send_proto_set.assert_called_once_with(
            _sender(first).call_args.args[0], wait=True
        )

        if acknowledged:
            with pytest.raises(HomeAssistantError) as err:
                await asyncio.wait_for(peer_edit, timeout=2)
            _assert_not_ready(err)
            _sender(second).assert_not_awaited()
            assert GROUP_KEY in second._stream_charge_writes

            stream_clock(102.0)
            await _push(second, _readback(enabled=enabled, members=members))
            await peer_number.async_set_native_value(1400)
        else:
            await asyncio.wait_for(peer_edit, timeout=2)
            members = MEMBERS
            enabled = False

        fields, wire_members = _write(second)
        assert (fields[1], fields[2], fields[3]) == (2, SLOT, int(enabled))
        assert wire_members == _settings((members[0], (UNIT_B, 82, 1400)))
        _assert_no_get(first, second)
    finally:
        release_worker.set()
        await asyncio.gather(*tasks, return_exceptions=True)


async def test_core_stop_keeps_grouped_publication_serialized(
    tmp_path: Path,
    enhanced_config_entry: MockConfigEntry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Use the real HA executor tracking and stop, without the inline executor
    # and additional shutdown in the hass fixture.
    hass = HomeAssistant(str(tmp_path))
    hass.config_entries = ConfigEntries(hass, {})
    first, second = _pair(hass, enhanced_config_entry, _readback())
    first_client = first._mqtt_client
    second_client = second._mqtt_client
    assert isinstance(first_client, MagicMock)
    assert isinstance(second_client, MagicMock)
    worker_started = asyncio.Event()
    disconnect_started = asyncio.Event()
    peer_disconnect_started = asyncio.Event()
    peer_started = asyncio.Event()
    release_worker = Event()
    release_disconnect = Event()
    release_peer_disconnect = Event()
    real_executor = hass.async_add_executor_job
    publications: list[asyncio.Future[object]] = []

    def run_in_worker(
        target: Callable[..., object], *args: object
    ) -> asyncio.Future[object]:
        job = real_executor(target, *args)
        if isinstance(target, partial) and target.func is first_client.send_proto_set:
            publications.append(job)
        return job

    def publish(_payload: bytes, *, wait: bool) -> bool:
        assert wait
        hass.loop.call_soon_threadsafe(worker_started.set)
        assert release_worker.wait(timeout=5)
        return True

    def disconnect() -> None:
        hass.loop.call_soon_threadsafe(disconnect_started.set)
        assert release_disconnect.wait(timeout=5)

    def disconnect_peer() -> None:
        hass.loop.call_soon_threadsafe(peer_disconnect_started.set)
        assert release_peer_disconnect.wait(timeout=5)

    async def stop_connections(_event: object) -> None:
        # Match the integration's sequential EVENT_HOMEASSISTANT_STOP handler.
        await first.async_shutdown()
        await second.async_shutdown()

    async def edit_peer() -> None:
        peer_started.set()
        await _number(second, "scheduled_charge_power_w").async_set_native_value(1400)

    monkeypatch.setattr(hass, "async_add_executor_job", run_in_worker)
    first_client.send_proto_set.side_effect = publish
    first_client.disconnect.side_effect = disconnect
    second_client.disconnect.side_effect = disconnect_peer
    first.async_send_proto_set_command = AsyncMock(
        wraps=EcoFlowDeviceCoordinator.async_send_proto_set_command.__get__(first)
    )
    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, stop_connections)
    first_edit = hass.async_create_task(
        _number(first, "scheduled_charge_power_w").async_set_native_value(1200)
    )
    tasks = [first_edit]
    shutdown = None
    try:
        await asyncio.wait_for(worker_started.wait(), timeout=2)
        peer_edit = hass.async_create_task(edit_peer())
        tasks.append(peer_edit)
        await asyncio.wait_for(peer_started.wait(), timeout=2)
        _sender(second).assert_not_awaited()

        shutdown = asyncio.create_task(hass.async_stop(force=True))
        tasks.append(shutdown)
        await asyncio.wait_for(disconnect_started.wait(), timeout=2)
        # HA has reached STOP while the publish worker still waits for PUBACK.
        # Cancelling the executor future now would release the group lock while
        # this worker could still deliver the first edit.
        (publication,) = publications
        assert not publication.done()
        assert not peer_edit.done()

        release_disconnect.set()
        await asyncio.wait_for(peer_disconnect_started.wait(), timeout=2)
        release_worker.set()
        await asyncio.wait_for(first_edit, timeout=2)
        with pytest.raises(HomeAssistantError) as err:
            await asyncio.wait_for(peer_edit, timeout=2)
        assert err.value.translation_key == "set_command_failed"
        release_peer_disconnect.set()
        await asyncio.wait_for(shutdown, timeout=2)
    finally:
        release_worker.set()
        release_disconnect.set()
        release_peer_disconnect.set()
        if shutdown is None:
            tasks.append(asyncio.create_task(hass.async_stop(force=True)))
        await asyncio.gather(*tasks, return_exceptions=True)

    fields, members = _write(first)
    assert (fields[1], fields[2]) == (2, SLOT)
    assert members == _settings(((UNIT_A, 95, 1200), MEMBERS[1]))
    first_client.send_proto_set.assert_called_once_with(
        _sender(first).call_args.args[0], wait=True
    )
    _sender(second).assert_not_awaited()
    first_client.send_get_all.assert_not_called()
    second_client.send_get_all.assert_not_called()


@pytest.mark.parametrize("matching_report", [True, False], ids=["match", "expire"])
async def test_empty_peer_list_does_not_add_charge_at_a_different_slot_during_hold(
    hass: HomeAssistant,
    enhanced_config_entry: MockConfigEntry,
    stream_clock: Callable[[float], None],
    matching_report: bool,
) -> None:
    grouped_slot = SLOT + 1
    first, second = _pair(hass, enhanced_config_entry, _readback(slot=grouped_slot))
    await _number(first, "scheduled_charge_power_w").async_set_native_value(1200)
    assert set(first._stream_charge_writes) == {
        (grouped_slot, frozenset((UNIT_A, UNIT_B)))
    }

    stream_clock(101.0)
    await _push(second, _task_reply(b"", seq=2))
    assert second.data is not None
    assert second.data["scheduled_charge_task_count"] == 0
    assert second.data["scheduled_task_slot_max"] == 0
    number = _number(second, "scheduled_charge_power_w")
    with pytest.raises(HomeAssistantError) as err:
        await number.async_set_native_value(1400)
    _assert_not_ready(err)
    _sender(second).assert_not_awaited()

    if matching_report:
        stream_clock(102.0)
        members = ((UNIT_A, 95, 1200), MEMBERS[1])
        await _push(second, _readback(members=members, slot=grouped_slot, seq=3))
        await number.async_set_native_value(1400)
        fields, wire_members = _write(second)
        assert (fields[1], fields[2], fields[3], fields[7]) == (
            2,
            grouped_slot,
            0,
            encode_varint((360 << 16) | 1320),
        )
        assert wire_members == _settings((members[0], (UNIT_B, 82, 1400)))
    else:
        stream_clock(110.0)
        await number.async_set_native_value(1400)
        fields, wire_members = _write(second)
        assert (fields[1], fields[2]) == (1, SLOT)
        assert wire_members == _settings(((UNIT_B, 100, 1400),))
        assert not second._stream_charge_writes
    _assert_no_get(first, second)


async def test_two_groups_keep_independent_holds_on_the_same_slot(
    hass: HomeAssistant,
    enhanced_config_entry: MockConfigEntry,
    stream_clock: Callable[[float], None],
) -> None:
    first, second = _pair(hass, enhanced_config_entry, _readback())
    other = ((UNIT_C, 90, 700), ("ES21TEST00000004", 85, 900))
    third, fourth = (
        _unit(
            hass,
            enhanced_config_entry,
            serial,
            _readback(members=other),
            first._stream_task_lock,
            first._stream_charge_writes,
        )
        for serial, _, _ in other
    )
    power = "scheduled_charge_power_w"
    await _number(first, power).async_set_native_value(1200)
    stream_clock(102.0)
    await _switch(third).async_turn_on()

    stream_clock(103.0)
    with pytest.raises(HomeAssistantError) as err:
        await _number(second, power).async_set_native_value(1400)
    _assert_not_ready(err)
    _sender(second).assert_not_awaited()

    # A report for A/B lets B edit without releasing C/D.
    changed = (UNIT_A, 95, 1200)
    _apply(second, _readback(members=(changed, MEMBERS[1])))
    await _number(second, power).async_set_native_value(1400)
    assert _write(second)[1] == _settings((changed, (UNIT_B, 82, 1400)))
    stream_clock(111.0)
    with pytest.raises(HomeAssistantError) as err:
        await _switch(fourth).async_turn_off()
    _assert_not_ready(err)
    _sender(fourth).assert_not_awaited()

    # C/D expires at 112 even though B has since updated A/B.
    stream_clock(112.0)
    await _switch(fourth).async_turn_off()
    assert _write(fourth)[1] == _settings(other)
    with pytest.raises(HomeAssistantError) as err:
        await _switch(first).async_turn_on()
    _assert_not_ready(err)
    _sender(first).assert_awaited_once()
    _assert_no_get(first, second, third, fourth)


async def test_grouped_power_edit_refuses_overlapping_whole_day_tasks(
    hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
) -> None:
    first, second = _pair(
        hass,
        enhanced_config_entry,
        _readback(enabled=True, start=0, end=1439, repeat=1, discharge_slot=2),
    )
    power = _number(first, "scheduled_charge_power_w")
    with pytest.raises(HomeAssistantError) as err:
        await power.async_set_native_value(1200)
    assert err.value.translation_key == "set_command_schedule_conflict"
    _sender(first).assert_not_awaited()
    assert not first._stream_charge_writes

    # The switch turns off optimistically. The last report still says ON.
    assert await first.async_set_stream_ac5000_task_enabled(2, "discharge", False)
    _sender(first).reset_mock()
    with pytest.raises(HomeAssistantError) as err:
        await power.async_set_native_value(1200)
    _assert_not_ready(err)
    _sender(first).assert_not_awaited()

    # With OFF confirmed, change only charge power and leave both tasks intact.
    charge = _task_blocks(_readback(enabled=True, start=0, end=1439, repeat=1))
    _apply(first, _task_reply(charge + _discharge_task(2, enabled=False), seq=2))
    await power.async_set_native_value(1200)
    fields, members = _write(first)
    assert (fields[1], fields[2], fields[3]) == (2, SLOT, 1)
    assert members == _settings(((UNIT_A, 95, 1200), MEMBERS[1]))
    _assert_no_get(first, second)


async def test_an_extra_discharge_task_does_not_hide_an_active_all_day_task(
    hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
) -> None:
    tasks = _task_blocks(_readback(enabled=True, start=0, end=1439, repeat=1))
    tasks += _discharge_task(2, enabled=False) + _discharge_task(3)
    first, second = _pair(hass, enhanced_config_entry, _task_reply(tasks, 1))
    with pytest.raises(HomeAssistantError) as err:
        await _number(first, "scheduled_charge_power_w").async_set_native_value(1200)
    assert err.value.translation_key == "set_command_schedule_conflict"
    _sender(first).assert_not_awaited()
    _assert_no_get(first, second)


async def test_pending_group_is_limited_to_its_members_and_slot(
    hass: HomeAssistant,
    enhanced_config_entry: MockConfigEntry,
    stream_clock: Callable[[float], None],
) -> None:
    first, second = _pair(hass, enhanced_config_entry, _readback())
    third = _unit(
        hass,
        enhanced_config_entry,
        UNIT_C,
        _readback(members=((UNIT_C, 90, 700),)),
        first._stream_task_lock,
        first._stream_charge_writes,
    )
    await _switch(first).async_turn_on()
    pending = first._stream_charge_writes[GROUP_KEY]
    stream_clock(101.0)

    await _number(third, "scheduled_charge_power_w").async_set_native_value(750)
    fields, members = _write(third)
    assert (fields[1], fields[2]) == (2, SLOT)
    assert members == _settings(((UNIT_C, 90, 750),))

    separate_slot = SLOT + 1
    tasks = _task_blocks(_readback()) + _task_blocks(
        _readback(members=(MEMBERS[1],), slot=separate_slot)
    )
    _apply(second, _task_reply(tasks, 1))
    await _switch(second, separate_slot).async_turn_on()
    fields, members = _write(second)
    assert (fields[1], fields[2], fields[3]) == (2, separate_slot, 1)
    assert members == _settings((MEMBERS[1],))
    assert first._stream_charge_writes == {GROUP_KEY: pending}

    _sender(second).reset_mock()
    with pytest.raises(HomeAssistantError) as err:
        await _switch(second).async_turn_off()
    _assert_not_ready(err)
    _sender(second).assert_not_awaited()
    _assert_no_get(first, second, third)


async def test_discharge_cannot_remove_a_grouped_whole_day_charge(
    hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
) -> None:
    first, second = _pair(
        hass, enhanced_config_entry, _readback(start=0, end=1439, repeat=1)
    )
    with pytest.raises(HomeAssistantError) as err:
        await _number(first, "scheduled_discharge_power_w").async_set_native_value(500)
    assert err.value.translation_key == "set_command_schedule_conflict"
    _sender(first).assert_not_awaited()
    _assert_no_get(first, second)


@pytest.mark.parametrize("existing_discharge", [False, True])
async def test_discharge_waits_before_removing_a_pending_group_slot(
    hass: HomeAssistant,
    enhanced_config_entry: MockConfigEntry,
    stream_clock: Callable[[float], None],
    existing_discharge: bool,
) -> None:
    first, second = _pair(
        hass, enhanced_config_entry, _readback(start=0, end=1439, repeat=1)
    )
    await _number(first, "scheduled_charge_power_w").async_set_native_value(1200)
    discharge_slot = SLOT + 1
    stream_clock(101.0)
    _apply(
        second,
        _readback(
            members=(MEMBERS[1],),
            start=0,
            end=1439,
            repeat=1,
            discharge_slot=discharge_slot if existing_discharge else None,
        ),
    )
    discharge = _number(second, "scheduled_discharge_power_w")
    with pytest.raises(HomeAssistantError) as err:
        await discharge.async_set_native_value(500)
    _assert_not_ready(err)
    _sender(second).assert_not_awaited()

    stream_clock(110.0)
    await discharge.async_set_native_value(500)
    removal, setting = _sender(second).await_args_list
    removal_fields = _task_set_fields(_pdata_of(removal))
    assert (removal_fields[1], removal_fields[2]) == (3, SLOT)
    setting_fields = _task_set_fields(_pdata_of(setting))
    assert setting_fields == {
        1: 2 if existing_discharge else 1,
        2: discharge_slot,
        3: 1,
        4: 0,
        5: 1,
        7: encode_varint(1439 << 16),
        9: encode_field_varint(1, 500),
    }
    _assert_no_get(first, second)
