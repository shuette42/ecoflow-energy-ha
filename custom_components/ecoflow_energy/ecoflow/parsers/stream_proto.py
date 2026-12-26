"""Protobuf telemetry parser for EcoFlow Stream devices.

Current scope targets BkSeries stream devices in app-auth MQTT mode.
The parser was derived from the BK31 Stream AC Pro capture and is
intentionally conservative: only fields observed repeatedly in live
captures are mapped. The same parser is reused for other BK-series
device prefixes until hardware-specific differences are identified.

The map is prefix-blind on purpose. A BK01 Stream Micro carries a
two-string PV front end and no battery, a BK31 carries a battery and no
PV, and both describe those readings with the same field numbers in the
same message. Which entities exist is decided per device prefix in
`const.py`, not by forking this map.

TODO: verify BK11 / BK41 / BK51 / BK61 field layouts against real
hardware; the current implementation assumes the same protobuf frames
and field numbers as BK31.

Current field notes from dump analysis:
- `grid_w` tracks the summed AC grid intake seen in the app "grid
  connection" view and matches the group AC-side battery power (field
  518, `batt_w`, see below) plus `home_from_grid_w` during charging
  cycles.
- `ac_grid_connection_power_w` is derived from the signed system grid
  connection path and matches the app "grid connection" / "Netz-Anschluss"
  value. It includes battery charging plus AC outlet pass-through load:
  negative = input from grid, positive = output/feed-in.
- `batt_w` is the system battery power the app shows (positive =
  charging), `254/21 field 518`, a float in watts on the AC side. It
  feeds `batt_charge_power_w` / `batt_discharge_power_w` (max(w, 0) and
  max(-w, 0)). Only the unit that computes the system block sends it; the
  other units of a group send 0.0, which is cleared to None like the rest
  of `_SYSTEM_BLOCK_KEYS` (#486, #710).
- `unit_batt_w` is this unit's own pack power (positive = charging), from
  the BMS frame `32/50` as `field 26 - field 27` (charge minus discharge,
  whole watts, DC pack side, so it includes the unit's own consumption).
  Both fields must be present. The BMS frame arrives about once a minute.
  AC outlet activity is exposed separately via `ac_outlet_1_w` /
  `ac_outlet_2_w`.
- `grid_w`, `home_w`, `solar_w`, `sys_grid_connection_power_w`,
  `home_from_batt_w` and `home_from_grid_w` are system readings. In a group
  of several units only one unit fills them; the others send 0.0, which is
  published as None (unknown), see `_SYSTEM_BLOCK_KEYS` (#486).
- `home_w` behaves like the overall active load path. In zero-export
  discharge captures, `home_w` stays aligned with the group discharge power while
  `ac_outlet_1_w` remains a diagnostic breakdown of that total rather
  than an extra load to add on top.
- `solar_w` appears to be Smart-Meter/App energy-flow data rather than
  direct PV production on the AC-coupled battery. Without a paired meter
  it may be absent or misleading, and in zero-export setups it can remain
  zero until surplus power would be exported.
- LED brightness is confirmed separately from battery health:
  `254/21 field 994` carries the live brightness percentage and is the
  only field mapped to `led_brightness`. `254/18 field 384` carries the
  set/ack (slider target) value and is intentionally not mapped, so the
  live value never flaps to the slider target on a SET acknowledgement.
  `32/50 field 15` stayed at `100` throughout the dedicated LED capture
  and does not track brightness changes.
- `254/21 field 393` (work mode) and `254/21 field 584` (task list) are read
  only and arrive as `work_mode` and `scheduled_tasks`. Field 393 is a message
  with exactly one sub-field set to 1, and the sub-field number is the mode:
  1 self-powered, 2 custom, 4 AI mode. Field 584 holds one entry (sub-field 1)
  per task. A task with a field 11 container is a charge task; its sub-field 1
  is 1 for grid and absent for solar only, and each sub-field 3 is a per-unit
  entry (serial in 1, SoC target in 2, power in 3). The values of the entry
  whose serial is the unit's own are read, never an entry by position, and a
  solar only task carries no power. A task with the plain varint field 12 and
  no field 11 is a discharge task at that power; a task with neither does not
  decode. Field 3 is the task number, field 4 equals 1 for a task that is
  switched on, field 5 equals 1 while it runs, field 8 is the repeat (1 daily,
  2 weekly, 4 once) and field 9 the weekday mask of a weekly task (bit 0
  Monday). Field 10 is the packed window, `((end_slot << 16) | start_slot) *
  30` with 30-minute slots. A frame that carries neither field publishes
  neither key, so a partial report never clears the last list. A list in which
  any task does not decode is published as None, never as a partial list. A
  status payload with a field that runs past its end publishes neither key, so
  the last mode and list stay.
"""

from __future__ import annotations

import datetime
import struct
from math import isfinite
from typing import Any

from ..proto.decoder import decode_header_message
from .stream_ac5000_proto import TASK_LIST_KEY

_TYPE_INT = "int"
_TYPE_FLOAT = "float"
_FLOAT_ZERO_EPS = 1e-6

# Work mode and task list of the 254/21 status frame (read only).
_FIELD_WORK_MODE = 393
_FIELD_TASK_LIST = 584
_WORK_MODE_KEY = "work_mode"
# Per task slot, the field 584 entry as the unit last reported it (hex), from
# the same list as `scheduled_tasks`: what a task switch sends back unchanged
# (#738). No entity reads it, and it stays out of the list entries so the
# task list sensor is unchanged. None while the list is unknown.
STREAM_TASK_ECHO_KEY = "stream_task_echo"
# Sub-field number of field 393 -> mode. Anything else decodes to None.
_WORK_MODES = {1: "self_powered", 2: "custom", 4: "ai_mode"}
_SLOT_MINUTES = 30
_LAST_SLOT = 48  # 24:00
# Field 8 of a task -> repeat. Monthly stays out until a frame shows its code;
# any other code, 0 included (a once task that has run out), has no repeat.
_TASK_REPEATS = {1: "daily", 2: "weekly", 4: "once"}
# Bit n of field 9 on a weekly task, Monday first.
_WEEKDAYS = (
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
)

# The unit's own state of charge offered as a stand-in for `soc_pct` when a
# message carries no system figure. Private: the coordinator promotes it on
# a single unit and drops it once a system figure has been seen (#323).
SOC_FALLBACK_KEY = "_soc_pct_fallback"

# cmd_func/cmd_id -> field_number -> (sensor_key, scalar_type)
_STREAM_FIELD_MAP: dict[tuple[int, int], dict[int, tuple[str, str]]] = {
    # Main status frame (observed every few seconds)
    (254, 21): {
        # Two states of charge, and they are only the same number on a single
        # unit. 262 is the system figure a linked pair reports as one battery
        # (the app's System SOC), 242 is this unit's own BMS. Both used to
        # land on `soc_pct`, so on two units joined by a parallel cable the
        # battery sensor flapped between them with every frame (#323).
        242: ("unit_soc_pct", _TYPE_INT),
        262: ("soc_pct", _TYPE_INT),
        270: ("max_charge_soc_pct", _TYPE_INT),
        271: ("min_discharge_soc_pct", _TYPE_INT),
        # PV string 1 input. Both are floats on the wire; the vendor quota
        # exposes the same two values as `plugInInfoPvVol` / `plugInInfoPvAmp`,
        # and `380 * 381` reproduces the PV 1 power in field 361.
        380: ("pv_voltage_v", _TYPE_FLOAT),
        381: ("pv_current_a", _TYPE_FLOAT),
        442: ("pv2_voltage_v", _TYPE_FLOAT),
        71: ("pv2_current_a", _TYPE_FLOAT),
        # Per-string PV power. The sum of both equals the grid connection
        # power in field 616 on units that feed everything into the grid.
        361: ("pv1_w", _TYPE_FLOAT),
        70: ("pv2_w", _TYPE_FLOAT),
        # Strings 3 and 4 on the four-input units. In two frames from a
        # Stream Ultra X with strings 2-4 wired, `70 + 996 + 997` equals the
        # solar total in field 517 (764.4 vs 763 W, 337.4 vs 335 W). Which of
        # the two is string 3 and which is string 4 is UNVERIFIED: only their
        # sum is pinned down, so a swap would show up as PV 3 and PV 4
        # exchanging values against the app.
        # Fields 998-1001 are the voltage and current of those same two
        # strings. In one frame from a Stream Ultra X, `998 * 999` = 21.23 W
        # matches 996 and `1000 * 1001` = 39.33 W matches 997, so the pairing
        # follows the power fields. The string 3/4 assignment is as above.
        996: ("pv3_w", _TYPE_FLOAT),
        997: ("pv4_w", _TYPE_FLOAT),
        998: ("pv3_voltage_v", _TYPE_FLOAT),
        999: ("pv3_current_a", _TYPE_FLOAT),
        1000: ("pv4_voltage_v", _TYPE_FLOAT),
        1001: ("pv4_current_a", _TYPE_FLOAT),
        461: ("backup_reserve_pct", _TYPE_INT),
        # Configured feed-in cap in watts (user-changeable in the app).
        521: ("feed_grid_power_limit_w", _TYPE_INT),
        # The two ceilings behind field 521: the unit's own and the one its
        # safety setting allows. No entity; the discharge task power number
        # takes its upper end from them (`stream_task_power_upper_w`, #864).
        727: ("feed_grid_power_max_w", _TYPE_INT),
        1543: ("feed_grid_safety_power_max_w", _TYPE_INT),
        # Summed AC intake from grid. Charge-dump correlation:
        # grid_w ~= (group AC-side battery power, field 518) + home_from_grid_w.
        515: ("grid_w", _TYPE_FLOAT),
        # Overall active load path. Outlet power appears to be included in
        # this total and is published separately for diagnostics.
        516: ("home_w", _TYPE_FLOAT),
        517: ("solar_w", _TYPE_FLOAT),
        # System battery power as the app's flow chart shows it (AC side,
        # positive = charge). Only the unit that computes the system block
        # publishes it; every other unit of a group sends 0.0, which
        # `_finalize_stream_state` clears like the readings above (#486). The
        # pack's own DC figure from the BMS frame (32/50 fields 26 and 27)
        # goes to `unit_batt_w` instead (#710).
        518: ("batt_w", _TYPE_FLOAT),
        # WiFi module signal strength in dBm (negative). This is a radio
        # reading, not a power path: it must never reach a battery key.
        602: ("wifi_rssi_dbm", _TYPE_FLOAT),
        613: ("ac_voltage_v", _TYPE_FLOAT),
        614: ("ac_current_a", _TYPE_FLOAT),
        615: ("ac_frequency_hz", _TYPE_FLOAT),
        616: ("grid_connection_power_w", _TYPE_FLOAT),
        # Grid connection state, mapped to its enum labels in
        # _finalize_stream_state.
        619: ("_grid_connection_state_raw", _TYPE_INT),
        # Sole source for the AC outlet enable flags on the telemetry frame.
        # The config-write path carries its own outlet fields, but those hold
        # the requested target rather than the live relay state and are
        # deliberately not mapped (same reasoning as LED field 384).
        #
        # VERIFIED for 980: a recording of a BK11 toggled in the app, issue
        # #677, switches outlet 1 alone (write field 380) and 980 follows it
        # both ways within two seconds while 982 stays put. 982 as outlet 2
        # rests on the same message and on an owner's report of 982 following
        # the right socket of a BK11 (#659); recordings of a BK61 (#753) and a
        # BK12 (#761) show 982 following the outlet 2 write.
        # The Standard Mode quota of a BK31 and a BK61 carries the same two
        # fields as `relay2Onoff` / `relay3Onoff` (#659), but no BK31
        # telemetry frame exists in this repo. Fields 380/381 used to feed the same two
        # keys and were corrected to PV voltage and current; if these two turn
        # out not to be present on a BK31, both outlet sensors go permanently
        # stale without anything being logged. A BK31 frame carrying 380/381
        # but not 980/982 would disprove this and reopen the question.
        980: ("ac_outlet_1_enabled", _TYPE_INT),
        982: ("ac_outlet_2_enabled", _TYPE_INT),
        # The unit's role in a linked system (`distributed_device_status`),
        # mapped to its labels in _finalize_stream_state (#753).
        990: ("_linked_system_role_raw", _TYPE_INT),
        992: ("sys_grid_connection_power_w", _TYPE_FLOAT),
        # Live LED brightness percentage. The set/ack value (field 384) is
        # intentionally NOT mapped to the same key: it carries the slider
        # target rather than the live value and would otherwise flap with 994.
        994: ("led_brightness", _TYPE_INT),
        1003: ("home_from_batt_w", _TYPE_FLOAT),
        # House/system load supplied from grid, excluding battery path.
        1004: ("home_from_grid_w", _TYPE_FLOAT),
        # Confirmed by live load dumps on AC1/AC2 outlets. These values act
        # as a diagnostic split of the total load path, not an extra load
        # that should be summed on top of `home_w`.
        1210: ("ac_outlet_1_w", _TYPE_FLOAT),
        1211: ("ac_outlet_2_w", _TYPE_FLOAT),
    },
    # Auxiliary status/config frame with a more precise SoC value
    (32, 50): {
        7: ("_batt_voltage_mv", _TYPE_INT),
        9: ("batt_temp_c", _TYPE_INT),
        11: ("batt_design_cap_mah", _TYPE_INT),
        12: ("batt_remain_cap_mah", _TYPE_INT),
        13: ("batt_full_cap_mah", _TYPE_INT),
        # Charge cycles (`cycles` in the BMS heartbeat, as on the Delta 3). A
        # Stream Ultra reading 141 had charged 14,166,121 mAh into a
        # 100,000 mAh pack (field 50 over field 13), 141.7 full cycles.
        14: ("bms_cycles", _TYPE_INT),
        # Stable 100 even during a dedicated LED brightness sweep.
        15: ("bms_soh_pct", _TYPE_INT),
        16: ("batt_max_cell_vol_mv", _TYPE_INT),
        17: ("batt_min_cell_vol_mv", _TYPE_INT),
        18: ("batt_max_cell_temp_c", _TYPE_INT),
        19: ("batt_min_cell_temp_c", _TYPE_INT),
        20: ("batt_max_mos_temp_c", _TYPE_INT),
        25: ("soc_precise_pct", _TYPE_FLOAT),
        # Per-pack power in whole watts, DC side. Both fields are sent
        # explicitly (one of them 0) and equal V x I of fields 7 and 8 within
        # 1 W. Field 8 (signed pack current) is not mapped: these two carry
        # the same reading already split by direction. Combined into
        # `unit_batt_w` in _finalize_stream_state (#486, #710).
        26: ("_batt_charge_power_w", _TYPE_INT),
        27: ("_batt_discharge_power_w", _TYPE_INT),
        32: ("_batt_charge_capacity_ah_rounded", _TYPE_INT),
        50: ("_batt_charge_capacity_mah_total", _TYPE_INT),
        51: ("_batt_discharge_capacity_mah_total", _TYPE_INT),
    },
    # SET acknowledgement path for backup reserve slider. Only the backup
    # reserve is read back here: the acknowledgement echoes the requested
    # target, so any field that also exists on the telemetry frame would
    # overwrite a live reading with a set-point (see LED field 384).
    (254, 18): {
        102: ("backup_reserve_pct", _TYPE_INT),
    },
}

# The system block of cmd 254/21: readings only the unit that computes the
# system fills. Field 518 (`batt_w`) is in the block with its two direction
# keys, derived in `_finalize_stream_state`. The system state of charge (262)
# is resolved in the coordinator (#336).
_SYSTEM_BLOCK_KEYS: tuple[str, ...] = (
    "grid_w",  # 515
    "home_w",  # 516
    "solar_w",  # 517
    "sys_grid_connection_power_w",  # 992
    "home_from_batt_w",  # 1003
    "home_from_grid_w",  # 1004
    "batt_w",  # 518
    "batt_charge_power_w",  # split of 518
    "batt_discharge_power_w",  # split of 518
)

# Grid connection state enum. Values outside this table decode to None so an
# unknown state can never reach an enum sensor as a raw integer.
_GRID_CONNECTION_STATE = {
    0: "invalid",
    1: "grid_in",
    2: "not_online",
    3: "feed_grid",
}

# Field 990 values. In two recordings of one group exactly one unit reported 1,
# and the app sent the system settings to it (#753). 0 is `ELECTION` in the
# app's enum, recorded on BK11, BK31 and BK61; reading it as "not leading" is
# an assumption.
_LINKED_SYSTEM_ROLE = {
    0: "not_leading",
    1: "main",
    2: "secondary",
}


def _read_varint(mv: memoryview, pos: int) -> tuple[int, int]:
    """Decode one protobuf varint from ``mv`` starting at ``pos``.

    Raises ``ValueError`` on an oversized (>64-bit) varint and ``IndexError``
    on truncated input; both are caught by the outer parse guard.
    """
    shift = 0
    value = 0
    while True:
        byte = mv[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, pos
        shift += 7
        if shift > 63:
            raise ValueError("oversized varint")


def _decode_scalar(wire_type: int, raw: bytes, scalar_type: str) -> float | int | None:
    """Decode one mapped scalar field into the requested target type."""
    if wire_type == 0:
        value, _ = _read_varint(memoryview(raw), 0)
        # Negative int32/int64 values arrive as 64-bit two's complement
        # (e.g. signed power/temperature paths below zero).
        if value >= 1 << 63:
            value -= 1 << 64
        return float(value) if scalar_type == _TYPE_FLOAT else int(value)

    if wire_type == 5:
        if len(raw) != 4:
            return None
        fval = struct.unpack("<f", raw)[0]
        if scalar_type == _TYPE_FLOAT:
            return fval
        # inf and NaN have no integer: skip the field instead of raising
        # OverflowError/ValueError and losing the whole message with it.
        return int(round(fval)) if isfinite(fval) else None

    if wire_type == 1:
        if len(raw) != 8:
            return None
        dval = struct.unpack("<d", raw)[0]
        if scalar_type == _TYPE_FLOAT:
            return dval
        return int(round(dval)) if isfinite(dval) else None

    return None


def _iter_fields(
    payload: bytes, *, strict: bool = False
) -> list[tuple[int, int, bytes]]:
    """Return ``(field_number, wire_type, raw_bytes)`` for one protobuf level.

    One level only: a length-delimited field comes back as its raw bytes, so
    a caller that needs to descend into a nested record calls this again on
    them. That is what the Smart Meter parser does with its energy record.

    Raises ``ValueError`` or ``IndexError`` on malformed input, which the
    caller treats as "this payload candidate is not protobuf".

    With ``strict`` an unknown wire type or a field that runs past the end of
    the payload raises ``ValueError`` too; by default both are tolerated, as the
    parsers that share this function have always read them.
    """
    fields: list[tuple[int, int, bytes]] = []
    mv = memoryview(payload)
    pos = 0

    while pos < len(mv):
        tag, pos = _read_varint(mv, pos)
        field_num = tag >> 3
        wire_type = tag & 0x07

        if wire_type == 0:
            start = pos
            _, pos = _read_varint(mv, pos)
            raw = mv[start:pos].tobytes()
        elif wire_type == 1:
            raw = mv[pos : pos + 8].tobytes()
            pos += 8
        elif wire_type == 2:
            length, pos = _read_varint(mv, pos)
            raw = mv[pos : pos + length].tobytes()
            pos += length
        elif wire_type == 5:
            raw = mv[pos : pos + 4].tobytes()
            pos += 4
        elif strict:
            raise ValueError("unknown wire type")
        else:
            break

        if strict and pos > len(mv):
            raise ValueError("field runs past the end of the payload")
        fields.append((field_num, wire_type, raw))

    return fields


def _decode_mapped_fields(
    pdata: bytes,
    field_map: dict[int, tuple[str, str]],
) -> dict[str, Any]:
    """Decode only the mapped fields from a protobuf payload."""
    result: dict[str, Any] = {}

    for field_num, wire_type, raw in _iter_fields(pdata):
        mapping = field_map.get(field_num)
        if mapping is None:
            continue

        sensor_key, scalar_type = mapping
        value = _decode_scalar(wire_type, raw, scalar_type)
        if value is not None:
            result[sensor_key] = value

    return result


def _varint_value(raw: bytes) -> int:
    """Return the varint in ``raw`` (a field value as ``_iter_fields`` gives it)."""
    value, _ = _read_varint(memoryview(raw), 0)
    return value


def _slot_to_time(slot: int) -> str:
    return f"{slot // 2:02d}:{_SLOT_MINUTES * (slot % 2):02d}"


def _decode_work_mode(raw: bytes) -> str | None:
    """Return the mode named by field 393, or None when it is not one we know.

    The container carries one sub-field set to 1. Zero or several set flags
    are not a mode the device was seen to report, so they are unknown too, and
    so is a container that does not decode: it must not cost the frame its
    other readings.
    """
    try:
        flagged = [
            number
            for number, wire_type, value in _iter_fields(raw, strict=True)
            if wire_type == 0 and _varint_value(value) == 1
        ]
    except (IndexError, ValueError):
        return None
    if len(flagged) != 1:
        return None
    return _WORK_MODES.get(flagged[0])


def _single_varint(raw: bytes) -> int | None:
    """Return the varint ``raw`` holds, or None when it holds more than one."""
    value, end = _read_varint(memoryview(raw), 0)
    return value if end == len(raw) else None


def _unit_values(raw: bytes) -> tuple[bytes | None, dict[int, int]]:
    """Return the serial and the varint fields of one per-unit entry."""
    serial: bytes | None = None
    values: dict[int, int] = {}
    for key, key_wire, value in _iter_fields(raw, strict=True):
        if key == 1 and key_wire == 2:
            serial = bytes(value)
        elif key_wire == 0:
            values[key] = _varint_value(value)
    return serial, values


def _decode_task_date(value: int) -> str | None:
    """Return the date a once task carries in field 9 as ``YYYY-MM-DD`` (#738).

    The value packs ``year << 9 | month << 5 | day``. It is the day the task
    was made, not the day it runs. A value that is not a real calendar date, or
    a year outside 2000 to 2099, is not a date: the entry then carries none.
    """
    year, month, day = value >> 9, (value >> 5) & 0xF, value & 0x1F
    if not 2000 <= year <= 2099:
        return None
    try:
        return datetime.date(year, month, day).isoformat()
    except ValueError:
        return None


def _decode_task(raw: bytes, device_sn: str | None) -> dict[str, Any] | None:
    """Decode one entry of field 584, or None when it does not decode.

    A charge task carries one entry per unit of a linked system, so its SoC
    target and power are read from the entry whose serial is ``device_sn``.
    Without a serial, or with no entry or several entries for it, they carry
    no value: the first entry is the first unit's, not this one's.
    """
    flags: dict[int, int] = {}
    window: int | None = None
    is_charge = False
    grid = False
    matches: list[dict[int, int]] = []
    own_sn = device_sn.encode() if device_sn else None

    for number, wire_type, value in _iter_fields(raw, strict=True):
        if wire_type == 0:
            flags[number] = _varint_value(value)
        elif wire_type == 2 and number == 10:
            if window is not None:
                # A second window: one start and one end cannot name both.
                return None
            window = _single_varint(value)
            if window is None:
                return None
        elif wire_type == 2 and number == 11:
            is_charge = True
            for inner, inner_wire, inner_value in _iter_fields(value, strict=True):
                if inner == 1 and inner_wire == 0:
                    grid = _varint_value(inner_value) == 1
                elif inner == 3 and inner_wire == 2:
                    serial, values = _unit_values(inner_value)
                    if own_sn is not None and serial == own_sn:
                        matches.append(values)

    slot = flags.get(3)
    if slot is None or window is None or window % _SLOT_MINUTES:
        return None
    if not is_charge and 12 not in flags:
        # Neither a charge container nor a discharge power: the kind would
        # be a guess, so the task does not decode.
        return None
    slots = window // _SLOT_MINUTES
    start_slot, end_slot = slots & 0xFFFF, slots >> 16
    if start_slot > _LAST_SLOT or end_slot > _LAST_SLOT:
        return None

    repeat = _TASK_REPEATS.get(flags.get(8, 0))
    entry: dict[str, Any] = {
        "slot": slot,
        "kind": "charge" if is_charge else "discharge",
        "enabled": flags.get(4) == 1,
        "running": flags.get(5) == 1,
        "start": _slot_to_time(start_slot),
        "end": _slot_to_time(end_slot),
        "repeat": repeat,
    }
    if repeat == "weekly":
        mask = flags.get(9, 0)
        entry["weekdays"] = [
            day for bit, day in enumerate(_WEEKDAYS) if mask & (1 << bit)
        ]
    if repeat == "once" and 9 in flags:
        task_date = _decode_task_date(flags[9])
        if task_date is not None:
            entry["date"] = task_date
    if is_charge:
        own = matches[0] if len(matches) == 1 else {}
        entry["source"] = "grid" if grid else "solar_only"
        # A solar only task has no power in the app (as on the AC 5000).
        entry["power_w"] = (own.get(3) or None) if grid else None
        entry["soc_target"] = own.get(2)
    else:
        entry["power_w"] = flags[12]
    return entry


def _decode_task_list(
    raw: bytes, device_sn: str | None
) -> tuple[list[dict[str, Any]], dict[int, str]] | None:
    """Decode the entries of one field 584, None if any entry does not decode.

    Returns the decoded tasks and, per slot, the entry's bytes as hex: what a
    task switch sends back unchanged (`STREAM_TASK_ECHO_KEY`).
    """
    tasks: list[dict[str, Any]] = []
    echo: dict[int, str] = {}
    try:
        for number, wire_type, value in _iter_fields(raw, strict=True):
            if number != 1:
                continue
            if wire_type != 2:
                return None
            task = _decode_task(value, device_sn)
            if task is None:
                return None
            tasks.append(task)
            echo[task["slot"]] = bytes(value).hex()
    except (IndexError, ValueError):
        return None
    return tasks, echo


def _decode_status_extras(pdata: bytes, device_sn: str | None) -> dict[str, Any]:
    """Return the work mode and the task list of a 254/21 payload, if present.

    A key is only returned when its field is in the payload, so a partial
    report leaves the last published value alone.
    """
    extras: dict[str, Any] = {}
    tasks: list[dict[str, Any]] | None = []
    echo: dict[int, str] | None = {}
    saw_list = False

    try:
        fields = _iter_fields(pdata, strict=True)
    except (IndexError, ValueError):
        # A cut status payload is "no update": the last mode and list stay.
        return {}

    for field_num, wire_type, raw in fields:
        if wire_type != 2:
            continue
        if field_num == _FIELD_WORK_MODE:
            extras[_WORK_MODE_KEY] = _decode_work_mode(raw)
        elif field_num == _FIELD_TASK_LIST:
            saw_list = True
            part = _decode_task_list(raw, device_sn)
            if part is None or tasks is None or echo is None:
                tasks = echo = None
            else:
                tasks = tasks + part[0]
                echo = {**echo, **part[1]}

    if saw_list:
        extras[TASK_LIST_KEY] = tasks
        extras[STREAM_TASK_ECHO_KEY] = echo
    return extras


def _finalize_stream_state(parsed: dict[str, Any]) -> dict[str, Any]:
    """Normalize mirrored fields and derive convenience sensor values."""
    result = dict(parsed)

    for key, value in list(result.items()):
        if (
            isinstance(value, float)
            and isfinite(value)
            and abs(value) < _FLOAT_ZERO_EPS
        ):
            result[key] = 0.0

    # A single unit is its own system, so a frame that carries only the
    # unit's BMS reading (field 242, or the precise figure of the auxiliary
    # frame) should still feed the battery sensor - but not from here. This
    # parser sees one frame at a time, and the coordinator merges frames: a
    # BMS-only frame promoted here would overwrite the system figure the
    # previous frame delivered, and the sensor would flap between the two
    # exactly as #323 describes. The stand-in travels on a private key and
    # `_resolve_soc` in the coordinator, which knows whether a system figure
    # was ever reported, decides whether it becomes `soc_pct`.
    if "soc_pct" not in result:
        if "unit_soc_pct" in result:
            result[SOC_FALLBACK_KEY] = result["unit_soc_pct"]
        elif "soc_precise_pct" in result:
            result[SOC_FALLBACK_KEY] = int(round(result["soc_precise_pct"]))

    grid_state_raw = result.pop("_grid_connection_state_raw", None)
    if isinstance(grid_state_raw, int):
        result["grid_connection_state"] = _GRID_CONNECTION_STATE.get(grid_state_raw)

    role_raw = result.pop("_linked_system_role_raw", None)
    if isinstance(role_raw, int):
        result["linked_system_role"] = _LINKED_SYSTEM_ROLE.get(role_raw)

    batt_voltage_mv = result.pop("_batt_voltage_mv", None)

    if isinstance(batt_voltage_mv, (int, float)):
        result["batt_voltage_v"] = float(batt_voltage_mv) / 1000.0

    charge_capacity_mah = result.pop("_batt_charge_capacity_mah_total", None)
    discharge_capacity_mah = result.pop("_batt_discharge_capacity_mah_total", None)
    charge_capacity_rounded = result.pop("_batt_charge_capacity_ah_rounded", None)

    # Lifetime capacity counters the BMS keeps itself. A zero is "nothing to
    # report", not a reading: the protocol declares these fields with explicit
    # presence, so a factory-new or reset BMS sends the 0 instead of omitting
    # it, and publishing it on a total_increasing sensor would make Home
    # Assistant book a meter reset and count the standing total twice.
    if isinstance(charge_capacity_mah, (int, float)) and charge_capacity_mah > 0:
        result["batt_charge_capacity_ah"] = float(charge_capacity_mah) / 1000.0
    elif (
        isinstance(charge_capacity_rounded, (int, float))
        and charge_capacity_rounded > 0
    ):
        result["batt_charge_capacity_ah"] = float(charge_capacity_rounded)

    if isinstance(discharge_capacity_mah, (int, float)) and discharge_capacity_mah > 0:
        result["batt_discharge_capacity_ah"] = float(discharge_capacity_mah) / 1000.0

    # The system battery power (518, positive = charge) split by direction for
    # the Energy Dashboard. Only a frame that carries 518 gets the pair, so an
    # absent field never fakes a 0 W reading; a real 0.0 gives 0 and 0.
    system_batt_w = result.get("batt_w")
    if isinstance(system_batt_w, (int, float)):
        result["batt_charge_power_w"] = max(float(system_batt_w), 0.0)
        result["batt_discharge_power_w"] = max(-float(system_batt_w), 0.0)

    # A unit that does not compute the system block sends it as zeros. In a
    # group of several units only one of them fills fields 515-518, 262, 992,
    # 1003 and 1004; every other unit sends 0.0 in all of them, in every
    # frame, while its own PV strings and grid connection (616) carry real
    # power (#486: 3 x BK11, two followers; #323: the BK31 beside a BK61).
    # Published as they come, a follower showed 0 W house load, 0 W solar and
    # 0 W grid, and its AC grid connection power flapped between the 0.0 of
    # 992 and its own 616 from one frame to the next. The tell is the one
    # `_resolve_soc` uses for the state of charge (#336): a system figure of
    # zero next to a unit figure above zero cannot be this system's charge.
    # Such a frame clears the system readings (None, shown as unknown rather
    # than as a false 0 W), and the grid connection falls back to the unit's
    # own 616. A single unit, or the unit that computes the block, reports a
    # system figure above zero and is untouched; so is an empty battery,
    # where both figures read zero. The decision uses the one frame: unlike
    # `_resolve_soc` it cannot see an earlier 242, and a follower frame whose
    # 262 mirrors its own 242 (seen once, #486) is not told from an idle
    # leader, so that update still reads 0 W.
    unit_soc = result.get("unit_soc_pct")
    if (
        result.get("soc_pct") == 0
        and isinstance(unit_soc, (int, float))
        and unit_soc > 0
    ):
        for key in _SYSTEM_BLOCK_KEYS:
            if key in result:
                result[key] = None

    grid_connection = result.get("sys_grid_connection_power_w")
    if not isinstance(grid_connection, (int, float)):
        grid_connection = result.get("grid_connection_power_w")
    if isinstance(grid_connection, (int, float)):
        result["ac_grid_connection_power_w"] = float(grid_connection)

    # This unit's own pack power from the BMS frame (DC side, positive =
    # charge), on the key every unit of a group has. Only a frame that carries
    # BOTH directions is a reading: each is sent explicitly with one of them
    # 0, so one alone means a partial or foreign frame and publishing a half
    # would fake a one-sided state. The coordinator splits `unit_batt_w` into
    # the two unit direction keys (`_resolve_unit_power`).
    charge_power = result.pop("_batt_charge_power_w", None)
    discharge_power = result.pop("_batt_discharge_power_w", None)
    if isinstance(charge_power, (int, float)) and isinstance(
        discharge_power, (int, float)
    ):
        result["unit_batt_w"] = float(charge_power) - float(discharge_power)
        # batt_charge_discharge_state is intentionally NOT set here. The
        # coordinator pops any parser-provided value and derives the state
        # from a hysteresis window over batt_w (see _derive_battery_state,
        # issue #50).

    return result


def _pdata_candidates(header: dict[str, Any]) -> list[bytes]:
    """Return the payload bytes to try for one header, most likely first.

    A header with ``enc_type == 1`` carries its payload XOR-masked with the
    low byte of its own sequence number. The mask is per header: a bundled
    frame holds several headers with different sequence numbers, so applying
    one header's key to another header's payload would corrupt it. The
    untouched bytes stay in the list as a fallback for a device that sets the
    flag without masking.

    The fallback is only ever reached when the unmasked bytes are not valid
    protobuf at all. An unmasked payload that parses but carries no mapped
    field is a complete, successful read of a message we do not map - most of
    what a Stream Micro sends looks like that - and retrying the masked bytes
    on top of it would feed random values into live sensors.
    """
    pdata_hex = header.get("pdata")
    if not isinstance(pdata_hex, str) or not pdata_hex:
        return []
    try:
        pdata = bytes.fromhex(pdata_hex)
    except ValueError:
        return []
    if not pdata:
        return []

    if header.get("enc_type") != 1:
        return [pdata]

    seq = header.get("seq")
    if not isinstance(seq, int) or not seq & 0xFF:
        return [pdata]

    xor_key = seq & 0xFF
    return [bytes(value ^ xor_key for value in pdata), pdata]


def parse_stream_proto_message(
    payload: bytes, device_sn: str | None = None
) -> dict[str, Any] | None:
    """Parse a Stream protobuf frame into flat sensor keys.

    ``device_sn`` is the serial of the unit the frame belongs to. A charge
    task of a linked system lists each unit's own SoC target and power, and
    only the entry with this serial is read.
    """
    try:
        headers, _ = decode_header_message(payload)
        if not headers:
            return None

        merged: dict[str, Any] = {}
        for header in headers:
            cmd_key = (int(header.get("cmd_func", -1)), int(header.get("cmd_id", -1)))
            field_map = _STREAM_FIELD_MAP.get(cmd_key)
            if field_map is None:
                continue
            for pdata in _pdata_candidates(header):
                try:
                    decoded = _decode_mapped_fields(pdata, field_map)
                    if cmd_key == (254, 21):
                        decoded.update(_decode_status_extras(pdata, device_sn))
                except (IndexError, ValueError):
                    # Only a payload that is not valid protobuf falls through
                    # to the next candidate. A clean decode ends the attempt,
                    # empty or not (see _pdata_candidates).
                    continue
                merged.update(decoded)
                break
            # A decode error is contained to the message that caused it: the
            # remaining headers of a bundle still contribute. Before the
            # per-candidate guard the error reached the frame-level handler
            # below and discarded the whole bundle.
    except Exception:
        return None
    if not merged:
        return None

    finalized = _finalize_stream_state(merged)
    return finalized or None
