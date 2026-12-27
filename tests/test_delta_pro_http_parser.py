"""DELTA Pro (`DCAB`) Developer API quota parser (#889).

The two fixtures are the raw quotas of two owners' units, copied unchanged
from a diagnostics download: one idle with AC off, one in AC pass-through.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from ecoflow_energy.ecoflow.parsers.delta_pro_http import (
    DELTA_PRO_BINARY_FIELDS,
    DELTA_PRO_HTTP_FIELD_MAP,
    delta_pro_raw_snapshot,
    parse_delta_pro_http_quota,
)

FIXTURES = Path(__file__).parent / "fixtures" / "delta_pro"


def _load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


IDLE = _load("dcab_idle_quota.json")
PASSTHROUGH = _load("dcab_passthrough_quota.json")

EXPECTED_IDLE = {
    "soc": 90.0,
    "bms_precise_soc": 89.629974,
    "ems_precise_soc": 89.63025,
    "bms_soh_pct": 100.0,
    "bms_cycles": 3.0,
    "batt_voltage_v": 50.113,
    "batt_current_a": -0.067,
    "batt_temp_c": 9.0,
    "batt_max_cell_temp_c": 9.0,
    "batt_min_cell_temp_c": 9.0,
    "batt_max_cell_vol_mv": 3345.0,
    "batt_min_cell_vol_mv": 3337.0,
    "bms_cell_vol_diff_mv": 8.0,
    "bms_max_mos_temp_c": 9.0,
    "bms_min_mos_temp_c": 9.0,
    "batt_remain_cap_mah": 71680.0,
    "batt_full_cap_mah": 79973.0,
    "batt_design_cap_mah": 80000.0,
    "remain_time_min": 8997.0,
    "watts_in_sum": 0.0,
    "watts_out_sum": 0.0,
    "ac_in_w": 0.0,
    "ac_out_w": 0.0,
    "ac_in_vol_v": 0.0,
    "ac_in_freq_hz": 0.0,
    "ac_out_vol_v": 0.0,
    "ac_out_amp_a": 0.0,
    "ac_out_freq_hz": 0.0,
    "ac_cfg_out_vol_v": 120.0,
    "ac_cfg_out_freq_hz": 60.0,
    "inv_out_temp_c": 10.0,
    "mppt_temp_c": 9.0,
    "max_charge_soc_pct": 90.0,
    "min_discharge_soc_pct": 0.0,
    "backup_reserve_pct": 59.0,
    "ac_charge_power_limit_w": 800.0,
    "generator_start_soc_pct": 0.0,
    "generator_stop_soc_pct": 100.0,
    "car_input_current_a": 8.0,
    "screen_brightness_pct": 100.0,
    "screen_timeout_s": 300.0,
    "unit_timeout_min": 120.0,
    "ac_timeout_min": 720.0,
    "ac_enabled": 0,
    "ac_xboost": 1,
    "dc_out_enabled": 0,
    "car_12v_enabled": 0,
    "ac_auto_on": 1,
    "backup_reserve_enabled": 0,
    "beep_enabled": 1,
}

EXPECTED_PASSTHROUGH = {
    "soc": 89.0,
    "bms_precise_soc": 88.80008,
    "ems_precise_soc": 88.79992,
    "bms_soh_pct": 100.0,
    "bms_cycles": 8.0,
    "batt_voltage_v": 49.923,
    "batt_current_a": -0.27,
    "batt_temp_c": 12.0,
    "batt_max_cell_temp_c": 13.0,
    "batt_min_cell_temp_c": 12.0,
    "batt_max_cell_vol_mv": 3326.0,
    "batt_min_cell_vol_mv": 3319.0,
    "bms_cell_vol_diff_mv": 7.0,
    "bms_max_mos_temp_c": 13.0,
    "bms_min_mos_temp_c": 13.0,
    "batt_remain_cap_mah": 70976.0,
    "batt_full_cap_mah": 79928.0,
    "batt_design_cap_mah": 80000.0,
    "remain_time_min": 21293.0,
    "watts_in_sum": 40.0,
    "watts_out_sum": 40.0,
    "ac_in_w": 40.0,
    "ac_out_w": 40.0,
    "ac_in_vol_v": 117.642,
    "ac_in_freq_hz": 60.0,
    "ac_out_vol_v": 117.877,
    "ac_out_amp_a": 0.549,
    "ac_out_freq_hz": 60.0,
    "ac_cfg_out_vol_v": 120.0,
    "ac_cfg_out_freq_hz": 60.0,
    "inv_out_temp_c": 19.0,
    "mppt_temp_c": 22.0,
    "max_charge_soc_pct": 90.0,
    "min_discharge_soc_pct": 0.0,
    "backup_reserve_pct": 80.0,
    "ac_charge_power_limit_w": 400.0,
    "generator_start_soc_pct": 0.0,
    "generator_stop_soc_pct": 100.0,
    "car_input_current_a": 8.0,
    "screen_brightness_pct": 100.0,
    "screen_timeout_s": 300.0,
    "unit_timeout_min": 120.0,
    "ac_timeout_min": 0.0,
    "ac_enabled": 1,
    "ac_xboost": 0,
    "dc_out_enabled": 1,
    "car_12v_enabled": 0,
    "ac_auto_on": 1,
    "backup_reserve_enabled": 0,
    "beep_enabled": 1,
}

# Data keys of readings left out on purpose (solar, USB, 12 V, battery
# power, charge state enums, extra batteries). None may appear.
OMITTED_DATA_KEYS = {
    "solar_in_w",
    "solar_in_vol_v",
    "solar_in_amp_a",
    "mppt_out_w",
    "usb1_w",
    "usb2_w",
    "usb_qc1_w",
    "usb_qc2_w",
    "typec1_w",
    "typec2_w",
    "car_out_w",
    "car_12v_out_w",
    "dcdc_12v_w",
    "batt_w",
    "ac_in_amp_a",
    "chg_dsg_state",
    "ems_chg_state",
    "chg_remain_time_min",
    "dsg_remain_time_min",
    "slave1_soc",
    "slave2_soc",
    "fan_level",
}


class TestBothUnits:
    @pytest.mark.parametrize(
        ("quota", "expected"),
        [(IDLE, EXPECTED_IDLE), (PASSTHROUGH, EXPECTED_PASSTHROUGH)],
        ids=["idle", "passthrough"],
    )
    def test_every_reading_maps_exactly(self, quota: dict, expected: dict) -> None:
        result = parse_delta_pro_http_quota(quota)

        assert result.keys() == expected.keys()
        for key, value in expected.items():
            assert result[key] == pytest.approx(value), key

    def test_counts_match_the_design(self) -> None:
        assert len(DELTA_PRO_HTTP_FIELD_MAP) == 43
        # Six strict fields plus the inverted beeper key.
        assert len(DELTA_PRO_BINARY_FIELDS) == 6
        assert len(EXPECTED_IDLE) == 50

    @pytest.mark.parametrize("quota", [IDLE, PASSTHROUGH], ids=["idle", "passthrough"])
    def test_no_omitted_reading_appears(self, quota: dict) -> None:
        result = parse_delta_pro_http_quota(quota)

        assert not OMITTED_DATA_KEYS & result.keys()
        assert not [key for key in result if "." in key]

    def test_the_fixtures_hold_the_omitted_keys(self) -> None:
        """Otherwise the absence check above proves nothing."""
        for key in ("mppt.inWatts", "pd.usb1Watts", "pd.carWatts", "kit.maxKitNum"):
            assert key in IDLE
            assert key in PASSTHROUGH


class TestStringValues:
    def test_portal_shaped_push(self) -> None:
        push = {
            "params": {"pd.soc": "89", "pd.beepState": "0", "inv.cfgAcOutFreq": "2"}
        }

        assert parse_delta_pro_http_quota(push["params"]) == {
            "soc": 89.0,
            "beep_enabled": 1,
            "ac_cfg_out_freq_hz": 60.0,
        }

    def test_decimal_string(self) -> None:
        assert parse_delta_pro_http_quota({"bmsMaster.f32ShowSoc": "88.8"}) == {
            "bms_precise_soc": 88.8
        }

    def test_milli_string_is_scaled(self) -> None:
        result = parse_delta_pro_http_quota({"inv.invOutVol": "117877"})

        assert result["ac_out_vol_v"] == pytest.approx(117.877)


class TestEdgeCodes:
    @pytest.mark.parametrize(("code", "hz"), [(1, 50.0), (2, 60.0), ("1", 50.0)])
    def test_known_frequency_codes(self, code: object, hz: float) -> None:
        assert parse_delta_pro_http_quota({"inv.cfgAcOutFreq": code}) == {
            "ac_cfg_out_freq_hz": hz
        }

    @pytest.mark.parametrize("code", [0, 3, 50, 60, 1.5, "x", True, False])
    def test_unknown_frequency_code_is_dropped(self, code: object) -> None:
        assert parse_delta_pro_http_quota({"inv.cfgAcOutFreq": code}) == {}

    @pytest.mark.parametrize(("raw", "enabled"), [(0, 1), (1, 0), (2, 0), ("2", 0)])
    def test_beep_state_is_inverted(self, raw: object, enabled: int) -> None:
        assert parse_delta_pro_http_quota({"pd.beepState": raw}) == {
            "beep_enabled": enabled
        }

    @pytest.mark.parametrize("raw", [2, -1, 0.5, "on", [1], None, True, False])
    def test_binary_outside_zero_one_is_dropped(self, raw: object) -> None:
        assert parse_delta_pro_http_quota({"inv.cfgAcEnabled": raw}) == {}

    @pytest.mark.parametrize(
        "raw",
        [
            "garbage",
            [1, 2],
            {"a": 1},
            None,
            "nan",
            "inf",
            float("nan"),
            float("inf"),
            float("-inf"),
            True,
            False,
        ],
    )
    def test_unusable_sensor_value_is_dropped(self, raw: object) -> None:
        assert parse_delta_pro_http_quota({"pd.soc": raw}) == {}

    @pytest.mark.parametrize(
        "raw", ["garbage", [0], None, "nan", float("inf"), True, False]
    )
    def test_unusable_beep_value_is_dropped(self, raw: object) -> None:
        assert parse_delta_pro_http_quota({"pd.beepState": raw}) == {}

    def test_empty_dict(self) -> None:
        assert parse_delta_pro_http_quota({}) == {}

    def test_partial_push_only_carries_its_keys(self) -> None:
        assert parse_delta_pro_http_quota({"inv.inputWatts": 12}) == {"ac_in_w": 12.0}

    def test_negative_battery_current_is_discharge(self) -> None:
        assert parse_delta_pro_http_quota({"bmsMaster.amp": -270}) == {
            "batt_current_a": pytest.approx(-0.27)
        }


class TestRawSnapshot:
    @pytest.mark.parametrize("quota", [IDLE, PASSTHROUGH], ids=["idle", "passthrough"])
    def test_drops_the_pack_serial_and_keeps_the_rest(self, quota: dict) -> None:
        snapshot = delta_pro_raw_snapshot(quota)

        assert len(quota) == 242
        assert "bmsMaster.packSn" in quota
        assert "bmsMaster.packSn" not in snapshot
        assert len(snapshot) == 241
        assert snapshot == {k: v for k, v in quota.items() if k != "bmsMaster.packSn"}

    def test_is_a_copy(self) -> None:
        quota = {"pd.soc": 90, "bmsMaster.packSn": [48]}
        snapshot = delta_pro_raw_snapshot(quota)
        snapshot["pd.soc"] = 1

        assert quota == {"pd.soc": 90, "bmsMaster.packSn": [48]}

    def test_any_pack_serial_suffix_is_dropped(self) -> None:
        assert delta_pro_raw_snapshot(
            {"bmsSlave1.packSn": [65], "bmsSlave1.soc": 0}
        ) == {"bmsSlave1.soc": 0}
