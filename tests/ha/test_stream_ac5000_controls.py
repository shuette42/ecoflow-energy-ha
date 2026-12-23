"""Write-path tests for the STREAM AC 5000 (ES22) controls.

Every control here builds a `cmd_func=254 / cmd_id=38` config write and hands
it to the coordinator's proto SET sender. The frames themselves are checked
against the app's own bytes in `tests/test_stream_ac5000_commands.py`; these
tests cover what the entity does with them, which is where the device-specific
awkwardness lives: the SoC limits share one field, and a power setpoint is
really a rewrite of a scheduled task.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ecoflow_energy.const import (
    AUTH_METHOD_APP,
    CONF_AUTH_METHOD,
    CONF_DEVICES,
    CONF_MODE,
    DOMAIN,
    MODE_ENHANCED,
    STREAMAC5000_NUMBERS,
    STREAMAC5000_SELECTS,
    STREAMAC5000_SWITCHES,
)
from custom_components.ecoflow_energy.coordinator import (
    DeviceValueNotReported,
    EcoFlowDeviceCoordinator,
)
from custom_components.ecoflow_energy.ecoflow.parsers.stream_ac5000_proto import (
    parse_stream_ac5000_message,
)
from custom_components.ecoflow_energy.ecoflow.proto.decoder import (
    decode_header_message,
)
from custom_components.ecoflow_energy.ecoflow.proto_encoding import (
    encode_field_bytes,
    encode_field_varint,
    encode_varint,
)
from custom_components.ecoflow_energy.ecoflow.stream_ac5000_commands import (
    MAX_GRID_INPUT_POWER_W,
    TASK_REMOVE,
)
from custom_components.ecoflow_energy.number import EcoFlowNumber
from custom_components.ecoflow_energy.select import EcoFlowSelect
from custom_components.ecoflow_energy.switch import EcoFlowSwitch

from .test_stream_ac5000_entities import ES22_DEVICE

TASK_FRAMES = (
    Path(__file__).parent.parent
    / "fixtures"
    / "stream_ac5000"
    / "es22_task_frames_masked.json"
)
ISSUE_653_FRAMES = TASK_FRAMES.with_name("es22_653_task_list_masked.json")
# A get-all reply from an ES21 whose list holds a once task (repeat 4, dated
# 2026-08-16) beside a daily one.
ES21_ONCE_TASK = TASK_FRAMES.with_name("es21_once_task_masked.json")

# A task the device already reports: discharge, 00:00-23:00, 600 W, number 2.
REPORTED: dict[str, Any] = {
    "max_charge_soc_pct": 90,
    "min_discharge_soc_pct": 15,
    "work_mode": "custom",
    "scheduled_discharge_power_w": 600,
    "scheduled_discharge_start_min": 0,
    "scheduled_discharge_end_min": 1380,
    "scheduled_discharge_enabled": True,
    "scheduled_discharge_task_slot": 2,
    "scheduled_discharge_time_mode": 1,
    "scheduled_discharge_task_count": 1,
    "scheduled_discharge_settable_count": 1,
    "scheduled_charge_task_count": 0,
    "scheduled_charge_settable_count": 0,
    "scheduled_task_slot_max": 2,
}


def _coordinator(
    hass: HomeAssistant, entry: MockConfigEntry, data: dict[str, Any] | None = None
) -> EcoFlowDeviceCoordinator:
    entry.add_to_hass(hass)
    coordinator = EcoFlowDeviceCoordinator(hass, entry, ES22_DEVICE)
    coordinator._device_data = dict(REPORTED if data is None else data)
    coordinator.async_set_updated_data(dict(coordinator._device_data))
    coordinator.async_send_proto_set_command = AsyncMock(return_value=True)
    return coordinator


def _number(coordinator: EcoFlowDeviceCoordinator, key: str) -> EcoFlowNumber:
    defn = next(d for d in STREAMAC5000_NUMBERS if d.key == key)
    entity = EcoFlowNumber(coordinator, defn)
    entity.async_write_ha_state = MagicMock()  # type: ignore[misc]
    return entity


def _select(coordinator: EcoFlowDeviceCoordinator, key: str) -> EcoFlowSelect:
    defn = next(d for d in STREAMAC5000_SELECTS if d.key == key)
    entity = EcoFlowSelect(coordinator, defn)
    entity.async_write_ha_state = MagicMock()  # type: ignore[misc]
    return entity


def _sender(coordinator: EcoFlowDeviceCoordinator) -> AsyncMock:
    """Narrow the coordinator's mocked proto SET sender for assertions."""
    sender = coordinator.async_send_proto_set_command
    assert isinstance(sender, AsyncMock)
    return sender


def _sent(coordinator: EcoFlowDeviceCoordinator) -> tuple[dict, bytes]:
    """Return the header and pdata of the single frame that was sent."""
    _sender(coordinator).assert_called_once()
    payload = _sender(coordinator).call_args[0][0]
    assert isinstance(payload, bytes)
    headers, _ = decode_header_message(payload)
    assert headers
    return headers[0], bytes.fromhex(headers[0]["pdata"])


def _field_10(pdata: bytes) -> dict[int, int]:
    """Return config field 10 of a write payload as {subfield: value}."""
    for number, value in _walk(pdata):
        if number == 10 and isinstance(value, bytes):
            return {sub: val for sub, val in _walk(value) if isinstance(val, int)}
    raise AssertionError("no config field 10 in this payload")


def _walk(buf: bytes):
    """Yield (field number, value) for one level of a protobuf message."""
    offset = 0
    while offset < len(buf):
        key, offset = _varint(buf, offset)
        number, wire = key >> 3, key & 7
        value: int | bytes
        if wire == 0:
            value, offset = _varint(buf, offset)
        elif wire == 2:
            length, offset = _varint(buf, offset)
            value, offset = buf[offset : offset + length], offset + length
        else:  # pragma: no cover - not present in config writes
            raise AssertionError(f"unexpected wire type {wire}")
        yield number, value


def _varint(buf: bytes, offset: int) -> tuple[int, int]:
    result = shift = 0
    while True:
        byte = buf[offset]
        offset += 1
        result |= (byte & 0x7F) << shift
        shift += 7
        if not byte & 0x80:
            return result, offset


def _pdata_of(call) -> bytes:
    """Return the pdata of one recorded send, for multi-frame writes."""
    headers, _ = decode_header_message(call[0][0])
    assert headers
    return bytes.fromhex(headers[0]["pdata"])


def _last_pdata(coordinator: EcoFlowDeviceCoordinator) -> bytes:
    """The task itself, when a removal of the other kind went out first."""
    return _pdata_of(_sender(coordinator).call_args_list[-1])


def _config_field(pdata: bytes) -> int:
    """pdata always opens with field 1 naming the config field being written."""
    assert pdata[0] == 0x08
    return pdata[1]


def _switch(coordinator: EcoFlowDeviceCoordinator, key: str) -> EcoFlowSwitch:
    defn = next(d for d in STREAMAC5000_SWITCHES if d.key == key)
    entity = EcoFlowSwitch(coordinator, defn)
    entity.async_write_ha_state = MagicMock()  # type: ignore[misc]
    return entity


def _suspending_sender(coordinator: EcoFlowDeviceCoordinator) -> list[bytes]:
    """Replace the sender with one that yields, and collect the pdata it sent.

    An `AsyncMock` completes without ever handing control back to the event
    loop, so two concurrent writes could not interleave against one and a race
    test would pass whether or not the sequence is serialised.
    """
    sent: list[bytes] = []

    async def send(payload: bytes, label: str) -> bool:
        headers, _ = decode_header_message(payload)
        sent.append(bytes.fromhex(headers[0]["pdata"]))
        await asyncio.sleep(0)
        return True

    coordinator.async_send_proto_set_command = send
    return sent


def _task_op_and_kind(pdata: bytes) -> tuple[int, int]:
    """Read `39.1.1` operation and `39.1.2` task type out of a task write."""
    for operation in (1, 2, 3):
        for kind in (1, 2):
            if bytes([0x08, operation, 0x10, kind]) in pdata:
                return operation, kind
    raise AssertionError("not a scheduled-task frame")


class TestWorkModeSelect:
    async def test_writes_a_config_field_25_frame(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        coordinator = _coordinator(hass, enhanced_config_entry)
        entity = _select(coordinator, "work_mode")

        await entity.async_select_option("self_powered")

        header, pdata = _sent(coordinator)
        assert int(header["cmd_func"]) == 254
        assert int(header["cmd_id"]) == 38
        assert _config_field(pdata) == 25
        assert pdata[-1] == 0  # self_powered
        assert coordinator.data["work_mode"] == "self_powered"

    async def test_failed_write_raises_and_keeps_the_device_value(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        coordinator = _coordinator(hass, enhanced_config_entry)
        coordinator.async_send_proto_set_command = AsyncMock(return_value=False)
        entity = _select(coordinator, "work_mode")

        with pytest.raises(HomeAssistantError):
            await entity.async_select_option("self_powered")

        assert coordinator.data["work_mode"] == "custom"


class TestSocLimitNumbers:
    async def test_charge_limit_carries_the_current_discharge_limit(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """Config field 29 holds both, so the untouched one travels along."""
        coordinator = _coordinator(hass, enhanced_config_entry)
        entity = _number(coordinator, "max_charge_soc_pct")

        await entity.async_set_native_value(85)

        header, pdata = _sent(coordinator)
        assert int(header["cmd_id"]) == 38
        assert _config_field(pdata) == 29
        # field 29 = {1: charge, 2: discharge}
        assert pdata.endswith(bytes([0x08, 85, 0x10, 15]))

    async def test_discharge_limit_carries_the_current_charge_limit(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        coordinator = _coordinator(hass, enhanced_config_entry)
        entity = _number(coordinator, "min_discharge_soc_pct")

        await entity.async_set_native_value(20)

        _header, pdata = _sent(coordinator)
        assert pdata.endswith(bytes([0x08, 90, 0x10, 20]))

    async def test_refuses_when_the_counterpart_is_unknown(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """Guessing it would change a limit the user never touched.

        Reported as not-ready rather than unsupported: it clears with the next
        status frame, and "unsupported" sends the user looking for a device
        limitation that does not exist.
        """
        coordinator = _coordinator(hass, enhanced_config_entry, data={})
        entity = _number(coordinator, "max_charge_soc_pct")

        with pytest.raises(HomeAssistantError) as err:
            await entity.async_set_native_value(85)

        assert err.value.translation_key == "set_command_not_ready"
        _sender(coordinator).assert_not_called()

    async def test_a_limit_the_device_would_reject_is_not_sent(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """The device refuses a pair where the limits cross.

        Rejected rather than not-ready: both values are known and the pair is
        the problem, so retrying later would not help.
        """
        coordinator = _coordinator(hass, enhanced_config_entry)
        entity = _number(coordinator, "max_charge_soc_pct")

        with pytest.raises(HomeAssistantError) as err:
            await entity.async_set_native_value(10)

        assert err.value.translation_key == "set_value_rejected"
        _sender(coordinator).assert_not_called()

    @pytest.mark.parametrize(
        ("key", "value", "counterpart", "expected"),
        [
            (
                "max_charge_soc_pct",
                85.0,
                "min_discharge_soc_pct",
                bytes([0x08, 85, 0x10, 15]),
            ),
            (
                "min_discharge_soc_pct",
                20.0,
                "max_charge_soc_pct",
                bytes([0x08, 90, 0x10, 20]),
            ),
        ],
    )
    async def test_a_float_counterpart_still_writes(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
        key: str,
        value: float,
        counterpart: str,
        expected: bytes,
    ) -> None:
        """The counterpart is a float for several seconds after any write.

        `number.set_value` hands Home Assistant a float and the optimistic
        write stores exactly that until the device echoes the change, so a
        strict int check would refuse every consecutive write in that window.
        """
        data = dict(REPORTED)
        data[counterpart] = float(data[counterpart])
        coordinator = _coordinator(hass, enhanced_config_entry, data=data)
        entity = _number(coordinator, key)

        await entity.async_set_native_value(value)

        _header, pdata = _sent(coordinator)
        assert pdata.endswith(expected)

    async def test_reserve_level_refuses_before_the_flag_is_reported(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """Field 30 carries the on/off flag with the level, so both are needed."""
        coordinator = _coordinator(hass, enhanced_config_entry, data={})
        entity = _number(coordinator, "backup_reserve")

        with pytest.raises(HomeAssistantError) as err:
            await entity.async_set_native_value(40)

        assert err.value.translation_key == "set_command_not_ready"
        _sender(coordinator).assert_not_called()

    async def test_a_float_reserve_still_toggles_the_switch(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """Same problem one platform over: the level feeds the switch."""
        from custom_components.ecoflow_energy.const import STREAMAC5000_SWITCHES
        from custom_components.ecoflow_energy.switch import EcoFlowSwitch

        data = dict(REPORTED, backup_reserve_enabled=True, backup_reserve_pct=30.0)
        coordinator = _coordinator(hass, enhanced_config_entry, data=data)
        defn = next(
            d for d in STREAMAC5000_SWITCHES if d.key == "backup_reserve_switch"
        )
        entity = EcoFlowSwitch(coordinator, defn)
        entity.async_write_ha_state = MagicMock()  # type: ignore[misc]

        await entity.async_turn_off()

        _header, pdata = _sent(coordinator)
        assert pdata == bytes([0x08, 30, 0xF2, 0x01, 0x04, 0x08, 0, 0x10, 30])

    async def test_switch_refuses_before_the_level_is_reported(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """The level travels with the flag, so it cannot be guessed."""
        from custom_components.ecoflow_energy.const import STREAMAC5000_SWITCHES
        from custom_components.ecoflow_energy.switch import EcoFlowSwitch

        coordinator = _coordinator(hass, enhanced_config_entry, data={})
        defn = next(
            d for d in STREAMAC5000_SWITCHES if d.key == "backup_reserve_switch"
        )
        entity = EcoFlowSwitch(coordinator, defn)
        entity.async_write_ha_state = MagicMock()  # type: ignore[misc]

        with pytest.raises(HomeAssistantError) as err:
            await entity.async_turn_off()

        assert err.value.translation_key == "set_command_not_ready"
        _sender(coordinator).assert_not_called()


# The task list as the parser publishes it with no task of either kind.
NO_TASKS: dict[str, Any] = {
    "work_mode": "custom",
    "scheduled_charge_task_count": 0,
    "scheduled_charge_settable_count": 0,
    "scheduled_discharge_task_count": 0,
    "scheduled_discharge_settable_count": 0,
    "scheduled_task_slot_max": 0,
}

# A whole-day charge task this integration wrote, numbered 1.
WHOLE_DAY_CHARGE: dict[str, Any] = {
    **NO_TASKS,
    "scheduled_charge_power_w": 600,
    "scheduled_charge_enabled": True,
    "scheduled_charge_start_min": 0,
    "scheduled_charge_end_min": 1439,
    "scheduled_charge_task_slot": 1,
    "scheduled_charge_time_mode": 1,
    "scheduled_charge_time_param": 0,
    "scheduled_charge_soc_target": 80,
    "scheduled_charge_task_count": 1,
    "scheduled_charge_settable_count": 1,
    "scheduled_task_slot_max": 1,
}


def _task_block(pdata: bytes, index: int = 0) -> bytes:
    """Return the `39.1` (or `40.1`) task block at `index` of a task write."""
    for number, value in _walk(pdata):
        if number in (39, 40) and isinstance(value, bytes):
            blocks = [v for n, v in _walk(value) if n == 1 and isinstance(v, bytes)]
            return blocks[index]
    raise AssertionError("no task list in this payload")


def _frame_254_39(inner: bytes) -> bytes:
    """A minimal `254/39` status frame around `inner`."""
    header = (
        encode_field_bytes(1, inner)
        + encode_field_varint(8, 254)
        + encode_field_varint(9, 39)
    )
    return encode_field_bytes(1, header)


def _issue_653_frames() -> dict[str, dict]:
    frames = json.loads(ISSUE_653_FRAMES.read_text(encoding="utf-8"))["frames"]
    return {frame["role"]: frame for frame in frames}


def _issue_653_state() -> dict[str, Any]:
    """What the parser publishes for the reporter's three-task list."""
    frame = _issue_653_frames()["list_before_ha_write"]
    parsed = parse_stream_ac5000_message(bytes.fromhex(frame["hex"]))
    assert parsed is not None
    return dict(parsed, work_mode="custom")


class TestAFractionIsStoredAsSent:
    """The unit gets a whole number, so the store must hold the same one.

    A fraction left in the shared store reads as "not reported" to the next
    grouped write and blocks the partner control until the unit reports again.
    """

    @staticmethod
    def _unit(
        hass: HomeAssistant,
        entry: MockConfigEntry,
        prefix: str,
        data: dict[str, Any],
    ) -> EcoFlowDeviceCoordinator:
        entry.add_to_hass(hass)
        device = dict(ES22_DEVICE, sn=f"{prefix}TEST00000001")
        coordinator = EcoFlowDeviceCoordinator(hass, entry, device)
        coordinator._device_data = dict(data)
        coordinator.async_set_updated_data(dict(coordinator._device_data))
        coordinator.async_send_proto_set_command = AsyncMock(return_value=True)
        return coordinator

    @pytest.mark.parametrize("prefix", ["ES21", "ES22"])
    @pytest.mark.parametrize("value", [90.5, 90.0])
    async def test_a_fractional_charge_limit_does_not_block_the_discharge_limit(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
        prefix: str,
        value: float,
    ) -> None:
        coordinator = self._unit(hass, enhanced_config_entry, prefix, REPORTED)

        await _number(coordinator, "max_charge_soc_pct").async_set_native_value(value)

        assert coordinator.data["max_charge_soc_pct"] == 90
        assert _sender(coordinator).call_count == 1
        await _number(coordinator, "min_discharge_soc_pct").async_set_native_value(15)
        assert _sender(coordinator).call_count == 2

    @pytest.mark.parametrize("prefix", ["ES21", "ES22"])
    @pytest.mark.parametrize("level", [40.5, 40.0])
    async def test_a_fractional_reserve_does_not_block_the_switch(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
        prefix: str,
        level: float,
    ) -> None:
        from custom_components.ecoflow_energy.const import STREAMAC5000_SWITCHES

        data = dict(REPORTED, backup_reserve_enabled=True, backup_reserve_pct=30)
        coordinator = self._unit(hass, enhanced_config_entry, prefix, data)

        await _number(coordinator, "backup_reserve").async_set_native_value(level)

        assert coordinator.data["backup_reserve_pct"] == 40
        defn = next(
            d for d in STREAMAC5000_SWITCHES if d.key == "backup_reserve_switch"
        )
        switch = EcoFlowSwitch(coordinator, defn)
        switch.async_write_ha_state = MagicMock()  # type: ignore[misc]
        await switch.async_turn_off()
        assert _sender(coordinator).call_count == 2
        headers, _ = decode_header_message(_sender(coordinator).call_args[0][0])
        pdata = bytes.fromhex(headers[0]["pdata"])
        # Field 30 is the config id; the level (40) closes the inner message.
        assert pdata == bytes([0x08, 30, 0xF2, 0x01, 0x04, 0x08, 0, 0x10, 40])


class TestPowerSetpoints:
    async def test_the_reported_task_is_updated_in_place(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """Only the watts change: number, window and on/off stay the owner's."""
        coordinator = _coordinator(hass, enhanced_config_entry)
        entity = _number(coordinator, "scheduled_discharge_power_w")

        await entity.async_set_native_value(300)

        header, pdata = _sent(coordinator)
        assert int(header["cmd_id"]) == 38
        assert _config_field(pdata) == 39
        # operation 2 (update) naming 2, the number the device reported
        assert bytes([0x08, 2, 0x10, 2]) in pdata
        # the reported window 00:00-23:00, not a whole day
        assert encode_field_bytes(7, encode_varint((1380 << 16) | 0)) in pdata
        assert encode_field_bytes(7, encode_varint((1439 << 16) | 0)) not in pdata
        # field 9 = {1: 300}
        assert encode_field_bytes(9, encode_field_varint(1, 300)) in pdata

    async def test_a_disabled_task_stays_disabled(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """Switching a task off is the owner's choice; a power write keeps it."""
        data = dict(REPORTED, scheduled_discharge_enabled=False)
        coordinator = _coordinator(hass, enhanced_config_entry, data=data)
        entity = _number(coordinator, "scheduled_discharge_power_w")

        await entity.async_set_native_value(300)

        _header, pdata = _sent(coordinator)
        # enabled = 0, and field 4 stays 0 as in every app write: it is the
        # device's own "active now" flag, not the inverse of field 3
        assert bytes.fromhex("18002000") in pdata
        assert bytes.fromhex("18002001") not in pdata

    async def test_a_once_task_keeps_its_repeat_and_date(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """A power write sends the repeat back as reported, not daily (#653).

        The once task is the recorded block from an ES21 list, unchanged. It
        is framed alone because its list also holds a daily charge task, and
        with two settable charge tasks no setpoint is reported at all.
        """
        frame = json.loads(ES21_ONCE_TASK.read_text(encoding="utf-8"))["frames"][0]
        headers, _ = decode_header_message(bytes.fromhex(frame["hex"]))
        reply = next(
            h for h in headers if (h.get("cmd_func"), h.get("cmd_id")) == (254, 39)
        )
        once = _task_block(bytes.fromhex(reply["pdata"]), 1)
        parsed = parse_stream_ac5000_message(
            _frame_254_39(encode_field_bytes(40, encode_field_bytes(1, once)))
        )
        assert parsed is not None
        assert parsed["scheduled_charge_time_mode"] == 4
        assert parsed["scheduled_charge_time_param"] == 1037584
        coordinator = _coordinator(
            hass, enhanced_config_entry, data=dict(parsed, work_mode="custom")
        )

        await _number(coordinator, "scheduled_charge_power_w").async_set_native_value(
            1000
        )

        _header, pdata = _sent(coordinator)
        fields = dict(_walk(_task_block(pdata)))
        assert (fields[2], fields[4], fields[5], fields[6]) == (2, 0, 4, 1037584)

    async def test_an_unreported_repeat_refuses_the_write(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """No repeat reported yet: refuse, never fall back to daily."""
        data = dict(REPORTED)
        del data["scheduled_discharge_time_mode"]
        coordinator = _coordinator(hass, enhanced_config_entry, data=data)
        entity = _number(coordinator, "scheduled_discharge_power_w")

        with pytest.raises(HomeAssistantError) as err:
            await entity.async_set_native_value(300)

        assert err.value.translation_key == "set_command_not_ready"
        _sender(coordinator).assert_not_called()

    async def test_the_reporters_charge_task_keeps_its_window(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """Issue #653, driven from the reporter's own task list.

        A solar and grid charge task 22:00-23:30 (number 1), a Solar only
        charge task 14:00-15:00 (number 2), a discharge task 07:00-08:00
        (number 3). The old write removed the discharge task and turned the
        Solar only task into a whole-day grid task. Now exactly one frame goes
        out and it names task 1.
        """
        coordinator = _coordinator(hass, enhanced_config_entry, data=_issue_653_state())
        entity = _number(coordinator, "scheduled_charge_power_w")

        await entity.async_set_native_value(100)

        _header, pdata = _sent(coordinator)
        assert bytes([0x08, 2, 0x10, 1]) in pdata
        assert encode_field_bytes(7, encode_varint((1410 << 16) | 1320)) in pdata
        # the app's charge limit of 95 % goes back unchanged
        assert encode_field_varint(2, 95) in pdata

    async def test_the_update_matches_the_apps_own_edit(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """Byte for byte against the app's edit of the same task.

        At 09:10:17Z the app changed task 1 from 2000 W to 1500 W and sent the
        whole list. Its block for task 1 is what this write must produce from
        the list the device reported just before.
        """
        coordinator = _coordinator(hass, enhanced_config_entry, data=_issue_653_state())
        entity = _number(coordinator, "scheduled_charge_power_w")

        await entity.async_set_native_value(1500)

        _header, pdata = _sent(coordinator)
        app = _issue_653_frames()["app_power_edit_whole_list"]
        app_headers, _ = decode_header_message(bytes.fromhex(app["hex"]))
        app_pdata = bytes.fromhex(app_headers[0]["pdata"])
        # The recording carries the serial masked to a run of X.
        ours = _task_block(pdata).replace(ES22_DEVICE["sn"].encode(), b"X" * 16)
        assert len(ES22_DEVICE["sn"]) == 16
        assert ours == _task_block(app_pdata, 0)

    async def test_a_device_without_a_task_gets_one_for_the_whole_day(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """A setpoint means nothing without a task, so one is added."""
        coordinator = _coordinator(hass, enhanced_config_entry, data=dict(NO_TASKS))
        entity = _number(coordinator, "scheduled_discharge_power_w")

        await entity.async_set_native_value(500)

        _header, pdata = _sent(coordinator)
        # operation 1 (add), numbered 1, the next free number
        assert bytes([0x08, 1, 0x10, 1]) in pdata
        # enabled = 1, field 4 = 0
        assert bytes.fromhex("18012000") in pdata
        # 00:00 to 23:59
        assert encode_field_bytes(7, encode_varint((1439 << 16) | 0)) in pdata

    async def test_an_add_takes_the_number_after_the_highest(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """The app numbered its own third task 3 (09:08:13Z in #653)."""
        data = dict(NO_TASKS, scheduled_task_slot_max=4)
        coordinator = _coordinator(hass, enhanced_config_entry, data=data)
        entity = _number(coordinator, "scheduled_charge_power_w")

        await entity.async_set_native_value(300)

        assert bytes([0x08, 1, 0x10, 5]) in _last_pdata(coordinator)

    async def test_the_charge_target_soc_is_carried_over(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """It decides what charging does, so a power change must not reset it."""
        coordinator = _coordinator(
            hass, enhanced_config_entry, data=dict(WHOLE_DAY_CHARGE)
        )
        entity = _number(coordinator, "scheduled_charge_power_w")

        await entity.async_set_native_value(700)

        pdata = _last_pdata(coordinator)
        assert encode_field_varint(2, 80) in pdata
        assert encode_field_varint(2, 100) not in pdata

    async def test_a_target_cleared_by_the_device_is_not_reused(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """Deleting the charge task in the app takes its target with it.

        The read path clears every `scheduled_charge_` key when a task list
        arrives without a charge task, the target included, so the next charge
        write has nothing to carry over and falls back to 100 percent.
        """
        data = dict(NO_TASKS, scheduled_charge_soc_target=None)
        coordinator = _coordinator(hass, enhanced_config_entry, data=data)
        entity = _number(coordinator, "scheduled_charge_power_w")

        await entity.async_set_native_value(600)

        pdata = _last_pdata(coordinator)
        assert encode_field_varint(2, 100) in pdata

    async def test_charge_power_is_per_device(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """A charge task names the device it applies to, a discharge one does not."""
        coordinator = _coordinator(hass, enhanced_config_entry, data=dict(NO_TASKS))
        entity = _number(coordinator, "scheduled_charge_power_w")

        await entity.async_set_native_value(600)

        assert ES22_DEVICE["sn"].encode() in _last_pdata(coordinator)

    async def test_zero_is_writable(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """A 0 W discharge task parks the battery; no task at all does not."""
        coordinator = _coordinator(hass, enhanced_config_entry)
        entity = _number(coordinator, "scheduled_discharge_power_w")

        await entity.async_set_native_value(0)

        _header, pdata = _sent(coordinator)
        assert bytes.fromhex("4a020800") in pdata

    async def test_a_whole_day_task_of_the_other_kind_is_removed_first(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """Two whole-day tasks overlap and the device then acts on neither."""
        data = dict(
            WHOLE_DAY_CHARGE, scheduled_charge_task_slot=2, scheduled_task_slot_max=2
        )
        coordinator = _coordinator(hass, enhanced_config_entry, data=data)
        client = MagicMock()
        coordinator._mqtt_client = client

        async def send_without_group_guard(_payload: bytes, *, label: str) -> bool:
            assert not coordinator._stream_charge_writes
            return True

        _sender(coordinator).side_effect = send_without_group_guard
        entity = _number(coordinator, "scheduled_discharge_power_w")

        await entity.async_set_native_value(300)

        sent = _sender(coordinator).call_args_list
        assert len(sent) == 2
        # operation 3 (remove) naming 2, the number reported, and it goes first
        assert bytes([0x08, 3, 0x10, 2]) in _pdata_of(sent[0])
        # operation 1 (add) at the next free number
        assert bytes([0x08, 1, 0x10, 3]) in _pdata_of(sent[1])
        assert coordinator.data["scheduled_charge_soc_target"] == 80
        assert not coordinator._stream_charge_writes
        client.send_get_all.assert_not_called()

    async def test_a_parked_charge_task_from_a_real_frame_is_removed_first(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """The whole chain from the 2026-08-08 incident, on the real frame.

        An optimiser parked this device with a 0 W charge task. A task at 0 W
        omits its watts, so the readback carried no power for it, so every
        later discharge write skipped the removal and landed on top of it. The
        device sat at its 200 W base output for 39 minutes while Home Assistant
        reported success on every write.

        Driven from the captured frame rather than from a hand-written state,
        because the defect was in what the frame decodes to. Seeding the state
        directly would pass either way.
        """
        frames = json.loads(TASK_FRAMES.read_text(encoding="utf-8"))["frames"]
        parsed = parse_stream_ac5000_message(bytes.fromhex(frames[1]["hex"]))
        assert parsed is not None
        coordinator = _coordinator(
            hass, enhanced_config_entry, data=dict(parsed, work_mode="custom")
        )
        entity = _number(coordinator, "scheduled_discharge_power_w")

        await entity.async_set_native_value(300)

        sent = _sender(coordinator).call_args_list
        assert len(sent) == 2, "the parked charge task was not removed"
        # operation 3 (remove) naming task 1, the parked charge task
        assert bytes([0x08, 3, 0x10, 1]) in _pdata_of(sent[0])

    async def test_nothing_is_removed_when_there_is_no_other_task(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        coordinator = _coordinator(hass, enhanced_config_entry, data=dict(NO_TASKS))
        entity = _number(coordinator, "scheduled_discharge_power_w")

        await entity.async_set_native_value(300)

        assert len(_sender(coordinator).call_args_list) == 1

    async def test_the_reporters_discharge_task_keeps_its_window(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """Issue #653, the discharge side: task 3, 07:00-08:00, alone.

        Two charge tasks stand beside it, neither of them whole-day, so
        nothing is removed and exactly one frame goes out.
        """
        coordinator = _coordinator(hass, enhanced_config_entry, data=_issue_653_state())
        entity = _number(coordinator, "scheduled_discharge_power_w")

        await entity.async_set_native_value(600)

        _header, pdata = _sent(coordinator)
        assert bytes([0x08, 2, 0x10, 3]) in pdata
        assert encode_field_bytes(7, encode_varint((480 << 16) | 420)) in pdata
        assert encode_field_bytes(9, encode_field_varint(1, 600)) in pdata

    async def test_an_update_beside_a_whole_day_task_removes_it_first(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """The pair from 2026-08-08: both kinds whole-day, the device idles."""
        data = dict(
            WHOLE_DAY_CHARGE,
            scheduled_discharge_power_w=300,
            scheduled_discharge_enabled=True,
            scheduled_discharge_start_min=0,
            scheduled_discharge_end_min=1439,
            scheduled_discharge_task_slot=2,
            scheduled_discharge_time_mode=1,
            scheduled_discharge_task_count=1,
            scheduled_discharge_settable_count=1,
            scheduled_task_slot_max=2,
        )
        coordinator = _coordinator(hass, enhanced_config_entry, data=data)
        entity = _number(coordinator, "scheduled_discharge_power_w")

        await entity.async_set_native_value(500)

        sent = _sender(coordinator).call_args_list
        assert len(sent) == 2
        assert bytes([0x08, 3, 0x10, 1]) in _pdata_of(sent[0])
        assert bytes([0x08, 2, 0x10, 2]) in _pdata_of(sent[1])

    async def test_a_failed_removal_stops_the_update_too(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """Same rule as on the add path: the pair would stay."""
        data = dict(
            WHOLE_DAY_CHARGE,
            scheduled_discharge_power_w=300,
            scheduled_discharge_enabled=True,
            scheduled_discharge_start_min=0,
            scheduled_discharge_end_min=1439,
            scheduled_discharge_task_slot=2,
            scheduled_discharge_time_mode=1,
            scheduled_discharge_task_count=1,
            scheduled_discharge_settable_count=1,
        )
        coordinator = _coordinator(hass, enhanced_config_entry, data=data)
        _sender(coordinator).return_value = False
        entity = _number(coordinator, "scheduled_discharge_power_w")

        with pytest.raises(HomeAssistantError):
            await entity.async_set_native_value(500)

        assert len(_sender(coordinator).call_args_list) == 1

    async def test_a_list_read_only_in_part_stops_the_write(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """Counts from an earlier list must not steer a write.

        The earlier list held no discharge task. The next one carries a block
        that cannot be read, which may be a new discharge task, so a write
        refuses rather than adding one beside it.
        """
        coordinator = _coordinator(hass, enhanced_config_entry, data=dict(NO_TASKS))
        kindless = encode_field_varint(2, 1) + encode_field_bytes(7, encode_varint(60))
        partial = parse_stream_ac5000_message(
            _frame_254_39(encode_field_bytes(40, encode_field_bytes(1, kindless)))
        )
        assert partial is not None
        coordinator._device_data.update(partial)
        coordinator.async_set_updated_data(dict(coordinator._device_data))
        entity = _number(coordinator, "scheduled_discharge_power_w")

        with pytest.raises(HomeAssistantError) as err:
            await entity.async_set_native_value(300)

        assert err.value.translation_key == "set_command_not_ready"
        _sender(coordinator).assert_not_called()

    async def test_the_other_kind_with_its_own_window_is_kept_on_an_update(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """The update keeps its window, so nothing new can overlap (#653)."""
        data = dict(
            WHOLE_DAY_CHARGE,
            scheduled_discharge_power_w=300,
            scheduled_discharge_enabled=True,
            scheduled_discharge_start_min=420,
            scheduled_discharge_end_min=480,
            scheduled_discharge_task_slot=2,
            scheduled_discharge_time_mode=1,
            scheduled_discharge_task_count=1,
            scheduled_discharge_settable_count=1,
        )
        coordinator = _coordinator(hass, enhanced_config_entry, data=data)
        entity = _number(coordinator, "scheduled_charge_power_w")

        await entity.async_set_native_value(900)

        _header, pdata = _sent(coordinator)
        assert bytes([0x08, 2, 0x10, 1]) in pdata

    async def test_a_whole_day_task_with_a_wrapping_window_is_updated(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """The app's 00:00-00:00 (+1) comes back as it was reported (#653)."""
        data = dict(
            WHOLE_DAY_CHARGE,
            scheduled_charge_start_min=0,
            scheduled_charge_end_min=0,
        )
        coordinator = _coordinator(hass, enhanced_config_entry, data=data)
        entity = _number(coordinator, "scheduled_charge_power_w")

        await entity.async_set_native_value(900)

        _header, pdata = _sent(coordinator)
        task = _task_block(pdata)
        assert bytes([0x08, 2, 0x10, 1]) in task
        # field 7 holding (0 << 16) | 0, exactly what the device reported
        assert bytes.fromhex("3a0100") in task

    async def test_the_removed_task_stops_being_reported(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """The device never retracts a deleted task, so this has to.

        It stops mentioning the task instead, and the parser's clear-everything
        branch needs an empty task list, which the replacement task prevents.
        """
        coordinator = _coordinator(
            hass, enhanced_config_entry, data=dict(WHOLE_DAY_CHARGE)
        )
        entity = _number(coordinator, "scheduled_discharge_power_w")

        await entity.async_set_native_value(300)

        for key in (
            "scheduled_charge_power_w",
            "scheduled_charge_enabled",
            "scheduled_charge_start_min",
            "scheduled_charge_end_min",
            "scheduled_charge_task_slot",
            "scheduled_charge_time_mode",
            "scheduled_charge_time_param",
        ):
            assert coordinator.data[key] is None
            assert coordinator.device_data[key] is None
        assert coordinator.data["scheduled_charge_task_count"] == 0
        # The app's charge limit. Clearing it too would reset a task set to
        # stop at 80% into charging to 100% on the next charge write.
        assert coordinator.data["scheduled_charge_soc_target"] == 80
        assert coordinator.data["scheduled_discharge_power_w"] == 300

    async def test_a_second_write_before_the_readback_waits_for_it(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """An added task's number is the device's to report, never a guess.

        The add is seeded, so the second write does not add another task. It
        refuses as "not ready" until the readback names the task, seconds
        later, and sends nothing.
        """
        coordinator = _coordinator(hass, enhanced_config_entry, data=dict(NO_TASKS))
        entity = _number(coordinator, "scheduled_discharge_power_w")

        await entity.async_set_native_value(300)
        _sender(coordinator).reset_mock()
        with pytest.raises(HomeAssistantError) as err:
            await entity.async_set_native_value(400)

        assert err.value.translation_key == "set_command_not_ready"
        _sender(coordinator).assert_not_called()

    async def test_a_failed_removal_does_not_write_the_new_task(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """Writing anyway would leave exactly the overlapping pair."""
        coordinator = _coordinator(
            hass, enhanced_config_entry, data=dict(WHOLE_DAY_CHARGE)
        )
        _sender(coordinator).return_value = False
        entity = _number(coordinator, "scheduled_discharge_power_w")

        with pytest.raises(HomeAssistantError):
            await entity.async_set_native_value(300)

        assert len(_sender(coordinator).call_args_list) == 1
        # The task may well still be there, so it stays reported.
        assert coordinator.data["scheduled_charge_power_w"] == 600

    @pytest.mark.parametrize(
        ("data", "key"),
        [
            pytest.param(
                {
                    "scheduled_discharge_task_count": 2,
                    "scheduled_discharge_settable_count": 2,
                },
                "scheduled_discharge_power_w",
                id="two-discharge-tasks",
            ),
            pytest.param(
                {
                    "scheduled_charge_task_count": 1,
                    "scheduled_charge_settable_count": 0,
                },
                "scheduled_charge_power_w",
                id="solar-only-charge-task",
            ),
            pytest.param(
                {
                    "scheduled_discharge_power_w": 800,
                    "scheduled_discharge_enabled": True,
                    "scheduled_discharge_start_min": 420,
                    "scheduled_discharge_end_min": 480,
                    "scheduled_discharge_task_slot": 3,
                    "scheduled_discharge_task_count": 1,
                    "scheduled_discharge_settable_count": 1,
                },
                "scheduled_charge_power_w",
                id="other-kind-with-own-window",
            ),
        ],
    )
    async def test_an_ambiguous_schedule_is_refused(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
        data: dict[str, Any],
        key: str,
    ) -> None:
        """No single task this power belongs to: refuse, send nothing (#653)."""
        coordinator = _coordinator(
            hass, enhanced_config_entry, data=dict(NO_TASKS, **data)
        )
        entity = _number(coordinator, key)

        with pytest.raises(HomeAssistantError) as err:
            await entity.async_set_native_value(300)

        assert err.value.translation_key == "set_command_schedule_conflict"
        _sender(coordinator).assert_not_called()

    async def test_refuses_before_a_task_list_was_read(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """Every get-all carries the list, an empty one included."""
        coordinator = _coordinator(
            hass, enhanced_config_entry, data={"work_mode": "custom"}
        )
        entity = _number(coordinator, "scheduled_discharge_power_w")

        with pytest.raises(HomeAssistantError) as err:
            await entity.async_set_native_value(300)

        assert err.value.translation_key == "set_command_not_ready"
        _sender(coordinator).assert_not_called()

    async def test_warns_when_the_mode_cannot_act_on_it(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The write succeeds and the device ignores it, which is worth saying."""
        data = dict(REPORTED, work_mode="self_powered")
        coordinator = _coordinator(hass, enhanced_config_entry, data=data)
        entity = _number(coordinator, "scheduled_discharge_power_w")

        await entity.async_set_native_value(300)

        _sender(coordinator).assert_called_once()
        assert "custom mode" in caplog.text

    async def test_no_warning_in_custom_mode(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        coordinator = _coordinator(hass, enhanced_config_entry)
        entity = _number(coordinator, "scheduled_discharge_power_w")

        await entity.async_set_native_value(300)

        assert "custom mode" not in caplog.text

    async def test_failed_write_raises_and_keeps_the_device_value(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        coordinator = _coordinator(hass, enhanced_config_entry)
        coordinator.async_send_proto_set_command = AsyncMock(return_value=False)
        entity = _number(coordinator, "scheduled_discharge_power_w")

        with pytest.raises(HomeAssistantError):
            await entity.async_set_native_value(300)

        assert coordinator.data["scheduled_discharge_power_w"] == 600


class TestConcurrentWrites:
    """Two controls writing one config field at the same moment.

    Home Assistant runs service calls to different entities as concurrent
    tasks, and every write on this device reads what the device currently
    reports before it can build its frame. Interleaved, each one acts on the
    state from before the other's write.
    """

    @pytest.mark.parametrize("first", ["charge", "discharge"])
    async def test_two_power_writes_never_leave_two_tasks(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry, first: str
    ) -> None:
        """The pair the remove-then-write sequence exists to prevent.

        Interleaved, the discharge write removes the charge task while the
        charge write is deciding it has no sibling to remove, and both then
        write. The device reports overlapping time periods and acts on
        neither, while both entities report success.

        Both starting orders are covered because only one of them is harmful,
        and nothing decides which one Home Assistant runs. When the discharge
        write goes first, the charge write finds a task it may only remove by
        the number the readback has not named yet, and refuses as "not ready"
        rather than guessing it.
        """
        coordinator = _coordinator(
            hass, enhanced_config_entry, data=dict(WHOLE_DAY_CHARGE)
        )
        sent = _suspending_sender(coordinator)

        writes = [
            _number(coordinator, "scheduled_charge_power_w").async_set_native_value(
                700
            ),
            _number(coordinator, "scheduled_discharge_power_w").async_set_native_value(
                300
            ),
        ]
        if first == "discharge":
            writes.reverse()
        results = await asyncio.gather(*writes, return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                assert isinstance(result, HomeAssistantError)
                assert result.translation_key == "set_command_not_ready"

        held = {1}  # the charge task the device starts with
        for pdata in sent:
            operation, kind = _task_op_and_kind(pdata)
            if operation == TASK_REMOVE:
                held.discard(kind)
            else:
                held.add(kind)
            assert len(held) <= 1, "the device was left holding both tasks"
        assert len(held) == 1

    async def test_two_soc_limit_writes_keep_both_changes(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """Field 29 holds both limits, so the loser's change is reverted.

        Interleaved, each write carries the other's value from before it was
        changed, and whichever frame lands second undoes the first.
        """
        coordinator = _coordinator(hass, enhanced_config_entry)
        sent = _suspending_sender(coordinator)

        await asyncio.gather(
            _number(coordinator, "max_charge_soc_pct").async_set_native_value(85),
            _number(coordinator, "min_discharge_soc_pct").async_set_native_value(20),
        )

        # field 29 = {1: charge, 2: discharge}
        assert sent[-1].endswith(bytes([0x08, 85, 0x10, 20]))

    async def test_the_reserve_switch_and_its_level_keep_both_changes(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """Field 30's two halves sit on two platforms.

        A per-platform lock could not cover this one, which is why the
        serialisation belongs to the coordinator.
        """
        data = dict(REPORTED, backup_reserve_enabled=False, backup_reserve_pct=30)
        coordinator = _coordinator(hass, enhanced_config_entry, data=data)
        sent = _suspending_sender(coordinator)

        await asyncio.gather(
            _number(coordinator, "backup_reserve").async_set_native_value(60),
            _switch(coordinator, "backup_reserve_switch").async_turn_on(),
        )

        # field 30 = {1: on/off, 2: level}
        assert sent[-1].endswith(bytes([0x08, 1, 0x10, 60]))


class TestBackupSocketSwitch:
    """The one config write on this device that reads nothing before sending.

    It goes through the coordinator like every other config write here, so the
    lock can serialise it against a write that does read first. That routing is
    what these two cover: the frame has to arrive at the wire unchanged by it.
    """

    async def test_turning_it_on_writes_config_field_19(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        coordinator = _coordinator(hass, enhanced_config_entry)
        entity = _switch(coordinator, "backup_socket_switch")

        await entity.async_turn_on()

        header, pdata = _sent(coordinator)
        assert int(header["cmd_func"]) == 254
        assert int(header["cmd_id"]) == 38
        assert _config_field(pdata) == 19
        assert pdata[-1] == 1

    async def test_a_failed_write_raises(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        coordinator = _coordinator(hass, enhanced_config_entry)
        coordinator.async_send_proto_set_command = AsyncMock(return_value=False)
        entity = _switch(coordinator, "backup_socket_switch")

        with pytest.raises(HomeAssistantError):
            await entity.async_turn_on()


class TestGridOutputPower:
    """The grid-tied output setpoint, config field 10.

    Its bound is not the model rating but a ceiling the device reports on
    `f10.6`, and its write carries two companion values that belong to the
    unit rather than to the caller. Both are places a plausible-looking
    shortcut would be silently wrong on somebody else's hardware.
    """

    REPORTED_WITH_FIELD_10 = {
        **REPORTED,
        "max_grid_output_power_w": 2000,
        "_grid_output_field_4": 21,
        "_grid_output_field_5": 800,
        "_grid_output_ceiling_w": 2500,
    }

    async def test_the_write_reproduces_the_recorded_app_frame(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """Not a hand-written expectation: this is the payload the EcoFlow
        app put on the wire for the same change on a live ES21 (#231).
        """
        recorded = json.loads(
            (
                Path(__file__).parents[1]
                / "fixtures/stream_ac5000/es21_write_frames_masked.json"
            ).read_text()
        )["frames"][1]
        expected = bytes.fromhex(
            decode_header_message(bytes.fromhex(recorded["hex"]))[0][0]["pdata"]
        )
        coordinator = _coordinator(
            hass, enhanced_config_entry, self.REPORTED_WITH_FIELD_10
        )
        entity = _number(coordinator, "max_grid_output_power_w")

        await entity.async_set_native_value(1000)

        _, pdata = _sent(coordinator)
        assert pdata == expected

    async def test_a_unit_reporting_other_companions_sends_those(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """The values are read per write, not captured once at setup.

        An ES22 reported 5 and 600 where the recorded ES21 has 21 and 800, so
        a build that reused the recorded pair would be wrong on the other
        model and no assertion on the setpoint alone would catch it.
        """
        coordinator = _coordinator(
            hass,
            enhanced_config_entry,
            {
                **self.REPORTED_WITH_FIELD_10,
                "_grid_output_field_4": 5,
                "_grid_output_field_5": 600,
            },
        )
        entity = _number(coordinator, "max_grid_output_power_w")

        await entity.async_set_native_value(1000)

        _, pdata = _sent(coordinator)
        assert _field_10(pdata) == {1: 1000, 4: 5, 5: 600}

    async def test_nothing_is_sent_before_the_device_reported_the_companions(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """A guessed companion would put another unit's numbers on the wire."""
        coordinator = _coordinator(
            hass, enhanced_config_entry, {"max_grid_output_power_w": 2000}
        )
        entity = _number(coordinator, "max_grid_output_power_w")

        with pytest.raises(HomeAssistantError):
            await entity.async_set_native_value(1000)

        _sender(coordinator).assert_not_called()

    async def test_the_reported_ceiling_narrows_the_slider(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """An ES22 was seen at a 600 W ceiling on a unit rated 2500."""
        coordinator = _coordinator(
            hass,
            enhanced_config_entry,
            {**self.REPORTED_WITH_FIELD_10, "_grid_output_ceiling_w": 600},
        )
        entity = _number(coordinator, "max_grid_output_power_w")

        assert entity.native_max_value == 600
        assert entity.native_min_value == 0

    async def test_an_implausible_ceiling_falls_back_to_the_declared_top(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """Above 7200 W is a sentinel or a field that changed meaning, so it
        counts as not reported and is never clamped to the plausible maximum.
        """
        coordinator = _coordinator(
            hass,
            enhanced_config_entry,
            {**self.REPORTED_WITH_FIELD_10, "_grid_output_ceiling_w": 9999},
        )
        entity = _number(coordinator, "max_grid_output_power_w")

        assert entity.native_max_value == 2500

    @pytest.mark.parametrize(
        ("ceiling", "expected"),
        [(3500, 3500), (7200, 7200), (7201, 2500), (0, 2500), (None, 2500)],
    )
    async def test_the_reported_ceiling_is_the_top_of_the_slider(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
        ceiling: int | None,
        expected: int,
    ) -> None:
        """3500 on a two-pack ES21 (#872), 7200 on a linked pair (#401)."""
        data = dict(self.REPORTED_WITH_FIELD_10)
        if ceiling is None:
            data.pop("_grid_output_ceiling_w")
        else:
            data["_grid_output_ceiling_w"] = ceiling
        coordinator = _coordinator(hass, enhanced_config_entry, data)
        entity = _number(coordinator, "max_grid_output_power_w")

        assert entity.native_max_value == expected
        assert entity.native_min_value == 0

    async def test_3000_is_sent_at_a_3500_ceiling(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        coordinator = _coordinator(
            hass,
            enhanced_config_entry,
            {**self.REPORTED_WITH_FIELD_10, "_grid_output_ceiling_w": 3500},
        )

        assert await coordinator.async_set_stream_ac5000_grid_output_power(3000)

        _, pdata = _sent(coordinator)
        assert _field_10(pdata) == {1: 3000, 4: 21, 5: 800}

    async def test_the_coordinator_refuses_above_the_ceiling(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """Checked again under the lock: the ceiling may have moved."""
        coordinator = _coordinator(
            hass,
            enhanced_config_entry,
            {**self.REPORTED_WITH_FIELD_10, "_grid_output_ceiling_w": 800},
        )

        with pytest.raises(ValueError, match=r"0\.\.800"):
            await coordinator.async_set_stream_ac5000_grid_output_power(1000)

        _sender(coordinator).assert_not_called()

    async def test_the_entity_turns_the_refusal_into_a_service_error(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        coordinator = _coordinator(
            hass,
            enhanced_config_entry,
            {**self.REPORTED_WITH_FIELD_10, "_grid_output_ceiling_w": 800},
        )
        entity = _number(coordinator, "max_grid_output_power_w")

        with pytest.raises(HomeAssistantError):
            await entity.async_set_native_value(1000)

        _sender(coordinator).assert_not_called()

    async def test_without_a_ceiling_the_fallback_bounds_the_write(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        data = dict(self.REPORTED_WITH_FIELD_10)
        data.pop("_grid_output_ceiling_w")
        coordinator = _coordinator(hass, enhanced_config_entry, data)

        with pytest.raises(ValueError, match=r"0\.\.2500"):
            await coordinator.async_set_stream_ac5000_grid_output_power(2501)
        _sender(coordinator).assert_not_called()

        assert await coordinator.async_set_stream_ac5000_grid_output_power(2500)
        _, pdata = _sent(coordinator)
        assert _field_10(pdata) == {1: 2500, 4: 21, 5: 800}

    async def test_missing_companions_are_reported_before_the_range(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        coordinator = _coordinator(
            hass, enhanced_config_entry, {"_grid_output_ceiling_w": 800}
        )

        with pytest.raises(DeviceValueNotReported):
            await coordinator.async_set_stream_ac5000_grid_output_power(1000)

        _sender(coordinator).assert_not_called()

    async def test_the_declared_range_holds_until_a_ceiling_arrives(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """The first minutes of a connection must not leave a dead slider."""
        coordinator = _coordinator(
            hass, enhanced_config_entry, {"max_grid_output_power_w": 2000}
        )
        entity = _number(coordinator, "max_grid_output_power_w")

        assert entity.native_max_value == 2500

    async def test_a_nonsense_ceiling_does_not_collapse_the_control(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        coordinator = _coordinator(
            hass,
            enhanced_config_entry,
            {**self.REPORTED_WITH_FIELD_10, "_grid_output_ceiling_w": 0},
        )
        entity = _number(coordinator, "max_grid_output_power_w")

        assert entity.native_max_value == 2500


class TestGridInputPower:
    """Max Grid Input Power, config field 10 one subfield over.

    It shares its config field with the grid-tied output setpoint and is
    written unlike it: watts alone, with none of the companion values the
    output write carries. Getting that wrong writes the other setting.
    """

    GRID_INPUT_FRAMES = (
        Path(__file__).parent.parent
        / "fixtures"
        / "stream_ac5000"
        / "es22_grid_input_write_masked.json"
    )

    def _recorded_pdata(self, index: int) -> bytes:
        frame = json.loads(self.GRID_INPUT_FRAMES.read_text())["frames"][index]
        header = decode_header_message(bytes.fromhex(frame["hex"]))[0][0]
        return bytes.fromhex(header["pdata"])

    async def test_the_write_reproduces_the_recorded_app_frame(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """The payload the EcoFlow app put on the wire for the same change on
        a live ES22, which the device then acknowledged (#284).
        """
        coordinator = _coordinator(
            hass, enhanced_config_entry, {"max_grid_input_power_w": 2500}
        )
        entity = _number(coordinator, "max_grid_input_power_w")

        await entity.async_set_native_value(1200)

        _, pdata = _sent(coordinator)
        assert pdata == self._recorded_pdata(0)

    async def test_it_sends_the_setpoint_and_nothing_else(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """A build that copied the output write would send subfield 1 and two
        companion values, changing the grid-tied output at the same time.
        """
        coordinator = _coordinator(
            hass,
            enhanced_config_entry,
            {
                "max_grid_input_power_w": 2500,
                "max_grid_output_power_w": 800,
                "_grid_output_field_4": 5,
                "_grid_output_field_5": 800,
            },
        )
        entity = _number(coordinator, "max_grid_input_power_w")

        await entity.async_set_native_value(2200)

        _, pdata = _sent(coordinator)
        assert _field_10(pdata) == {2: 2200}

    async def test_it_writes_without_waiting_for_a_reported_value(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """Nothing is read from the device first, so nothing can hold it up.

        The output setpoint refuses until its companions arrive; this one has
        none, and refusing here would be a limitation nobody asked for.
        """
        coordinator = _coordinator(hass, enhanced_config_entry, {})
        entity = _number(coordinator, "max_grid_input_power_w")

        await entity.async_set_native_value(2600)

        _, pdata = _sent(coordinator)
        assert _field_10(pdata) == {2: 2600}

    async def test_the_written_value_is_shown_before_the_device_answers(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        coordinator = _coordinator(
            hass, enhanced_config_entry, {"max_grid_input_power_w": 2500}
        )
        entity = _number(coordinator, "max_grid_input_power_w")

        await entity.async_set_native_value(1200)

        assert coordinator.data["max_grid_input_power_w"] == 1200

    async def test_a_failed_write_keeps_the_device_value(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        coordinator = _coordinator(
            hass, enhanced_config_entry, {"max_grid_input_power_w": 2500}
        )
        coordinator.async_send_proto_set_command = AsyncMock(return_value=False)
        entity = _number(coordinator, "max_grid_input_power_w")

        with pytest.raises(HomeAssistantError):
            await entity.async_set_native_value(1200)

        assert coordinator.data["max_grid_input_power_w"] == 2500

    async def test_the_range_admits_every_value_the_device_took(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """2600 W is on file as accepted (#284) and a two-pack ES21 reports
        3000 W back (#872), so a slider stopping below either would refuse a
        value the hardware holds.
        """
        coordinator = _coordinator(
            hass, enhanced_config_entry, {"max_grid_input_power_w": 2500}
        )
        entity = _number(coordinator, "max_grid_input_power_w")

        recorded = {1200, 2200, 2600, 2500, 3000}
        assert entity.native_min_value <= min(recorded)
        assert entity.native_max_value >= max(recorded)
        # A range that admits them and a step that does not would still leave
        # the recorded values unreachable from the slider.
        assert entity.native_step is not None
        assert all(value % entity.native_step == 0 for value in recorded)

    async def test_the_write_goes_out_under_the_device_config_lock(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """It names config field 10, which the output setpoint also writes.

        The output write reads two values off the device and sends them back
        with its setpoint. A write outside the lock could land between that
        read and that send, so the guard is that this frame goes out while
        the lock is held rather than merely that it goes out.
        """
        coordinator = _coordinator(
            hass, enhanced_config_entry, {"max_grid_input_power_w": 2500}
        )
        held: list[bool] = []

        async def _record(*_args, **_kwargs):
            held.append(coordinator._device_config_lock.locked())
            return True

        coordinator.async_send_proto_set_command = AsyncMock(side_effect=_record)
        entity = _number(coordinator, "max_grid_input_power_w")

        await entity.async_set_native_value(1200)

        assert held == [True]

    async def test_the_output_ceiling_does_not_bound_this_one(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """The reporter's own unit shows why they cannot share a bound: its
        output ceiling sits at 800 W while it charges at 2500.
        """
        coordinator = _coordinator(
            hass,
            enhanced_config_entry,
            {"max_grid_input_power_w": 2500, "_grid_output_ceiling_w": 800},
        )
        entity = _number(coordinator, "max_grid_input_power_w")

        assert entity.native_max_value == MAX_GRID_INPUT_POWER_W == 3000


ES21_DEVICE: dict[str, Any] = {**ES22_DEVICE, "sn": "ES21TEST00000001"}


async def _number_through_the_service(
    hass: HomeAssistant, key: str, values: dict[str, Any]
) -> tuple[EcoFlowDeviceCoordinator, str]:
    """The number platform in the real state machine, one ES21 unit."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_MODE: MODE_ENHANCED,
            CONF_AUTH_METHOD: AUTH_METHOD_APP,
            CONF_DEVICES: [ES21_DEVICE],
        },
        unique_id=f"test_number_service_{key}",
    )
    entry.add_to_hass(hass)
    coordinator = EcoFlowDeviceCoordinator(hass, entry, ES21_DEVICE)
    coordinator._device_data = dict(values)
    coordinator.async_set_updated_data(dict(values))
    coordinator.async_send_proto_set_command = AsyncMock(return_value=True)
    coordinator._device_available = True
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {ES21_DEVICE["sn"]: coordinator}
    entry.mock_state(hass, ConfigEntryState.LOADED)
    await hass.config_entries.async_forward_entry_setups(entry, ["number"])
    await hass.async_block_till_done()
    entity_id = er.async_get(hass).async_get_entity_id(
        "number", DOMAIN, f"{ES21_DEVICE['sn']}_{key}"
    )
    assert entity_id
    return coordinator, entity_id


async def _grid_output_through_the_service(
    hass: HomeAssistant, ceiling: int
) -> tuple[EcoFlowDeviceCoordinator, str]:
    values = {
        **TestGridOutputPower.REPORTED_WITH_FIELD_10,
        "_grid_output_ceiling_w": ceiling,
    }
    return await _number_through_the_service(hass, "max_grid_output_power_w", values)


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_number_set_value_writes_3000_at_a_3500_ceiling(
    hass: HomeAssistant,
) -> None:
    """The reporter's own automation step, through the real service (#872)."""
    coordinator, entity_id = await _grid_output_through_the_service(hass, 3500)

    state = hass.states.get(entity_id)
    assert state is not None
    assert state.attributes["max"] == 3500

    await hass.services.async_call(
        "number", "set_value", {"entity_id": entity_id, "value": 3000}, blocking=True
    )

    _, pdata = _sent(coordinator)
    assert _field_10(pdata) == {1: 3000, 4: 21, 5: 800}


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_number_set_value_refuses_3000_at_an_800_ceiling(
    hass: HomeAssistant,
) -> None:
    coordinator, entity_id = await _grid_output_through_the_service(hass, 800)

    with pytest.raises((HomeAssistantError, ValueError)):
        await hass.services.async_call(
            "number",
            "set_value",
            {"entity_id": entity_id, "value": 3000},
            blocking=True,
        )

    _sender(coordinator).assert_not_called()


class TestSocRangesFromTheApp:
    """Min Discharge SoC 0..30 and a whole-percent reserve (#860)."""

    @staticmethod
    def _unit(
        hass: HomeAssistant,
        entry: MockConfigEntry,
        prefix: str,
        data: dict[str, Any],
    ) -> EcoFlowDeviceCoordinator:
        entry.add_to_hass(hass)
        device = dict(ES22_DEVICE, sn=f"{prefix}TEST00000001")
        coordinator = EcoFlowDeviceCoordinator(hass, entry, device)
        coordinator._device_data = dict(data)
        coordinator.async_set_updated_data(dict(coordinator._device_data))
        coordinator.async_send_proto_set_command = AsyncMock(return_value=True)
        return coordinator

    @pytest.mark.parametrize("prefix", ["ES21", "ES22"])
    @pytest.mark.parametrize("partner", [40, 49])
    async def test_charge_limit_write_carries_a_reported_discharge_limit_above_30(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
        prefix: str,
        partner: int,
    ) -> None:
        """The new 30 bounds the entity only, never the partner value."""
        data = dict(REPORTED, min_discharge_soc_pct=partner)
        coordinator = self._unit(hass, enhanced_config_entry, prefix, data)

        await _number(coordinator, "max_charge_soc_pct").async_set_native_value(85)

        _header, pdata = _sent(coordinator)
        assert _config_field(pdata) == 29
        assert pdata.endswith(bytes([0x08, 85, 0x10, partner]))
        assert coordinator.data["min_discharge_soc_pct"] == partner

    async def test_a_discharge_limit_above_30_is_shown_as_reported(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        data = dict(REPORTED, min_discharge_soc_pct=40)
        coordinator = _coordinator(hass, enhanced_config_entry, data)
        entity = _number(coordinator, "min_discharge_soc_pct")

        assert entity.native_value == 40
        assert entity.native_max_value == 30


async def _set_through_the_service(hass: HomeAssistant, entity_id: str, value: float):
    await hass.services.async_call(
        "number", "set_value", {"entity_id": entity_id, "value": value}, blocking=True
    )


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_number_set_value_refuses_min_discharge_31(hass: HomeAssistant) -> None:
    coordinator, entity_id = await _number_through_the_service(
        hass, "min_discharge_soc_pct", REPORTED
    )

    with pytest.raises(ServiceValidationError):
        await _set_through_the_service(hass, entity_id, 31)

    _sender(coordinator).assert_not_called()


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_number_set_value_writes_min_discharge_30(hass: HomeAssistant) -> None:
    coordinator, entity_id = await _number_through_the_service(
        hass, "min_discharge_soc_pct", REPORTED
    )

    await _set_through_the_service(hass, entity_id, 30)

    _, pdata = _sent(coordinator)
    assert pdata.endswith(bytes([0x08, 0x5A, 0x10, 0x1E]))


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_number_set_value_writes_a_reserve_of_42(hass: HomeAssistant) -> None:
    values = dict(REPORTED, backup_reserve_enabled=True, backup_reserve_pct=30)
    coordinator, entity_id = await _number_through_the_service(
        hass, "backup_reserve", values
    )
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.attributes["step"] == 1

    await _set_through_the_service(hass, entity_id, 42)

    _, pdata = _sent(coordinator)
    assert pdata.endswith(bytes([0x08, 0x01, 0x10, 0x2A]))


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_number_set_value_writes_max_charge_beside_a_discharge_of_40(
    hass: HomeAssistant,
) -> None:
    values = dict(REPORTED, min_discharge_soc_pct=40)
    coordinator, entity_id = await _number_through_the_service(
        hass, "max_charge_soc_pct", values
    )

    await _set_through_the_service(hass, entity_id, 85)

    _, pdata = _sent(coordinator)
    assert pdata.endswith(bytes([0x08, 85, 0x10, 40]))


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_number_set_value_refuses_a_reserve_of_101(hass: HomeAssistant) -> None:
    values = dict(REPORTED, backup_reserve_enabled=True, backup_reserve_pct=30)
    coordinator, entity_id = await _number_through_the_service(
        hass, "backup_reserve", values
    )

    with pytest.raises(ServiceValidationError):
        await _set_through_the_service(hass, entity_id, 101)

    _sender(coordinator).assert_not_called()
