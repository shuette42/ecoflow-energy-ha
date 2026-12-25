"""DELTA Pro (`DCAB`) Developer API quota parser.

Parses the flat "module.field" quota the Developer API returns for a DELTA
Pro, from GET /iot-open/sign/device/quota/all and from the Standard Mode
`/quota` MQTT push (same keys, values may arrive as strings), into the keys
of DELTAPRO_SENSORS and DELTAPRO_BINARY_SENSORS in const.py.

Read-only: the map was built from two units (one idle, one in AC
pass-through) cross-checked against the EcoFlow app (#889). Every reading
the two units could not confirm is left out, see the notes at the end of the
field map. A key missing from the input produces no output key, so a partial
push only updates what it carries. The parser keeps no state across calls.
"""

from __future__ import annotations

import logging
import math
from typing import Any

from . import _safe_float

_LOGGER = logging.getLogger(__name__)

# Quota key -> parser key. Values pass through `_safe_float`; the scaled
# fields are converted in `_SCALE` below.
DELTA_PRO_HTTP_FIELD_MAP: dict[str, str] = {
    # --- Battery (master pack only) ---
    "pd.soc": "soc",
    "bmsMaster.f32ShowSoc": "bms_precise_soc",
    "ems.f32LcdShowSoc": "ems_precise_soc",
    "bmsMaster.soh": "bms_soh_pct",
    "bmsMaster.cycles": "bms_cycles",
    "bmsMaster.vol": "batt_voltage_v",
    "bmsMaster.amp": "batt_current_a",
    "bmsMaster.temp": "batt_temp_c",
    "bmsMaster.maxCellTemp": "batt_max_cell_temp_c",
    "bmsMaster.minCellTemp": "batt_min_cell_temp_c",
    "bmsMaster.maxCellVol": "batt_max_cell_vol_mv",
    "bmsMaster.minCellVol": "batt_min_cell_vol_mv",
    "bmsMaster.maxVolDiff": "bms_cell_vol_diff_mv",
    "bmsMaster.maxMosTemp": "bms_max_mos_temp_c",
    "bmsMaster.minMosTemp": "bms_min_mos_temp_c",
    "bmsMaster.remainCap": "batt_remain_cap_mah",
    "bmsMaster.fullCap": "batt_full_cap_mah",
    "bmsMaster.designCap": "batt_design_cap_mah",
    "pd.remainTime": "remain_time_min",
    # --- Power ---
    "pd.wattsInSum": "watts_in_sum",
    "pd.wattsOutSum": "watts_out_sum",
    "inv.inputWatts": "ac_in_w",
    "inv.outputWatts": "ac_out_w",
    # --- AC input / output ---
    "inv.acInVol": "ac_in_vol_v",
    "inv.acInFreq": "ac_in_freq_hz",
    "inv.invOutVol": "ac_out_vol_v",
    "inv.invOutAmp": "ac_out_amp_a",
    "inv.invOutFreq": "ac_out_freq_hz",
    "inv.cfgAcOutVoltage": "ac_cfg_out_vol_v",
    "inv.cfgAcOutFreq": "ac_cfg_out_freq_hz",
    # --- Temperatures ---
    "inv.outTemp": "inv_out_temp_c",
    "mppt.mpptTemp": "mppt_temp_c",
    # --- Settings, read back only ---
    "ems.maxChargeSoc": "max_charge_soc_pct",
    "ems.minDsgSoc": "min_discharge_soc_pct",
    "pd.bppowerSoc": "backup_reserve_pct",
    "inv.cfgSlowChgWatts": "ac_charge_power_limit_w",
    "ems.minOpenOilEbSoc": "generator_start_soc_pct",
    "ems.maxCloseOilEbSoc": "generator_stop_soc_pct",
    "mppt.cfgDcChgCurrent": "car_input_current_a",
    "pd.lcdBrightness": "screen_brightness_pct",
    "pd.lcdOffSec": "screen_timeout_s",
    "pd.standByMode": "unit_timeout_min",
    "inv.cfgStandbyMin": "ac_timeout_min",
    # Deliberately not mapped in this version:
    # - `pd.sysChgDsgState`, `ems.chgState`, `bmsMaster.chgDsgState`: the
    #   value meaning is unknown, both units report the same value idle and
    #   in pass-through.
    # - `mppt.inWatts` / `inVol` / `inAmp` (solar input): 0 on both units, so
    #   the scale is not settled, and a wrong factor would corrupt a solar
    #   energy history that cannot be repaired.
    # - `mppt.outVol` / `outAmp` / `outWatts`: the circuit is unknown, it
    #   reports power with no solar connected.
    # - USB and USB-C ports (`pd.usb*Watts`, `pd.qcUsb*Watts`,
    #   `pd.typec*Watts`): 0 on both units, the unit is unconfirmed.
    # - 12 V and car output (`pd.carWatts`, `mppt.carOutWatts`,
    #   `mppt.dcdc12v*`): 0 on both units, the scale is unconfirmed.
    # - `bmsMaster.inputWatts` / `outputWatts`: reads 0 while the battery
    #   current shows a discharge, so it does not track the battery.
    # - `inv.acInAmp`: reads 0 while AC input power is flowing.
    # - `inv.dcIn*`, `mppt.dc24v*`: the circuit is unknown, no app label.
    # - `ems.chgRemainTime`, `ems.dsgRemainTime`, `ems.lcdShowSoc`,
    #   `bmsMaster.soc`, `pd.carState`: duplicates of mapped keys or not
    #   confirmed against the app.
    # - `pd.chgPowerAc`, `pd.dsgPowerAc`, `pd.chgSunPower`, `pd.chgPowerDc`,
    #   `pd.dsgPowerDc`: the unit and the reset behaviour are unconfirmed.
    # - `bmsMaster.totalChgCap` / `totalDsgCap`: report a placeholder value.
    # - `ems.openUpsFlag`, `pd.minAcoutSoc`, `inv.fanState`, `ems.fanLevel`:
    #   no app reading to compare with, constant on both units.
    # - `bmsSlave1.*`, `bmsSlave2.*`, `kit.*`: no extra battery was attached
    #   to either unit, so there is no reading to map.
}

# Fields reported in milli-units: divide by 1000.
_MILLI_FIELDS: frozenset[str] = frozenset(
    {
        "batt_voltage_v",
        "batt_current_a",
        "ac_in_vol_v",
        "ac_out_vol_v",
        "ac_out_amp_a",
        "ac_cfg_out_vol_v",
        "car_input_current_a",
    }
)

# Output frequency setting: the device reports a code, not hertz. Any other
# code is dropped, so an unseen value shows nothing rather than a wrong one.
_AC_OUT_FREQ_CODES: dict[int, int] = {1: 50, 2: 60}

# Quota key -> data key. The value must be 0 or 1, anything else is dropped.
DELTA_PRO_BINARY_FIELDS: dict[str, str] = {
    "inv.cfgAcEnabled": "ac_enabled",
    "inv.cfgAcXboost": "ac_xboost",
    "pd.dcOutState": "dc_out_enabled",
    "mppt.carState": "car_12v_enabled",
    "pd.acautooutConfig": "ac_auto_on",
    "pd.watthisconfig": "backup_reserve_enabled",
}

# The beeper key reports "muted": 0 means the beeper is on, any other number
# means it is off. Inverted before output, so `beep_enabled` is 0 or 1.
_BEEP_STATE_KEY = "pd.beepState"
_BEEP_ENABLED_KEY = "beep_enabled"

# Keys left out of the diagnostics snapshot. `bmsMaster.packSn` is a list of
# character codes the string-based serial redaction does not see; on another
# unit it may spell a real battery pack serial.
DELTA_PRO_RAW_QUOTA_EXCLUDED_SUFFIXES: tuple[str, ...] = (".packSn",)


def _convert(data_key: str, value: float) -> float | None:
    """Apply the field's scaling, or return None for an unusable code."""
    if data_key == "ac_cfg_out_freq_hz":
        if not value.is_integer():
            return None
        hz = _AC_OUT_FREQ_CODES.get(int(value))
        return float(hz) if hz is not None else None
    if data_key in _MILLI_FIELDS:
        return value / 1000.0
    return value


def _parse_number(raw: Any) -> float | None:
    """Parse a finite numeric value, rejecting booleans."""
    if isinstance(raw, bool):
        return None
    value = _safe_float(raw)
    if value is None or not math.isfinite(value):
        return None
    return value


def parse_delta_pro_http_quota(quota_data: dict) -> dict[str, Any]:
    """Map a DELTA Pro quota dict to sensor and binary sensor keys."""
    result: dict[str, Any] = {}
    if not isinstance(quota_data, dict):
        return result

    for quota_key, data_key in DELTA_PRO_HTTP_FIELD_MAP.items():
        if quota_key not in quota_data:
            continue
        value = _parse_number(quota_data[quota_key])
        if value is None:
            continue
        converted = _convert(data_key, value)
        if converted is None:
            _LOGGER.debug(
                "DELTA Pro: dropped unknown value %r for %s",
                quota_data[quota_key],
                quota_key,
            )
            continue
        result[data_key] = converted

    for quota_key, data_key in DELTA_PRO_BINARY_FIELDS.items():
        if quota_key not in quota_data:
            continue
        value = _parse_number(quota_data[quota_key])
        if value not in (0.0, 1.0):
            if value is not None:
                _LOGGER.debug(
                    "DELTA Pro: dropped unknown value %r for %s",
                    quota_data[quota_key],
                    quota_key,
                )
            continue
        result[data_key] = int(value)

    if _BEEP_STATE_KEY in quota_data:
        beep = _parse_number(quota_data[_BEEP_STATE_KEY])
        if beep is not None:
            result[_BEEP_ENABLED_KEY] = 1 if beep == 0 else 0

    return result


def delta_pro_raw_snapshot(quota_data: dict) -> dict[str, Any]:
    """Return a copy of the quota for diagnostics, minus the excluded keys."""
    if not isinstance(quota_data, dict):
        return {}
    return {
        key: value
        for key, value in quota_data.items()
        if not (
            isinstance(key, str) and key.endswith(DELTA_PRO_RAW_QUOTA_EXCLUDED_SUFFIXES)
        )
    }
