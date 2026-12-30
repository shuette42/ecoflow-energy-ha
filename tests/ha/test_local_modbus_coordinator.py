"""Local Modbus coordinator and the entities built on it (PowerOcean).

The client is stubbed with decoded register frames, so these tests cover what
the coordinator and the sensor platform do with a poll: availability after
repeated failures, which entities a local entry creates, how a value the poll
did not deliver renders, and that a lifetime counter never moves backwards.
The second half covers control: the heartbeat (cadence, lapse, refusal, unload)
and the confirmed write of the two settings.
"""

from __future__ import annotations

import asyncio
import json
import logging
import socket
import struct
from collections.abc import Awaitable, Sequence
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import homeassistant.util.dt as dt_util
import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_HOST, CONF_PORT, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import CoreState, HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
    mock_restore_cache_with_extra_data,
)

from custom_components.ecoflow_energy.const import (
    CONF_DEVICES,
    CONF_MODE,
    CONF_UNIT_ID,
    DEVICE_TYPE_POWEROCEAN,
    DOMAIN,
    LOCAL_COUNTER_HELD_NOTICE_S,
    LOCAL_MODBUS_FAILURES_UNAVAILABLE,
    LOCAL_MODBUS_HEARTBEAT_INTERVAL_S,
    LOCAL_MODBUS_HEARTBEAT_LAPSE_S,
    MODE_LOCAL,
    POWEROCEAN_LOCAL_KEYS,
    POWEROCEAN_LOCAL_SENSOR_DEFS,
)
from custom_components.ecoflow_energy.coordinator import (
    EcoFlowDeviceCoordinator,
    local_modbus,
    modbus_link,
)
from custom_components.ecoflow_energy.coordinator.local_modbus import (
    EcoFlowLocalModbusCoordinator,
)
from custom_components.ecoflow_energy.coordinator.modbus_link import SharedModbusLink
from custom_components.ecoflow_energy.diagnostics import (
    REDACTED,
    async_get_config_entry_diagnostics,
)
from custom_components.ecoflow_energy.ecoflow.modbus_local import (
    BACKUP_RATIO_OFFSET,
    BRIGHTNESS_OFFSET,
    DEFAULT_SETPOINT_CAP_W,
    HEARTBEAT_OFFSET,
    ModbusConnectError,
    ModbusExceptionResponse,
    ModbusLocalClient,
    ModbusTimeoutError,
)
from custom_components.ecoflow_energy.ecoflow.parsers.powerocean_modbus import (
    FAULT_BLOCKS,
    FAULT_EVENT_COUNT,
    FAULT_EVENT_OFFSET,
    LIFETIME_COUNTER_KEYS,
    POLL_BLOCKS,
    SETUP_BLOCKS,
)
from custom_components.ecoflow_energy.sensor import async_setup_entry as sensor_setup

from .conftest import add_entities_collector
from .device_info_fields import ABSENT, device_info_field
from .test_powerglow_gating import POWEROCEAN_DEVICE, _entry

_FIXTURE = json.loads(
    (
        Path(__file__).parent.parent / "fixtures" / "powerocean_modbus_frames.json"
    ).read_text()
)
DEVICE = _FIXTURE["device"]
DAY = _FIXTURE["samples"]["day"]
NIGHT = _FIXTURE["samples"]["night"]
SERIAL = DEVICE["serial"]

DEVICE_DICT: dict[str, Any] = {
    "sn": SERIAL,
    "name": "PowerOcean",
    "product_name": "PowerOcean",
    "device_type": DEVICE_TYPE_POWEROCEAN,
    "online": 1,
}

NEW_KEYS = {
    "solar_lifetime_energy_kwh",
    "grid_import_lifetime_energy_kwh",
    "grid_export_lifetime_energy_kwh",
    "fault_count",
    "batt_voltage_v",
    "batt_current_a",
    "batt_temp_c",
    "local_system_alerts",
    "fault_codes",
    "local_feed_in_mode",
    "local_feed_in_limit_w",
}
# Integrated energy keys of the cloud entry. Local mode publishes none of them.
INTEGRATED_KEYS = {
    "solar_energy_kwh",
    "home_energy_kwh",
    "grid_import_energy_kwh",
    "grid_export_energy_kwh",
}

# Fixture field -> (register offset, wire type), written out by hand from the
# protocol table so the encoding does not borrow the parser's own map.
_REGISTERS: dict[str, tuple[int, str]] = {
    "load_w": (0x0206, "f32"),
    "grid_w": (0x0208, "f32"),
    "solar_w": (0x020A, "f32"),
    "battery_w": (0x020C, "f32"),
    "soc": (0x020E, "u16"),
    "backup_ratio": (0x0217, "u16"),
    "grid_feed_mode": (0x0218, "u16"),
    "max_grid_feed_power": (0x0219, "u32"),
    "battery_capacity_wh": (0x0227, "u32"),
    "battery_voltage": (0x023D, "f32"),
    "battery_current": (0x023F, "f32"),
    "battery_temp": (0x0241, "f32"),
    "inv_freq": (0x0251, "f32"),
    "pv1_voltage": (0x0253, "f32"),
    "pv2_voltage": (0x0255, "f32"),
    "pv3_voltage": (0x0257, "f32"),
    "pv1_current": (0x0259, "f32"),
    "pv2_current": (0x025B, "f32"),
    "pv3_current": (0x025D, "f32"),
    "max_feed_power": (0x0260, "u32"),
    "fault_count": (0x0800, "u16"),
    "batteries_online": (0x0820, "u16"),
    "grid_draw_total_kwh": (0x0870, "f32"),
    "grid_feed_total_kwh": (0x0880, "f32"),
    "bat_charge_total_kwh": (0x08B0, "f32"),
    "bat_discharge_total_kwh": (0x08C0, "f32"),
    "solar_total_kwh": (0x08D0, "f32"),
}


def _encode(kind: str, value: float) -> bytes:
    """Encode a decoded value the way the device sends it: word-swapped."""
    if kind == "u16":
        return struct.pack(">H", int(value))
    raw = struct.pack(">I", int(value)) if kind == "u32" else struct.pack(">f", value)
    return raw[2:4] + raw[0:2]


def _frame(sample: dict[str, Any], **overrides: float) -> dict[int, bytes]:
    """Register bytes of one full answer: poll blocks plus the identity blocks."""
    values = {**sample, **overrides}
    blocks = {start: bytearray(2 * count) for start, count in POLL_BLOCKS}
    for name, value in values.items():
        offset, kind = _REGISTERS[name]
        data = _encode(kind, value)
        for start, count in POLL_BLOCKS:
            if start <= offset and offset + len(data) // 2 <= start + count:
                low = (offset - start) * 2
                blocks[start][low : low + len(data)] = data
    answer = {start: bytes(raw) for start, raw in blocks.items()}
    answer[0x0000] = struct.pack(
        ">HHH",
        DEVICE["protocol_version"],
        DEVICE["product_category"],
        DEVICE["product_number"],
    )
    answer[0x0003] = SERIAL.encode("ascii")
    answer[0x000B] = bytes(DEVICE["firmware"])
    return answer


class StubClient:
    """Answers each poll from a script: a frame, or an error to raise.

    Writes are recorded in ``writes`` and accepted unless ``write_errors`` holds
    an error for them (consumed in order, one per write). A written register is
    remembered and answered by a one-register read, which is how the
    coordinator confirms a write; ``read_back_override`` makes the device hold
    another value than the one written. While ``gate`` is set and not yet
    released, a write waits before it is recorded, so ``writes`` holds the
    writes that completed.
    """

    def __init__(self, script: list[dict[int, bytes] | Exception]) -> None:
        self._script = list(script)
        self.gate: asyncio.Event | None = None
        self.calls = 0
        self.fault_calls = 0
        # The blocks each poll asked for, in order.
        self.requested: list[tuple[tuple[int, int], ...]] = []
        self.writes: list[tuple[int, int]] = []
        self.write_errors: list[Exception | None] = []
        self.registers: dict[int, int] = {}
        self.read_back_override: int | None = None
        # The fault event words (0x0801-0x0814) every poll answers, or the error
        # that read raises. The fault read is its own call and takes no script step.
        self.fault_events: list[int] = [0] * FAULT_EVENT_COUNT
        self.fault_error: Exception | None = None
        # When set, the control registers answer as the unit does.
        self.battery: FakeBattery | None = None

    async def read_blocks(self, blocks: Sequence[tuple[int, int]]) -> dict[int, bytes]:
        if tuple(blocks) == FAULT_BLOCKS:
            self.fault_calls += 1
            if self.fault_error is not None:
                raise self.fault_error
            return {FAULT_EVENT_OFFSET: struct.pack(">20H", *self.fault_events)}
        if self.battery is not None and tuple(blocks) in FakeBattery.BLOCKS:
            return self.battery.read(blocks[0][0])
        if tuple(blocks) == FakeBattery.BLOCKS[0]:
            # A unit with no battery command: the status word is not a poll.
            return {0x0211: bytes(4)}
        self.calls += 1
        self.requested.append(tuple(blocks))
        if len(blocks) == 1 and blocks[0][1] == 1 and blocks[0][0] in self.registers:
            offset = blocks[0][0]
            held = self.registers[offset]
            if self.read_back_override is not None:
                held = self.read_back_override
            return {offset: struct.pack(">H", held)}
        step = self._script.pop(0)
        if isinstance(step, Exception):
            raise step
        if self.battery is not None:
            step = self.battery.overlay(step)
        return step

    def queue(self, *steps: dict[int, bytes] | Exception) -> None:
        """Append poll answers (or errors) to the script."""
        self._script.extend(steps)

    async def write_register(self, offset: int, value: int) -> None:
        if self.gate is not None:
            await self.gate.wait()
        self.writes.append((offset, value))
        error = self.write_errors.pop(0) if self.write_errors else None
        if error is not None:
            raise error
        self.registers[offset] = value

    async def write_registers32(
        self, offset: int, value: int, cap: int = DEFAULT_SETPOINT_CAP_W
    ) -> None:
        self.writes.append((offset, value))
        if self.battery is not None:
            self.battery.write(offset, value)


class FakeBattery:
    """Control registers as the unit answered on 2026-11-07.

    Control method (bits 7-10 of 0x0211) follows the last 0x0215 write after
    two seconds. 0x023A holds the words as written (high word first, so it
    decodes swapped) until the unit processes the value, five seconds after a
    write that changed it; only then does it count as processed. A write of
    the value it already processed is never processed and stays in the
    written form until the next changed write.
    ``log`` holds every 32-bit write with the control method the unit showed
    at that moment.
    """

    BLOCKS = (((0x0211, 2),), ((0x023A, 2),))

    def __init__(self, clock: Clock, method: int = 0, setpoint: int = -1) -> None:
        self.clock = clock
        self.held = True
        self.command = 0x30 if method == 3 else 0
        self.command_at = -100.0
        self.previous_method = method
        self.setpoint = setpoint
        self.setpoint_at = -100.0
        # The value the unit last processed, and whether the register still
        # holds an identical write in its written form.
        self.processed = setpoint
        self.pending: int | None = None
        self.stuck = False
        self.normalises = True
        self.ignore_battery_command = False
        self.log: list[tuple[int, int, int]] = []

    def _process(self) -> None:
        if self.pending is not None and self.clock.now - self.setpoint_at >= 5:
            self.processed, self.pending = self.pending, None

    def method(self) -> int:
        if self.clock.now - self.command_at < 2:
            return self.previous_method
        return 3 if self.command == 0x30 and not self.ignore_battery_command else 0

    def write(self, offset: int, value: int) -> None:
        self.log.append((offset, value, self.method()))
        if offset == 0x0215:
            self.previous_method = self.method()
            self.command, self.command_at = value, self.clock.now
        else:
            self._process()
            self.stuck = value == self.processed or not self.normalises
            self.pending = None if self.stuck else value
            self.setpoint, self.setpoint_at = value, self.clock.now

    def _raw(self, offset: int) -> bytes:
        if offset == 0x0211:
            raw = struct.pack(">I", (self.method() << 7) | (int(self.held) << 11))
        else:
            raw = struct.pack(">i", self.setpoint)
            self._process()
            if self.stuck or self.pending is not None:
                return raw  # high word first: decodes swapped
        return raw[2:4] + raw[0:2]

    def read(self, offset: int) -> dict[int, bytes]:
        return {offset: self._raw(offset)}

    def overlay(self, answer: dict[int, bytes]) -> dict[int, bytes]:
        out = dict(answer)
        for offset in (0x0211, 0x023A):
            for start, raw in out.items():
                if start <= offset < start + len(raw) // 2:
                    low = (offset - start) * 2
                    out[start] = raw[:low] + self._raw(offset) + raw[low + 4 :]
        return out


def _local_entry() -> MockConfigEntry:
    # Version 3 is the current config entry version: a local entry is created
    # by the flow at that version and must never pass through the v1 -> v3
    # migration, which would add an `auth_method` key to credential-free data.
    return MockConfigEntry(
        domain=DOMAIN,
        version=3,
        data={
            CONF_MODE: MODE_LOCAL,
            CONF_HOST: "modbus.example.test",
            CONF_PORT: 502,
            CONF_UNIT_ID: 1,
            CONF_DEVICES: [DEVICE_DICT],
        },
    )


def _with_stub(
    hass: HomeAssistant, entry: MockConfigEntry, script: list[Any]
) -> tuple[EcoFlowLocalModbusCoordinator, StubClient]:
    entry.add_to_hass(hass)
    stub = StubClient(script)
    return EcoFlowLocalModbusCoordinator(hass, entry, DEVICE_DICT, client=stub), stub


def _coordinator(
    hass: HomeAssistant, entry: MockConfigEntry, script: list[Any]
) -> EcoFlowLocalModbusCoordinator:
    return _with_stub(hass, entry, script)[0]


async def _polled(
    hass: HomeAssistant, entry: MockConfigEntry, *later: Any
) -> tuple[EcoFlowLocalModbusCoordinator, StubClient]:
    """A coordinator whose first poll passed the serial check, as it always is
    by the time a control switch exists. ``later`` is the script after that poll."""
    coordinator, stub = _with_stub(hass, entry, [_frame(DAY), *later])
    await coordinator.async_refresh()
    assert coordinator.last_poll_ok is True
    return coordinator, stub


# Same register values, but the identity block names another device.
OTHER_SERIAL = "HJ31DUMMY0000002"


def _frame_of_another_device(sample: dict[str, Any]) -> dict[int, bytes]:
    answer = _frame(sample)
    answer[0x0003] = OTHER_SERIAL.encode("ascii")
    return answer


async def test_failures_keep_data_until_the_threshold_then_one_success_restores(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """B1: no flicker before threshold, silent recovery on brief dropout, no reauth."""
    # Below two there is no "before the threshold" left to check.
    N = LOCAL_MODBUS_FAILURES_UNAVAILABLE
    assert N >= 2
    clock = {"now": 1000.0}
    monkeypatch.setattr(local_modbus, "_monotonic", lambda: clock["now"])
    caplog.set_level(
        logging.DEBUG, logger="custom_components.ecoflow_energy.coordinator"
    )
    timeout = ModbusTimeoutError("no answer")
    entry = _local_entry()
    # One good poll, N failures to reach the threshold, one more past it, then
    # the device answers again 17 s later (like a brief device reset).
    coordinator = _coordinator(
        hass,
        entry,
        [_frame(DAY), *[timeout] * (N + 1), _frame(DAY)],
    )

    def _noisy() -> list[str]:
        return [
            record.getMessage()
            for record in caplog.records
            if record.levelno >= logging.INFO and "Local Modbus" in record.getMessage()
        ]

    with patch.object(entry, "async_start_reauth") as reauth:
        await coordinator.async_refresh()
        assert coordinator.data["soc_pct"] == 100
        assert coordinator.device_available is True
        assert _noisy() == []

        for failures in range(1, N):
            await coordinator.async_refresh()
            assert coordinator.consecutive_failures == failures
            assert coordinator.device_available is True
            assert coordinator.data["soc_pct"] == 100
            assert _noisy() == []

        await coordinator.async_refresh()
        assert coordinator.consecutive_failures == N
        assert coordinator.device_available is False
        assert coordinator.data["soc_pct"] == 100
        assert _noisy() == []

        clock["now"] += 10.0
        await coordinator.async_refresh()
        assert coordinator.device_available is False
        assert _noisy() == []

        clock["now"] += 7.0
        await coordinator.async_refresh()
        assert coordinator.device_available is True
        assert coordinator.consecutive_failures == 0
        assert _noisy() == []
        assert any(
            record.levelno == logging.DEBUG and "answering again" in record.getMessage()
            for record in caplog.records
        )

    reauth.assert_not_called()


@pytest.mark.parametrize(
    "error",
    [
        ModbusTimeoutError("no answer"),
        ModbusConnectError("shared Modbus connection failed: could not connect"),
    ],
    ids=["timeout", "shared-connect"],
)
async def test_not_answering_warns_once_after_two_minutes_and_resets_on_recovery(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
) -> None:
    """Silence warns once at 120 s past unavailability, logs INFO, and resets."""
    N = LOCAL_MODBUS_FAILURES_UNAVAILABLE
    clock = {"now": 1000.0}
    monkeypatch.setattr(local_modbus, "_monotonic", lambda: clock["now"])
    caplog.set_level(
        logging.DEBUG, logger="custom_components.ecoflow_energy.coordinator"
    )
    coordinator = _coordinator(
        hass,
        _local_entry(),
        [
            _frame(DAY),
            *[error] * (N + 3),
            _frame(DAY),
            *[error] * (N + 1),
            _frame(DAY),
        ],
    )

    def _warnings() -> list[str]:
        return [
            r.getMessage()
            for r in caplog.records
            if r.levelno >= logging.WARNING and "Local Modbus" in r.getMessage()
        ]

    def _infos() -> list[str]:
        return [
            r.getMessage()
            for r in caplog.records
            if r.levelno == logging.INFO and "Local Modbus" in r.getMessage()
        ]

    await coordinator.async_refresh()
    for _ in range(N):
        await coordinator.async_refresh()
    assert coordinator.device_available is False
    assert _warnings() == []

    # One second short of the two-minute threshold: still quiet.
    clock["now"] = 1000.0 + 119.0
    await coordinator.async_refresh()
    assert _warnings() == []

    # At two minutes: one WARNING, and no duplicate on further failures.
    clock["now"] = 1000.0 + 120.0
    await coordinator.async_refresh()
    assert len(_warnings()) == 1
    assert "Modbus is enabled" in _warnings()[0]
    assert "single connection" in _warnings()[0]

    clock["now"] = 1000.0 + 130.0
    await coordinator.async_refresh()
    assert len(_warnings()) == 1

    # Recovery after a warned outage logs one INFO.
    clock["now"] = 1000.0 + 140.0
    await coordinator.async_refresh()
    assert coordinator.device_available is True
    assert len(_infos()) == 1
    assert "answering again" in _infos()[0]

    # A second long outage warns again once and logs INFO on its recovery.
    clock["now"] = 2000.0
    for _ in range(N):
        await coordinator.async_refresh()
    assert coordinator.device_available is False
    assert len(_warnings()) == 1

    clock["now"] = 2000.0 + 120.0
    await coordinator.async_refresh()
    assert len(_warnings()) == 2

    clock["now"] = 2000.0 + 125.0
    await coordinator.async_refresh()
    assert coordinator.device_available is True
    assert len(_infos()) == 2


async def test_local_entry_creates_the_local_entities_and_a_missing_value_is_unknown(
    hass: HomeAssistant,
) -> None:
    """B2: exactly the shared keys plus four new ones, none of the integrated keys."""
    # A PV1 voltage the parser drops (not finite): an enabled entity whose key
    # the poll does not deliver.
    stub = StubClient([_frame(DAY, pv1_voltage=float("nan"))])
    entry = _local_entry()
    entry.add_to_hass(hass)

    with patch(
        "custom_components.ecoflow_energy.coordinator.local_modbus.create_link",
        return_value=stub,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    registry = er.async_get(hass)
    registered = er.async_entries_for_config_entry(registry, entry.entry_id)
    assert {item.platform for item in registered} == {DOMAIN}
    # The sensors plus the control entities of the writable mode (their own
    # tests are in test_local_modbus_entities.py); nothing from other platforms.
    assert {item.domain for item in registered} == {
        "sensor",
        "switch",
        "number",
        "select",
        "binary_sensor",
    }
    unique_ids = {item.unique_id for item in registered if item.domain == "sensor"}
    expected = {f"{SERIAL}_{key}" for key in POWEROCEAN_LOCAL_KEYS | NEW_KEYS}
    expected.add(f"{SERIAL}_connection_mode")
    assert unique_ids == expected
    assert {item.unique_id for item in registered if item.domain != "sensor"} == {
        f"{SERIAL}_{key}"
        for key in (
            "modbus_control",
            "local_backup_reserve",
            "local_indicator_brightness",
            "modbus_control_active",
            "local_off_grid",
            "local_system_abnormal",
            "local_bms_connected",
            "local_battery_mode",
            "local_battery_setpoint_w",
        )
    }
    assert f"{SERIAL}_mqtt_status" not in unique_ids
    assert not {f"{SERIAL}_{key}" for key in INTEGRATED_KEYS} & unique_ids

    def _state(key: str) -> str | None:
        entity_id = registry.async_get_entity_id("sensor", DOMAIN, f"{SERIAL}_{key}")
        assert entity_id is not None, key
        state = hass.states.get(entity_id)
        return None if state is None else state.state

    # Never 0 for a value the device did not deliver.
    assert _state("mppt_pv1_voltage_v") == "unknown"
    assert float(_state("mppt_pv2_voltage_v") or "nan") == pytest.approx(
        DAY["pv2_voltage"], abs=0.01
    )
    assert _state("soc_pct") == "100"
    assert float(_state("solar_lifetime_energy_kwh") or "nan") == pytest.approx(
        DAY["solar_total_kwh"], abs=0.01
    )
    # The diagnostic sensor is disabled by default; the coordinator carries it.
    assert hass.data[DOMAIN][entry.entry_id][SERIAL].connection_mode == "local"

    # Negative control: a cloud PowerOcean builds the integrated keys and none
    # of the four local ones, so the key assertions above can tell them apart.
    cloud_entry = _entry()
    cloud_entry.add_to_hass(hass)
    cloud = EcoFlowDeviceCoordinator(hass, cloud_entry, POWEROCEAN_DEVICE)
    hass.data[DOMAIN][cloud_entry.entry_id] = {POWEROCEAN_DEVICE["sn"]: cloud}
    created: list[Any] = []
    await sensor_setup(hass, cloud_entry, add_entities_collector(created))
    cloud_ids = {entity.unique_id for entity in created}
    cloud_sn = POWEROCEAN_DEVICE["sn"]
    assert {f"{cloud_sn}_{key}" for key in INTEGRATED_KEYS} <= cloud_ids
    assert not {f"{cloud_sn}_{key}" for key in NEW_KEYS} & cloud_ids
    assert f"{cloud_sn}_mqtt_status" in cloud_ids

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.entry_id not in hass.data[DOMAIN]


async def test_a_lifetime_counter_never_moves_backwards(hass: HomeAssistant) -> None:
    """B3: a lower reading keeps the last value, a higher one passes."""
    counters = {
        "solar_lifetime_energy_kwh": ("solar_total_kwh", 21000.0),
        "grid_import_lifetime_energy_kwh": ("grid_draw_total_kwh", 8000.0),
        "grid_export_lifetime_energy_kwh": ("grid_feed_total_kwh", 10000.0),
        "batt_charge_energy_kwh": ("bat_charge_total_kwh", 6000.0),
        "batt_discharge_energy_kwh": ("bat_discharge_total_kwh", 6000.0),
    }
    lower = dict(counters.values())
    coordinator = _coordinator(
        hass,
        _local_entry(),
        [_frame(DAY), _frame(DAY, soc=40, **lower), _frame(NIGHT)],
    )

    await coordinator.async_refresh()
    for key, (field, _) in counters.items():
        assert coordinator.data[key] == pytest.approx(DAY[field], abs=1e-3), key

    await coordinator.async_refresh()
    for key, (field, _) in counters.items():
        assert coordinator.data[key] == pytest.approx(DAY[field], abs=1e-3), key
    # Only counters are held: an ordinary reading follows the device down.
    assert coordinator.data["soc_pct"] == 40

    await coordinator.async_refresh()
    for key, (field, _) in counters.items():
        assert coordinator.data[key] == pytest.approx(NIGHT[field], abs=1e-3), key
    assert coordinator.data["solar_lifetime_energy_kwh"] > DAY["solar_total_kwh"]


async def _set_up_local_entry(
    hass: HomeAssistant, entry: MockConfigEntry, script: list[Any]
) -> bool:
    """Set the entry up with the Modbus client replaced by a scripted stub."""
    entry.add_to_hass(hass)
    with patch(
        "custom_components.ecoflow_energy.coordinator.local_modbus.create_link",
        return_value=StubClient(script),
    ):
        result = await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return result


async def test_an_unreachable_device_at_setup_is_retried_not_failed(
    hass: HomeAssistant,
) -> None:
    """A device that does not answer the first poll is a retry, never a reauth."""
    entry = _local_entry()

    assert not await _set_up_local_entry(
        hass, entry, [ModbusConnectError("connection refused")]
    )

    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert entry.entry_id not in hass.data.get(DOMAIN, {})
    assert not hass.config_entries.flow.async_progress()
    await hass.config_entries.async_unload(entry.entry_id)


async def test_a_device_held_with_other_link_settings_is_a_setup_error_with_the_reason(
    hass: HomeAssistant,
) -> None:
    """The refusal is final: the entry fails with the reason and is not retried."""
    entry = _local_entry()
    entry.add_to_hass(hass)

    with patch(
        "custom_components.ecoflow_energy.coordinator.local_modbus.create_link",
        side_effect=HomeAssistantError("held with other link settings"),
    ):
        assert not await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert entry.error_reason_translation_key == "local_shared_modbus_conflict"
    assert entry.entry_id not in hass.data.get(DOMAIN, {})


async def test_local_diagnostics_carry_the_link_and_the_data_without_the_serial(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The local branch reports the link (host redacted), poll health and readings."""
    monkeypatch.setattr(modbus_link, "SHARED_CONNECTION", False)
    monkeypatch.setattr(modbus_link, "SHARED_CONNECTION_REASON", "no shared module")
    entry = _local_entry()
    assert await _set_up_local_entry(hass, entry, [_frame(DAY)])
    # The readings hold no serial, so without help the final assertion could not
    # fail: plant the full serial in the data the diagnostics copy.
    coordinator = hass.data[DOMAIN][entry.entry_id][SERIAL]
    coordinator.device_data["identity_probe"] = SERIAL

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    assert diagnostics["config_entry"] == {
        "mode": MODE_LOCAL,
        "host": REDACTED,
        "port": 502,
        "unit_id": 1,
        "device_count": 1,
        "connection_backend": "own",
        "own_client_reason": "no shared module",
    }
    (device,) = diagnostics["devices"]
    assert device["last_poll_ok"] is True
    assert device["consecutive_failures"] == 0
    assert device["device_data"]["soc_pct"] == 100
    # Positive control: the planted value is in the output, but not as the serial.
    assert "identity_probe" in device["device_data"]
    assert device["device_data"]["identity_probe"] != SERIAL
    assert SERIAL not in json.dumps(diagnostics)
    # The host is the owner's own network address: nowhere in the download.
    assert "modbus.example.test" not in json.dumps(diagnostics)
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize(
    ("shared", "backend", "reason_keys"),
    [(True, "shared", []), (False, "own", ["own_client_reason"])],
    ids=["shared", "own"],
)
async def test_local_diagnostics_name_the_connection_the_entry_runs_on(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    shared: bool,
    backend: str,
    reason_keys: list[str],
) -> None:
    """Both backends are reported; only the own client carries its reason."""
    monkeypatch.setattr(modbus_link, "SHARED_CONNECTION", shared)
    monkeypatch.setattr(
        modbus_link,
        "SHARED_CONNECTION_REASON",
        "" if shared else "No module named 'modbus_connection'",
    )
    entry = _local_entry()
    assert await _set_up_local_entry(hass, entry, [_frame(DAY)])

    config = (await async_get_config_entry_diagnostics(hass, entry))["config_entry"]

    assert config["connection_backend"] == backend
    assert [key for key in config if key.startswith("own_client")] == reason_keys
    if reason_keys:
        assert config["own_client_reason"] == "No module named 'modbus_connection'"
    assert "modbus.example.test" not in json.dumps(config)
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_the_serial_is_read_on_the_first_poll_only_and_firmware_is_kept(
    hass: HomeAssistant,
) -> None:
    """The identity blocks ride along once; the device registry gets the firmware."""
    coordinator, stub = _with_stub(hass, _local_entry(), [_frame(DAY), _frame(DAY)])
    assert device_info_field(coordinator.device_info, "sw_version") is ABSENT

    await coordinator.async_refresh()
    await coordinator.async_refresh()

    assert stub.requested == [SETUP_BLOCKS + POLL_BLOCKS, POLL_BLOCKS]
    assert device_info_field(coordinator.device_info, "sw_version") == "5.1.37.10"


async def test_the_serial_is_read_again_after_the_device_was_unavailable(
    hass: HomeAssistant,
) -> None:
    """Whatever answers after an outage is checked, not trusted."""
    N = LOCAL_MODBUS_FAILURES_UNAVAILABLE
    timeout = ModbusTimeoutError("no answer")
    coordinator, stub = _with_stub(
        hass, _local_entry(), [_frame(DAY), *[timeout] * N, _frame(DAY)]
    )

    # One good poll, N failures (the serial is not asked for while the device
    # still counts as available), then the first answer after the outage.
    for _ in range(N + 2):
        await coordinator.async_refresh()

    assert stub.requested == [
        SETUP_BLOCKS + POLL_BLOCKS,
        *[POLL_BLOCKS] * N,
        SETUP_BLOCKS + POLL_BLOCKS,
    ]


async def test_another_device_on_the_first_poll_is_a_failed_setup_not_data(
    hass: HomeAssistant,
) -> None:
    """A foreign serial at setup publishes nothing and names no full serial."""
    coordinator = _coordinator(hass, _local_entry(), [_frame_of_another_device(DAY)])

    await coordinator.async_refresh()

    assert coordinator.last_update_success is False
    assert coordinator.device_data == {}
    assert coordinator.consecutive_failures == 1
    assert coordinator.last_error is not None
    assert "serial mismatch" in coordinator.last_error
    assert OTHER_SERIAL not in coordinator.last_error
    assert SERIAL not in coordinator.last_error


async def test_another_device_after_an_outage_is_one_warning_and_never_data(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """The mismatch counts as a failure, warns once, and clears on a matching answer."""
    caplog.set_level(
        logging.DEBUG, logger="custom_components.ecoflow_energy.coordinator"
    )
    N = LOCAL_MODBUS_FAILURES_UNAVAILABLE
    timeout = ModbusTimeoutError("no answer")
    coordinator = _coordinator(
        hass,
        _local_entry(),
        [
            _frame(DAY),
            *[timeout] * N,
            _frame_of_another_device(NIGHT),
            _frame_of_another_device(NIGHT),
            _frame(NIGHT),
        ],
    )

    def _mismatch_warnings() -> list[str]:
        return [
            record.getMessage()
            for record in caplog.records
            if record.levelno >= logging.WARNING
            and "serial mismatch" in record.getMessage()
        ]

    # One good poll, then N failures: the device is unavailable.
    for _ in range(N + 1):
        await coordinator.async_refresh()
    assert coordinator.device_available is False
    assert _mismatch_warnings() == []

    await coordinator.async_refresh()
    # The other device's readings (NIGHT: 2 %) never reach the data.
    assert coordinator.consecutive_failures == N + 1
    assert coordinator.device_available is False
    assert coordinator.data["soc_pct"] == 100
    assert len(_mismatch_warnings()) == 1
    assert OTHER_SERIAL not in _mismatch_warnings()[0]

    await coordinator.async_refresh()
    assert coordinator.consecutive_failures == N + 2
    assert coordinator.data["soc_pct"] == 100
    assert len(_mismatch_warnings()) == 1

    await coordinator.async_refresh()
    assert coordinator.device_available is True
    assert coordinator.consecutive_failures == 0
    assert coordinator.data["soc_pct"] == 2
    # No line at any level carries either full serial number.
    assert SERIAL not in caplog.text
    assert OTHER_SERIAL not in caplog.text


async def test_a_rejected_read_names_its_block_and_warns_without_the_enable_hint(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """An exception answer warns at poll #5, not on a single blip, and logs INFO."""
    caplog.set_level(
        logging.DEBUG, logger="custom_components.ecoflow_energy.coordinator"
    )
    N = LOCAL_MODBUS_FAILURES_UNAVAILABLE
    rejected = ModbusExceptionResponse(2, 0x0870)
    coordinator = _coordinator(
        hass, _local_entry(), [_frame(DAY), *[rejected] * (N + 1), _frame(DAY)]
    )

    # One good poll and the first rejected read: still below the threshold.
    await coordinator.async_refresh()
    await coordinator.async_refresh()
    assert coordinator.device_available is True
    assert coordinator.last_error is not None
    assert "ModbusExceptionResponse" in coordinator.last_error
    assert "0x0870" in coordinator.last_error
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []

    # The remaining N - 1 rejected reads reach the threshold and warn once.
    for _ in range(N - 1):
        await coordinator.async_refresh()
    assert coordinator.device_available is False
    (record,) = [r for r in caplog.records if r.levelno >= logging.WARNING]
    message = record.getMessage()
    assert "rejected a read" in message
    assert "0x0870" in message
    assert "Modbus is enabled" not in message

    # Another rejected read past the threshold does not warn a second time.
    await coordinator.async_refresh()
    assert len([r for r in caplog.records if r.levelno >= logging.WARNING]) == 1

    # Recovery logs INFO because a poll warning fired.
    await coordinator.async_refresh()
    assert coordinator.device_available is True
    infos = [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.INFO and "answering again" in r.getMessage()
    ]
    assert len(infos) == 1


async def test_transient_refusal_before_threshold_stays_silent(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Alternating single transient refusals (e.g. busy code 6) stay quiet."""
    caplog.set_level(
        logging.DEBUG, logger="custom_components.ecoflow_energy.coordinator"
    )
    busy = ModbusExceptionResponse(6, 0x0870)
    coordinator = _coordinator(
        hass,
        _local_entry(),
        [_frame(DAY), busy, _frame(DAY), busy, _frame(DAY)],
    )

    for _ in range(5):
        await coordinator.async_refresh()
    assert coordinator.device_available is True
    noisy = [
        r.getMessage()
        for r in caplog.records
        if r.levelno >= logging.INFO and "Local Modbus" in r.getMessage()
    ]
    assert noisy == []


async def test_silence_warning_not_repeated_after_refusal(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """After a silence warning, a refusal warns once but resumed silence does not."""
    N = LOCAL_MODBUS_FAILURES_UNAVAILABLE
    clock = {"now": 1000.0}
    monkeypatch.setattr(local_modbus, "_monotonic", lambda: clock["now"])
    caplog.set_level(
        logging.DEBUG, logger="custom_components.ecoflow_energy.coordinator"
    )
    timeout = ModbusTimeoutError("no answer")
    refusal = ModbusExceptionResponse(2, 0x0870)
    coordinator = _coordinator(
        hass,
        _local_entry(),
        [
            _frame(DAY),
            *[timeout] * N,
            timeout,
            refusal,
            timeout,
            timeout,
            _frame(DAY),
        ],
    )

    def _warnings() -> list[str]:
        return [
            r.getMessage()
            for r in caplog.records
            if r.levelno >= logging.WARNING and "Local Modbus" in r.getMessage()
        ]

    await coordinator.async_refresh()
    for _ in range(N):
        await coordinator.async_refresh()
    assert _warnings() == []

    # First silence warning at T0 + 120 s.
    clock["now"] = 1000.0 + 120.0
    await coordinator.async_refresh()
    assert len(_warnings()) == 1
    assert "Modbus is enabled" in _warnings()[0]

    # Refusal warns once and clears the silence clock.
    clock["now"] = 1000.0 + 140.0
    await coordinator.async_refresh()
    assert len(_warnings()) == 2
    assert "rejected a read" in _warnings()[1]

    # Silence resumes and lasts another 120 s: no duplicate silence warning.
    clock["now"] = 1000.0 + 150.0
    await coordinator.async_refresh()
    clock["now"] = 1000.0 + 270.0
    await coordinator.async_refresh()
    assert len(_warnings()) == 2

    # Recovery logs a single INFO.
    clock["now"] = 1000.0 + 275.0
    await coordinator.async_refresh()
    infos = [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.INFO and "answering again" in r.getMessage()
    ]
    assert len(infos) == 1


@pytest.mark.parametrize(
    ("actionable_event", "expected_fragment"),
    [
        (ModbusExceptionResponse(2, 0x0870), "rejected a read"),
        (_frame_of_another_device(DAY), "serial mismatch"),
    ],
    ids=["refusal", "serial-mismatch"],
)
async def test_actionable_error_after_timeout_warns_and_restarts_silence_clock(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    actionable_event: Any,
    expected_fragment: str,
) -> None:
    """Timeout -> refusal/mismatch warns immediately and restarts the silence clock."""
    N = LOCAL_MODBUS_FAILURES_UNAVAILABLE
    clock = {"now": 1000.0}
    monkeypatch.setattr(local_modbus, "_monotonic", lambda: clock["now"])
    caplog.set_level(
        logging.DEBUG, logger="custom_components.ecoflow_energy.coordinator"
    )
    timeout = ModbusTimeoutError("no answer")
    coordinator = _coordinator(
        hass,
        _local_entry(),
        [
            _frame(DAY),
            *[timeout] * N,
            actionable_event,
            timeout,
            timeout,
            timeout,
            _frame(DAY),
        ],
    )

    def _warnings() -> list[str]:
        return [
            r.getMessage()
            for r in caplog.records
            if r.levelno >= logging.WARNING and "Local Modbus" in r.getMessage()
        ]

    # Good poll, then N timeouts turn the device unavailable at T0 without warning.
    await coordinator.async_refresh()
    for _ in range(N):
        await coordinator.async_refresh()
    assert coordinator.device_available is False
    assert _warnings() == []

    # Actionable answer at T0 + 100 s warns immediately and clears the silence clock.
    clock["now"] = 1000.0 + 100.0
    await coordinator.async_refresh()
    assert len(_warnings()) == 1
    assert expected_fragment in _warnings()[0]

    # Silence resumes at T0 + 130 s: starts a fresh 120 s clock (not from T0).
    clock["now"] = 1000.0 + 130.0
    await coordinator.async_refresh()
    assert len(_warnings()) == 1

    clock["now"] = 1000.0 + 130.0 + 119.0
    await coordinator.async_refresh()
    assert len(_warnings()) == 1

    # At +120 s from the fresh silence start, the silence warning fires once.
    clock["now"] = 1000.0 + 130.0 + 120.0
    await coordinator.async_refresh()
    assert len(_warnings()) == 2
    assert "Modbus is enabled" in _warnings()[1]

    # Recovery logs INFO once.
    clock["now"] = 1000.0 + 130.0 + 125.0
    await coordinator.async_refresh()
    assert coordinator.device_available is True
    infos = [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.INFO and "answering again" in r.getMessage()
    ]
    assert len(infos) == 1


def _solar(coordinator: EcoFlowLocalModbusCoordinator) -> float | None:
    value = coordinator.data.get("solar_lifetime_energy_kwh")
    return None if value is None else float(value)


async def test_a_first_reading_below_the_restored_counter_is_not_published(
    hass: HomeAssistant,
) -> None:
    """The restored value is the floor: below it nothing is published."""
    restored = DAY["solar_total_kwh"] + 40.0
    coordinator = _coordinator(
        hass,
        _local_entry(),
        [
            _frame(DAY),
            _frame(DAY, solar_total_kwh=restored - 0.5),
            _frame(DAY, solar_total_kwh=restored + 0.5),
        ],
    )
    coordinator.seed_energy_total("solar_lifetime_energy_kwh", restored)

    await coordinator.async_refresh()
    # The other counters have no floor and pass; the one below its floor is absent.
    assert "solar_lifetime_energy_kwh" not in coordinator.data
    assert coordinator.data["grid_import_lifetime_energy_kwh"] == pytest.approx(
        DAY["grid_draw_total_kwh"], abs=1e-3
    )

    await coordinator.async_refresh()
    assert "solar_lifetime_energy_kwh" not in coordinator.data

    await coordinator.async_refresh()
    assert _solar(coordinator) == pytest.approx(restored + 0.5, abs=1e-3)


async def test_a_counter_already_published_below_the_restored_value_is_withdrawn(
    hass: HomeAssistant,
) -> None:
    """Entities are added after the first poll, so the seed arrives late."""
    restored = DAY["solar_total_kwh"] + 40.0
    coordinator = _coordinator(
        hass,
        _local_entry(),
        [_frame(DAY), _frame(DAY), _frame(DAY, solar_total_kwh=restored + 0.5)],
    )
    await coordinator.async_refresh()
    assert _solar(coordinator) == pytest.approx(DAY["solar_total_kwh"], abs=1e-3)

    coordinator.seed_energy_total("solar_lifetime_energy_kwh", restored)
    # Not a counter: a restored value for any other key changes nothing.
    coordinator.seed_energy_total("soc_pct", 1_000_000.0)

    assert "solar_lifetime_energy_kwh" not in coordinator.data
    assert "solar_lifetime_energy_kwh" not in coordinator.device_data
    assert coordinator.data["soc_pct"] == 100

    await coordinator.async_refresh()
    assert "solar_lifetime_energy_kwh" not in coordinator.data

    await coordinator.async_refresh()
    assert _solar(coordinator) == pytest.approx(restored + 0.5, abs=1e-3)


async def test_a_restored_counter_shows_until_the_device_passes_it(
    hass: HomeAssistant,
) -> None:
    """End to end: the entity renders the restored value, then the live one."""
    restored = DAY["solar_total_kwh"] + 40.0
    entity_id = "sensor.ecoflow_powerocean_solar_lifetime_energy"
    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State(entity_id, str(restored)),
                {"native_value": restored, "native_unit_of_measurement": "kWh"},
            )
        ],
    )
    entry = _local_entry()
    assert await _set_up_local_entry(
        hass, entry, [_frame(DAY), _frame(DAY, solar_total_kwh=restored + 5.0)]
    )

    state = hass.states.get(entity_id)
    assert state is not None
    assert float(state.state) == pytest.approx(restored, abs=0.01)

    coordinator = hass.data[DOMAIN][entry.entry_id][SERIAL]
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    state = hass.states.get(entity_id)
    assert state is not None
    assert float(state.state) == pytest.approx(restored + 5.0, abs=0.01)
    assert await hass.config_entries.async_unload(entry.entry_id)


def test_the_counters_the_parser_knows_are_the_total_increasing_local_sensors() -> None:
    """One list: a counter sensor the parser does not flag would never be held."""
    sensor_counters = {
        sensor_def.key
        for sensor_def in POWEROCEAN_LOCAL_SENSOR_DEFS
        if sensor_def.state_class == "total_increasing"
    }

    assert sensor_counters == LIFETIME_COUNTER_KEYS


# ----------------------------------------------------------------------
# Control: heartbeat and confirmed writes
# ----------------------------------------------------------------------


class Clock:
    """The heartbeat's clock, moved by hand."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    fake = Clock()
    monkeypatch.setattr(local_modbus, "_monotonic", fake)
    return fake


async def _advance(hass: HomeAssistant, clock: Clock, seconds: float) -> None:
    """Move the fake clock and fire the heartbeat's sleep timer if it is due."""
    clock.now += seconds
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
    await hass.async_block_till_done()
    await asyncio.sleep(0)


def _control_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.WARNING and "Local Modbus" in record.getMessage()
    ]


def _beats(stub: StubClient) -> int:
    return sum(1 for write in stub.writes if write == (HEARTBEAT_OFFSET, 1))


# A gated write is released by the test only after the call under test returned,
# so a call that wrongly writes waits on the gate for good. Bounding the await
# turns that hang into a failure that names the test. Never put the fake-clock
# `_advance` inside it: firing the due timers would fire this timeout too.
_GATE_TIMEOUT_S = 5


async def _bounded[T](awaitable: Awaitable[T]) -> T:
    """Await ``awaitable`` for at most ``_GATE_TIMEOUT_S`` of real time."""
    async with asyncio.timeout(_GATE_TIMEOUT_S):
        return await awaitable


async def test_control_on_writes_the_first_beat_and_reports_on_after_the_ack(
    hass: HomeAssistant, clock: Clock
) -> None:
    coordinator, stub = _with_stub(hass, _local_entry(), [])
    assert coordinator.control_enabled is False
    assert stub.writes == []

    await coordinator.async_set_control(True)

    assert stub.writes == [(HEARTBEAT_OFFSET, 1)]
    assert coordinator.control_enabled is True
    await coordinator.async_set_control(False)


async def test_a_beat_follows_every_interval_and_not_before(
    hass: HomeAssistant, clock: Clock
) -> None:
    assert LOCAL_MODBUS_HEARTBEAT_INTERVAL_S == 15
    coordinator, stub = await _polled(hass, _local_entry())
    await coordinator.async_set_control(True)
    await hass.async_block_till_done()
    assert _beats(stub) == 1

    # Each advance is measured from the moment the timer was set, so one second
    # short of the interval leaves the timer asleep and the full interval wakes it.
    for beats in (2, 3):
        await _advance(hass, clock, LOCAL_MODBUS_HEARTBEAT_INTERVAL_S - 1)
        assert _beats(stub) == beats - 1
        await _advance(hass, clock, LOCAL_MODBUS_HEARTBEAT_INTERVAL_S)
        assert _beats(stub) == beats
    assert coordinator.control_enabled is True
    await coordinator.async_set_control(False)


async def test_control_off_stops_the_beats_and_writes_nothing(
    hass: HomeAssistant, clock: Clock
) -> None:
    coordinator, stub = await _polled(hass, _local_entry())
    await coordinator.async_set_control(True)
    await hass.async_block_till_done()
    await _advance(hass, clock, 15)
    assert _beats(stub) == 2

    await coordinator.async_set_control(False)

    assert coordinator.control_enabled is False
    assert coordinator._heartbeat_task is None
    for _ in range(5):
        await _advance(hass, clock, 15)
    assert stub.writes == [(HEARTBEAT_OFFSET, 1)] * 2


@pytest.mark.parametrize(
    "error",
    [
        ModbusTimeoutError("no answer"),
        ModbusConnectError("refused"),
        ModbusExceptionResponse(2, HEARTBEAT_OFFSET),
    ],
)
async def test_a_failed_first_beat_raises_and_leaves_control_off(
    hass: HomeAssistant, clock: Clock, error: Exception
) -> None:
    coordinator, stub = _with_stub(hass, _local_entry(), [])
    stub.write_errors = [error]

    with pytest.raises(HomeAssistantError):
        await coordinator.async_set_control(True)

    assert coordinator.control_enabled is False
    assert coordinator._heartbeat_task is None
    await _advance(hass, clock, 60)
    assert stub.writes == [(HEARTBEAT_OFFSET, 1)]


async def test_a_failed_beat_is_retried_and_logged_at_debug_only(
    hass: HomeAssistant, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(
        logging.DEBUG, logger="custom_components.ecoflow_energy.coordinator"
    )
    coordinator, stub = await _polled(hass, _local_entry())
    stub.write_errors = [None, ModbusTimeoutError("no answer"), None]
    await coordinator.async_set_control(True)
    await hass.async_block_till_done()

    await _advance(hass, clock, 15)
    assert coordinator.control_enabled is True
    assert _control_warnings(caplog) == []
    assert any(
        record.levelno == logging.DEBUG and "heartbeat" in record.getMessage()
        for record in caplog.records
    )

    await _advance(hass, clock, 15)
    assert _beats(stub) == 3
    assert coordinator.control_enabled is True
    assert coordinator._last_beat_ack == clock.now
    await coordinator.async_set_control(False)


async def test_sixty_seconds_without_an_ack_turn_control_off_with_one_warning(
    hass: HomeAssistant, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    assert LOCAL_MODBUS_HEARTBEAT_LAPSE_S == 60
    coordinator, stub = await _polled(hass, _local_entry())
    stub.write_errors = [None] + [ModbusTimeoutError("no answer")] * 10
    with patch.object(coordinator, "async_update_listeners") as notify:
        await coordinator.async_set_control(True)
        await hass.async_block_till_done()
        notified_before_lapse = notify.call_count

        for _ in range(3):
            await _advance(hass, clock, 15)
            assert coordinator.control_enabled is True
        assert _control_warnings(caplog) == []
        assert notify.call_count == notified_before_lapse

        await _advance(hass, clock, 15)

        assert coordinator.control_enabled is False
        assert coordinator._heartbeat_task is None
        assert notify.call_count == notified_before_lapse + 1
    warnings = _control_warnings(caplog)
    assert len(warnings) == 1
    assert coordinator.device_tag in warnings[0]
    assert SERIAL not in caplog.text

    # The device answering again does not take control back by itself.
    stub.write_errors = []
    writes_at_lapse = len(stub.writes)
    for _ in range(3):
        await _advance(hass, clock, 15)
    assert len(stub.writes) == writes_at_lapse
    assert coordinator.control_enabled is False
    assert len(_control_warnings(caplog)) == 1


async def test_a_refused_beat_stops_the_heartbeat_at_once_with_one_warning(
    hass: HomeAssistant, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    coordinator, stub = await _polled(hass, _local_entry())
    stub.write_errors = [None, ModbusExceptionResponse(2, HEARTBEAT_OFFSET)]
    await coordinator.async_set_control(True)
    await hass.async_block_till_done()

    await _advance(hass, clock, 15)

    assert coordinator.control_enabled is False
    assert coordinator._heartbeat_task is None
    assert len(_control_warnings(caplog)) == 1
    await _advance(hass, clock, 15)
    assert _beats(stub) == 2


async def test_control_is_off_whenever_an_entry_starts(
    hass: HomeAssistant, clock: Clock
) -> None:
    entry = _local_entry()
    first, first_stub = _with_stub(hass, entry, [])
    await first.async_set_control(True)
    assert first.control_enabled is True

    second_stub = StubClient([])
    second = EcoFlowLocalModbusCoordinator(hass, entry, DEVICE_DICT, client=second_stub)

    assert second.control_enabled is False
    await _advance(hass, clock, 15)
    assert second_stub.writes == []
    await first.async_set_control(False)


async def test_unloading_the_entry_cancels_the_heartbeat_and_writes_nothing(
    hass: HomeAssistant, clock: Clock
) -> None:
    entry = _local_entry()
    assert await _set_up_local_entry(hass, entry, [_frame(DAY)])
    coordinator = hass.data[DOMAIN][entry.entry_id][SERIAL]
    stub = coordinator._link
    await coordinator.async_set_control(True)
    await hass.async_block_till_done()
    assert _beats(stub) == 1
    task = coordinator._heartbeat_task
    assert task is not None

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert task.done()
    assert coordinator.control_enabled is False
    await _advance(hass, clock, 60)
    assert _beats(stub) == 1


@pytest.mark.parametrize(
    ("key", "offset"),
    [
        ("ems_backup_ratio_pct", BACKUP_RATIO_OFFSET),
        ("local_indicator_brightness_pct", BRIGHTNESS_OFFSET),
    ],
)
async def test_a_setting_is_applied_only_after_the_register_reads_back(
    hass: HomeAssistant, key: str, offset: int
) -> None:
    coordinator, stub = _with_stub(hass, _local_entry(), [_frame(DAY)])
    await coordinator.async_refresh()
    polls = stub.calls

    await coordinator.async_write_register(key, 40)

    assert stub.writes == [(offset, 40)]
    assert stub.requested[polls:] == [((offset, 1),)]
    assert coordinator.data[key] == 40
    assert coordinator.device_data[key] == 40


async def test_a_value_the_device_does_not_hold_fails_and_changes_nothing(
    hass: HomeAssistant,
) -> None:
    coordinator, stub = _with_stub(hass, _local_entry(), [_frame(DAY)])
    await coordinator.async_refresh()
    before = coordinator.data["ems_backup_ratio_pct"]
    stub.read_back_override = before

    with pytest.raises(HomeAssistantError) as excinfo:
        await coordinator.async_write_register("ems_backup_ratio_pct", before + 1)

    assert excinfo.value.translation_key == "local_register_mismatch"
    assert excinfo.value.translation_placeholders == {
        "key": "ems_backup_ratio_pct",
        "held": str(before),
        "value": str(before + 1),
    }

    assert stub.writes == [(BACKUP_RATIO_OFFSET, before + 1)]
    assert coordinator.data["ems_backup_ratio_pct"] == before
    assert coordinator.device_data["ems_backup_ratio_pct"] == before


async def test_a_write_that_fails_on_the_wire_is_an_error_and_changes_nothing(
    hass: HomeAssistant,
) -> None:
    coordinator, stub = _with_stub(hass, _local_entry(), [_frame(DAY)])
    await coordinator.async_refresh()
    before = coordinator.data["ems_backup_ratio_pct"]
    stub.write_errors = [ModbusTimeoutError("no answer")]

    with pytest.raises(HomeAssistantError) as excinfo:
        await coordinator.async_write_register("ems_backup_ratio_pct", before + 1)

    assert excinfo.value.translation_key == "local_register_write_failed"
    assert excinfo.value.translation_placeholders == {
        "key": "ems_backup_ratio_pct",
        "value": str(before + 1),
        "error": "ModbusTimeoutError: no answer",
    }

    assert coordinator.data["ems_backup_ratio_pct"] == before


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("soc_pct", 50),
        ("ems_backup_ratio_pct", -1),
        ("ems_backup_ratio_pct", 101),
        ("local_indicator_brightness_pct", 101),
    ],
)
async def test_a_foreign_key_or_an_out_of_range_value_is_refused_before_any_write(
    hass: HomeAssistant, key: str, value: int
) -> None:
    coordinator, stub = _with_stub(hass, _local_entry(), [_frame(DAY)])
    await coordinator.async_refresh()

    with pytest.raises(ValueError):
        await coordinator.async_write_register(key, value)

    assert stub.writes == []


@pytest.mark.parametrize("value", [0, 100])
async def test_the_range_limits_themselves_are_accepted(
    hass: HomeAssistant, value: int
) -> None:
    coordinator, stub = _with_stub(hass, _local_entry(), [_frame(DAY)])
    await coordinator.async_refresh()

    await coordinator.async_write_register("local_indicator_brightness_pct", value)

    assert coordinator.data["local_indicator_brightness_pct"] == value


# ----------------------------------------------------------------------
# Control: availability, concurrency, lapse window and error mapping
# ----------------------------------------------------------------------


def _stopped_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    """The control-stopped WARNINGs; the poll's own availability warning is not one."""
    return [w for w in _control_warnings(caplog) if "control stopped" in w]


@pytest.mark.parametrize(
    "error",
    [ModbusTimeoutError("no answer"), ModbusExceptionResponse(2, 0x0870)],
)
async def test_the_heartbeat_stops_when_polls_fail_while_writes_still_succeed(
    hass: HomeAssistant,
    clock: Clock,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
) -> None:
    """Polls fail five times, beats are still acknowledged: nothing more is written."""
    coordinator, stub = await _polled(
        hass, _local_entry(), *[error] * LOCAL_MODBUS_FAILURES_UNAVAILABLE
    )
    await coordinator.async_set_control(True)
    await hass.async_block_till_done()
    for _ in range(LOCAL_MODBUS_FAILURES_UNAVAILABLE):
        await coordinator.async_refresh()
    assert coordinator.device_available is False
    beats = _beats(stub)

    await _advance(hass, clock, 15)

    assert coordinator.control_enabled is False
    assert coordinator._heartbeat_task is None
    assert _beats(stub) == beats
    assert len(_stopped_warnings(caplog)) == 1
    for _ in range(3):
        await _advance(hass, clock, 15)
    assert _beats(stub) == beats
    assert len(_stopped_warnings(caplog)) == 1


async def test_a_beat_is_not_written_to_a_device_that_has_not_passed_the_serial_check(
    hass: HomeAssistant, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    coordinator, stub = _with_stub(hass, _local_entry(), [])
    assert coordinator._identity_verified is False
    await coordinator.async_set_control(True)
    await hass.async_block_till_done()

    await _advance(hass, clock, 15)

    assert coordinator.control_enabled is False
    assert _beats(stub) == 1
    assert len(_stopped_warnings(caplog)) == 1


async def test_two_overlapping_turn_ons_start_one_heartbeat_that_turn_off_stops(
    hass: HomeAssistant, clock: Clock
) -> None:
    coordinator, stub = await _polled(hass, _local_entry())
    stub.gate = asyncio.Event()
    first = asyncio.create_task(coordinator.async_set_control(True))
    second = asyncio.create_task(coordinator.async_set_control(True))
    for _ in range(3):
        await asyncio.sleep(0)
    stub.gate.set()
    await _bounded(asyncio.gather(first, second))
    await hass.async_block_till_done()
    assert _beats(stub) == 1
    assert coordinator.control_enabled is True

    await _bounded(coordinator.async_set_control(False))

    for _ in range(3):
        await _advance(hass, clock, 15)
    assert _beats(stub) == 1
    assert coordinator.control_enabled is False


async def test_a_turn_off_that_arrives_during_the_first_beat_wins_over_the_turn_on(
    hass: HomeAssistant, clock: Clock
) -> None:
    coordinator, stub = await _polled(hass, _local_entry())
    stub.gate = asyncio.Event()
    turn_on = asyncio.create_task(coordinator.async_set_control(True))
    for _ in range(3):
        await asyncio.sleep(0)

    await _bounded(coordinator.async_set_control(False))
    stub.gate.set()
    await _bounded(turn_on)
    await hass.async_block_till_done()

    assert coordinator.control_enabled is False
    assert coordinator._heartbeat_task is None
    for _ in range(3):
        await _advance(hass, clock, 15)
    # Only the beat that was already in flight reached the device.
    assert _beats(stub) == 1


async def test_a_turn_off_after_two_queued_turn_ons_wins(
    hass: HomeAssistant, clock: Clock
) -> None:
    """The last call to arrive holds, even with a turn-on still waiting for the lock.

    The first turn-on is mid-beat, the second waits behind it for the lock, and
    the turn-off arrives last. The second turn-on must not start a heartbeat
    once it gets the lock: the user's last action was off.
    """
    coordinator, stub = await _polled(hass, _local_entry())
    stub.gate = asyncio.Event()
    first = asyncio.create_task(coordinator.async_set_control(True))
    for _ in range(3):
        await asyncio.sleep(0)
    second = asyncio.create_task(coordinator.async_set_control(True))
    for _ in range(3):
        await asyncio.sleep(0)

    await _bounded(coordinator.async_set_control(False))
    stub.gate.set()
    await _bounded(asyncio.gather(first, second))
    await hass.async_block_till_done()

    assert coordinator.control_enabled is False
    assert coordinator._heartbeat_task is None
    # Only the first turn-on's beat, already in flight, reached the device.
    assert _beats(stub) == 1
    for _ in range(3):
        await _advance(hass, clock, 15)
    assert _beats(stub) == 1


async def test_a_stale_loop_that_lapses_leaves_the_live_heartbeat_alone(
    hass: HomeAssistant, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    coordinator, stub = await _polled(hass, _local_entry())
    await coordinator.async_set_control(True)
    await hass.async_block_till_done()
    live = coordinator._heartbeat_task
    assert live is not None

    # This test task is not the registered heartbeat task: it stands in for a
    # loop that was replaced and lapses late.
    coordinator._heartbeat_lapsed("an orphaned loop")

    assert coordinator._heartbeat_task is live
    assert coordinator.control_enabled is True
    assert _control_warnings(caplog) == []
    await coordinator.async_set_control(False)


async def test_a_beat_acknowledged_after_the_window_does_not_take_control_again(
    hass: HomeAssistant, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    """ADR decision 3: a lapsed heartbeat is not revived by a device that answers."""
    coordinator, stub = await _polled(hass, _local_entry())
    stub.write_errors = [None] + [ModbusTimeoutError("no answer")] * 3
    await coordinator.async_set_control(True)
    await hass.async_block_till_done()
    for _ in range(3):
        await _advance(hass, clock, 15)
    assert coordinator.control_enabled is True
    written = len(stub.writes)

    # The fourth tick is late (the link was busy). The device would answer it.
    await _advance(hass, clock, 20)

    assert coordinator.control_enabled is False
    assert len(stub.writes) == written
    assert len(_stopped_warnings(caplog)) == 1


async def test_a_beat_stuck_waiting_for_the_link_fails_before_the_window_closes(
    hass: HomeAssistant, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    """A poll or a write holding the link must not delay a beat past the lapse."""
    coordinator, stub = await _polled(hass, _local_entry())
    await coordinator.async_set_control(True)
    await hass.async_block_till_done()
    stub.gate = asyncio.Event()

    await _advance(hass, clock, 15)
    assert coordinator.control_enabled is True

    # The beat waits for what is left of the window (45 s) minus the margin.
    await _advance(hass, clock, 44)

    assert coordinator.control_enabled is False
    assert _beats(stub) == 1
    assert len(_stopped_warnings(caplog)) == 1


async def test_an_unload_while_the_first_beat_is_in_flight_starts_no_heartbeat(
    hass: HomeAssistant, clock: Clock
) -> None:
    entry = _local_entry()
    assert await _set_up_local_entry(hass, entry, [_frame(DAY)])
    coordinator = hass.data[DOMAIN][entry.entry_id][SERIAL]
    stub = coordinator._link
    stub.gate = asyncio.Event()
    turn_on = asyncio.create_task(coordinator.async_set_control(True))
    for _ in range(3):
        await asyncio.sleep(0)

    assert await _bounded(hass.config_entries.async_unload(entry.entry_id))
    await hass.async_block_till_done()
    stub.gate.set()
    await _bounded(turn_on)

    assert coordinator.control_enabled is False
    assert coordinator._heartbeat_task is None
    for _ in range(3):
        await _advance(hass, clock, 15)
    assert _beats(stub) == 1


async def test_a_turn_on_that_arrives_after_the_unload_writes_nothing(
    hass: HomeAssistant, clock: Clock
) -> None:
    """A service call racing the unload must not start a beat on a stopped entry."""
    entry = _local_entry()
    assert await _set_up_local_entry(hass, entry, [_frame(DAY)])
    coordinator = hass.data[DOMAIN][entry.entry_id][SERIAL]
    stub = coordinator._link
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    await coordinator.async_set_control(True)

    assert _beats(stub) == 0
    assert coordinator.control_enabled is False
    assert coordinator._heartbeat_task is None
    for _ in range(3):
        await _advance(hass, clock, 15)
    assert _beats(stub) == 0


async def test_an_unexpected_error_on_a_beat_ends_the_heartbeat_with_one_warning(
    hass: HomeAssistant, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    coordinator, stub = await _polled(hass, _local_entry())
    stub.write_errors = [None, RuntimeError("raw text naming modbus.example.test")]
    await coordinator.async_set_control(True)
    await hass.async_block_till_done()

    await _advance(hass, clock, 15)

    assert coordinator.control_enabled is False
    assert coordinator._heartbeat_task is None
    warnings = _stopped_warnings(caplog)
    assert len(warnings) == 1
    assert "RuntimeError" in warnings[0]
    assert "modbus.example.test" not in warnings[0]
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


class _ResetUnit:
    """A shared unit whose socket was reset: a raw OSError, not a library error."""

    async def read_holding_registers(self, address: int, count: int) -> list[int]:
        raise ConnectionResetError("reset by peer")

    async def write_register(self, address: int, value: int) -> None:
        raise ConnectionResetError("reset by peer")


@pytest.fixture
def shared_library(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give the adapter a library error base, whether or not the real one imported."""
    names = SimpleNamespace(ModbusError=type("LibError", (Exception,), {}))
    monkeypatch.setattr(modbus_link, "mc", names, raising=False)


async def test_a_socket_reset_on_a_beat_through_the_shared_link_is_a_failed_beat(
    hass: HomeAssistant,
    clock: Clock,
    caplog: pytest.LogCaptureFixture,
    shared_library: None,
) -> None:
    coordinator, _stub = await _polled(hass, _local_entry())
    await coordinator.async_set_control(True)
    await hass.async_block_till_done()
    coordinator._link = SharedModbusLink(_ResetUnit())

    await _advance(hass, clock, 15)

    # A failed beat is retried; it is not the end of the heartbeat.
    assert coordinator.control_enabled is True
    assert _control_warnings(caplog) == []
    for _ in range(3):
        await _advance(hass, clock, 15)
    assert coordinator.control_enabled is False
    assert len(_stopped_warnings(caplog)) == 1


async def test_a_socket_reset_on_a_poll_through_the_shared_link_is_a_failed_poll(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture, shared_library: None
) -> None:
    coordinator, _stub = await _polled(hass, _local_entry())
    coordinator._link = SharedModbusLink(_ResetUnit())

    await coordinator.async_refresh()

    assert coordinator.consecutive_failures == 1
    assert coordinator.last_error is not None
    assert coordinator.last_error.startswith("ModbusConnectError")
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


async def test_a_mismatching_read_back_puts_the_held_value_on_display_and_raises(
    hass: HomeAssistant,
) -> None:
    coordinator, stub = await _polled(hass, _local_entry())
    before = coordinator.data["ems_backup_ratio_pct"]
    assert before not in (1, 99)
    stub.read_back_override = 99

    with pytest.raises(HomeAssistantError) as excinfo:
        await coordinator.async_write_register("ems_backup_ratio_pct", 1)

    assert excinfo.value.translation_key == "local_register_mismatch"
    assert excinfo.value.translation_placeholders == {
        "key": "ems_backup_ratio_pct",
        "held": "99",
        "value": "1",
    }

    assert coordinator.data["ems_backup_ratio_pct"] == 99
    assert coordinator.device_data["ems_backup_ratio_pct"] == 99


async def test_the_read_back_is_decoded_by_the_polls_own_parser(
    hass: HomeAssistant,
) -> None:
    coordinator, _stub = await _polled(hass, _local_entry())
    seen: list[dict[int, bytes]] = []
    real = local_modbus.parse_registers

    def spy(blocks: Any) -> dict[str, Any]:
        seen.append(dict(blocks))
        return real(blocks)

    with patch.object(local_modbus, "parse_registers", spy):
        await coordinator.async_write_register("ems_backup_ratio_pct", 40)

    assert seen == [{BACKUP_RATIO_OFFSET: struct.pack(">H", 40)}]
    assert coordinator.data["ems_backup_ratio_pct"] == 40

    # A register the parser has no value for is an error, not a guess.
    with (
        patch.object(local_modbus, "parse_registers", lambda blocks: {}),
        pytest.raises(HomeAssistantError) as excinfo,
    ):
        await coordinator.async_write_register("ems_backup_ratio_pct", 41)
    assert excinfo.value.translation_key == "local_register_unusable_readback"
    assert excinfo.value.translation_placeholders == {"key": "ems_backup_ratio_pct"}
    assert coordinator.data["ems_backup_ratio_pct"] == 40


async def test_a_refused_shared_unit_fails_setup_without_the_host_in_the_reason(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    host = "modbus.example.test"
    entry = _local_entry()
    entry.add_to_hass(hass)
    refused = HomeAssistantError(
        f"Modbus device {host}:502 is already in use with different link settings"
    )

    with patch(
        "custom_components.ecoflow_energy.coordinator.local_modbus.create_link",
        side_effect=refused,
    ):
        assert not await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert entry.error_reason_translation_key == "local_shared_modbus_conflict"
    assert not entry.error_reason_translation_placeholders
    assert host not in (entry.reason or "")
    # The whole log text, traceback of the chained cause included.
    assert host not in caplog.text


SOLAR = "solar_lifetime_energy_kwh"


def _held_clock(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Replace the coordinator's wall clock with one the test moves."""
    clock: dict[str, Any] = {"now": dt_util.utcnow()}
    monkeypatch.setattr(local_modbus, "_utcnow", lambda: clock["now"])
    return clock


async def test_a_dropped_counter_is_listed_only_after_the_notice_window(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reading held back is remembered and reported once it is 24 h old."""
    clock = _held_clock(monkeypatch)
    start = clock["now"]
    restored = DAY["solar_total_kwh"] + 40.0
    coordinator = _coordinator(
        hass, _local_entry(), [_frame(DAY), _frame(DAY), _frame(DAY)]
    )
    coordinator.seed_energy_total(SOLAR, restored)
    await coordinator.async_refresh()

    # Held, but too young for the notice.
    assert SOLAR in coordinator.held_counters()
    assert coordinator.held_counters(older_than_s=LOCAL_COUNTER_HELD_NOTICE_S) == {}

    clock["now"] = start + timedelta(seconds=LOCAL_COUNTER_HELD_NOTICE_S - 1)
    await coordinator.async_refresh()
    assert coordinator.held_counters(older_than_s=LOCAL_COUNTER_HELD_NOTICE_S) == {}

    clock["now"] = start + timedelta(seconds=LOCAL_COUNTER_HELD_NOTICE_S)
    await coordinator.async_refresh()
    held = coordinator.held_counters(older_than_s=LOCAL_COUNTER_HELD_NOTICE_S)
    assert set(held) == {SOLAR}
    assert held[SOLAR]["since"] == start
    assert held[SOLAR]["published"] == pytest.approx(restored)
    assert held[SOLAR]["device_value"] == pytest.approx(
        DAY["solar_total_kwh"], abs=1e-3
    )
    # The result is a copy: changing it does not touch the coordinator.
    held[SOLAR]["device_value"] = -1.0
    assert coordinator.held_counters()[SOLAR]["device_value"] != -1.0


async def test_a_growing_or_recovered_counter_is_never_listed(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Negative control: only a reading below the bound is held."""
    clock = _held_clock(monkeypatch)
    coordinator = _coordinator(
        hass,
        _local_entry(),
        [
            _frame(DAY),
            _frame(DAY, solar_total_kwh=DAY["solar_total_kwh"] + 1.0),
            _frame(DAY, solar_total_kwh=DAY["solar_total_kwh"] - 5.0),
            _frame(DAY, solar_total_kwh=DAY["solar_total_kwh"] + 2.0),
        ],
    )
    await coordinator.async_refresh()
    await coordinator.async_refresh()
    clock["now"] += timedelta(days=3)
    # A counter that only grows is not held, however long the clock ran.
    assert coordinator.held_counters() == {}

    await coordinator.async_refresh()
    assert SOLAR in coordinator.held_counters()

    # Passing the bound again clears the entry.
    await coordinator.async_refresh()
    assert coordinator.held_counters() == {}
    assert _solar(coordinator) == pytest.approx(DAY["solar_total_kwh"] + 2.0, abs=1e-3)


async def test_accepting_the_device_counter_publishes_its_value_at_once(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reset counter: the floor follows the device and the entity moves on."""
    _held_clock(monkeypatch)
    low = DAY["solar_total_kwh"] - 5.0
    coordinator = _coordinator(
        hass,
        _local_entry(),
        [
            _frame(DAY),
            _frame(DAY, solar_total_kwh=low),
            _frame(DAY, solar_total_kwh=low + 1.0),
        ],
    )
    await coordinator.async_refresh()
    await coordinator.async_refresh()
    # Ours is kept while the reading is held.
    assert _solar(coordinator) == pytest.approx(DAY["solar_total_kwh"], abs=1e-3)

    assert coordinator.accept_device_counter(SOLAR) is True
    assert coordinator.held_counters() == {}
    # The device value is published at once, before any poll.
    assert _solar(coordinator) == pytest.approx(low, abs=1e-3)
    assert coordinator.device_data[SOLAR] == pytest.approx(low, abs=1e-3)

    await coordinator.async_refresh()
    assert _solar(coordinator) == pytest.approx(low + 1.0, abs=1e-3)
    assert coordinator.held_counters() == {}

    # Nothing held for these keys: False, and nothing changes.
    assert coordinator.accept_device_counter(SOLAR) is False
    assert coordinator.accept_device_counter("soc_pct") is False
    assert _solar(coordinator) == pytest.approx(low + 1.0, abs=1e-3)


async def test_since_stays_at_the_first_drop_while_the_device_value_follows(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The timer counts the whole run of drops, the value is the latest one."""
    clock = _held_clock(monkeypatch)
    first_drop = clock["now"]
    base = DAY["solar_total_kwh"]
    coordinator = _coordinator(
        hass,
        _local_entry(),
        [
            _frame(DAY),
            _frame(DAY, solar_total_kwh=base - 5.0),
            _frame(DAY, solar_total_kwh=base - 4.0),
            _frame(DAY, solar_total_kwh=base - 3.0),
        ],
    )
    await coordinator.async_refresh()
    await coordinator.async_refresh()
    for _ in range(2):
        clock["now"] += timedelta(hours=1)
        await coordinator.async_refresh()

    entry = coordinator.held_counters()[SOLAR]
    assert entry["since"] == first_drop
    assert entry["device_value"] == pytest.approx(base - 3.0, abs=1e-3)
    assert entry["published"] == pytest.approx(base, abs=1e-3)


async def test_accepting_lowers_a_restored_floor_to_the_device_value(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The restored floor is what holds a counter after a restart; accept moves it."""
    _held_clock(monkeypatch)
    base = DAY["solar_total_kwh"]
    restored = base + 40.0
    coordinator = _coordinator(
        hass,
        _local_entry(),
        [_frame(DAY), _frame(DAY, solar_total_kwh=base + 1.0)],
    )
    coordinator.seed_energy_total(SOLAR, restored)
    await coordinator.async_refresh()
    assert SOLAR not in coordinator.data

    assert coordinator.accept_device_counter(SOLAR) is True
    await coordinator.async_refresh()
    # Below the old restored value, above the accepted one: published now.
    assert _solar(coordinator) == pytest.approx(base + 1.0, abs=1e-3)


async def test_a_refused_fault_block_costs_the_list_and_never_the_poll(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """A device rejecting 0x0801 keeps its other readings and is not asked again."""
    caplog.set_level(
        logging.DEBUG, logger="custom_components.ecoflow_energy.coordinator"
    )
    faulty = _frame(DAY, fault_count=1)
    coordinator, stub = _with_stub(hass, _local_entry(), [faulty, faulty, faulty])
    stub.fault_error = ModbusExceptionResponse(2, FAULT_EVENT_OFFSET)

    for _ in range(3):
        await coordinator.async_refresh()

    assert coordinator.last_poll_ok is True
    assert coordinator.consecutive_failures == 0
    assert coordinator.data["soc_pct"] == 100
    assert "fault_codes" not in coordinator.data
    assert stub.fault_calls == 1
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []
    assert sum("refused the fault event" in r.getMessage() for r in caplog.records) == 1


async def test_a_failed_fault_read_drops_the_old_list_and_is_retried(
    hass: HomeAssistant,
) -> None:
    """A timeout is not a refusal: unknown until the next poll reads the list again."""
    faulty = _frame(DAY, fault_count=1)
    coordinator, stub = _with_stub(hass, _local_entry(), [faulty, faulty, faulty])
    stub.fault_events[0] = 100
    await coordinator.async_refresh()
    assert coordinator.data["fault_codes"] == [100]

    stub.fault_error = ModbusTimeoutError("no answer")
    await coordinator.async_refresh()
    assert coordinator.last_poll_ok is True
    assert "fault_codes" not in coordinator.data

    stub.fault_error = None
    stub.fault_events[0] = 521
    await coordinator.async_refresh()
    assert coordinator.data["fault_codes"] == [521]


@pytest.mark.parametrize("code", [1, 2, 3])
async def test_an_illegal_function_address_or_value_ends_the_fault_reads(
    hass: HomeAssistant, code: int
) -> None:
    """Codes 1, 2 and 3 say the device does not offer the block: never asked again."""
    faulty = _frame(DAY, fault_count=1)
    coordinator, stub = _with_stub(hass, _local_entry(), [faulty, faulty, faulty])
    stub.fault_error = ModbusExceptionResponse(code, FAULT_EVENT_OFFSET)

    for _ in range(3):
        await coordinator.async_refresh()

    assert stub.fault_calls == 1
    assert "fault_codes" not in coordinator.data


@pytest.mark.parametrize("code", [4, 6, 11])
async def test_a_busy_or_failing_device_is_asked_for_the_fault_list_again(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture, code: int
) -> None:
    """Slave busy (6) and the like are transient: the next poll reads the list."""
    caplog.set_level(
        logging.DEBUG, logger="custom_components.ecoflow_energy.coordinator"
    )
    faulty = _frame(DAY, fault_count=1)
    coordinator, stub = _with_stub(hass, _local_entry(), [faulty, faulty, faulty])
    stub.fault_events[0] = 100
    stub.fault_error = ModbusExceptionResponse(code, FAULT_EVENT_OFFSET)
    await coordinator.async_refresh()
    await coordinator.async_refresh()
    assert "fault_codes" not in coordinator.data
    assert stub.fault_calls == 2

    stub.fault_error = None
    await coordinator.async_refresh()

    assert stub.fault_calls == 3
    assert coordinator.data["fault_codes"] == [100]
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []
    # One DEBUG line per failing run, not one per poll.
    assert sum("fault events not read" in r.getMessage() for r in caplog.records) == 1


async def test_local_diagnostics_carry_the_raw_registers_and_no_serial(
    hass: HomeAssistant,
) -> None:
    """Hex start address -> words; the serial's words are null, the rest are as read."""
    entry = _local_entry()
    assert await _set_up_local_entry(hass, entry, [_frame(DAY, fault_count=1)])

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    (device,) = diagnostics["devices"]
    raw = device["raw_registers"]
    assert {"0x0206", "0x0870", "0x0801", "0x0003"} <= set(raw)
    assert len(raw["0x0870"]) == 98
    frame = _frame(DAY)
    assert raw["0x0206"] == list(struct.unpack(">15H", frame[0x0206]))
    assert raw["0x0870"] != [0] * 98
    # The first poll read the identity block: its eight words are withheld.
    assert raw["0x0003"] == [None] * 8
    assert SERIAL not in json.dumps(diagnostics)
    # Positive control: the coordinator does hold the serial's words, so the
    # null above is the diagnostics' doing and not an empty read.
    coordinator = hass.data[DOMAIN][entry.entry_id][SERIAL]
    serial_words = list(struct.unpack(">8H", SERIAL.encode("ascii")))
    assert list(struct.unpack(">8H", coordinator.last_raw[0x0003])) == serial_words
    assert not any(
        serial_words[:2] == words[i : i + 2]
        for words in raw.values()
        for i in range(len(words) - 1)
        if None not in words[i : i + 2]
    )
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_the_raw_registers_are_those_of_the_last_successful_poll(
    hass: HomeAssistant,
) -> None:
    """Empty before a poll, replaced by each success, kept through a failure."""
    coordinator = _coordinator(
        hass,
        _local_entry(),
        [_frame(DAY), _frame(DAY, soc=42), ModbusTimeoutError("down")],
    )
    assert coordinator.last_raw == {}

    await coordinator.async_refresh()
    first = coordinator.last_raw
    await coordinator.async_refresh()
    second = coordinator.last_raw
    await coordinator.async_refresh()

    assert first != second
    assert coordinator.last_poll_ok is False
    assert coordinator.last_raw == second


async def test_a_clear_device_is_never_asked_for_its_fault_events(
    hass: HomeAssistant,
) -> None:
    """Count 0 is a known "no fault" without the extra read; count > 0 reads."""
    clear, faulty = _frame(DAY), _frame(DAY, fault_count=2)
    coordinator, stub = _with_stub(hass, _local_entry(), [clear, clear, faulty, clear])
    stub.fault_events[:2] = [100, 521]

    await coordinator.async_refresh()
    await coordinator.async_refresh()
    assert coordinator.data["fault_codes"] == []
    assert stub.fault_calls == 0
    assert FAULT_EVENT_OFFSET not in coordinator.last_raw

    await coordinator.async_refresh()
    assert coordinator.data["fault_codes"] == [100, 521]
    assert stub.fault_calls == 1
    assert FAULT_EVENT_OFFSET in coordinator.last_raw

    # The fault went away: back to a known empty list, with no second read.
    await coordinator.async_refresh()
    assert coordinator.data["fault_codes"] == []
    assert stub.fault_calls == 1


async def test_a_poll_without_the_fault_count_leaves_the_fault_list_unknown(
    hass: HomeAssistant,
) -> None:
    """No count, no claim: the list is not invented and nothing extra is read."""
    frame = _frame(DAY)
    del frame[0x0800]
    coordinator, stub = _with_stub(hass, _local_entry(), [_frame(DAY), frame])
    await coordinator.async_refresh()
    assert coordinator.data["fault_codes"] == []

    await coordinator.async_refresh()

    assert "fault_codes" not in coordinator.data
    assert stub.fault_calls == 0


# ----------------------------------------------------------------------
# Battery control: mode and setpoint
# ----------------------------------------------------------------------

COMMAND = 0x0215
SETPOINT = 0x023A


async def _battery_rig(
    hass: HomeAssistant,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
    method: int = 0,
    on_sleep: Any = None,
) -> tuple[EcoFlowLocalModbusCoordinator, StubClient, FakeBattery]:
    """A polled coordinator with control on, a fake unit and waits on the clock."""
    coordinator, stub = await _polled(hass, _local_entry(), *[_frame(DAY)] * 40)
    stub.battery = FakeBattery(clock, method=method)
    coordinator.control_enabled = True

    async def fake_sleep(seconds: float) -> None:
        clock.now += seconds
        if on_sleep is not None:
            await on_sleep()
        await asyncio.sleep(0)

    monkeypatch.setattr(local_modbus, "_sleep", fake_sleep)
    return coordinator, stub, stub.battery


def _setpoint_writes_under_live_method(fake: FakeBattery) -> list[tuple[int, int, int]]:
    return [entry for entry in fake.log if entry[0] == SETPOINT and entry[2] != 0]


async def test_charge_ends_battery_control_before_the_setpoint_and_engages_after(
    hass: HomeAssistant, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The unit is already in battery control: the setpoint must wait for method 0.
    coordinator, stub, fake = await _battery_rig(hass, clock, monkeypatch, method=3)
    coordinator._battery_setpoint_w = 800
    await coordinator.async_set_battery_mode("charge")

    assert [(o, v) for o, v, _ in fake.log][-3:] == [
        (COMMAND, 0),
        (SETPOINT, 800),
        (COMMAND, 0x30),
    ]
    assert _setpoint_writes_under_live_method(fake) == []
    assert coordinator.data["battery_setpoint_w"] == 800
    assert coordinator.data["battery_mode"] == "charge"


async def test_hold_writes_minus_one_and_discharge_the_negative_setpoint(
    hass: HomeAssistant, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    coordinator, stub, fake = await _battery_rig(hass, clock, monkeypatch)
    fake.setpoint = fake.processed = 200
    await coordinator.async_set_battery_mode("hold")
    assert (SETPOINT, -1) in stub.writes
    assert coordinator.data["battery_mode"] == "hold"

    # No setpoint stored yet: Discharge uses 500 W.
    await coordinator.async_set_battery_mode("discharge")
    assert [(o, v) for o, v, _ in fake.log][-3:] == [
        (COMMAND, 0),
        (SETPOINT, -500),
        (COMMAND, 0x30),
    ]
    assert coordinator.data["battery_mode"] == "discharge"
    assert _setpoint_writes_under_live_method(fake) == []


async def test_automatic_sends_command_zero_only_and_confirms_it(
    hass: HomeAssistant, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    coordinator, stub, fake = await _battery_rig(hass, clock, monkeypatch, method=3)
    await coordinator.async_set_battery_mode("automatic")
    assert [(o, v) for o, v, _ in fake.log] == [(COMMAND, 0)]
    assert coordinator.data["battery_mode"] == "automatic"


async def test_a_setpoint_in_automatic_writes_the_setpoint_register_only(
    hass: HomeAssistant, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    coordinator, stub, fake = await _battery_rig(hass, clock, monkeypatch)
    await coordinator.async_set_battery_setpoint(-1200)
    assert [(o, v) for o, v, _ in fake.log] == [(SETPOINT, -1200)]
    assert coordinator.data["battery_mode"] == "automatic"


@pytest.mark.parametrize("watts", [0, 49, -49, 5001, -5001])
async def test_an_out_of_range_setpoint_is_refused_before_any_frame(
    hass: HomeAssistant, clock: Clock, monkeypatch: pytest.MonkeyPatch, watts: int
) -> None:
    coordinator, stub, fake = await _battery_rig(hass, clock, monkeypatch)
    with pytest.raises(HomeAssistantError) as err:
        await coordinator.async_set_battery_setpoint(watts)
    assert err.value.translation_key == "battery_setpoint_out_of_range"
    assert fake.log == []
    assert local_modbus.BATTERY_SETPOINT_CAP_W == 5000


@pytest.mark.parametrize("call", ["mode", "setpoint"])
async def test_battery_commands_are_refused_while_control_is_off(
    hass: HomeAssistant, clock: Clock, monkeypatch: pytest.MonkeyPatch, call: str
) -> None:
    coordinator, stub, fake = await _battery_rig(hass, clock, monkeypatch)
    coordinator.control_enabled = False
    with pytest.raises(HomeAssistantError) as err:
        if call == "mode":
            await coordinator.async_set_battery_mode("charge")
        else:
            await coordinator.async_set_battery_setpoint(800)
    assert err.value.translation_key == "battery_control_needs_modbus_control"
    assert fake.log == []
    assert stub.writes == []


async def test_a_swapped_read_back_is_never_published(
    hass: HomeAssistant, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    published: list[Any] = []
    coordinator: EcoFlowLocalModbusCoordinator | None = None

    async def poll() -> None:
        assert coordinator is not None
        await coordinator.async_refresh()
        published.append(coordinator.data.get("battery_setpoint_w"))

    coordinator, stub, fake = await _battery_rig(
        hass, clock, monkeypatch, on_sleep=poll
    )
    await poll()
    await coordinator.async_set_battery_setpoint(100)
    # Polls after the settle time read the true value.
    await poll()

    assert fake.log == [(SETPOINT, 100, 0)]
    # +100 read with its words swapped is 6553600.
    assert 6553600 not in published
    assert set(published) <= {-1, 100}
    assert published[-1] == 100


async def test_a_failed_step_after_the_battery_command_ends_in_one_command_zero(
    hass: HomeAssistant, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    coordinator, stub, fake = await _battery_rig(hass, clock, monkeypatch)
    fake.ignore_battery_command = True
    with pytest.raises(HomeAssistantError) as err:
        await coordinator.async_set_battery_mode("charge")
    assert err.value.translation_key == "battery_command_failed"
    writes = [(o, v) for o, v, _ in fake.log]
    after = writes[writes.index((COMMAND, 0x30)) + 1 :]
    assert after == [(COMMAND, 0)]
    # Automatic was confirmed, so control stays on.
    assert coordinator.control_enabled is True


async def test_unconfirmed_automatic_after_a_failure_stops_the_heartbeat(
    hass: HomeAssistant,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    coordinator, stub, fake = await _battery_rig(hass, clock, monkeypatch)
    fake.ignore_battery_command = True
    accept = fake.write

    def write(offset: int, value: int) -> None:
        # The link drops right after the battery command went out.
        if any(entry[:2] == (COMMAND, 0x30) for entry in fake.log):
            raise ModbusTimeoutError("no answer")
        accept(offset, value)

    monkeypatch.setattr(fake, "write", write)
    with pytest.raises(HomeAssistantError) as err:
        await coordinator.async_set_battery_mode("charge")
    assert err.value.translation_key == "battery_command_failed"
    assert stub.writes[-2:] == [(COMMAND, 0x30), (COMMAND, 0)]
    assert coordinator.control_enabled is False
    warnings = _control_warnings(caplog)
    assert len(warnings) == 1
    assert "did not confirm Automatic" in warnings[0]


async def test_control_turned_off_mid_sequence_aborts_to_command_zero(
    hass: HomeAssistant, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    coordinator: EcoFlowLocalModbusCoordinator | None = None

    turn_offs: list[asyncio.Task[None]] = []

    async def switch_off() -> None:
        # Another caller, as a service call is: the sequence keeps running.
        assert coordinator is not None
        if not turn_offs and any(entry[0] == SETPOINT for entry in fake.log):
            turn_offs.append(
                hass.async_create_task(coordinator.async_set_control(False))
            )

    coordinator, stub, fake = await _battery_rig(
        hass, clock, monkeypatch, on_sleep=switch_off
    )
    with pytest.raises(HomeAssistantError) as err:
        await coordinator.async_set_battery_mode("charge")
    await _bounded(turn_offs[0])
    assert err.value.translation_key == "battery_control_needs_modbus_control"
    writes = [(o, v) for o, v, _ in fake.log]
    assert (COMMAND, 0x30) not in writes
    after_setpoint = writes[[o for o, _ in writes].index(SETPOINT) + 1 :]
    assert after_setpoint == [(COMMAND, 0)]
    assert coordinator.control_enabled is False


@pytest.mark.parametrize(
    ("data", "mode"),
    [
        (
            {
                "modbus_control_active": False,
                "control_method": 3,
                "battery_setpoint_w": 800,
            },
            "automatic",
        ),
        (
            {
                "modbus_control_active": True,
                "control_method": 0,
                "battery_setpoint_w": 800,
            },
            "automatic",
        ),
        (
            {
                "modbus_control_active": True,
                "control_method": 3,
                "battery_setpoint_w": -1,
            },
            "hold",
        ),
        (
            {
                "modbus_control_active": True,
                "control_method": 3,
                "battery_setpoint_w": 5,
            },
            "hold",
        ),
        (
            {
                "modbus_control_active": True,
                "control_method": 3,
                "battery_setpoint_w": -5,
            },
            "hold",
        ),
        (
            {
                "modbus_control_active": True,
                "control_method": 3,
                "battery_setpoint_w": 6,
            },
            "charge",
        ),
        (
            {
                "modbus_control_active": True,
                "control_method": 3,
                "battery_setpoint_w": -6,
            },
            "discharge",
        ),
        (
            {
                "modbus_control_active": True,
                "control_method": 1,
                "battery_setpoint_w": 800,
            },
            None,
        ),
        (
            {
                "modbus_control_active": True,
                "control_method": 2,
                "battery_setpoint_w": 800,
            },
            None,
        ),
        ({}, None),
    ],
)
def test_the_battery_mode_is_derived_from_bit_11_first(
    data: dict[str, Any], mode: str | None
) -> None:
    assert local_modbus.derive_battery_mode(data) == mode


async def _charging_entry(
    hass: HomeAssistant, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> tuple[EcoFlowLocalModbusCoordinator, FakeBattery, list[int]]:
    """A set-up entry in Charge; the list holds the log length at each beat stop."""
    entry = _local_entry()
    assert await _set_up_local_entry(hass, entry, [_frame(DAY)] * 40)
    coordinator = hass.data[DOMAIN][entry.entry_id][SERIAL]
    coordinator._link.battery = fake = FakeBattery(clock)
    monkeypatch.setattr(local_modbus, "_sleep", _clock_sleep(clock))
    await coordinator.async_set_control(True)
    await coordinator.async_set_battery_mode("charge")
    assert fake.method() == 3
    cancelled_at: list[int] = []
    cancel = coordinator._cancel_heartbeat

    def recording_cancel() -> None:
        cancelled_at.append(len(fake.log))
        cancel()

    monkeypatch.setattr(coordinator, "_cancel_heartbeat", recording_cancel)
    return coordinator, fake, cancelled_at


def _clock_sleep(clock: Clock) -> Any:
    async def fake_sleep(seconds: float) -> None:
        clock.now += seconds
        await asyncio.sleep(0)

    return fake_sleep


@pytest.mark.parametrize("how", ["switch_off", "unload", "stop"])
async def test_ending_control_in_charge_returns_to_automatic_before_the_beats_stop(
    hass: HomeAssistant, clock: Clock, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    coordinator, fake, cancelled_at = await _charging_entry(hass, clock, monkeypatch)
    before = len(fake.log)

    if how == "switch_off":
        await coordinator.async_set_control(False)
    elif how == "unload":
        # Awaited by the unload itself: no wait for pending tasks before the check.
        assert await hass.config_entries.async_unload(coordinator.config_entry.entry_id)
    else:
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
        await hass.async_block_till_done()

    assert fake.log[before:] == [(COMMAND, 0, 3)]
    assert fake.method() == 0
    assert coordinator.device_data["control_method"] == 0
    assert coordinator._may_be_method3 is False
    assert cancelled_at[0] == before + 1
    assert coordinator.control_enabled is False


async def test_switching_off_with_no_battery_command_writes_nothing(
    hass: HomeAssistant, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    coordinator, stub, fake = await _battery_rig(hass, clock, monkeypatch)
    await coordinator.async_set_control(False)
    assert fake.log == []
    assert stub.writes == []
    assert coordinator.control_enabled is False


async def test_switching_on_ends_a_command_left_over_from_a_lapse(
    hass: HomeAssistant, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # After a lapse the unit runs Automatic but still shows control method 3.
    coordinator, stub, fake = await _battery_rig(hass, clock, monkeypatch, method=3)
    coordinator.control_enabled = False

    await coordinator.async_set_control(True)

    assert stub.writes[0] == (HEARTBEAT_OFFSET, 1)
    assert fake.log == [(COMMAND, 0, 3)]
    assert fake.method() == 0
    assert coordinator.control_enabled is True
    assert coordinator._may_be_method3 is False
    await coordinator.async_set_control(False)


async def test_a_link_error_while_ending_control_does_not_raise(
    hass: HomeAssistant, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    coordinator, stub, fake = await _battery_rig(hass, clock, monkeypatch)
    await coordinator.async_set_battery_mode("charge")

    async def broken(*_args: Any) -> None:
        raise ModbusConnectError("link down")

    monkeypatch.setattr(stub, "write_registers32", broken)
    await coordinator.async_set_control(False)

    assert coordinator.control_enabled is False
    # Not confirmed: the next turn-on ends the command.
    assert coordinator._may_be_method3 is True


@pytest.mark.parametrize(
    ("how", "level"), [("switch_off", logging.WARNING), ("stop", logging.INFO)]
)
async def test_an_unconfirmed_automatic_warns_except_while_home_assistant_stops(
    hass: HomeAssistant,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    how: str,
    level: int,
) -> None:
    # A stop cancels the background tasks before the stop event, so the link
    # is gone and the unit's own lapse is what ends the command (#696).
    coordinator, _fake, _cancelled_at = await _charging_entry(hass, clock, monkeypatch)

    async def broken(*_args: Any) -> None:
        raise ModbusConnectError("link down")

    monkeypatch.setattr(coordinator, "_command", broken)
    caplog.set_level(logging.INFO, logger="custom_components.ecoflow_energy")
    if how == "switch_off":
        await coordinator.async_set_control(False)
    else:
        hass.set_state(CoreState.stopping)
        try:
            hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
            await hass.async_block_till_done()
        finally:
            hass.set_state(CoreState.running)

    records = [r for r in caplog.records if "did not confirm Automatic" in r.message]
    assert [r.levelno for r in records] == [level]
    assert "returns to Automatic by itself" in records[0].getMessage()
    assert coordinator.control_enabled is False
    assert coordinator._may_be_method3 is True


async def test_a_turn_on_during_the_return_to_automatic_keeps_the_beats(
    hass: HomeAssistant, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    coordinator, fake, _ = await _charging_entry(hass, clock, monkeypatch)
    task = coordinator._heartbeat_task
    turn_off = hass.async_create_task(coordinator.async_set_control(False))
    await asyncio.sleep(0)
    assert coordinator.control_enabled is False

    await coordinator.async_set_control(True)
    await _bounded(turn_off)

    assert coordinator.control_enabled is True
    assert coordinator._heartbeat_task is task
    assert task is not None and not task.done()
    assert fake.method() == 0
    await coordinator.async_set_control(False)


@pytest.mark.parametrize("phase", [0, 1])
async def test_a_poll_between_the_settle_reads_neither_confirms_nor_fails_the_setpoint(
    hass: HomeAssistant, clock: Clock, monkeypatch: pytest.MonkeyPatch, phase: int
) -> None:
    coordinator: EcoFlowLocalModbusCoordinator | None = None
    sleeps = [0]
    published: list[Any] = []

    async def poll_every_other_wait() -> None:
        assert coordinator is not None
        if not any(entry[0] == SETPOINT for entry in fake.log):
            return
        sleeps[0] += 1
        if sleeps[0] % 2 == phase:
            await coordinator.async_refresh()
            published.append(coordinator.data.get("battery_setpoint_w"))

    coordinator, stub, fake = await _battery_rig(
        hass, clock, monkeypatch, on_sleep=poll_every_other_wait
    )
    before = coordinator.data.get("battery_setpoint_w")
    await coordinator.async_set_battery_mode("charge")

    assert [(o, v) for o, v, _ in fake.log] == [
        (COMMAND, 0),
        (SETPOINT, 500),
        (COMMAND, 0x30),
    ]
    assert published
    # 500 read with its words swapped is 32768000.
    assert set(published) <= {before, 500}
    assert coordinator.data["battery_mode"] == "charge"


async def test_control_turned_off_while_the_battery_command_confirms_ends_in_automatic(
    hass: HomeAssistant, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    coordinator: EcoFlowLocalModbusCoordinator | None = None
    turn_off: list[asyncio.Task[None]] = []

    async def off_after_the_battery_command() -> None:
        assert coordinator is not None
        if any(entry[:2] == (COMMAND, 0x30) for entry in fake.log) and not turn_off:
            turn_off.append(
                hass.async_create_task(coordinator.async_set_control(False))
            )

    coordinator, stub, fake = await _battery_rig(
        hass, clock, monkeypatch, on_sleep=off_after_the_battery_command
    )
    with pytest.raises(HomeAssistantError) as err:
        await coordinator.async_set_battery_mode("charge")
    await _bounded(turn_off[0])

    assert err.value.translation_key == "battery_control_needs_modbus_control"
    writes = [(o, v) for o, v, _ in fake.log]
    assert writes[writes.index((COMMAND, 0x30)) + 1 :] == [(COMMAND, 0)]
    assert fake.command == 0
    assert coordinator._may_be_method3 is False
    assert coordinator.control_enabled is False


async def test_a_setpoint_after_a_lapse_ends_the_battery_command_first(
    hass: HomeAssistant, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Bit 11 clear, control method still 3, and this run never sent 0x30.
    coordinator, stub, fake = await _battery_rig(hass, clock, monkeypatch, method=3)
    fake.held = False
    await coordinator.async_set_battery_setpoint(800)

    assert _setpoint_writes_under_live_method(fake) == []
    assert [(o, v) for o, v, _ in fake.log] == [(COMMAND, 0), (SETPOINT, 800)]


async def test_turning_off_a_control_that_never_ran_writes_nothing(
    hass: HomeAssistant, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    coordinator, stub, fake = await _battery_rig(hass, clock, monkeypatch, method=3)
    fake.held = False
    coordinator.control_enabled = False
    await coordinator.async_refresh()
    await coordinator.async_set_control(False)
    assert fake.log == []


async def test_charge_after_a_restart_uses_the_setpoint_the_device_holds(
    hass: HomeAssistant, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    coordinator, stub, fake = await _battery_rig(hass, clock, monkeypatch)
    fake.setpoint = -1200
    await coordinator.async_refresh()
    await coordinator.async_set_battery_mode("charge")
    assert (SETPOINT, 1200) in [(o, v) for o, v, _ in fake.log]


async def test_after_control_ended_a_foreign_battery_command_is_left_alone(
    hass: HomeAssistant, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    coordinator, stub, fake = await _battery_rig(hass, clock, monkeypatch)
    coordinator.control_enabled = False
    await coordinator.async_set_control(True)
    await coordinator.async_set_control(False)
    # Another Modbus master puts the unit into battery control.
    fake.command, fake.command_at = 0x30, clock.now - 10
    await coordinator.async_refresh()
    await coordinator.async_set_control(False)
    assert fake.log == []


async def test_a_setpoint_above_the_cap_is_not_used_by_charge(
    hass: HomeAssistant, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    coordinator, stub, fake = await _battery_rig(hass, clock, monkeypatch)
    fake.setpoint = 8000
    await coordinator.async_refresh()
    await coordinator.async_set_battery_mode("charge")
    assert (SETPOINT, 500) in [(o, v) for o, v, _ in fake.log]


async def test_a_poll_read_during_the_settle_is_dropped_even_if_handled_after_it(
    hass: HomeAssistant, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    coordinator: EcoFlowLocalModbusCoordinator | None = None
    release = asyncio.Event()
    polls: list[asyncio.Task[None]] = []

    async def held_fault_read() -> dict[int, bytes]:
        await release.wait()
        return {}

    async def poll_once_while_settling() -> None:
        assert coordinator is not None
        if any(entry[0] == SETPOINT for entry in fake.log) and not polls:
            polls.append(hass.async_create_task(coordinator.async_refresh()))
            for _ in range(5):
                await asyncio.sleep(0)

    coordinator, stub, fake = await _battery_rig(
        hass, clock, monkeypatch, on_sleep=poll_once_while_settling
    )
    before = coordinator.data.get("battery_setpoint_w")
    # A reported fault makes the poll wait for the event list after its read.
    stub.queue(*[_frame(DAY, fault_count=1)] * 2)
    stub._script = stub._script[-2:]
    monkeypatch.setattr(coordinator, "_read_fault_events", held_fault_read)
    await coordinator.async_set_battery_setpoint(100)
    release.set()
    await _bounded(polls[0])

    # +100 read with its words swapped is 6553600.
    assert coordinator.data.get("battery_setpoint_w") in (before, 100)
    assert coordinator._battery_setpoint_w == 100


async def test_control_off_and_on_again_mid_sequence_aborts_the_mode_call(
    hass: HomeAssistant, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    coordinator: EcoFlowLocalModbusCoordinator | None = None
    toggles: list[asyncio.Task[None]] = []
    off_at: list[int] = []

    async def off_and_on_after_the_setpoint() -> None:
        assert coordinator is not None
        if any(entry[0] == SETPOINT for entry in fake.log) and not toggles:
            off_at.append(len(fake.log))
            toggles.append(hass.async_create_task(coordinator.async_set_control(False)))
            toggles.append(hass.async_create_task(coordinator.async_set_control(True)))
            for _ in range(5):
                await asyncio.sleep(0)
            assert coordinator.control_enabled is True

    coordinator, stub, fake = await _battery_rig(
        hass, clock, monkeypatch, on_sleep=off_and_on_after_the_setpoint
    )
    coordinator.control_enabled = False
    await coordinator.async_set_control(True)
    with pytest.raises(HomeAssistantError):
        await coordinator.async_set_battery_mode("charge")
    for task in toggles:
        await _bounded(task)

    assert (COMMAND, 0x30) not in [(o, v) for o, v, _ in fake.log[off_at[0] :]]
    assert fake.command == 0
    await coordinator.async_set_control(False)


def _setpoint_writes(fake: FakeBattery) -> list[int]:
    return [value for offset, value, _ in fake.log if offset == SETPOINT]


async def test_charge_with_the_value_the_register_already_holds_skips_the_write(
    hass: HomeAssistant, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    coordinator, stub, fake = await _battery_rig(hass, clock, monkeypatch)
    await coordinator.async_set_battery_setpoint(1000)
    await coordinator.async_set_battery_mode("charge")

    assert _setpoint_writes(fake) == [1000]
    assert fake.log[-1][:2] == (COMMAND, 0x30)
    assert coordinator.data["battery_setpoint_w"] == 1000
    assert coordinator.data["battery_mode"] == "charge"
    assert _setpoint_writes_under_live_method(fake) == []


async def test_a_register_stuck_in_the_written_form_is_cleared_with_minus_one(
    hass: HomeAssistant, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    coordinator, stub, fake = await _battery_rig(hass, clock, monkeypatch)
    _stuck_at_1000(coordinator, fake)
    await coordinator.async_set_battery_mode("charge")

    assert _setpoint_writes(fake) == [-1, 1000]
    assert _setpoint_writes_under_live_method(fake) == []
    assert coordinator.data["battery_setpoint_w"] == 1000
    assert coordinator.data["battery_mode"] == "charge"


async def test_a_failed_setpoint_never_publishes_a_value_beyond_the_cap(
    hass: HomeAssistant, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    coordinator, stub, fake = await _battery_rig(hass, clock, monkeypatch)
    fake.normalises = False
    with pytest.raises(HomeAssistantError) as err:
        await coordinator.async_set_battery_mode("charge")
    assert err.value.translation_key == "battery_command_failed"
    await coordinator.async_refresh()

    # 500 W in the written form decodes to 32768000.
    assert "battery_setpoint_w" not in coordinator.data
    assert fake.command == 0


def _stuck_at_1000(
    coordinator: EcoFlowLocalModbusCoordinator, fake: FakeBattery
) -> None:
    """1000 W was written twice: the register keeps the words as written."""
    fake.setpoint = fake.processed = 1000
    fake.stuck = True
    coordinator._battery_setpoint_w = 1000


async def test_control_turned_off_while_a_stuck_register_is_cleared_writes_no_target(
    hass: HomeAssistant, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    coordinator: EcoFlowLocalModbusCoordinator | None = None

    async def off_during_the_clearing() -> None:
        assert coordinator is not None
        if _setpoint_writes(fake) == [-1] and coordinator.control_enabled:
            coordinator.control_enabled = False

    coordinator, stub, fake = await _battery_rig(
        hass, clock, monkeypatch, on_sleep=off_during_the_clearing
    )
    _stuck_at_1000(coordinator, fake)
    with pytest.raises(HomeAssistantError):
        await coordinator.async_set_battery_mode("charge")

    assert _setpoint_writes(fake) == [-1]
    assert fake.log[-1][:2] == (COMMAND, 0)


async def test_a_target_that_fails_after_the_clearing_does_not_show_minus_one(
    hass: HomeAssistant, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    coordinator: EcoFlowLocalModbusCoordinator | None = None

    async def unit_stops_processing() -> None:
        if _setpoint_writes(fake) == [-1]:
            fake.normalises = False

    coordinator, stub, fake = await _battery_rig(
        hass, clock, monkeypatch, on_sleep=unit_stops_processing
    )
    _stuck_at_1000(coordinator, fake)
    before = coordinator.data.get("battery_setpoint_w")
    with pytest.raises(HomeAssistantError):
        await coordinator.async_set_battery_mode("charge")

    assert _setpoint_writes(fake) == [-1, 1000]
    assert coordinator.data.get("battery_setpoint_w") == before != -1


async def test_charge_after_a_failed_setpoint_uses_the_last_confirmed_one(
    hass: HomeAssistant, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    coordinator, stub, fake = await _battery_rig(hass, clock, monkeypatch)
    await coordinator.async_set_battery_setpoint(500)
    real_write = coordinator._link.write_registers32

    async def broken(*args: Any, **kwargs: Any) -> None:
        raise local_modbus.ModbusLocalError("wire")

    coordinator._link.write_registers32 = broken  # type: ignore[method-assign]
    with pytest.raises(HomeAssistantError):
        await coordinator.async_set_battery_setpoint(4000)
    coordinator._link.write_registers32 = real_write  # type: ignore[method-assign]

    assert coordinator._battery_setpoint_w == 500
    fake.log.clear()
    await coordinator.async_set_battery_mode("charge")
    written = [v for o, v, _ in fake.log if o == SETPOINT]
    # The register still holds 500, so it is not written again.
    assert 4000 not in written
    assert coordinator.data["battery_setpoint_w"] == 500
    assert coordinator.data["battery_mode"] == "charge"


async def test_a_confirmed_setpoint_is_kept_when_only_the_battery_command_fails(
    hass: HomeAssistant, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    coordinator, stub, fake = await _battery_rig(hass, clock, monkeypatch)
    fake.ignore_battery_command = True

    real_read_status = coordinator._read_status
    first_read = True

    async def not_in_automatic() -> dict[str, Any]:
        # The first look says battery control is live, so the full sequence
        # runs into 0x30; every later read is the unit's own answer.
        nonlocal first_read
        if first_read:
            first_read = False
            return {"control_method": 3}
        return await real_read_status()

    monkeypatch.setattr(coordinator, "_read_status", not_in_automatic)
    with pytest.raises(HomeAssistantError):
        await coordinator.async_set_battery_setpoint(-800)
    assert (COMMAND, 0x30) in [(o, v) for o, v, _ in fake.log]
    # The register confirmed -800: number and cache agree on it.
    assert coordinator.data["battery_setpoint_w"] == -800
    assert coordinator._battery_setpoint_w == -800


async def test_hold_does_not_become_the_stored_setpoint(
    hass: HomeAssistant, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    coordinator, stub, fake = await _battery_rig(hass, clock, monkeypatch)
    await coordinator.async_set_battery_setpoint(700)
    await coordinator.async_set_battery_mode("hold")
    assert (SETPOINT, -1) in [(o, v) for o, v, _ in fake.log]
    assert coordinator._battery_setpoint_w == 700


# ---------------------------------------------------------------------------
# The download names the error class, never the address the error quotes
# ---------------------------------------------------------------------------


async def _download_after_a_failed_poll(
    hass: HomeAssistant, link: Any
) -> tuple[dict[str, Any], str]:
    """One good poll, then ``link`` takes over and fails; return the device block
    and the whole download as text."""
    entry = _local_entry()
    coordinator = _coordinator(hass, entry, [_frame(DAY)])
    await coordinator.async_refresh()
    assert coordinator.last_poll_ok is True
    coordinator._link = link
    await coordinator.async_refresh()
    assert coordinator.last_poll_ok is False, repr(coordinator.last_exception)
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {SERIAL: coordinator}

    dump = await async_get_config_entry_diagnostics(hass, entry)

    (device,) = dump["devices"]
    return device, json.dumps(dump)


def _closed_loopback_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@pytest.mark.usefixtures("socket_enabled")
async def test_a_refused_connection_names_no_address_in_the_download(
    hass: HomeAssistant,
) -> None:
    """The real client against a closed port: asyncio's text quotes the peer."""
    port = _closed_loopback_port()
    link = ModbusLocalClient("127.0.0.1", port, 1, timeout=2.0)

    device, text = await _download_after_a_failed_poll(hass, link)

    assert device["last_error"].startswith("ModbusConnectError: ConnectionRefusedError")
    assert str(port) not in device["last_error"]
    assert "127.0.0.1" not in text


async def test_a_refused_host_name_names_no_resolved_address_in_the_download(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A name resolving to two addresses fails with one OSError listing both.

    The text is what asyncio raised for ``localhost`` on a closed port when
    measured; the test socket guard allows no connect to ``::1``, so the call
    is replaced rather than made.
    """

    async def refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError(
            "Multiple exceptions: [Errno 61] Connect call failed ('::1', 54601, 0, 0)"
            ", [Errno 61] Connect call failed ('127.0.0.1', 54601)"
        )

    monkeypatch.setattr(asyncio, "open_connection", refuse)
    link = ModbusLocalClient("localhost", 54601, 1, timeout=2.0)

    device, text = await _download_after_a_failed_poll(hass, link)

    assert device["last_error"] == "ModbusConnectError: OSError"
    for address in ("127.0.0.1", "::1", "localhost"):
        assert address not in text


class _LibError(Exception):
    """Stands in for the shared-connection library's base error."""


class _LibConnection(_LibError):
    """Stands in for its connection error."""


class _LibOther(_LibError):
    """Stands in for any other error of the library."""


class _LibTimeout(_LibError, TimeoutError):
    """Stands in for its timeout."""


class _LibException(_LibError):
    """Stands in for its Modbus exception response."""

    exception_code = 2


class _FailingUnit:
    def __init__(self, error: Exception) -> None:
        self._error = error

    async def read_holding_registers(self, address: int, count: int) -> list[int]:
        raise self._error


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (_LibConnection("could not connect to pv.lan:502"), "ModbusConnectError"),
        (_LibOther("no route to pv.lan:502"), "ModbusProtocolError"),
    ],
    ids=["connection", "other"],
)
async def test_a_shared_connection_error_names_no_host_in_the_download(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    expected: str,
) -> None:
    """Modelled on the library's message, which is not installed here (the text
    ``could not connect to <host>:<port>`` was read from its source, not run)."""
    monkeypatch.setattr(
        modbus_link,
        "mc",
        SimpleNamespace(
            ModbusError=_LibError,
            ModbusTimeoutError=_LibTimeout,
            ModbusConnectionError=_LibConnection,
            ModbusExceptionError=_LibException,
        ),
        raising=False,
    )

    device, text = await _download_after_a_failed_poll(
        hass, SharedModbusLink(_FailingUnit(error))
    )

    assert device["last_error"] == f"{expected}: {type(error).__name__}"
    assert "pv.lan" not in text


async def test_heartbeat_not_acknowledged_raises_translated_home_assistant_error(
    hass: HomeAssistant,
) -> None:
    """local_modbus.py:494 raises translated HomeAssistantError."""
    from homeassistant.exceptions import ServiceValidationError

    coordinator, stub = await _polled(hass, _local_entry())
    stub.write_errors = [ModbusTimeoutError("heartbeat timed out")]

    with pytest.raises(HomeAssistantError) as excinfo:
        await coordinator.async_set_control(True)

    assert not isinstance(excinfo.value, ServiceValidationError)
    assert excinfo.value.translation_key == "local_heartbeat_not_acknowledged"
    assert excinfo.value.translation_placeholders == {
        "error": "ModbusTimeoutError: heartbeat timed out"
    }
    assert isinstance(excinfo.value.__cause__, ModbusTimeoutError)


async def test_first_poll_failure_raises_translated_update_failed_branches(
    hass: HomeAssistant,
) -> None:
    """local_modbus.py:1074 translates unreachable and protocol UpdateFailed paths."""
    from homeassistant.helpers.update_coordinator import UpdateFailed

    from custom_components.ecoflow_energy.ecoflow.modbus_local import (
        ModbusProtocolError,
    )

    coordinator_conn, _stub = _with_stub(
        hass, _local_entry(), [ModbusConnectError("refused")]
    )
    with pytest.raises(local_modbus._UpdateFailedUnreachable) as exc_conn:
        await coordinator_conn._async_update_data()
    assert exc_conn.value.translation_key == "local_device_not_reachable"
    assert exc_conn.value.translation_placeholders == {
        "device": coordinator_conn.device_tag,
        "error": "ModbusConnectError",
    }
    assert exc_conn.value.__cause__ is None
    assert coordinator_conn.device_sn not in str(
        exc_conn.value.translation_placeholders
    )

    coordinator_proto, _stub2 = _with_stub(
        hass, _local_entry(), [ModbusProtocolError("bad crc")]
    )
    with pytest.raises(UpdateFailed) as exc_proto:
        await coordinator_proto._async_update_data()
    assert exc_proto.value.translation_key == "local_device_not_reachable"
    assert exc_proto.value.translation_placeholders == {
        "device": coordinator_proto.device_tag,
        "error": "ModbusProtocolError: bad crc",
    }


async def test_local_modbus_translated_errors_never_leak_endpoint_details(
    hass: HomeAssistant,
) -> None:
    """Connect errors scrub host/port from placeholders and suppress raw __cause__."""
    raw_os = OSError(61, "Connect call failed ('192.0.2.55', 502)")
    expected_error = f"ModbusConnectError: {type(raw_os).__name__}, errno 61"
    connect_err = ModbusConnectError("192.0.2.55:502 refused")
    connect_err.__cause__ = raw_os

    # 1. Initial unreachable poll
    coordinator_init, _stub = _with_stub(hass, _local_entry(), [connect_err])
    with pytest.raises(local_modbus._UpdateFailedUnreachable) as exc_init:
        await coordinator_init._async_update_data()
    assert exc_init.value.__cause__ is None
    assert exc_init.value.translation_placeholders == {
        "device": coordinator_init.device_tag,
        "error": expected_error,
    }
    assert "192.0.2.55" not in str(exc_init.value.translation_placeholders)
    assert "502" not in str(exc_init.value.translation_placeholders)

    # 2. Control heartbeat write
    coordinator_hb, stub_hb = await _polled(hass, _local_entry())
    stub_hb.write_errors = [connect_err]
    with pytest.raises(HomeAssistantError) as exc_hb:
        await coordinator_hb.async_set_control(True)
    assert exc_hb.value.__cause__ is None
    assert exc_hb.value.translation_placeholders == {"error": expected_error}
    assert "192.0.2.55" not in str(exc_hb.value.translation_placeholders)

    # 3. Register write
    coordinator_wr, stub_wr = await _polled(hass, _local_entry())
    stub_wr.write_errors = [connect_err]
    with pytest.raises(HomeAssistantError) as exc_wr:
        await coordinator_wr.async_write_register("ems_backup_ratio_pct", 30)
    assert exc_wr.value.__cause__ is None
    assert exc_wr.value.translation_placeholders == {
        "key": "ems_backup_ratio_pct",
        "value": "30",
        "error": expected_error,
    }
    assert "192.0.2.55" not in str(exc_wr.value.translation_placeholders)
