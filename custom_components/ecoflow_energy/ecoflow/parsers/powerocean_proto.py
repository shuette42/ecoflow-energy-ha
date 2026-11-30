"""PowerOcean protobuf key remapping for Enhanced Mode.

Converts raw protobuf decoder output (EnergyStream, EMS heartbeat,
battery heartbeat, EMS change report) into sensor-compatible keys
used by the coordinator and entity platforms.

No Home Assistant dependencies - stdlib only.
"""

from __future__ import annotations

import logging
from base64 import b64decode
from typing import Any, Literal

from ..const import device_log_tag
from .powerocean_http import (
    _CHG_DSG_STATE_MAP,
    _FEED_MODE_MAP,
    _GRID_STATUS_MAP,
    _PCS_RUN_STATE_INT_MAP,
    _PCS_RUN_STATE_MAP,
    _WORK_MODE_INT_MAP,
    _WORK_MODE_MAP,
    EMS_WORK_STATES,
    ENERGY_TOTAL_PLACEHOLDER_WH,
    PARALLEL_UNIT_MAX,
    drop_invalid_percentages,
)

_LOGGER = logging.getLogger(__name__)

# Proto enum sensor keys present in EMS Change Report (cmd_id=8).
# With oneof wrappers in the proto, zero-values are preserved.
_PROTO_ENUM_INT: dict[str, dict[int, str]] = {
    "batt_charge_discharge_state": _CHG_DSG_STATE_MAP,
    "ems_feed_mode": _FEED_MODE_MAP,
    "ems_work_mode": _WORK_MODE_INT_MAP,
    "pcs_run_state": _PCS_RUN_STATE_INT_MAP,
}

# String enum maps (HTTP path sends "WORKMODE_SELFUSE" etc.)
_PROTO_ENUM_STR: dict[str, dict[str, str]] = {
    "pcs_run_state": _PCS_RUN_STATE_MAP,
    "ems_work_mode": _WORK_MODE_MAP,
}

# Work state enum (separate from work mode). Present in HTTP
# (ems_change_report.emsWorkState) and proto EMS Change Report (field 205).
_WORK_STATE_ENUM_INT: dict[str, dict[int, str]] = {
    "ems_work_state": EMS_WORK_STATES,
}

_CONNECTIVITY_KEYS: frozenset[str] = frozenset(
    {"wifi_status", "ethernet_status", "cellular_status"}
)

# WiFi/Ethernet: 0 = connected, non-zero = error/disconnected.
# 4G (cellular): 1 = connected per observed portal behavior.
_WIFI_ETH_KEYS: frozenset[str] = frozenset({"wifi_status", "ethernet_status"})


def _apply_enum_mappings(result: dict[str, Any]) -> None:
    """Apply all enum and connectivity mappings to sensor-keyed result in place.

    Unknown integer values (e.g. firmware adding new states) are never
    passed through, because HA's enum sensors raise
    ``ValueError: state value 'N' not in options`` for any value not in
    the declared options list. Most enums drop the key; ``grid_status`` is
    set to ``None`` so that an unknown code clears the previous state.
    """
    if "grid_status" in result:
        raw_grid = result["grid_status"]
        # The value arrives as a float here, so a bool cannot reach this check.
        result["grid_status"] = (
            _GRID_STATUS_MAP.get(int(raw_grid))
            if isinstance(raw_grid, (int, float)) and raw_grid in (0, 1)
            else None
        )
    for sensor_key, mapping in _PROTO_ENUM_INT.items():
        if sensor_key in result:
            value = result[sensor_key]
            if isinstance(value, str) and sensor_key in _PROTO_ENUM_STR:
                # String value (HTTP-style enum): leave it for the
                # string-map loop below instead of dropping it here.
                continue
            iv = int(value) if isinstance(value, (int, float)) else None
            if iv is not None and iv in mapping:
                result[sensor_key] = mapping[iv]
            else:
                # Drop unknown enum value - keeping the raw int crashes the
                # HA sensor with "not in list of options".
                _LOGGER.debug(
                    "Unknown enum value for %s: %r (dropped)",
                    sensor_key,
                    result[sensor_key],
                )
                result.pop(sensor_key, None)

    for sensor_key, mapping in _WORK_STATE_ENUM_INT.items():
        if sensor_key in result:
            iv = (
                int(result[sensor_key])
                if isinstance(result[sensor_key], (int, float))
                else None
            )
            if iv is not None and iv in mapping:
                result[sensor_key] = mapping[iv]
            else:
                _LOGGER.debug(
                    "Unknown work-state value: %r (dropped)",
                    result[sensor_key],
                )
                result.pop(sensor_key, None)

    for sensor_key in _CONNECTIVITY_KEYS:
        if sensor_key in result:
            iv = (
                int(result[sensor_key])
                if isinstance(result[sensor_key], (int, float))
                else 0
            )
            if sensor_key in _WIFI_ETH_KEYS:
                result[sensor_key] = "connected" if iv == 0 else "disconnected"
            else:
                result[sensor_key] = "connected" if iv == 1 else "disconnected"

    for sensor_key, str_mapping in _PROTO_ENUM_STR.items():
        if sensor_key in result:
            raw_val = str(result[sensor_key])
            result[sensor_key] = str_mapping.get(raw_val, raw_val)

    # Energized output can be supplied by backup; it cannot establish grid state.
    result.pop("grid_is_energized", None)


# EnergyStream (fast ~3s updates): proto key -> sensor key
PROTO_TO_SENSOR: dict[str, str] = {
    "solar": "solar_w",
    "home_direct": "home_w",
    "batt_pb": "batt_w",
    "grid_raw_f2": "grid_w",
    "soc": "soc_pct",
}

# Heartbeat (cmd_id=1) key -> sensor key mapping
HEARTBEAT_TO_SENSOR: dict[str, str] = {
    "pcs_ac_freq": "pcs_ac_freq_hz",
    "ems_bp_alive_num": "ems_bp_alive_num",
    "ems_pv_inv_pwr": "pv_inverter_power_w",
    "ems_work_mode": "ems_work_mode",
    # Hottest of the EMS-internal NTC probes. Already decoded from the
    # heartbeat (field 81), it simply had no entity.
    "ems_ntc_temp_max": "ems_ntc_temp_max_c",
}

# Battery heartbeat (cmd_id=7) key -> sensor key mapping
BP_TO_SENSOR: dict[str, str] = {
    "bp_soh": "bp_soh_pct",
    "bp_cycles": "bp_cycles",
    # bp_remain_watth intentionally excluded - computed as sum of all packs
    "bp_vol": "bp_voltage_v",
    "bp_amp": "bp_current_a",
    "bp_max_cell_temp": "bp_max_cell_temp_c",
    "bp_min_cell_temp": "bp_min_cell_temp_c",
    "bp_env_temp": "bp_env_temp_c",
    "bp_max_mos_temp": "bp_max_mos_temp_c",
    "bp_cell_max_vol": "bp_cell_max_vol_mv",
    "bp_cell_min_vol": "bp_cell_min_vol_mv",
    "bp_real_soc": "bp_real_soc_pct",
    "bp_real_soh": "bp_real_soh_pct",
    "bp_down_limit_soc": "bp_down_limit_soc_pct",
    "bp_up_limit_soc": "bp_up_limit_soc_pct",
}

# Intermediate key for field 352 of the cmd_id=8 report. It is never an entity:
# state_apply resolves it into `ems_app_surplus_pct` or drops it.
EMS_CHANGE_DEV_SOC_KEY = "ems_change_dev_soc_pct"

# EMS change report (cmd_id=8) key -> sensor key mapping
EMS_CHANGE_TO_SENSOR: dict[str, str] = {
    "bp_online_sum": "bp_online_sum",
    "ems_feed_mode": "ems_feed_mode",
    "ems_feed_ratio": "ems_feed_ratio_pct",
    "ems_feed_pwr": "ems_feed_power_limit_w",
    "sys_grid_sta": "grid_status",
    "bp_chg_dsg_sta": "batt_charge_discharge_state",
    "pcs_run_sta": "pcs_run_state",
    "ems_work_mode": "ems_work_mode",
    "pcs_pf_value": "pcs_power_factor",
    "bp_total_chg_energy": "batt_charge_energy_kwh",
    "bp_total_dsg_energy": "batt_discharge_energy_kwh",
    "sys_bat_chg_up_limit": "ems_charge_upper_limit_pct",
    "sys_bat_dsg_down_limit": "ems_discharge_lower_limit_pct",
    "ems_keep_soc": "ems_keep_soc_pct",
    "sys_bat_backup_ratio": "ems_backup_ratio_pct",
    "wifi_sta_stat": "wifi_status",
    "eth_wan_stat": "ethernet_status",
    "iot_4g_sta": "cellular_status",
    "grid_is_energized": "grid_is_energized",
    # Field 152, integer percent as sent (no scaling); the same key the
    # Standard Mode quota `emsCtrlLedBright` fills (Discussion #638).
    "ems_ctrl_led_bright": "ems_led_brightness",
    "ems_work_state": "ems_work_state",
    # Previously undecoded, both cmd_id=8 fields.
    "ems_sg_ready_en": "ems_sg_ready_enabled",
    "ems_sg_run_stat": "ems_sg_ready_state",
    "battery_limit_reason": "battery_limit_reason",
    # R372 read-back of the app's solar surplus setting (field 352). Not in
    # PERCENT_SENSOR_KEYS on purpose: the state_apply resolver range-checks it
    # (an out-of-range value must become None, not a deleted key).
    "ems_change_dev_soc": EMS_CHANGE_DEV_SOC_KEY,
}

# EMS state report (cmd_id=17) key -> sensor key mapping.
#
# The device sends this through the same message type as cmd_id=8 but with a
# completely disjoint field set: a PowerOcean Plus Get-All bundle contains
# both, 27 fields in cmd 8 and 71 in cmd 17, with zero overlap. It gets its
# own table rather than sharing the one above, because sharing would silently
# hand cmd 17 the right to write keys whose cmd-17 meaning is not established.
#
# That is not hypothetical. In the R374 bundle the phase containers report
# 237 V on all three phases and -3725 W of export while cmd 17 reports
# `sys_grid_sta = 0` and `bp_chg_dsg_sta = 2` - "on-grid" and "discharging"
# on a grid-exporting unit whose battery power is zero. The battery state
# contradicts the bundle; the matching grid state alone does not establish
# the cmd-17 mapping for `grid_status`. The same reasoning
# excludes `sys_work_sta`, `ems_work_state`, `bp_soc`, `bp_online_sum` and
# the two lifetime energy counters (0 in every observed frame).
#
# Those keys keep their existing owner. Re-add one here only with a capture
# that shows the cmd-17 value tracking the device state it claims to
# describe.
EMS_STATE_TO_SENSOR: dict[str, str] = {
    # Error and warning codes. The five PCS and MPPT *fault* codes below also
    # come out of the HTTP quota, so those entities exist in both modes and
    # this message is what finally fills them on account sign-in. The two MPPT
    # *warning* codes are not in the quota at all - they are marked
    # enhanced_only in const.py, because an entity created in Standard Mode
    # would have nothing to read.
    "pcs_ac_err_code": "pcs_ac_error_code",
    "pcs_dc_err_code": "pcs_dc_error_code",
    "pcs_ac_warning_code": "pcs_ac_warning_code",
    "mppt1_fault_code": "mppt1_fault_code",
    "mppt2_fault_code": "mppt2_fault_code",
    "mppt1_warning_code": "mppt1_warning_code",
    "mppt2_warning_code": "mppt2_warning_code",
    # Arc-fault detector and hardware fault flags.
    "afci_sellf_test_result": "afci_self_test_result",
    "afci_fault_flag_ch1": "afci_fault_ch1",
    "afci_fault_flag_ch2": "afci_fault_ch2",
    "bp_line_off_flag": "battery_line_off",
    "bat_relay_close_fail_flag": "battery_relay_fault",
    # Self-check, maintenance and topology states.
    "sys_heat_stat": "sys_heat_state",
    "sys_cal_stat": "sys_calibration_state",
    "parallel_type": "parallel_mode",
    "ems_sys_self_check_stat": "ems_self_check_state",
    # Run state and connectivity. Kept because the same bundle corroborates
    # them: the inverter is running, and the unit is reachable over WiFi.
    "pcs_run_sta": "pcs_run_state",
    "wifi_sta_stat": "wifi_status",
    "eth_wan_stat": "ethernet_status",
    "iot_4g_sta": "cellular_status",
}

# Lifetime energy totals. A zero here is never a reading: the counters only
# ever grow, so the device reports 0 when it has nothing to report. Feeding
# it into a total_increasing sensor makes Home Assistant read a meter reset
# and book the whole standing total a second time. The PowerOcean Plus sends
# exactly this - its cmd_id=17 carries both counters at 0 on every frame.
_LIFETIME_ENERGY_SENSORS: frozenset[str] = frozenset(
    {"batt_charge_energy_kwh", "batt_discharge_energy_kwh"}
)

# Battery pack proto key suffix -> sensor key suffix (for multi-pack extraction)
BP_PACK_SENSOR_MAP: dict[str, str] = {
    "bp_soc": "soc",
    "bp_pwr": "power_w",
    "bp_soh": "soh",
    "bp_cycles": "cycles",
    "bp_vol": "voltage_v",
    "bp_amp": "current_a",
    "bp_remain_watth": "remain_watth",
    "bp_max_cell_temp": "max_cell_temp_c",
    "bp_min_cell_temp": "min_cell_temp_c",
    "bp_env_temp": "env_temp_c",
    "bp_calendar_soh": "calendar_soh",
    "bp_cycle_soh": "cycle_soh",
    "bp_max_mos_temp": "max_mos_temp_c",
    "bp_hv_mos_temp": "hv_mos_temp_c",
    "bp_lv_mos_temp": "lv_mos_temp_c",
    "bp_bus_vol": "bus_voltage_v",
    "bp_ptc_temp": "ptc_temp_c",
    "bp_cell_max_vol": "cell_max_vol_mv",
    "bp_cell_min_vol": "cell_min_vol_mv",
    "bp_design_cap": "design_cap_mah",
    "bp_full_cap": "full_cap_mah",
    "bp_err_code": "error_code",
}

# Core battery identity keys: if ANY of these are present in a proto pack
# dict, the pack is real. Proto3 MessageToDict omits zero-valued fields,
# but a real battery always has bp_design_cap/bp_full_cap > 0 and bp_sn
# non-empty, so at least one key will be present. An EMS module placeholder
# produces {} (no battery fields at all).
BP_IDENTITY_KEYS: frozenset[str] = frozenset(
    {
        "bp_soc",
        "bp_pwr",
        "bp_soh",
        "bp_vol",
        "bp_cycles",
        "bp_design_cap",
        "bp_full_cap",
        "bp_sn",
    }
)


def remap_proto_keys(raw: dict[str, Any]) -> dict[str, Any]:
    """Remap protobuf decoder keys to sensor keys.

    Protobuf outputs: solar, home_direct, batt_pb, grid_raw_f2, soc
    Sensors expect:   solar_w, home_w, batt_w, grid_w, soc_pct

    Also computes derived power splits (same logic as HTTP parser output).
    """
    result: dict[str, Any] = {}
    for proto_key, value in raw.items():
        sensor_key = PROTO_TO_SENSOR.get(proto_key, proto_key)
        result[sensor_key] = value

    # Derived power splits (same logic as HTTP parser)
    grid_w = result.get("grid_w")
    if grid_w is not None:
        result["grid_import_power_w"] = grid_w if grid_w > 0.0 else 0.0
        result["grid_export_power_w"] = abs(grid_w) if grid_w < 0.0 else 0.0

    batt_w = result.get("batt_w")
    if batt_w is not None:
        result["batt_charge_power_w"] = batt_w if batt_w > 0.0 else 0.0
        result["batt_discharge_power_w"] = abs(batt_w) if batt_w < 0.0 else 0.0

    drop_invalid_percentages(result)

    return result


# Unit row field -> reading suffix. `sys_grid_pwr` is left out on purpose: on
# a unit row it is the flow between the two units (near-equal and opposite on
# the two rows while the total row sits near zero), not the property's grid
# connection, and Grid Power stays the one sensor for that. `sys_load_pwr` is
# left out for the same kind of reason: the two unit rows split the house load
# by where the inverter sits, which is not a figure an owner can act on, and
# the issue asks for solar, battery and charge level only.
_PARALLEL_UNIT_MAP: dict[str, str] = {
    "mppt_pwr": "solar_w",
    "bp_pwr": "batt_w",
    "bp_soc": "soc_pct",
}
# A unit row is a full snapshot like the total row, and proto3 leaves a
# zero float off the wire: the unit without PV sends no `mppt_pwr` at all.
# Without the fill its Solar Power would never leave `unknown`, and the other
# unit's would hold its last daylight value through the night.
_PARALLEL_UNIT_ZERO_FILL = ("mppt_pwr", "bp_pwr")


def remap_parallel_unit_keys(
    rows: list[dict[str, Any]], unit_sn_to_index: dict[str, int]
) -> dict[str, Any]:
    """Map the unit rows of a parallel energy stream (96/50) to per-inverter keys.

    Each row is numbered by its serial, never by its position, so a unit keeps
    its number for as long as the integration runs. New serials are only
    numbered from a list that brings `PARALLEL_UNIT_MAX` units at once - every
    list on record does - and then in sorted order, so the numbering is the
    same after every restart. A list naming one unit alone before that has
    happened is not numbered at all: taken as it came, the unit whose serial
    sorts second would become Inverter 1 whenever it happened to arrive
    first, and the history under that name would switch units. A serial first
    seen after every slot is taken gets none, so a slot can never move to
    another unit. The serial itself never reaches a key or a value.

    Args:
        rows: The unit rows, each carrying `dev_sn`; rows without one are skipped.
        unit_sn_to_index: Mutable serial-to-slot mapping (updated in place).
    """
    result: dict[str, Any] = {}
    stamped = [
        row for row in rows if isinstance(row.get("dev_sn"), str) and row["dev_sn"]
    ]
    complete = len(stamped) >= PARALLEL_UNIT_MAX
    for row in sorted(stamped, key=lambda row: row["dev_sn"]):
        sn = row["dev_sn"]
        if sn not in unit_sn_to_index:
            if not complete or len(unit_sn_to_index) >= PARALLEL_UNIT_MAX:
                continue
            unit_sn_to_index[sn] = len(unit_sn_to_index) + 1
        prefix = f"inverter_{unit_sn_to_index[sn]}"
        for proto_key, suffix in _PARALLEL_UNIT_MAP.items():
            value = row.get(proto_key)
            if value is None and proto_key in _PARALLEL_UNIT_ZERO_FILL:
                value = 0.0
            if value is not None:
                result[f"{prefix}_{suffix}"] = float(value)
    drop_invalid_percentages(result)
    return result


def flatten_heartbeat(raw: dict[str, Any]) -> dict[str, Any]:
    """Extract nested messages from an EMS heartbeat (cmd_id=1).

    All MPPT heartbeat containers are flattened in order, exposing up to four
    physical PV inputs. For nested messages that exist, missing proto3 scalar
    values are treated as zero because a heartbeat is a full snapshot; this
    prevents a previous non-zero power/voltage/current value from staying stale
    when the device sends an explicit zero that MessageToDict omits.

    The grid phases are the one exception: two containers describe them and a
    scalar is only zeroed when neither reported it. See the comment there.
    """
    result: dict[str, Any] = {}

    # Scalar fields -> sensor keys
    for proto_key, sensor_key in HEARTBEAT_TO_SENSOR.items():
        val = raw.get(proto_key)
        if val is not None:
            result[sensor_key] = float(val) if isinstance(val, (int, float)) else val

    _apply_enum_mappings(result)

    # MPPT per-string. Captured PowerOcean Plus traffic carries one
    # mppt_heart_beat container holding three mppt_pv entries, so the previous
    # two-entry cap was what hid the third string. Several containers are still
    # walked in order because nothing guarantees a single one.
    #
    # pv_index is positional across containers: entry order decides which
    # physical string becomes mppt_pv1..4. A device that changes entry count or
    # container order between messages would silently remap the sensors. The
    # captured frames keep a stable order, and the entries carry no identifier
    # to key on, so position is the only option available.
    mppt_hb = raw.get("mppt_heart_beat")
    pv_index = 1
    if isinstance(mppt_hb, list):
        for mppt_data in mppt_hb:
            if not isinstance(mppt_data, dict):
                continue
            pv_arr = mppt_data.get("mppt_pv", [])
            if not isinstance(pv_arr, list):
                continue
            for pv in pv_arr:
                if pv_index > 4:
                    break
                if not isinstance(pv, dict):
                    continue
                prefix = f"mppt_pv{pv_index}"
                for field, suffix in (
                    ("pwr", "power_w"),
                    ("vol", "voltage_v"),
                    ("amp", "current_a"),
                ):
                    result[f"{prefix}_{suffix}"] = float(pv.get(field, 0.0))
                pv_index += 1
            if pv_index > 4:
                break

    # Grid phase data. Two containers describe the same three phases and both
    # can appear in one message, each carrying a different subset:
    #
    #   pcs_load_info[]   voltage and frequency
    #   pcs_a/b/c_phase   voltage, current, active, reactive and apparent power
    #
    # A value the device actually sent must never be replaced by a fabricated
    # zero. Both containers are therefore collected first and a scalar is only
    # zero-filled when no container reported it, which keeps a phase that drops
    # to zero from holding a stale reading. On an HJ31 pcs_load_info carries no
    # current and no power at all, so filling those from it reported 0 W while
    # the device was exporting over 200 W on a phase. Both fields exist in the
    # schema, so an omitted one is indistinguishable from a transmitted zero,
    # which is why absence must not be read as a measurement.
    #
    # On a conflict pcs_a/b/c_phase wins, because it is collected second. That
    # container is the one that models a phase electrically, so it is the
    # authoritative source for these sensors. Pinned by
    # test_phase_container_wins_over_load_info_on_conflict.
    #
    # The positional mapping of pcs_load_info entries to A, B and C is an
    # assumption. The schema carries no phase identifier there. It holds on the
    # observed hardware and is currently unobservable anyway, because the phase
    # container overwrites every key the load container can contribute.
    collected: dict[str, dict[str, float]] = {}

    def _collect(
        label: str,
        phase: dict[str, Any],
        fields: tuple[tuple[str, str], ...],
    ) -> None:
        # Created unconditionally, before any field is read. A container that
        # arrives with every scalar at its proto3 default carries no fields at
        # all, and that is exactly the dead-grid case whose zeros must still be
        # written. Moving this into the loop below would silently reintroduce
        # stale readings.
        target = collected.setdefault(label, {})
        for field, suffix in fields:
            value = phase.get(field)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                target[suffix] = float(value)

    load_info = raw.get("pcs_load_info")
    if isinstance(load_info, list):
        phase_names = ("a", "b", "c")
        for idx, phase in enumerate(load_info[:3]):
            if isinstance(phase, dict):
                _collect(
                    phase_names[idx],
                    phase,
                    (
                        ("vol", "voltage_v"),
                        ("amp", "current_a"),
                        ("pwr", "active_power_w"),
                    ),
                )

    for phase_key, label in (
        ("pcs_a_phase", "a"),
        ("pcs_b_phase", "b"),
        ("pcs_c_phase", "c"),
    ):
        phase = raw.get(phase_key)
        if isinstance(phase, dict):
            _collect(
                label,
                phase,
                (
                    ("vol", "voltage_v"),
                    ("amp", "current_a"),
                    ("act_pwr", "active_power_w"),
                    ("react_pwr", "reactive_power_var"),
                    ("apparent_pwr", "apparent_power_va"),
                ),
            )

    # Zero-fill only what no container reported. Reactive and apparent power
    # exist solely in pcs_a/b/c_phase, so they are filled only for a phase that
    # container described.
    for label, values in collected.items():
        for suffix in ("voltage_v", "current_a", "active_power_w"):
            result[f"grid_phase_{label}_{suffix}"] = values.get(suffix, 0.0)
        if isinstance(raw.get(f"pcs_{label}_phase"), dict):
            for suffix in ("reactive_power_var", "apparent_power_va"):
                result[f"grid_phase_{label}_{suffix}"] = values.get(suffix, 0.0)

    # PCS voltage can remain live during islanded backup. Only the explicit
    # EMS change report determines the grid connection state.

    return result


def remap_bp_keys(
    raw: dict[str, Any],
    bp_sn_to_index: dict[str, int],
    device_sn: str,
) -> dict[str, Any]:
    """Remap battery heartbeat and EMS change keys to sensor keys.

    Args:
        raw: Raw protobuf-decoded dict (mutated: all_packs is popped).
        bp_sn_to_index: Mutable SN-to-pack-index mapping (updated in place).
        device_sn: Device serial number for debug logging.
    """
    result: dict[str, Any] = {}

    # Multi-pack extraction from proto heartbeat (cmd_id=7)
    # Filter out phantom/empty packs using key-presence check:
    # A real battery pack always has at least one core identity key
    # (bp_design_cap, bp_full_cap, bp_sn are always >0/non-empty for real packs).
    # Proto3 MessageToDict omits zero-valued fields, so an EMS module
    # placeholder or wire-default entry produces {} (no identity keys).
    # This replaces the previous numeric non-zero filter that falsely
    # rejected idle packs whose power/SoC happened to be zero (#10).
    all_packs = raw.pop("all_packs", [])
    real_packs = [
        pack
        for pack in all_packs
        if isinstance(pack, dict) and any(key in pack for key in BP_IDENTITY_KEYS)
    ]
    _LOGGER.debug(
        # Four characters, like every other log line here. This one printed
        # the whole serial, and a reporter's 15 minute debug log carried it
        # 2714 times into a public issue (#219).
        "BP heartbeat for %s: %d pack(s) in message, %d real",
        device_log_tag(device_sn),
        len(all_packs),
        len(real_packs),
    )
    for pos, pack_data in enumerate(real_packs[:5], 1):
        # Stable pack numbering via SN. Mid-session the device sends one
        # pack per heartbeat, so positional indexing would assign every pack
        # to pack1; using bp_sn as key gives each physical battery a
        # consistent number across messages.
        #
        # The get-all bundle at connect is the exception and reads the other
        # way: one heartbeat there carries every pack at once, measured on
        # live hardware as "2 pack(s) in message, 2 real". That is also the
        # only moment the map is empty, so on a healthy connect the numbering
        # is settled by this one message rather than accumulated over
        # minutes. Do not read the mid-session behaviour as the general rule -
        # PLAN-076 built a whole mechanism on that misreading.
        sn = pack_data.get("bp_sn", "")
        if sn:
            if sn not in bp_sn_to_index:
                bp_sn_to_index[sn] = len(bp_sn_to_index) + 1
            idx = bp_sn_to_index[sn]
        else:
            # No SN available - fall back to positional index
            idx = pos
        if idx > 5:
            continue
        prefix = f"pack{idx}"
        for proto_key, sensor_suffix in BP_PACK_SENSOR_MAP.items():
            val = pack_data.get(proto_key)
            if val is not None:
                result[f"{prefix}_{sensor_suffix}"] = float(val)
        # Lifetime energy Wh -> kWh. Same zero and placeholder guard as the
        # `_LIFETIME_ENERGY_SENSORS` branch below (F4 of the
        # plan-051-052-energy-guards review): these are `total_increasing`
        # sensors too (const.py), and a fresh restart has nothing in
        # `_device_data` for `_enforce_monotonic` to compare against, so an
        # unguarded zero or placeholder here publishes as a meter reset the
        # same way it did on the EMS-change-report counters.
        for proto_key, sensor_suffix in (
            ("bp_accu_chg_energy", "accu_chg_energy_kwh"),
            ("bp_accu_dsg_energy", "accu_dsg_energy_kwh"),
        ):
            val = pack_data.get(proto_key)
            if (
                isinstance(val, (int, float))
                and val > 0
                and val != ENERGY_TOTAL_PLACEHOLDER_WH
            ):
                result[f"{prefix}_{sensor_suffix}"] = float(val) / 1000.0

    # Try battery key mapping first, then EMS change mapping
    for proto_key, value in raw.items():
        sensor_key = BP_TO_SENSOR.get(proto_key) or EMS_CHANGE_TO_SENSOR.get(proto_key)
        if sensor_key:
            # Energy totals from EMS change report: Wh -> kWh
            if sensor_key in _LIFETIME_ENERGY_SENSORS:
                if (
                    isinstance(value, (int, float))
                    and value > 0
                    and value != ENERGY_TOTAL_PLACEHOLDER_WH
                ):
                    result[sensor_key] = float(value) / 1000.0
            else:
                result[sensor_key] = (
                    float(value) if isinstance(value, (int, float)) else value
                )

    # Apply enum mappings to remapped sensor keys.
    # Map values when present; never inject zero-defaults.
    # EMS change reports only include fields that actually changed,
    # so most updates contain only bp_soc or are empty.
    # Injecting defaults would overwrite correct values from HTTP.
    _apply_enum_mappings(result)

    drop_invalid_percentages(result)

    return result


def remap_ems_param_change_keys(raw: dict[str, Any]) -> dict[str, Any]:
    """Remap an EMS param change report (cmd_id=13) to sensor keys (ADR-011).

    Every field is renamed by the generic proto decoder already (`dev_soc` to
    `ems_app_surplus_pct` among others) and arrives here unmapped, so this
    function's only job is to keep every one of those names flowing into
    device data and the diagnostics key list: breaker rating, peak shaving
    block, mode flags, none of which is an entity today. Narrowing the
    pass-through to the surplus field alone would drop the rest from
    diagnostics, which is the one thing this function must not do.

    `ems_app_surplus_pct` feeds a write path (the backup-reserve pair write
    in number.py), so a value the EMS never populated must not look like a
    real reading. It becomes an explicit `None` rather than being dropped:
    a control's last valid value is what the user's next write would send
    back, and the device has just said it holds none.
    """
    result = dict(raw)
    value = result.get("ems_app_surplus_pct")
    if isinstance(value, (int, float)) and not 0.0 <= value <= 100.0:
        result["ems_app_surplus_pct"] = None
    return result


# --- PowerPulse wallbox (cmd_func 209) ---

# PowerGlow heating rod report (`HRChargingParamReport`, cmd_func 212).
# Only fields with both a name from the message definition and a check against
# the reporter's own session are read. `hr_online_bits`, `hr_error_code`,
# `hr_selfcheck_percent` and `hr_run_flag` stay unread on purpose: they move,
# but nothing observed says what they mean, and a sensor named after a guess
# is worse than no sensor. See PLAN-079. `hr_water_tank_volume` is read since
# #588: it is 1500 in every report of the reporter's download and the app's
# "Anpassen" setting shows 1500 L, so value and unit are both confirmed.
#
# The five readings below become floats and feed sensors. The mode, the run
# state and the rod's own serial are read for the PowerGlow controls
# (PLAN-190): a write must address the rod by its serial, and a switch or
# select needs the device's state to confirm against. Those three stay as the
# device sends them and have no sensor entity.
HEATING_ROD_TO_SENSOR: dict[str, str] = {
    "hr_temp": "heating_rod_water_temp_c",
    "hr_heating_power": "heating_rod_power_w",
    "hr_target_temp": "heating_rod_target_temp_c",
    "hr_target_power": "heating_rod_target_power_w",
    "hr_water_tank_volume": "heating_rod_tank_volume_l",
}

# Integer state values: `hr_mode` is 0 Solar or 1 Manual, `hr_run_stat` the
# rod's run state as reported.
HEATING_ROD_STATE_KEYS: dict[str, str] = {
    "hr_mode": "heating_rod_mode",
    "hr_run_stat": "heating_rod_run_state",
}
_HEATING_ROD_SN_LENGTH = 16
_HEATING_ROD_MODE_NAMES: dict[int, str] = {0: "solar", 1: "manual"}


def remap_heating_rod_keys(raw: dict[str, Any]) -> dict[str, Any]:
    """Remap a PowerGlow report (cmd_func 212, cmd_id 8).

    The same four readings the Standard Mode quota supplies (plus the tank
    volume in liters, which only this Enhanced Mode report carries), from the report
    the PowerOcean forwards on its real-time stream. The powers are integer
    watts and the temperatures are floats in degrees Celsius, both as sent -
    a reporter capture carries 2159 W drawn against a 2160 W target at 69 of a
    requested 80 degrees, and no scaling reconciles those with the app.

    Three more values ride along for the controls: `heating_rod_mode` and
    `heating_rod_run_state` as the integers the device sends, and
    `heating_rod_sn`, the rod's own 16-character serial, which a write has to
    address. A serial of any other length is dropped. None of the three
    reaches a sensor.

    One derived value rides along for the operating-mode select:
    `heating_rod_operating_mode`, one of "off", "solar" or "manual". The app
    shows one control where the device has two settings, so it is "off" while
    the run state is 0, whatever the mode, and otherwise the mode's name (0
    Solar, 1 Manual). A running rod gets no value when the run state is missing
    or the mode is neither 0 nor 1, so a frame that cannot tell never
    overwrites a known state with a guess.

    An idle rod reports its power as a real zero rather than omitting it, which
    the oneof wrapper on the message preserves. Nothing here is a meter, so no
    key reaches a total_increasing sensor.
    """
    result: dict[str, Any] = {}

    for proto_key, value in raw.items():
        sensor_key = HEATING_ROD_TO_SENSOR.get(proto_key)
        if sensor_key is not None:
            if isinstance(value, (int, float)):
                result[sensor_key] = float(value)
            continue
        state_key = HEATING_ROD_STATE_KEYS.get(proto_key)
        if state_key is not None:
            if isinstance(value, int) and not isinstance(value, bool):
                result[state_key] = value
            continue
        if (
            proto_key == "hr_sn"
            and isinstance(value, str)
            and len(value) == _HEATING_ROD_SN_LENGTH
        ):
            result["heating_rod_sn"] = value

    run_state = result.get("heating_rod_run_state")
    mode = result.get("heating_rod_mode")
    if run_state == 0:
        result["heating_rod_operating_mode"] = "off"
    elif run_state is not None and mode in _HEATING_ROD_MODE_NAMES:
        result["heating_rod_operating_mode"] = _HEATING_ROD_MODE_NAMES[mode]

    return result


# Where the rod's power came from (`HRPowerSourceReport`, cmd_func 212, cmd_id
# 33). Evidence is a reporter download of 2026-10-23 with seven of these
# reports: five carry only the rod's serial, two carry the total (field 2) and
# the shares. The first reads 2=152, 4=116, 5=33, 6=3 while the app showed PV
# 116, battery 33, grid 3 and rod 152. The second reads 2=153, 4=112, 5=41 with
# no field 6, and 112 + 41 = 153.
HEATING_ROD_POWER_SOURCE_TO_SENSOR: dict[str, str] = {
    "hr_power_from_pv": "heating_rod_power_from_pv_w",
    "hr_power_from_battery": "heating_rod_power_from_battery_w",
    "hr_power_from_grid": "heating_rod_power_from_grid_w",
}

# The coordinator's note that a 212/33 carried neither the total nor a share
# (#700). Not a reading: `_resolve_bare_share_report` pops it before the store,
# an entity or diagnostics see it, and decides from accumulated state whether
# it becomes 0 W shares.
HEATING_ROD_BARE_SHARE_REPORT_KEY = "hr_share_report_bare"


def remap_heating_rod_power_source_keys(raw: dict[str, Any]) -> dict[str, Any]:
    """Remap a PowerGlow power report (cmd_func 212, cmd_id 33).

    A report that carries the total (field 2) publishes all three shares as
    float watts. The shares add up to the total, so a share the report leaves
    out beside the total is 0 W, not unknown: the second reporter frame holds
    112 W from PV and 41 W from the battery against a total of 153 W and no
    grid field.

    A report without the total publishes nothing here. The rod sends this
    report on a ~5 s timer whether it heats or not, and at idle every frame is
    the bare serial: all sources at 0 W, the zero-omitting encoder leaving
    every field out. Whether that becomes 0 W shares depends on accumulated
    state, so the coordinator applies it, and only while Heating Rod Power is
    known at 0 W; a bare frame during a run then leaves the shares as they
    were.

    The total itself is not published: the drawn power already comes from
    cmd_id 8 as `heating_rod_power_w`, one reading from one source. The shares
    are instantaneous powers, never meters, so none of them reaches a
    total_increasing sensor.
    """
    if not isinstance(raw.get("hr_total_power"), (int, float)):
        return {}

    result: dict[str, Any] = {}
    for proto_key, sensor_key in HEATING_ROD_POWER_SOURCE_TO_SENSOR.items():
        value = raw.get(proto_key)
        result[sensor_key] = float(value) if isinstance(value, (int, float)) else 0.0
    return result


# --- PowerHeat heat pump on the PowerOcean Plus (211/1 and 96/41, #707) ---

# (sub-message, field) -> key. Each reading was matched to the app on one
# PowerOcean Plus at one moment, with the neighbouring frames agreeing. The
# zones' field 2 is a stored set point that does not match the app and is not
# read; the report's serial and its state fields are not read either.
HEATPUMP_TEMP_FIELDS: tuple[tuple[str, str, str], ...] = (
    ("hp_master", "temp_ambient", "heatpump_outdoor_temp_c"),
    ("hp_master", "temp_inlet", "heatpump_return_temp_c"),
    ("hp_master", "temp_outlet", "heatpump_flow_temp_c"),
    ("sector_a", "temp_curr", "heatpump_zone_a_temp_c"),
    ("sector_b", "temp_curr", "heatpump_zone_b_temp_c"),
    ("sector_dhw", "temp_target", "heatpump_hot_water_target_temp_c"),
    ("sector_dhw", "temp_curr", "heatpump_hot_water_temp_c"),
)
HEATPUMP_TEMP_KEYS: tuple[str, ...] = tuple(key for _, _, key in HEATPUMP_TEMP_FIELDS)
HEATPUMP_POWER_KEY = "heatpump_power_w"
HEATPUMP_KEYS: frozenset[str] = frozenset((*HEATPUMP_TEMP_KEYS, HEATPUMP_POWER_KEY))

# The coordinator's note that a 211/1 report arrived. Not a reading:
# `_apply_data` pops it before the store and restarts the heat pump clock.
HEATPUMP_REPORT_KEY = "heatpump_report_seen"

# Outside this range a temperature is a placeholder, not a reading: a heat
# pump on another PowerOcean model sends -3270.0 for a zone it does not use.
_HEATPUMP_TEMP_MIN_C = -50.0
_HEATPUMP_TEMP_MAX_C = 120.0


def remap_heatpump_keys(raw: dict[str, Any]) -> dict[str, float | None]:
    """Remap a PowerHeat report (cmd_func 211, cmd_id 1).

    The seven temperatures are floats in degC as sent. A field left out of a
    sub-message that is present reads 0.0: the device sends a full report on
    every push and its encoder omits a zero (the outdoor temperature went
    missing for minutes while it sat between 0.2 and 0.3 degC). A sub-message
    that is absent from this full report publishes `None` for its keys, so a
    zone reported before and gone now reads unknown instead of keeping its
    last value. A value outside -50 to 120 degC is published as `None` too.
    The coordinator drops a `None` for a key that never held a value.

    The omitted-zero rule holds only inside a sub-message that carries at
    least one of its temperatures on the wire: one with a switch state alone
    publishes nothing for its keys, and a report without any temperature on
    the wire publishes nothing at all, so it neither reads 0.0 nor restarts
    the heat pump clock.
    """
    sent = {
        sub_name: {f for s, f, _ in HEATPUMP_TEMP_FIELDS if s == sub_name} & sub.keys()
        for sub_name in {s for s, _, _ in HEATPUMP_TEMP_FIELDS}
        if isinstance(sub := raw.get(sub_name), dict)
    }
    if not any(sent.values()):
        return {}
    result: dict[str, float | None] = {}
    for sub_name, field_name, key in HEATPUMP_TEMP_FIELDS:
        sub = raw.get(sub_name)
        if not isinstance(sub, dict):
            result[key] = None
            continue
        if not sent[sub_name]:
            continue
        value = sub.get(field_name, 0.0)
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            continue
        value = float(value)
        if not _HEATPUMP_TEMP_MIN_C <= value <= _HEATPUMP_TEMP_MAX_C:
            result[key] = None
        else:
            result[key] = value
    return result


def remap_heatpump_power(raw: dict[str, Any]) -> dict[str, float]:
    """Remap a PowerHeat power report (cmd_func 96, cmd_id 41).

    `hp_pwr` is the pump's power in W as sent. Present report, absent field
    reads 0.0 (the encoder omits a zero); no report part, nothing.
    """
    energy = raw.get("hp_energy")
    if not isinstance(energy, dict):
        return {}
    value = energy.get("hp_pwr", 0.0)
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return {}
    return {HEATPUMP_POWER_KEY: float(value)}


EV_CHARGING_TO_SENSOR: dict[str, str] = {
    "ev_pwr": "ev_charge_power_w",
    "ev_charging_energy": "ev_session_energy_wh",
    "order_time": "ev_session_duration_s",
    "charging_status": "ev_charge_status",
    "charge_vehicle_id": "ev_vehicle_id",
}

# The charging status arrives as the enum's own name.
_EV_CHARGE_STATUS_MAP: dict[str, str] = {
    "EV_CHG_STS_NONE": "none",
    "EV_CHG_STS_AVAILABLE": "available",
    "EV_CHG_STS_PREPARING": "preparing",
    "EV_CHG_STS_CHARGING": "charging",
    "EV_CHG_STS_SUSPENDED_EVSE": "suspended_charger",
    "EV_CHG_STS_SUSPENDED_EV": "suspended_vehicle",
    "EV_CHG_STS_FINISHING": "finishing",
    "EV_CHG_STS_FAULTED": "faulted",
}

# What the charger reports before a car has been recognized. It is a string
# field, so the placeholder arrives as text rather than as an absent field.
_EV_NO_VEHICLE = "-1"


# The wallbox settings the same report carries (#731), each the read-back of
# one write the app makes (`build_wallbox_param_set_payload`). Integers and
# booleans, never floats: a switch compares them as they are.
_EV_SETTING_KEYS: dict[str, str] = {
    "ev_plug_and_play": "ev_plug_and_play",
    "work_mode": "ev_charge_mode_raw",
    "use_grid_first": "ev_battery_discharge_block",
    "switch_bits": "ev_continuous_charging",
}


def _ev_setting_value(proto_key: str, value: int) -> bool | int:
    """Type one wallbox setting: the mode stays a number, the rest on/off.

    Continuous charging is bit 0 of the switch bits; no other bit was ever
    seen set on this wallbox, and none of them is this switch.
    """
    if proto_key == "work_mode":
        return value
    if proto_key == "switch_bits":
        return bool(value & 1)
    return value != 0


def remap_ev_charging_keys(raw: dict[str, Any]) -> dict[str, Any]:
    """Remap a PowerPulse charging report (cmd_func 209, cmd_id 8).

    The frame describes one charging session, not a lifetime total: when a new
    session opens, power, energy, duration and the timestamps reset together.
    Nothing here is therefore a meter, and no key is fed to a total_increasing
    sensor.
    """
    result: dict[str, Any] = {}

    for proto_key, value in raw.items():
        if proto_key == "ev_sn":
            if isinstance(value, str) and value:
                result["ev_charger_sn"] = value
            continue
        setting_key = _EV_SETTING_KEYS.get(proto_key)
        if setting_key is not None:
            if type(value) is int:
                result[setting_key] = _ev_setting_value(proto_key, value)
            continue
        sensor_key = EV_CHARGING_TO_SENSOR.get(proto_key)
        if sensor_key is None:
            continue
        if sensor_key == "ev_charge_status":
            mapped = _EV_CHARGE_STATUS_MAP.get(str(value))
            # An unknown state would crash the enum sensor with "not in list
            # of options", so it is dropped rather than passed through. The
            # last known status therefore stays in place for every later
            # reader of it.
            if mapped is not None:
                result[sensor_key] = mapped
            continue
        if sensor_key == "ev_vehicle_id":
            text = str(value)
            result[sensor_key] = None if text == _EV_NO_VEHICLE else text
            continue
        result[sensor_key] = float(value) if isinstance(value, (int, float)) else value

    return result


def remap_ems_state_keys(raw: dict[str, Any]) -> dict[str, Any]:
    """Remap an EMS state report (cmd_id=17) to sensor keys.

    Deliberately narrower than `remap_bp_keys`: only the fields listed in
    `EMS_STATE_TO_SENSOR` are surfaced, everything else in the frame is
    dropped. See the note on that table for why.
    """
    result: dict[str, Any] = {}

    for proto_key, value in raw.items():
        sensor_key = EMS_STATE_TO_SENSOR.get(proto_key)
        if sensor_key is None:
            continue
        result[sensor_key] = float(value) if isinstance(value, (int, float)) else value

    _apply_enum_mappings(result)

    return result


# The device's own numbering of a schedule slot, 1-based. A unit numbers its
# slots itself and does not count from 1: indices up to 18 were seen on a
# PowerOcean Plus (#714 debug log), and a limit of 32 was tested by the
# reporter. Nothing here assumes how many slots exist - the cap below only
# stops a malformed list from producing keys without end.
SCHEDULE_MAX_INDEX = 32

# Minutes in a day. A window edge is minutes since local midnight, so 1440 is
# the last value that can mean anything (midnight at the end of the day).
_MINUTES_PER_DAY = 24 * 60

# Every key one reported schedule produces, so an index that disappears from
# the list can be retracted in full rather than left standing on its last
# reading.
_SCHEDULE_KEY_SUFFIXES: tuple[str, ...] = (
    "enabled",
    "running",
    "power_w",
    "window",
    "type",
    "time_mode",
    "time_param",
    "time_table",
)


def _decode_time_table(value: Any) -> int | None:
    """Read the packed window block as the single varint it holds.

    The block is length-delimited on the wire and declared `bytes`, so
    `MessageToDict` hands it over base64-encoded in a `str`, and that is the
    only form this ever sees: the decode path has no branch that yields the
    raw bytes. Anything else is refused. Four bytes, one varint, verified on
    every frame of the reporter capture on #328 that carries the field.

    Anything that is not a terminated varint returns None rather than a
    partial number: this is the one field whose encoding was read off a single
    sample, and half of a window is worse than no window.
    """
    if not isinstance(value, str):
        return None
    try:
        raw = b64decode(value, validate=True)
    except Exception:
        return None

    result = 0
    for position, byte in enumerate(raw):
        result |= (byte & 0x7F) << (7 * position)
        if not byte & 0x80:
            if position != len(raw) - 1:
                # Trailing bytes after a terminated varint mean the block is
                # not what this reading assumes it is.
                return None
            if position and not byte:
                # A final group of zero bits pads the varint without adding to
                # it. The number would read the same, but the write path echoes
                # this field back to the device by re-encoding it, and the
                # encoder emits the short form - so a padded block would go
                # back to the device shorter than it arrived. No captured frame
                # carries one, so refusing costs nothing that has been seen,
                # and refusing means the slot's write asks to be retried rather
                # than resending a block the device did not send.
                return None
            return result
    return None


def _format_window(time_table: int | None) -> str | None:
    """Render the window as `HH:MM-HH:MM`, or None when it cannot be read.

    The varint splits as `start | end << 16`, both minutes since local
    midnight. The reporter capture on #328 carries 80610480, which is 1200 and
    1230: a window from 20:00 to 20:30. The start half is anchored - the task
    began running between two reads bracketing 20:00 local - while the end
    half rests on the split rather than on a window that was watched closing.
    The end may also be 1440, rendered `24:00` for a window that runs to
    midnight: the schedule on #714 reads 22:30 to 24:00 in the app and carries
    1350 | 1440 << 16. That is the only place 1440 is allowed.
    """
    if time_table is None:
        return None
    start = time_table & 0xFFFF
    end = (time_table >> 16) & 0xFFFF
    if start == 0 and end == 0:
        # Both halves zero is an unset block, not a window from midnight to
        # midnight. A window of zero length is not something the app offers,
        # no capture holds one, and rendering it would put a real-looking
        # `00:00-00:00` on the entity. Zero and unset are kept apart
        # everywhere else on this message, and they are kept apart here.
        return None
    if start >= _MINUTES_PER_DAY or end > _MINUTES_PER_DAY:
        # A start runs 0 to 1439, an end 0 to 1440. The 1440 is seen only as an
        # end ("until midnight", the #714 capture, shown as 22:30-24:00 in the
        # app); no capture shows it as a start, and anything beyond it is not a
        # minute of the day. The whole window is refused, as it is for any
        # other half that cannot be read.
        return None
    return f"{start // 60:02d}:{start % 60:02d}-{end // 60:02d}:{end % 60:02d}"


# The wallbox charging schedule (209/2) is published as one list, not one key
# per task: the device sends the whole list in one message, and a list that is
# replaced as a whole retracts a deleted task without index tracking.
EV_TASK_LIST_KEY = "ev_scheduled_tasks"

# Low nibble of `time_mode`. Only the two values seen against the app are
# named; anything else is published as None rather than guessed.
_EV_TASK_REPEAT = {1: "daily", 2: "weekly"}

# `time_param` of a weekly task: bit 0 is Monday, bit 6 Sunday. One sample
# (#731): 9 with Monday and Thursday selected in the app.
_WEEKDAYS: tuple[str, ...] = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def _ev_task_entry(task: dict[str, Any]) -> dict[str, Any]:
    """One wallbox schedule task as the list sensor shows it."""
    time_mode = task.get("time_mode")
    repeat = (
        _EV_TASK_REPEAT.get(time_mode & 0x0F) if isinstance(time_mode, int) else None
    )
    weekdays: list[str] = []
    time_param = task.get("time_param")
    if repeat == "weekly" and isinstance(time_param, int):
        weekdays = [
            name for bit, name in enumerate(_WEEKDAYS) if time_param & (1 << bit)
        ]
    current = task.get("param")
    return {
        "task": task.get("task_index"),
        # A proto bool that is false is not serialised, so absent means off.
        "enabled": bool(task.get("is_enable", False)),
        "current_a": current if isinstance(current, int) else None,
        "window": _format_window(_decode_time_table(task.get("time_table"))),
        "repeat": repeat,
        "weekdays": weekdays,
    }


def remap_ev_timer_task_keys(raw: dict[str, Any]) -> dict[str, Any]:
    """Remap a PowerPulse charging schedule report (cmd_func 209, cmd_id 2).

    Returns `{EV_TASK_LIST_KEY: [entry, ...]}` in the order the device sends
    the tasks. A report naming the wallbox but carrying no task is an empty
    schedule and yields `[]`; a report with neither yields nothing.
    """
    tasks = raw.get("ev_time_task_cfg")
    if not isinstance(tasks, list):
        if raw.get("ev_sn") is None:
            return {}
        tasks = []
    entries = [task for task in tasks if isinstance(task, dict)]
    # Private (not shown by the list sensor): the task type per index, which
    # decides whether a task gets an on/off switch, and the wallbox the list
    # belongs to (#789). Every list replaces both: a list without a valid
    # owner sets the owner to None, so no earlier wallbox's serial is paired
    # with these tasks. An index that is not an int >= 1 gets no type; one
    # that appears twice gets None, so neither copy is switchable.
    indexes = [task.get("task_index") for task in entries]
    types: dict[int, Any] = {}
    for task, index in zip(entries, indexes, strict=True):
        if type(index) is int and index >= 1:
            types[index] = task.get("type") if indexes.count(index) == 1 else None
    ev_sn = raw.get("ev_sn")
    return {
        EV_TASK_LIST_KEY: [_ev_task_entry(task) for task in entries],
        EV_TASK_TYPES_KEY: types,
        EV_TASK_SN_KEY: ev_sn if isinstance(ev_sn, str) and len(ev_sn) == 16 else None,
    }


# Private keys of the 209/2 report (#789), see `remap_ev_timer_task_keys`.
EV_TASK_TYPES_KEY = "_ev_task_types"
EV_TASK_SN_KEY = "_ev_task_sn"

# The only task type on record (a charging window with a current); every
# other type gets no switch and its write is refused.
EV_TASK_TYPE_SWITCHABLE = 1


def ev_task_switchable_entry(
    data: dict[str, Any], task_index: object, owner_sn: object
) -> dict[str, Any] | None:
    """Return task `task_index`'s list entry when it may be switched, else None.

    Switchable (#789): the last list belongs to `owner_sn` (the PowerOcean's
    current wallbox, a 16-character serial) and carries the index exactly
    once, as an int >= 1, as a type 1 charging window. One rule for the
    switch's discovery, state and availability, the write and its
    confirmation.
    """
    if type(task_index) is not int or task_index < 1:
        return None
    if not isinstance(owner_sn, str) or len(owner_sn) != 16:
        return None
    if data.get(EV_TASK_SN_KEY) != owner_sn:
        return None
    types = data.get(EV_TASK_TYPES_KEY)
    if not isinstance(types, dict) or types.get(task_index) != EV_TASK_TYPE_SWITCHABLE:
        return None
    tasks = data.get(EV_TASK_LIST_KEY)
    if not isinstance(tasks, list):
        return None
    return next(
        (t for t in tasks if isinstance(t, dict) and t.get("task") == task_index),
        None,
    )


def ev_task_write_refusal(
    data: dict[str, Any], task_index: int, enable: bool, owner_sn: object
) -> Literal["missing", "unchanged"] | None:
    """Return why switching wallbox schedule task `task_index` must not be sent.

    `missing`: the task is not switchable (`ev_task_switchable_entry`): no
    list yet, a list of another or of no wallbox, the task absent, duplicated
    or not a type 1 window. `unchanged`: the list already reports the target
    state, so there is nothing to send. None: send.
    """
    entry = ev_task_switchable_entry(data, task_index, owner_sn)
    if entry is None:
        return "missing"
    if entry.get("enabled") is enable:
        return "unchanged"
    return None


def remap_timer_task_keys(
    raw: dict[str, Any], known_indices: set[int]
) -> dict[str, Any]:
    """Remap the scheduled-task list (cmd_func 96, cmd_id 10) to schedule keys.

    The message carries the device's whole task list, so a frame that carries
    it carries every task, and a task that is gone is simply not mentioned.
    `known_indices` is the caller's record of which slots have been reported
    before; an index that drops out of the list has all of its keys published
    as None, because nothing else would ever retract them and the readings
    would go on describing a schedule the device no longer holds.

    Absence is a value on this message, not a gap. A bool that is false is not
    serialised, so a task reported without field 4 is disarmed - that is how
    both sides of the wire express it, and reading the missing field as
    "unknown" would show a disarmed schedule as one whose state is on its way.
    The same holds for field 5, the device's own "running now". The numbers are
    the other way round: an absent power or window is published as None, since
    no capture holds a task without them and a stale number is worse than an
    empty one.

    Four of the keys have a reading behind them. `type`, `time_mode`,
    `time_param` and `time_table` do not: they are the parts of the task whose
    encoding is only partly resolved, and any write against this slot has to
    hand them back exactly as they were reported rather than compose them.
    """
    tasks = raw.get("time_task_cfg")
    if not isinstance(tasks, list):
        tasks = []

    result: dict[str, Any] = {}
    reported: set[int] = set()

    for task in tasks:
        if not isinstance(task, dict):
            continue
        index = task.get("task_index")
        if not isinstance(index, int) or isinstance(index, bool):
            continue
        if index < 1 or index > SCHEDULE_MAX_INDEX:
            _LOGGER.debug(
                "PowerOcean schedule list carries index %s, outside 1 to %s",
                index,
                SCHEDULE_MAX_INDEX,
            )
            continue
        if index in reported:
            _LOGGER.debug(
                "PowerOcean schedule list carries index %s twice, "
                "reporting the last of them",
                index,
            )
        reported.add(index)

        prefix = f"schedule_{index}_"
        result[f"{prefix}enabled"] = bool(task.get("is_enable", False))
        result[f"{prefix}running"] = bool(task.get("is_effect", False))

        power = task.get("sys_chg_dsg_pwr")
        result[f"{prefix}power_w"] = (
            power if isinstance(power, int) and not isinstance(power, bool) else None
        )

        time_table = _decode_time_table(task.get("time_table"))
        result[f"{prefix}time_table"] = time_table
        result[f"{prefix}window"] = _format_window(time_table)

        for proto_key, suffix in (
            ("type", "type"),
            ("time_mode", "time_mode"),
            ("time_param", "time_param"),
        ):
            value = task.get(proto_key)
            result[f"{prefix}{suffix}"] = (
                value
                if isinstance(value, int) and not isinstance(value, bool)
                else None
            )

    for index in sorted(known_indices - reported):
        for suffix in _SCHEDULE_KEY_SUFFIXES:
            result[f"schedule_{index}_{suffix}"] = None

    known_indices.clear()
    known_indices.update(reported)

    return result


# Every key one reported feed-to-grid schedule produces, mirroring
# `_SCHEDULE_KEY_SUFFIXES` above so an index that disappears from the list can
# be retracted in full - nothing else would ever clear these keys either.
_TOU_TASK_KEY_SUFFIXES: tuple[str, ...] = (
    "enabled",
    "running",
    "power_w",
    "window",
    "type",
    "time_mode",
    "time_param",
    "time_table",
)


def _format_windows(values: list[int] | None) -> str | None:
    """Render up to two packed windows as `HH:MM-HH:MM, HH:MM-HH:MM`.

    Each entry uses the same `_format_window` as the single-window family -
    the reporter capture on #381 shows the identical `start | end << 16`
    split, verified byte for byte against the frames that carry it. Any entry
    that cannot be read, or an empty list, refuses the whole string: half of a
    schedule is worse than none, the same rule the single-window renderer
    already applies to itself.
    """
    if not values:
        return None
    rendered: list[str] = []
    for value in values:
        window = _format_window(value)
        if window is None:
            return None
        rendered.append(window)
    return ", ".join(rendered)


def remap_tou_task_keys(raw: dict[str, Any], known_indices: set[int]) -> dict[str, Any]:
    """Remap the feed-to-grid schedule list (cmd_func 96, cmd_id 14).

    Same list-and-retract shape as `remap_timer_task_keys` above, on the
    device's second task list. `tou_task_cfg` carries the feed-to-grid tasks;
    `pou_task_cfg` is declared on the message and never populated in any
    capture held here, so nothing here reads it. `known_indices` is a second,
    independent set from the timer family's own - the two lists have
    independent index spaces (the reporter capture on #381 carries feed
    indices 2, 3 and 4), and the `feed_schedule_` prefix keeps their published
    keys apart from `schedule_` the same way the two index sets keep the
    retraction bookkeeping apart.

    A bool not serialised is a False the device chose to express that way,
    not a value that has not arrived yet - `is_enable` and `is_effect` are
    read as False when missing for exactly that reason, mirroring the timer
    family. The window, power and echoed fields follow the opposite rule:
    none of them has ever been observed missing on a reported task, so a
    number that is absent publishes as None rather than a stale reading.
    """
    tasks = raw.get("tou_task_cfg")
    if not isinstance(tasks, list):
        tasks = []

    result: dict[str, Any] = {}
    reported: set[int] = set()

    for task in tasks:
        if not isinstance(task, dict):
            continue
        index = task.get("task_index")
        if not isinstance(index, int) or isinstance(index, bool):
            continue
        if index < 1 or index > SCHEDULE_MAX_INDEX:
            _LOGGER.debug(
                "PowerOcean feed schedule list carries index %s, outside 1 to %s",
                index,
                SCHEDULE_MAX_INDEX,
            )
            continue
        if index in reported:
            _LOGGER.debug(
                "PowerOcean feed schedule list carries index %s twice, "
                "reporting the last of them",
                index,
            )
        reported.add(index)

        prefix = f"feed_schedule_{index}_"
        result[f"{prefix}enabled"] = bool(task.get("is_enable", False))
        result[f"{prefix}running"] = bool(task.get("is_effect", False))

        power = task.get("sys_meter_dsg_pwr")
        result[f"{prefix}power_w"] = (
            power if isinstance(power, int) and not isinstance(power, bool) else None
        )

        sub_info = task.get("tou_sub_info")
        sub_info = sub_info if isinstance(sub_info, dict) else {}

        time_table = sub_info.get("time_table")
        if isinstance(time_table, list) and all(
            isinstance(value, int) and not isinstance(value, bool)
            for value in time_table
        ):
            result[f"{prefix}time_table"] = time_table
        else:
            time_table = None
            result[f"{prefix}time_table"] = None
        result[f"{prefix}window"] = _format_windows(time_table)

        type_value = task.get("type")
        result[f"{prefix}type"] = (
            type_value
            if isinstance(type_value, int) and not isinstance(type_value, bool)
            else None
        )

        for proto_key in ("time_mode", "time_param"):
            value = sub_info.get(proto_key)
            result[f"{prefix}{proto_key}"] = (
                value
                if isinstance(value, int) and not isinstance(value, bool)
                else None
            )

    for index in sorted(known_indices - reported):
        for suffix in _TOU_TASK_KEY_SUFFIXES:
            result[f"feed_schedule_{index}_{suffix}"] = None

    known_indices.clear()
    known_indices.update(reported)

    return result
