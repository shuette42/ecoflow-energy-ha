"""Protobuf telemetry parser for the EcoFlow Ocean 2 (`RE11` and kin).

Two frames on cmd_func 254: the main telemetry on cmd_id 39, and the
per-module battery frame on cmd_id 46. They are shaped differently and are
read by separate functions - telemetry carries every reading in one payload,
while a module frame carries exactly one module and a frame bundles one
header per module.

Unlike the Stream and Delta 3 frames, an Ocean 2 telemetry payload is
**nested**: the readings sit inside length-delimited sub-messages (65, 7/87,
4) rather than at the top level. A flat field map like `_STREAM_FIELD_MAP`
cannot express that, which is why decoding here reuses the declared-path
walker (`_compile`/`_walk`) that `stream_ac5000_proto` already implements for
the same shape, instead of a second copy of it.

That walker writes one dict key per declared path and has no notion of one
path superseding another, so the four power paths that exist in more than one
block (65.4/7.3/87.3 for solar, 7.2/87.2/4.13 for grid, 65.20/7.4/87.4 for
battery, 7.1/87.1 for the home load) are each declared under a distinct,
block-prefixed key, and the precedence between them - block 87 over block 7
over the summary/inverter fallback - is resolved afterwards in
`_parse_telemetry`, not by the walker.

Field assignments below were verified against live hardware in Enhanced mode
by cross-checking every value against the EcoFlow app over several days,
including a 3.6 kW wallbox charge that moved all four power paths at once,
and confirmed afterwards against a seven hour recording from a second,
unrelated installation: the numbers line up frame for frame, the load-bearing
readings and the module block included.

They come from https://github.com/jensfr1/ha-ecoflow-ocean2, a standalone
Ocean 2 integration that decodes the full frame set, including the
per-module battery data this parser reads below.

Standard Mode is not an option for this device: the HTTP quota call answers
error 1006 ("current device is not allowed to get device info"), the same
situation as the J32D/J32E PowerOcean variants (#89, #145).
"""

from __future__ import annotations

import struct
from math import isfinite
from typing import Any

from ..proto.decoder import decode_header_message
from .powerocean_http import EMS_WORK_STATES
from .stream_ac5000_proto import (
    _TYPE_FLOAT,
    _TYPE_INT,
    _compile,
    _decode_scalar,
    _iter_fields,
    _walk,
)
from .stream_proto import _pdata_candidates

# The two frames this device sends on cmd_func 254.
_CMD_FUNC = 254
_CMD_ID_TELEMETRY = 39
_CMD_ID_MODULE = 46

# Declared paths -> (temporary key, scalar type, scale). Every power path
# that exists in more than one block gets its own block-prefixed key here;
# `_parse_telemetry` picks between them afterwards, the walker does not.
_OCEAN2_FIELD_MAP: dict[str, tuple[str, str, float]] = {
    # Block 65 - system summary. 65.6/65.7 look like grid readings and are
    # not: 65.7 is the configured feed-in limit (constant 10000 on a unit
    # capped at 10 kW, constant 0 on a zero-export unit), indistinguishable
    # from a real meter at rest for a long time. 65.4 is read as a fallback
    # for solar - the flow blocks below win when present.
    "65.4": ("_summary_solar_w", _TYPE_FLOAT, 1),
    "65.15": ("batt_remaining_wh", _TYPE_FLOAT, 1),
    "65.17": ("soc_pct", _TYPE_FLOAT, 1),
    "65.20": ("_summary_batt_w_signed", _TYPE_FLOAT, 1),
    # Blocks 7 and 87 - the energy flow summary as the app shows it: home
    # load, grid power, PV power, battery power (signed), all four sharing
    # one measurement instant and balancing within it. Both can appear in
    # the same frame and then differ slightly - block 7 trails by roughly
    # one measurement cycle and drops fields more often.
    "7.1": ("_flow7_home_w", _TYPE_FLOAT, 1),
    "7.2": ("_flow7_grid_w", _TYPE_FLOAT, 1),
    "7.3": ("_flow7_solar_w", _TYPE_FLOAT, 1),
    "7.4": ("_flow7_batt_w", _TYPE_FLOAT, 1),
    "87.1": ("_flow87_home_w", _TYPE_FLOAT, 1),
    "87.2": ("_flow87_grid_w", _TYPE_FLOAT, 1),
    "87.3": ("_flow87_solar_w", _TYPE_FLOAT, 1),
    "87.4": ("_flow87_batt_w", _TYPE_FLOAT, 1),
    # Block 4 - inverter. 4.1 is the AC output power at the inverter's own
    # instant. 4.13 is the grid meter at its own instant, positive = import.
    # 4.3 (inverter phase breakdown), 4.4 (grid phase breakdown) and 4.14 (PV
    # strings) are not declared here: each repeats per phase or per string,
    # which one flat key cannot hold, so they are read separately below.
    "4.1": ("pcs_ac_power_w", _TYPE_FLOAT, 1),
    "4.13": ("_inverter_grid_w", _TYPE_FLOAT, 1),
    # Top level of DisplayPropertyUpload (254/39). Only the get_reply snapshot
    # carries these; the change-only property pushes never do, so an absent key
    # means "no update", never zero. Both arrive as an explicit 0 when zero.
    "10": ("backup_reserve_pct", _TYPE_INT, 1),
    "92": ("edev_soc_ratio_pct", _TYPE_INT, 1),
    # Field 21 is the storm guard record `{enable, open_flag, end_time}`. Only
    # 21.1 is read: it is the switch the app shows and the read-back for the
    # storm guard write. Like fields 10 and 92 it rides on the full get_reply
    # snapshot only, so an absent key means "no update", never "off". 21.2 and
    # 21.3 are not mapped, their meaning is not confirmed.
    "21.1": ("_storm_guard_enabled", _TYPE_INT, 1),
    # Field 3 is the EMS status record. It rides mostly on the full get_reply
    # upload (one property frame in the 2026-09-19 RE11 recording carries it
    # too), so an absent key means "no update". Three of its varints are read,
    # as wire numbers here and as state names in `_parse_telemetry`.
    "3.2": ("_ems_work_mode", _TYPE_INT, 1),
    "3.3": ("_ems_work_state", _TYPE_INT, 1),
    "3.10": ("_ems_control_mode", _TYPE_INT, 1),
    # Field 67 is the power saving record: 67.1 the mode, 67.2 and 67.3 the
    # entry and exit thresholds in watts. It rides on the full get_reply
    # snapshot, rarely on a property push, so an absent key means "no update".
    # 67.4 to 67.7 are not mapped, their meaning is not known.
    "67.1": ("_power_saving_mode", _TYPE_INT, 1),
    "67.2": ("power_saving_entry_w", _TYPE_FLOAT, 1),
    "67.3": ("power_saving_exit_w", _TYPE_FLOAT, 1),
}

#: Wire value -> state name for 3.2, the work mode the app shows. The wire
#: numbering is this device's own (the PowerOcean sends 0 and 12 for the same
#: two modes), so the table stays here, but the names are the PowerOcean
#: `ems_work_mode` states and share its translations. 0 is not a mode and is
#: left out, like any value this table does not name.
OCEAN2_WORK_MODES: dict[int, str] = {
    1: "self_use",
    2: "ai_schedule",
}

# 3.3, what the system is doing right now, uses `EMS_WORK_STATES` from the
# PowerOcean parser as it is: same wire values, same meaning, one table.

#: Wire value -> state name for 3.10, which program is overriding the plain
#: work mode. 0 is a real value: "none" means no override is active, and the
#: device sends it as an explicit zero.
OCEAN2_CONTROL_MODES: dict[int, str] = {
    0: "none",
    1: "soc_calibration",
    2: "storm_guard",
    3: "eco",
    4: "task",
    5: "schedule",
    6: "ac_backup",
    7: "grid_operator",
    8: "remote",
    9: "standby",
    10: "frequency_response",
    11: "third_party",
}

#: Wire value -> state name for 67.1, the power saving mode. 0 is a real mode.
#: A value this table does not name is dropped.
OCEAN2_POWER_SAVING_MODES: dict[int, str] = {
    0: "deep",
    2: "standard",
    3: "off",
}

#: Temporary walker key -> (sensor key, wire table). `ems_work_mode` and
#: `ems_work_state` are the PowerOcean's sensor keys too: the state names are
#: the same, so the translations are shared. `ems_control_mode` is this
#: device's alone.
_EMS_STATES: tuple[tuple[str, str, dict[int, str]], ...] = (
    ("_ems_work_mode", "ems_work_mode", OCEAN2_WORK_MODES),
    ("_ems_work_state", "ems_work_state", EMS_WORK_STATES),
    ("_ems_control_mode", "ems_control_mode", OCEAN2_CONTROL_MODES),
)
_OCEAN2_TREE: dict[int, Any] = _compile(_OCEAN2_FIELD_MAP)
# `_walk` only consults `repeated` for a path whose tree node is a dict, so
# each repeated group below needs a (content-free) dict node here purely to
# make it eligible for that check - an undeclared field is otherwise skipped
# silently, never raised, so this is not a workaround for an error path.
# `_inv_phases`/`_grid_phases`/`_pv_strings` read the collected raw bytes
# below, not through this tree.
_OCEAN2_TREE[4][3] = {}
_OCEAN2_TREE[4][4] = {}
_OCEAN2_TREE[4][14] = {}
_INV_PHASES_GROUP = "4.3"
_INV_PHASES_KEY = "_inv_phase_blocks"
_GRID_PHASES_GROUP = "4.4"
_GRID_PHASES_KEY = "_grid_phase_blocks"
_PV_STRINGS_GROUP = "4.14"
_PV_STRINGS_KEY = "_pv_string_blocks"

#: Wire index -> phase label inside a `4.3`/`4.4` phase record.
_PHASE_LABELS = {1: "a", 2: "b", 3: "c"}


# Block 5 of the `254/46` frame - one battery module per header, with the
# module number in 5.15.
#
# A frame bundles several of these headers, and the bundle size is not the
# module count: a 98-record capture holds bundles of thirteen and fourteen
# while carrying only two distinct module numbers, with field 37 - a
# timestamp - stepping 3 to 7 seconds between the records inside one bundle.
# It is a backlog of per-module heartbeats, not a snapshot of the pack. The
# entities are still created on report rather than declared for a fixed
# count: the module count is an installation choice either way, and keying
# on the number actually seen is what makes the bundle case work at all.
#
# Three of these were corrected against the running unit on 2026-07-31, and
# each correction was the wrong quantity rather than the wrong scale:
#
#   54  is the energy left in the module, not its capacity. Measured 4114 Wh
#       at 81.5 % and 4137 Wh at 82.0 %, which puts the full pack near
#       5046 Wh. Read as a capacity it falls while the module discharges -
#       harmless on a desk, permanently misleading in service.
#   39  is the state of health, not the state of charge: constant 100.0
#       across a whole measurement while 38 moved. The pair 38/39 mirrors
#       the 2/3 of the older generation. Read as a float; field 3 carries
#       the same number as a varint.
#    6  is a cell voltage in millivolts, not the pack voltage - it follows
#       the load.
#
# The pack voltage does exist, in field 9. It was overlooked because 16.5 V
# reads as implausibly low for a home battery - but the modules are wired 5S:
# 16.46 V over 3.311 V per cell is exactly five cells in series. Confirmed
# through the power balance, field 9 times field 10 hitting field 1 within
# 1 % on both modules independently.
_MODULE_FIELD_MAP: dict[str, tuple[str, str, float]] = {
    "5.15": ("_index", _TYPE_INT, 1),
    "5.1": ("power_w", _TYPE_FLOAT, 1),
    # 39, not 3. Both read a constant 100 on a healthy pack, so the values
    # cannot tell them apart - the wire type can: field 3 arrives as a varint
    # and 39 as a float, checked on raw frames from an RE11. The pair 38/39
    # mirrors the 2/3 of the older generation, 38 being the state of charge
    # that actually moves. Declaring 3 as a float meant the walker rejected
    # it on type and the entity stayed empty; no test caught that, because
    # the tests built field 3 as a float themselves.
    "5.39": ("soh_pct", _TYPE_FLOAT, 1),
    "5.38": ("soc_pct", _TYPE_FLOAT, 1),
    "5.54": ("remaining_wh", _TYPE_FLOAT, 1),
    "5.17": ("cycles", _TYPE_INT, 1),
    "5.9": ("voltage_v", _TYPE_FLOAT, 1),
    "5.10": ("current_a", _TYPE_FLOAT, 1),
    # Millivolts, like the PowerOcean cell-voltage entities - 3437 on a real
    # frame. Published as mV rather than scaled to volts: 5 x 3.437 V is
    # 17.19 V against 17.11 V in field 9, which is the 5S wiring and the
    # cross-check that the field is a cell rather than the pack.
    "5.6": ("cell_voltage_mv", _TYPE_FLOAT, 1),
    # Temperatures: field 5.5 carries the module's per-cell temperature array
    # (decoded in `_module_cell_temps` as the arithmetic mean for `cell_temp_c`),
    # alongside the reported cell minimum (5.31) and maximum (5.30). Field 5.21
    # is the module's PTC heater temperature, which sits near the cells during
    # warm operation and rises well above them during cold-weather preheating.
    # 23/24/32/33 follow the load within a minute, swinging 11 to 17 K at up to
    # 7 K per minute, which is power electronics rather than cells.
    "5.21": ("ptc_temp_c", _TYPE_FLOAT, 1),
    "5.30": ("cell_temp_max_c", _TYPE_FLOAT, 1),
    "5.31": ("cell_temp_min_c", _TYPE_FLOAT, 1),
    "5.23": ("_mos_a_c", _TYPE_FLOAT, 1),
    "5.24": ("_mos_b_c", _TYPE_FLOAT, 1),
    "5.32": ("_mos_c_c", _TYPE_FLOAT, 1),
    "5.33": ("_mos_d_c", _TYPE_FLOAT, 1),
}
_MODULE_TREE: dict[int, Any] = _compile(_MODULE_FIELD_MAP)

#: Highest module number that gets entity definitions. The reporter's unit
#: has two, recordings from other installations carry fourteen; sixteen
#: leaves headroom without costing anything, because every module entity is
#: created on report rather than up front.
MAX_MODULES = 16

#: The four power-electronics readings are published as one maximum. They sit
#: on different parts of the same board and the hottest is what matters; four
#: near-identical entities per module would be noise at fourteen modules.
_MOS_KEYS = ("_mos_a_c", "_mos_b_c", "_mos_c_c", "_mos_d_c")


def _module_cell_temps(pdata: bytes) -> list[float]:
    """Decode repeated float field `5.5` (per-cell temperatures) from a module frame.

    Supports both packed (`wire_type == 2`) and unpacked (`wire_type == 5`)
    protobuf repeated float encodings. Returns an empty list (fail-closed) when
    field `5.5` is absent, empty, carries an unexpected wire type, has a
    malformed packed byte length, or contains only non-finite floats.
    """
    temps: list[float] = []
    for field_num, wire_type, raw in _iter_fields(pdata):
        if field_num != 5 or wire_type != 2 or not isinstance(raw, bytes):
            continue
        for sub_num, sub_wire, sub_raw in _iter_fields(raw):
            if sub_num != 5:
                continue
            if sub_wire == 2 and isinstance(sub_raw, bytes):
                if len(sub_raw) == 0:
                    continue
                if len(sub_raw) % 4 != 0:
                    return []
                count = len(sub_raw) // 4
                for val in struct.unpack(f"<{count}f", sub_raw):
                    if isfinite(val):
                        temps.append(val)
            elif sub_wire == 5 and isinstance(sub_raw, bytes) and len(sub_raw) == 4:
                val = struct.unpack("<f", sub_raw)[0]
                if isfinite(val):
                    temps.append(val)
            else:
                return []
    return temps


def _parse_module(pdata: bytes) -> dict[str, Any]:
    """Decode one `cmd_id 46` payload into keys for a single module.

    Returns an empty dict when the payload carries no usable module number:
    without it there is nothing to attach the readings to, and guessing a
    position would put one module's cell voltages under another's name.
    """
    walked: dict[str, Any] = {}
    _walk(pdata, _MODULE_TREE, walked, set())

    # Same guard `_parse_telemetry` applies to its own readings: a NaN or an
    # infinity reaching a sensor raises inside Home Assistant's rounding and
    # aborts the rest of that update, and `_walk` itself has no notion of this.
    for key in [
        key
        for key, value in walked.items()
        if isinstance(value, float) and not isfinite(value)
    ]:
        del walked[key]

    index = walked.pop("_index", None)
    if (
        not isinstance(index, (int, float))
        or not isfinite(index)
        or not 1 <= int(index) <= MAX_MODULES
    ):
        return {}

    cell_temps = _module_cell_temps(pdata)
    if cell_temps:
        mean_temp = sum(cell_temps) / len(cell_temps)
        if isfinite(mean_temp):
            walked["cell_temp_c"] = mean_temp

    mos = [walked.pop(key) for key in _MOS_KEYS if key in walked]
    if mos:
        walked["mos_temp_c"] = max(mos)

    prefix = f"module{int(index)}_"
    return {prefix + key: value for key, value in walked.items()}


def _pick(values: dict[str, Any], *keys: str) -> float | None:
    """Return the first present value among `keys`, in priority order."""
    for key in keys:
        if key in values:
            return values[key]  # type: ignore[no-any-return]
    return None


def _inv_phases(blocks: list[Any]) -> dict[str, float]:
    """Decode the raw `4.3` occurrences collected by the walker.

    Each occurrence holds one repeated field 1 per inverter phase, the phase
    index in field 6 (1/2/3 -> a/b/c) and voltage/current/active/reactive/
    apparent power in fields 1-5. Disabled by default in the entities, but
    decoded here regardless - same reasoning as `_pv_strings`: a repeated
    group cannot live in the flat tree, so it is read directly with
    `_iter_fields`.
    """
    out: dict[str, float] = {}
    for block in blocks:
        if not isinstance(block, bytes):
            continue
        for field_num, wire_type, raw in _iter_fields(block):
            if field_num != 1 or wire_type != 2:
                continue
            values: dict[int, float] = {}
            for sub_num, sub_wire, sub_raw in _iter_fields(raw):
                if sub_num not in (1, 2, 3, 4, 5, 6):
                    continue
                decoded = _decode_scalar(sub_wire, sub_raw, _TYPE_FLOAT)
                if decoded is not None and isfinite(decoded):
                    values[sub_num] = decoded
            index = values.get(6)
            if index is None or int(index) not in _PHASE_LABELS:
                continue
            label = _PHASE_LABELS[int(index)]
            for sub_num, suffix in (
                (1, "voltage_v"),
                (2, "current_a"),
                (3, "active_power_w"),
                (4, "reactive_power_var"),
                (5, "apparent_power_va"),
            ):
                value = values.get(sub_num)
                if value is not None:
                    out[f"inv_phase_{label}_{suffix}"] = value
    return out


def _grid_phases(blocks: list[Any]) -> dict[str, float]:
    """Decode the raw `4.4` occurrences collected by the walker.

    Each occurrence holds one repeated field 1 per grid phase, the phase
    index in field 5 (1/2/3 -> a/b/c) and the phase voltage in field 1.
    Field 3 carries the AC frequency. A three-phase unit repeats it on every
    record, a single-phase unit fills it only on the phase A record and sends
    0.0 on the unindexed and the unused phase records. It is therefore
    published once as `pcs_ac_freq_hz`, and it is the frequency of the phase
    A record (index 1) as sent, 0.0 included: a grid outage reads 0.0 Hz next
    to the 0 V of the same record instead of leaving the last frequency in
    place. Only when phase A carries no frequency field does the first other
    indexed record with a frequency above zero stand in. Unindexed records
    never supply it, and with neither source the key is absent.

    Grid-port current (field 2) and power (field 4) in this block do not
    track the grid meter in the verified capture - only voltage and the
    shared frequency are read here.
    """
    out: dict[str, float] = {}
    phase_a_freq: float | None = None
    fallback_freq: float | None = None
    for block in blocks:
        if not isinstance(block, bytes):
            continue
        for field_num, wire_type, raw in _iter_fields(block):
            if field_num != 1 or wire_type != 2:
                continue
            values: dict[int, float] = {}
            for sub_num, sub_wire, sub_raw in _iter_fields(raw):
                if sub_num not in (1, 3, 5):
                    continue
                decoded = _decode_scalar(sub_wire, sub_raw, _TYPE_FLOAT)
                if decoded is not None and isfinite(decoded):
                    values[sub_num] = decoded
            index = values.get(5)
            if index is None or int(index) not in _PHASE_LABELS:
                continue
            freq = values.get(3)
            if freq is not None:
                if int(index) == 1:
                    if phase_a_freq is None:
                        phase_a_freq = freq
                elif fallback_freq is None and freq > 0:
                    fallback_freq = freq
            voltage = values.get(1)
            if voltage is not None:
                out[f"grid_phase_{_PHASE_LABELS[int(index)]}_voltage_v"] = voltage
    if phase_a_freq is not None:
        out["pcs_ac_freq_hz"] = phase_a_freq
    elif fallback_freq is not None:
        out["pcs_ac_freq_hz"] = fallback_freq
    return out


def _pv_strings(blocks: list[Any]) -> dict[str, float]:
    """Decode the raw `4.14` occurrences collected by the walker.

    Each occurrence holds one repeated field 1 per PV string, string number
    in its own field 1, voltage in field 2, current in field 3 and power in
    field 4. One flat result can only hold the last occurrence of a declared
    path, which is exactly what a repeated group is for - see `_walk`'s
    docstring - so this reads the raw bytes directly with `_iter_fields`
    rather than through the tree.
    """
    out: dict[str, float] = {}
    for block in blocks:
        if not isinstance(block, bytes):
            continue
        for field_num, wire_type, raw in _iter_fields(block):
            if field_num != 1 or wire_type != 2:
                continue
            index: float | None = None
            voltage: float | None = None
            current: float | None = None
            power: float | None = None
            for sub_num, sub_wire, sub_raw in _iter_fields(raw):
                if sub_num == 1:
                    index = _decode_scalar(sub_wire, sub_raw, _TYPE_FLOAT)
                elif sub_num == 2:
                    voltage = _decode_scalar(sub_wire, sub_raw, _TYPE_FLOAT)
                elif sub_num == 3:
                    current = _decode_scalar(sub_wire, sub_raw, _TYPE_FLOAT)
                elif sub_num == 4:
                    power = _decode_scalar(sub_wire, sub_raw, _TYPE_FLOAT)
            if index is None or not isfinite(index) or not 1 <= index <= 4:
                continue
            n = int(index)
            if power is not None and isfinite(power):
                out[f"pv{n}_w"] = power
            if voltage is not None and isfinite(voltage):
                out[f"pv{n}_voltage_v"] = voltage
            if current is not None and isfinite(current):
                out[f"pv{n}_current_a"] = current
    return out


def _parse_telemetry(
    pdata: bytes, *, include_inv_phases: bool = True
) -> dict[str, Any]:
    """Decode one cmd_id 39 payload into flat sensor keys.

    `include_inv_phases=False` drops block 4.3 for the units where it does
    not carry the inverter output (see `OCEAN2_INV_PHASES_UNMAPPED`).

    `_walk`/`_read_field` raise `ValueError` on a wire type they do not know
    (3/4, the deprecated proto2 group markers), which the caller in
    `parse_ocean2_proto_message` catches around this whole call and drops the
    candidate - the entire frame, not just the field that follows the bad
    tag. Proto3 never emits those wire types, so this only fires on garbage,
    and garbage is safer dropped whole than partially decoded. Accepted:
    `stream_ac5000_proto.parse_stream_ac5000_message` takes the same trade.
    """
    walked: dict[str, Any] = {}
    seen: set[str] = set()
    repeated = {
        _INV_PHASES_GROUP: _INV_PHASES_KEY,
        _GRID_PHASES_GROUP: _GRID_PHASES_KEY,
        _PV_STRINGS_GROUP: _PV_STRINGS_KEY,
    }
    _walk(pdata, _OCEAN2_TREE, walked, seen, repeated=repeated)

    # A NaN or an infinity reaching a sensor raises inside Home Assistant's
    # rounding and aborts the rest of that update, so it is dropped here -
    # the same place the sibling parsers drop theirs. `_walk` itself has no
    # notion of this; every numeric leaf declared above passes through it.
    for key in [
        key
        for key, value in walked.items()
        if isinstance(value, float) and not isfinite(value)
    ]:
        del walked[key]

    out: dict[str, Any] = {}

    soc = walked.get("soc_pct")
    if soc is not None:
        out["soc_pct"] = soc
    # A present zero must survive (`is not None`, never truthiness): a reserve
    # of 0 % is a real setting, and an absent key means "no update".
    backup_reserve = walked.get("backup_reserve_pct")
    if backup_reserve is not None:
        out["backup_reserve_pct"] = backup_reserve
    edev_soc_ratio = walked.get("edev_soc_ratio_pct")
    if edev_soc_ratio is not None:
        out["edev_soc_ratio_pct"] = edev_soc_ratio
    # A bool, and a present 0 is a real "off" (same `is not None` rule).
    storm_guard = walked.get("_storm_guard_enabled")
    if storm_guard is not None:
        out["storm_guard_enabled"] = bool(storm_guard)
    # The three EMS states: a wire value this device has not shown us is
    # dropped rather than guessed (the sensor would reject an unknown option
    # anyway), and 0 stays a candidate - for 3.10 and 3.3 it is the real "none".
    for walker_key, sensor_key, table in _EMS_STATES:
        wire = walked.get(walker_key)
        if wire is not None and wire in table:
            out[sensor_key] = table[wire]
    # A reported mode this table does not name reads unknown: keeping the
    # previous mode would show one the device no longer reports. An absent
    # field is still no update.
    saving_mode = walked.get("_power_saving_mode")
    if saving_mode is not None:
        out["power_saving_mode"] = OCEAN2_POWER_SAVING_MODES.get(saving_mode)
    for key in ("power_saving_entry_w", "power_saving_exit_w"):
        threshold = walked.get(key)
        if threshold is not None:
            out[key] = threshold
    remaining = walked.get("batt_remaining_wh")
    if remaining is not None:
        out["batt_remaining_wh"] = remaining
    pcs_ac_power_w = walked.get("pcs_ac_power_w")
    if pcs_ac_power_w is not None:
        out["pcs_ac_power_w"] = pcs_ac_power_w

    # Home load: only the flow blocks carry it, 87 over 7 - block 7 trails
    # block 87 by roughly one measurement cycle and drops fields more often.
    # Observed 2026-07-28: block 7 reported 550 W while block 87 reported
    # 560 W in the same frame, and the app showed 560 W.
    home_w = _pick(walked, "_flow87_home_w", "_flow7_home_w")
    if home_w is not None:
        out["home_w"] = home_w

    # Grid power: the flow blocks read it at the same instant as the other
    # three readings below and win; 4.13 is a finer-grained meter but reads
    # its own instant (up to 6 W apart in the fixture) and is the fallback
    # for a frame that lacks a flow block.
    grid_w = _pick(walked, "_flow87_grid_w", "_flow7_grid_w", "_inverter_grid_w")
    if grid_w is not None:
        out["grid_w"] = grid_w

    # Solar power: same reasoning - the flow blocks win (up to 17 W apart
    # from 65.4 in the fixture), the system summary is the fallback.
    solar_w = _pick(walked, "_flow87_solar_w", "_flow7_solar_w", "_summary_solar_w")
    if solar_w is not None:
        out["solar_w"] = solar_w

    # Battery power: the flow blocks win here too. 65.20, read only as a
    # fallback, is signed with the opposite convention - negative while the
    # pack charges. Measured on an RE11 over 17 consecutive frames during a
    # charge: 65.20 ran -871, -862, -852 W against +880, +830, +850 W in
    # block 87.4, the magnitudes tracking within the usual inter-block lag
    # and the sign inverted. That matches the 13 non-zero frames in the
    # second-installation recording where 65.20 equalled -(87.4) exactly.
    batt_w = _pick(walked, "_flow87_batt_w", "_flow7_batt_w")
    if batt_w is not None:
        out["batt_w"] = batt_w
    elif "_summary_batt_w_signed" in walked:
        out["batt_w"] = -walked["_summary_batt_w_signed"]

    # 4.3/4.4 hold one sub-message per phase, 4.14 one per PV string, all
    # reported only when something in them changes, so a frame may carry any
    # subset - including none.
    if include_inv_phases:
        out.update(_inv_phases(walked.get(_INV_PHASES_KEY, [])))
    out.update(_grid_phases(walked.get(_GRID_PHASES_KEY, [])))
    out.update(_pv_strings(walked.get(_PV_STRINGS_KEY, [])))

    return out


def _finalize(parsed: dict[str, Any]) -> dict[str, Any]:
    """Split the signed power paths into the directional keys HA needs.

    The device reports one signed value per path. The energy dashboard wants
    two one-directional counters per path instead, because a Riemann sum over
    a signed value cancels itself out.

    Both halves are written whenever the signed source is present, including
    the zero: leaving the idle direction out would freeze its sensor at the
    last non-zero reading, and its energy counter would keep integrating a
    flow that stopped.
    """
    result = dict(parsed)

    batt_w = result.get("batt_w")
    if isinstance(batt_w, (int, float)):
        result["batt_charge_power_w"] = max(0.0, float(batt_w))
        result["batt_discharge_power_w"] = max(0.0, -float(batt_w))

    grid_w = result.get("grid_w")
    if isinstance(grid_w, (int, float)):
        result["grid_import_power_w"] = max(0.0, float(grid_w))
        result["grid_export_power_w"] = max(0.0, -float(grid_w))

    return result


#: The readings whose sign depends on the unit: total AC power (4.1) and the
#: active power of each inverter phase (4.3.1[n].3). Everything else the
#: parser publishes has the same sign on every unit seen so far.
_AC_SIGN_KEYS = (
    "pcs_ac_power_w",
    *(f"inv_phase_{label}_active_power_w" for label in _PHASE_LABELS.values()),
)


def _invert_ac_sign(parsed: dict[str, Any]) -> None:
    """Flip the sign of the AC power readings in place.

    `0.0 - value` rather than `-value`: a negated zero is -0.0, which Home
    Assistant would render as "-0.0" on an idle inverter.
    """
    for key in _AC_SIGN_KEYS:
        value = parsed.get(key)
        if isinstance(value, (int, float)):
            parsed[key] = 0.0 - value


def parse_ocean2_proto_message(
    payload: bytes,
    *,
    invert_ac_sign: bool = False,
    include_inv_phases: bool = True,
) -> dict[str, Any] | None:
    """Parse an Ocean 2 protobuf frame into flat sensor keys.

    `invert_ac_sign` is for the units that report total AC power and the
    inverter phase active power with the opposite sign (see
    `OCEAN2_AC_SIGN_INVERTED`). It is applied after the walk and before the
    directional split, so no other key derives from a flipped reading.
    `include_inv_phases=False` omits the inverter phase keys (block 4.3) for
    the units listed in `OCEAN2_INV_PHASES_UNMAPPED`.
    """
    try:
        headers, _ = decode_header_message(payload)
    except (IndexError, ValueError, struct.error):
        return None
    if not headers:
        return None

    merged: dict[str, Any] = {}
    for header in headers:
        if header.get("cmd_func") != _CMD_FUNC:
            continue
        cmd_id = header.get("cmd_id")
        if cmd_id not in (_CMD_ID_TELEMETRY, _CMD_ID_MODULE):
            continue
        for pdata in _pdata_candidates(header):
            try:
                decoded = (
                    _parse_telemetry(pdata, include_inv_phases=include_inv_phases)
                    if cmd_id == _CMD_ID_TELEMETRY
                    else _parse_module(pdata)
                )
            except (IndexError, ValueError, struct.error):
                # Only a payload that is not valid protobuf falls through to
                # the next candidate; a clean decode ends the attempt whether
                # it produced fields or not.
                continue
            merged.update(decoded)
            break

    if not merged:
        return None
    if invert_ac_sign:
        _invert_ac_sign(merged)
    return _finalize(merged)
