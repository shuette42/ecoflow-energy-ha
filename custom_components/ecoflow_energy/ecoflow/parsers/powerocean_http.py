"""PowerOcean HTTP Quota API response parser.

Parses the response from GET /iot-open/sign/device/quota/all into
flat sensor keys matching POWEROCEAN_SENSORS in const.py.

The /quota/all response contains 300+ keys including:
- Top-level power values: mpptPwr, sysLoadPwr, bpPwr, sysGridPwr, bpSoc
- Nested battery packs: bp_addr.{sn}.bpCycles, bp_addr.{sn}.bpSoh, ...
- EMS data: emsBpAliveNum, ems_change_report.*, energy_stream.*
- PV data: mpptHeartBeat[].mpptPv[]

Reference: EcoFlow IoT Developer Platform - PowerOcean section.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from . import _safe_float

_LOGGER = logging.getLogger(__name__)

# --- State value mappings (numeric -> enum string) ---

_CHG_DSG_STATE_MAP: dict[int, str] = {
    0: "standby",
    1: "charging",
    2: "discharging",
}

_GRID_STATUS_MAP: dict[int, str] = {
    0: "ok",
    1: "not_detected",
}

_PCS_RUN_STATE_MAP: dict[str, str] = {
    "RUNSTA_STANDBY": "standby",
    "RUNSTA_RUN": "running",
    "RUNSTA_STOP": "stopped",
}

_WORK_MODE_MAP: dict[str, str] = {
    "WORKMODE_SELFUSE": "self_use",
    "WORKMODE_TOU": "time_of_use",
    "WORKMODE_BACKUP": "backup",
    "WORKMODE_DBG": "debug",
    "WORKMODE_AC_MAKEUP": "ac_makeup",
    "WORKMODE_DRM_MODE": "drm",
    "WORKMODE_REMOTE_SCHED": "remote_schedule",
    "WORKMODE_STANDBY_MODE": "standby",
    "WORKMODE_SOC_CALIB": "soc_calibration",
    "WORKMODE_TIMER_MODE": "timer",
    "WORKMODE_FCR_MODE": "fcr",
    "WORKMODE_THIRD_MODE": "third_party",
    "WORKMODE_AI_SCHEDULE": "ai_schedule",
    "WORKMODE_KRAKEN": "kraken",
}

# Integer-keyed variants for Proto path (proto sends int, HTTP sends string)
_WORK_MODE_INT_MAP: dict[int, str] = {
    0: "self_use",
    1: "time_of_use",
    2: "backup",
    3: "debug",
    4: "ac_makeup",
    5: "drm",
    6: "remote_schedule",
    7: "standby",
    8: "soc_calibration",
    9: "timer",
    10: "fcr",
    11: "third_party",
    12: "ai_schedule",
    13: "kraken",
}

_PCS_RUN_STATE_INT_MAP: dict[int, str] = {
    0: "standby",
    1: "running",
    2: "stopped",
}

_FEED_MODE_MAP: dict[int, str] = {
    0: "off",
    1: "no_limit",
    2: "zero",
    3: "limit",
}

# What the EMS is doing right now (`ems_work_state`). One table for every
# device that reports it: the Ocean 2 sends the same wire values with the same
# meaning (parsers/ocean2_proto.py imports this, it does not restate it).
EMS_WORK_STATES: dict[int, str] = {
    0: "none",
    1: "init",
    2: "idle",
    3: "startup_ext_bp",
    4: "startup_inner_bp",
    5: "startup_pv",
    6: "startup_grid",
    7: "running",
    8: "stop",
    9: "maintain",
}

# How many inverters of a parallel system get their own readings (96/50,
# #436). Every list on record carries two unit rows beside the total row: the
# #347 pair of two J32E and a J329 pair from #328. A third row gets no slot
# rather than a guess. Lives here rather than beside the protobuf mapping so
# the percent keys below can name the per-inverter charge level.
PARALLEL_UNIT_MAX = 2

# Number of battery packs that get pack{n}_* keys and sensors. Six is the
# largest pack count an owner has reported (Discussion 808); no EcoFlow source
# names a maximum. Raise it here only with a capture or an EcoFlow-sourced
# limit. A pack beyond the limit is dropped silently on both routes.
MAX_PACKS = 6

# Sensor keys this parser and its protobuf counterpart publish with unit "%".
# Kept in sync with the "%" entries of POWEROCEAN_SENSORS in const.py.
PERCENT_SENSOR_KEYS: frozenset[str] = frozenset(
    {
        "soc_pct",
        "bp_soh_pct",
        "bp_real_soc_pct",
        "bp_real_soh_pct",
        "bp_down_limit_soc_pct",
        "bp_up_limit_soc_pct",
        "ems_feed_ratio_pct",
        "ems_charge_upper_limit_pct",
        "ems_discharge_lower_limit_pct",
        "ems_keep_soc_pct",
        "ems_backup_ratio_pct",
    }
    | {
        f"pack{index}_{suffix}"
        for index in range(1, MAX_PACKS + 1)
        for suffix in ("soc", "soh", "calendar_soh", "cycle_soh")
    }
    | {f"inverter_{index}_soc_pct" for index in range(1, PARALLEL_UNIT_MAX + 1)}
)


def drop_invalid_percentages(result: dict[str, Any]) -> None:
    """Remove percentage keys whose value falls outside 0-100, in place.

    A percentage outside that range is not a reading at all. The EMS leaves a
    field it never populated at the unsigned wire maximum, so an unavailable
    value arrives as 4294967295 and used to render verbatim as "4294967295 %".

    The value is dropped rather than clamped on purpose: clamping the wire
    maximum to 100 would turn a missing reading into a plausible-looking wrong
    one, which is harder for a user to spot than a gap. Removing the key leaves
    the sensor on its last valid reading instead.
    """
    for key in PERCENT_SENSOR_KEYS.intersection(result):
        value = result[key]
        if isinstance(value, (int, float)) and not 0.0 <= value <= 100.0:
            _LOGGER.debug("Discarding out-of-range percentage %s=%r", key, value)
            del result[key]


# The wire maximum for an unsigned 32-bit energy counter (ADR-010). The EMS
# leaves a field it never populated at this value, the same reason
# PERCENT_SENSOR_KEYS above can arrive at 4294967295.
ENERGY_TOTAL_PLACEHOLDER_WH = 4_294_967_295


def _valid_energy_wh(value: Any) -> float | None:
    """Return the raw Wh reading, or None if it is not a real lifetime total.

    Checked before the /1000 conversion to kWh. These fields only ever grow,
    so the device reports zero when it has nothing to report yet - feeding
    that to a total_increasing sensor next to a restored higher value reads
    as a meter reset and re-counts the standing total. The wire maximum is
    the same unpopulated-field placeholder as the percentage guard above.
    """
    v = _safe_float(value)
    if v is None or v <= 0.0 or v == ENERGY_TOTAL_PLACEHOLDER_WH:
        return None
    return v


def parse_powerocean_http_quota(quota_data: dict) -> dict[str, Any]:
    """Parse a PowerOcean GET /quota/all response into flat sensor keys.

    Args:
        quota_data: The "data" dict from the API response.

    Returns:
        Dict mapping sensor keys to values.
    """
    result: dict[str, Any] = {}

    # --- Top-level power values ---
    _simple = {
        "mpptPwr": "solar_w",
        "sysLoadPwr": "home_w",
        "sysGridPwr": "grid_w",
        "bpPwr": "batt_w",
        "bpSoc": "soc_pct",
    }
    for http_key, sensor_key in _simple.items():
        if http_key in quota_data:
            v = _safe_float(quota_data[http_key])
            if v is not None:
                result[sensor_key] = v

    # --- Derived power values ---
    grid_w = result.get("grid_w")
    if grid_w is not None:
        result["grid_import_power_w"] = grid_w if grid_w > 0.0 else 0.0
        result["grid_export_power_w"] = abs(grid_w) if grid_w < 0.0 else 0.0

    batt_w = result.get("batt_w")
    if batt_w is not None:
        result["batt_charge_power_w"] = batt_w if batt_w > 0.0 else 0.0
        result["batt_discharge_power_w"] = abs(batt_w) if batt_w < 0.0 else 0.0

    # --- EMS data ---
    if "emsBpAliveNum" in quota_data:
        v = _safe_float(quota_data["emsBpAliveNum"])
        if v is not None:
            result["ems_bp_alive_num"] = v

    # --- Optional PowerGlow heating rod (PowerOcean accessory) ---
    # The accessory is exposed through the PowerOcean quota, not its own SN.
    # The value is plain watts and is passed through unscaled: the EcoFlow app
    # renders this reading without arithmetic and switches to kW at 1000, which
    # a deci-watt reading would place at 10000. Neighbouring fields of the same
    # payload are unscaled too (temperature in whole degrees, tank volume in
    # litres). Awaiting a non-zero reading from real hardware to confirm the
    # cloud passes it through unchanged as well.
    #
    # Only the power key is confirmed, by the reporter who has the hardware.
    # The remaining keys are read under every spelling the accessory could use,
    # first match wins, and nothing is written when none of them is present. A
    # spelling that never arrives costs an empty entity that is disabled by
    # default; a spelling guessed wrong costs a release cycle.
    _extract_heating_rod(quota_data, result)

    # --- Battery pack data (first pack found in bp_addr.*) ---
    _extract_battery_pack(quota_data, result)

    # --- Per-pack battery data (all packs → pack{n}_* keys) ---
    result.update(_extract_all_battery_packs(quota_data))

    # --- MPPT per-string (mpptHeartBeat[0].mpptPv[0..3]) ---
    # The ceiling of four matches the proto parser. Ordinary PowerOcean units
    # report two entries and are unaffected; Plus units report more but are
    # currently Enhanced-only, so this path does not see them yet. Keeping both
    # parsers at the same ceiling means the entity set does not depend on which
    # transport delivered the data.
    mppt_hb = quota_data.get("mpptHeartBeat")
    if isinstance(mppt_hb, list) and mppt_hb:
        pvs = mppt_hb[0].get("mpptPv") if isinstance(mppt_hb[0], dict) else None
        if isinstance(pvs, list):
            for i, pv in enumerate(pvs[:4], start=1):
                if isinstance(pv, dict):
                    for field, suffix in [
                        ("pwr", "power_w"),
                        ("vol", "voltage_v"),
                        ("amp", "current_a"),
                    ]:
                        if field in pv:
                            v = _safe_float(pv[field])
                            if v is not None:
                                result[f"mppt_pv{i}_{suffix}"] = v

    # --- Grid phase data (flat keys from GET /quota/all) ---
    _phase_fields = {
        "vol": "voltage_v",
        "actPwr": "active_power_w",
        "amp": "current_a",
        "reactPwr": "reactive_power_var",
        "apparentPwr": "apparent_power_va",
    }
    for phase_key, phase_label in [
        ("pcsAPhase", "a"),
        ("pcsBPhase", "b"),
        ("pcsCPhase", "c"),
    ]:
        for api_field, sensor_suffix in _phase_fields.items():
            flat_key = f"{phase_key}.{api_field}"
            if flat_key in quota_data:
                v = _safe_float(quota_data[flat_key])
                if v is not None:
                    result[f"grid_phase_{phase_label}_{sensor_suffix}"] = v
            else:
                # Fallback: nested dict (from POST /quota or MQTT)
                phase = quota_data.get(phase_key)
                if isinstance(phase, dict) and api_field in phase:
                    v = _safe_float(phase[api_field])
                    if v is not None:
                        result[f"grid_phase_{phase_label}_{sensor_suffix}"] = v

    # --- PV Inverter Power (MPPT → PCS link) ---
    if "pvInvPwr" in quota_data:
        v = _safe_float(quota_data["pvInvPwr"])
        if v is not None:
            result["pv_inverter_power_w"] = v

    # --- Energy stream data (from ems_change_report or energy_stream) ---
    _extract_energy_stream(quota_data, result)

    # --- EMS extended fields (from ems_change_report.*) ---
    _extract_ems_extended(quota_data, result)

    drop_invalid_percentages(result)

    return result


#: Heating rod readings, mapped to the key spellings the accessory may use.
#: The accessory mirrors one of three client-side objects and they disagree on
#: some names, so every candidate is tried in order and the first hit wins.
#: ``targetPower`` and ``targetTemp`` are spelled identically in all three.
_HEATING_ROD_KEYS: dict[str, tuple[str, ...]] = {
    "heating_rod_power_w": ("heatingPower",),
    "heating_rod_water_temp_c": ("curTemp", "currentTemp", "temp"),
    "heating_rod_target_power_w": ("targetPower",),
    "heating_rod_target_temp_c": ("targetTemp",),
}


def _extract_heating_rod(quota_data: dict, result: dict) -> None:
    """Read the PowerGlow heating rod values out of the PowerOcean quota.

    Values are unscaled: watts for power, whole degrees Celsius for
    temperature. The app's own setpoint range is 10 to 80 degrees, which rules
    out tenths, and it renders the power reading without arithmetic.
    """
    for result_key, candidates in _HEATING_ROD_KEYS.items():
        for candidate in candidates:
            quota_key = f"ems_heating_rod.{candidate}"
            if quota_key not in quota_data:
                continue
            value = _safe_float(quota_data[quota_key])
            if value is not None:
                result[result_key] = value
            break


def _extract_battery_pack(quota_data: dict, result: dict) -> None:
    """Extract battery pack data from bp_addr.{sn} nested objects.

    Takes the first real battery pack for single-value sensors.
    Aggregates bp_remain_watth as sum across all real packs.
    """
    real_packs: list[dict] = []
    for key, val in quota_data.items():
        if key.startswith("bp_addr.") and key != "bp_addr.updateTime":
            # API returns bp_addr.{sn} as JSON string, not dict
            if isinstance(val, str):
                try:
                    val = json.loads(val)
                except (json.JSONDecodeError, ValueError):
                    continue
            if isinstance(val, dict) and _is_real_battery_pack(val):
                real_packs.append(val)

    if not real_packs:
        return

    # Use first real pack for single-value sensors
    bp_data = real_packs[0]

    _bp_map = {
        "bpSoh": "bp_soh_pct",
        "bpCycles": "bp_cycles",
        "bpVol": "bp_voltage_v",
        "bpAmp": "bp_current_a",
        "bpMaxCellTemp": "bp_max_cell_temp_c",
        "bpMinCellTemp": "bp_min_cell_temp_c",
        "bpEnvTemp": "bp_env_temp_c",
        "bpMaxMosTemp": "bp_max_mos_temp_c",
        "bpCellMaxVol": "bp_cell_max_vol_mv",
        "bpCellMinVol": "bp_cell_min_vol_mv",
        "bpRealSoc": "bp_real_soc_pct",
        "bpRealSoh": "bp_real_soh_pct",
        "bpDownLimitSoc": "bp_down_limit_soc_pct",
        "bpUpLimitSoc": "bp_up_limit_soc_pct",
    }

    for http_key, sensor_key in _bp_map.items():
        if http_key in bp_data:
            v = _safe_float(bp_data[http_key])
            if v is not None:
                result[sensor_key] = v

    # Aggregate remaining capacity across all real packs
    total_remain = 0.0
    has_remain = False
    for pack in real_packs:
        v = _safe_float(pack.get("bpRemainWatth"))
        if v is not None:
            total_remain += v
            has_remain = True
    if has_remain:
        result["bp_remain_watth"] = total_remain


def _extract_energy_stream(quota_data: dict, result: dict) -> None:
    """Extract energy stream / EMS change report data."""
    # Try ems_change_report prefix
    ems_prefix = "ems_change_report."
    # Numeric EMS fields (non-enum)
    _ems_numeric = {
        "bpOnlineSum": "bp_online_sum",
        "pcsPfValue": "pcs_power_factor",
        "emsFeedPwr": "ems_feed_power_limit_w",
        "emsFeedRatio": "ems_feed_ratio_pct",
    }
    for http_key, sensor_key in _ems_numeric.items():
        full_key = ems_prefix + http_key
        if full_key in quota_data:
            v = quota_data[full_key]
            if isinstance(v, (int, float)):
                result[sensor_key] = v
            else:
                fv = _safe_float(v)
                if fv is not None:
                    result[sensor_key] = fv

    # Enum EMS fields (numeric -> string)
    _ems_enum_int: dict[str, tuple[str, dict[int, str]]] = {
        "emsFeedMode": ("ems_feed_mode", _FEED_MODE_MAP),
        "bpChgDsgSta": ("batt_charge_discharge_state", _CHG_DSG_STATE_MAP),
    }
    for http_key, (sensor_key, mapping) in _ems_enum_int.items():
        full_key = ems_prefix + http_key
        if full_key in quota_data:
            v = quota_data[full_key]
            iv = int(v) if isinstance(v, (int, float)) else None
            if iv is not None and iv in mapping:
                result[sensor_key] = mapping[iv]

    # Explicit EMS grid connection state, not voltage on the backup output.
    if ems_prefix + "sysGridSta" in quota_data:
        raw_grid = quota_data[ems_prefix + "sysGridSta"]
        result["grid_status"] = (
            _GRID_STATUS_MAP.get(raw_grid) if type(raw_grid) is int else None
        )

    # Enum EMS fields (string -> string)
    _ems_enum_str: dict[str, tuple[str, dict[str, str]]] = {
        "emsWordMode": ("ems_work_mode", _WORK_MODE_MAP),
        "pcsRunSta": ("pcs_run_state", _PCS_RUN_STATE_MAP),
    }
    for http_key, (sensor_key, str_mapping) in _ems_enum_str.items():
        full_key = ems_prefix + http_key
        if full_key in quota_data:
            raw = quota_data[full_key]
            result[sensor_key] = str_mapping.get(str(raw), str(raw))

    # Energy totals from energy_stream if available
    _energy_keys = {
        "energy_stream.solarTotalEnergy": "solar_energy_kwh",
        "energy_stream.homeTotalEnergy": "home_energy_kwh",
        "energy_stream.gridInTotalEnergy": "grid_import_energy_kwh",
        "energy_stream.gridOutTotalEnergy": "grid_export_energy_kwh",
        "energy_stream.bpChgTotalEnergy": "batt_charge_energy_kwh",
        "energy_stream.bpDsgTotalEnergy": "batt_discharge_energy_kwh",
    }
    for http_key, sensor_key in _energy_keys.items():
        if http_key in quota_data:
            v = _valid_energy_wh(quota_data[http_key])
            if v is not None:
                # API returns Wh, sensors expect kWh
                result[sensor_key] = v / 1000.0

    # Also check top-level energy totals (from POST /quota response)
    _top_energy = {
        "mpptTotalEnergy": "solar_energy_kwh",
        "sysTotalLoadEnergy": "home_energy_kwh",
        "bpTotalChgEnergy": "batt_charge_energy_kwh",
        "bpTotalDsgEnergy": "batt_discharge_energy_kwh",
        "sysTotalGridEnergy": "grid_import_energy_kwh",
    }
    for http_key, sensor_key in _top_energy.items():
        if http_key in quota_data and sensor_key not in result:
            v = _valid_energy_wh(quota_data[http_key])
            if v is not None:
                result[sensor_key] = v / 1000.0

    # ems_change_report energy totals (GET /quota/all flattened keys)
    _ems_energy = {
        "ems_change_report.bpTotalChgEnergy": "batt_charge_energy_kwh",
        "ems_change_report.bpTotalDsgEnergy": "batt_discharge_energy_kwh",
    }
    for http_key, sensor_key in _ems_energy.items():
        if http_key in quota_data and sensor_key not in result:
            v = _valid_energy_wh(quota_data[http_key])
            if v is not None:
                result[sensor_key] = v / 1000.0

    # Grid frequency from PCS
    if "pcs_change_report.gridFreq" in quota_data:
        v = _safe_float(quota_data["pcs_change_report.gridFreq"])
        if v is not None:
            result["pcs_ac_freq_hz"] = v


def _is_real_battery_pack(bp_dict: dict) -> bool:
    """Check if a bp_addr dict represents a real battery pack.

    The EcoFlow API may return a phantom/empty entry (e.g. the EMS module)
    before real battery packs.  A real pack always has at least one core
    battery field with a non-None value.
    """
    _BATTERY_INDICATORS = ("bpSoc", "bpPwr", "bpSoh", "bpCycles", "bpVol")
    return any(bp_dict.get(k) is not None for k in _BATTERY_INDICATORS)


def _extract_all_battery_packs(quota_data: dict) -> dict[str, Any]:
    """Extract per-pack battery data from all bp_addr.{SN} keys.

    Maps each pack to pack{n}_* sensor keys (n = 1..MAX_PACKS).
    Existing bp_* sensors are NOT affected - this produces separate keys.
    Phantom/empty entries (no core battery fields) are skipped so that
    numbering starts at 1 for the first real battery pack.
    """
    result: dict[str, Any] = {}

    pack_num = 0
    # Sort the bp_addr.{sn} keys so pack numbering is deterministic
    # regardless of dict insertion order in the API response.
    pack_keys = sorted(
        k for k in quota_data if k.startswith("bp_addr.") and k != "bp_addr.updateTime"
    )
    for key in pack_keys:
        val = quota_data[key]

        if isinstance(val, str):
            try:
                val = json.loads(val)
            except (json.JSONDecodeError, TypeError):
                continue

        if not isinstance(val, dict):
            continue

        # Skip phantom/empty packs (e.g. EMS module entry)
        if not _is_real_battery_pack(val):
            continue

        pack_num += 1
        if pack_num > MAX_PACKS:
            break

        prefix = f"pack{pack_num}"

        # Core + diagnostic fields (no scaling needed - verified from probe data)
        _field_map = {
            "bpSoc": f"{prefix}_soc",
            "bpPwr": f"{prefix}_power_w",
            "bpSoh": f"{prefix}_soh",
            "bpCycles": f"{prefix}_cycles",
            "bpVol": f"{prefix}_voltage_v",
            "bpAmp": f"{prefix}_current_a",
            "bpRemainWatth": f"{prefix}_remain_watth",
            "bpMaxCellTemp": f"{prefix}_max_cell_temp_c",
            "bpMinCellTemp": f"{prefix}_min_cell_temp_c",
            "bpEnvTemp": f"{prefix}_env_temp_c",
            "bpCalendarSoh": f"{prefix}_calendar_soh",
            "bpCycleSoh": f"{prefix}_cycle_soh",
            "bpMaxMosTemp": f"{prefix}_max_mos_temp_c",
            "bpHvMosTemp": f"{prefix}_hv_mos_temp_c",
            "bpLvMosTemp": f"{prefix}_lv_mos_temp_c",
            "bpBusVol": f"{prefix}_bus_voltage_v",
            "bpPtcTemp": f"{prefix}_ptc_temp_c",
            "bpCellMaxVol": f"{prefix}_cell_max_vol_mv",
            "bpCellMinVol": f"{prefix}_cell_min_vol_mv",
            "bpDesignCap": f"{prefix}_design_cap_mah",
            "bpFullCap": f"{prefix}_full_cap_mah",
            "bpErrCode": f"{prefix}_error_code",
        }

        for api_key, sensor_key in _field_map.items():
            val_field = val.get(api_key)
            if val_field is not None:
                fv = _safe_float(val_field)
                if fv is not None:
                    result[sensor_key] = fv

        # Lifetime energy: Wh -> kWh (divide by 1000)
        for api_key, sensor_key in (
            ("bpAccuChgEnergy", f"{prefix}_accu_chg_energy_kwh"),
            ("bpAccuDsgEnergy", f"{prefix}_accu_dsg_energy_kwh"),
        ):
            val_field = val.get(api_key)
            if val_field is not None:
                fv = _safe_float(val_field)
                if fv is not None:
                    result[sensor_key] = fv / 1000.0

    return result


def _extract_ems_extended(quota_data: dict, result: dict) -> None:
    """Extract additional EMS/system fields from ems_change_report.* keys."""
    ems_prefix = "ems_change_report."

    _ems_extended = {
        "sysBatChgUpLimit": "ems_charge_upper_limit_pct",
        "sysBatDsgDownLimit": "ems_discharge_lower_limit_pct",
        "emsKeepSoc": "ems_keep_soc_pct",
        "sysBatBackupRatio": "ems_backup_ratio_pct",
        "mppt1FaultCode": "mppt1_fault_code",
        "mppt2FaultCode": "mppt2_fault_code",
        "pcsAcErrCode": "pcs_ac_error_code",
        "pcsDcErrCode": "pcs_dc_error_code",
        "pcsAcWarningCode": "pcs_ac_warning_code",
        "emsCtrlLedBright": "ems_led_brightness",
    }
    for api_key, sensor_key in _ems_extended.items():
        full_key = ems_prefix + api_key
        if full_key in quota_data:
            fv = _safe_float(quota_data[full_key])
            if fv is not None:
                result[sensor_key] = fv

    # Connectivity fields: 0 = connected (OK), non-zero = disconnected/error.
    # wifi_sta_stat/eth_wan_stat: 0 when interface is up (verified via live probe).
    # iot_4g_sta (sint32): 1 = connected per observed portal behavior,
    #   but 0 = connected for wifi/eth (different semantics per interface).
    _CONN_WIFI_ETH = ("wifiStaStat", "ethWanStat")
    for api_key, sensor_key in (
        ("wifiStaStat", "wifi_status"),
        ("ethWanStat", "ethernet_status"),
        ("iot4gSta", "cellular_status"),
    ):
        full_key = ems_prefix + api_key
        if full_key in quota_data:
            fv = _safe_float(quota_data[full_key])
            if fv is not None:
                iv = int(fv)
                if api_key in _CONN_WIFI_ETH:
                    # WiFi/Ethernet: 0 = connected, non-zero = disconnected
                    result[sensor_key] = "connected" if iv == 0 else "disconnected"
                else:
                    # 4G: 1 = connected per observed portal behavior
                    result[sensor_key] = "connected" if iv == 1 else "disconnected"

    # Work state enum (numeric -> string)
    ems_ws_key = ems_prefix + "emsWorkState"
    if ems_ws_key in quota_data:
        fv = _safe_float(quota_data[ems_ws_key])
        if fv is not None:
            iv = int(fv)
            if iv in EMS_WORK_STATES:
                result["ems_work_state"] = EMS_WORK_STATES[iv]

    # Nested poAiSchedule fields (system capabilities)
    _ai_schedule = {
        "poAiSchedule.bpFullCap": "ems_total_battery_capacity_wh",
        "poAiSchedule.pcsMaxOutPwr": "pcs_max_output_power_w",
        "poAiSchedule.pcsMaxInPwr": "pcs_max_input_power_w",
        "poAiSchedule.bpChgPwrMax": "bp_max_charge_power_w",
        "poAiSchedule.bpDsgPwrMax": "bp_max_discharge_power_w",
    }
    for api_key, sensor_key in _ai_schedule.items():
        full_key = ems_prefix + api_key
        if full_key in quota_data:
            fv = _safe_float(quota_data[full_key])
            if fv is not None:
                result[sensor_key] = fv
