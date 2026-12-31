"""Tests for entity definitions in const.py - uniqueness and completeness."""

from __future__ import annotations

import ast
import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from ecoflow_energy.const import (
    _SN_PREFIX_EXCLUDED_KEYS,
    DELTA2MAX_BINARY_SENSORS,
    DELTA2MAX_NUMBERS,
    DELTA2MAX_SENSORS,
    DELTA2MAX_SWITCHES,
    DELTA3_POWER_TO_ENERGY,
    DELTA3_SELECTS,
    DELTA3_SENSORS,
    DELTA_PROFILE_R331,
    DELTA_PROFILE_R351,
    DELTAPRO_BINARY_SENSORS,
    DELTAPRO_SENSORS,
    DEVICE_TYPE_DISPLAY_NAMES,
    DEVICE_TYPE_OCEAN2,
    ENHANCED_ONLY_DEVICE_TYPES,
    OCEAN2_CONTROLS,
    OCEAN2_INV_PHASE_KEYS,
    OCEAN2_SENSORS,
    POWEROCEAN_BINARY_SENSORS,
    POWEROCEAN_SENSORS,
    POWERPULSE_CONTROLS,
    RAW_FRAME_BUNDLE_HARD_CAP,
    RAW_FRAME_BUNDLE_MAX_BYTES,
    RAW_FRAME_KEYS_MAX,
    RAW_FRAME_LOG_KEYS_MAX,
    RAW_FRAME_LOG_PER_KEY_MAX,
    RAW_FRAME_MAX_BYTES,
    RAW_FRAME_PER_KEY_MAX,
    RAW_FRAME_WINDOW_KEYS_MAX,
    RAW_FRAME_WINDOW_WRITE_RESERVE,
    SCHEDULE_MAX_INDEX,
    SMARTMETER_SENSORS,
    SMARTPLUG_NUMBERS,
    SMARTPLUG_SENSORS,
    SMARTPLUG_SWITCHES,
    STREAM_AC5000_CONTROL_PREFIXES,
    STREAM_BINARY_SENSORS,
    STREAM_NUMBER_CONTROLS,
    STREAM_NUMBERS,
    STREAM_OUTLET_CONTROL_PREFIXES,
    STREAM_SENSORS,
    STREAM_SWITCHES,
    WAVE3_BINARY_SENSORS,
    WAVE3_NUMBERS,
    WAVE3_SELECTS,
    WAVE3_SENSORS,
    WAVE3_SWITCHES,
    excluded_keys_for_serial,
    filter_defs_for_serial,
    get_delta_profile,
    get_device_name,
    get_device_type,
)
from ecoflow_energy.ecoflow.const import (
    _POWERSTREAM_KEYWORDS,
    _SN_PREFIX_DISPLAY_NAMES,
    _SN_PREFIX_MAP,
    _STREAM_KEYWORDS,
    OCEAN2_AC_SIGN_INVERTED,
    OCEAN2_INV_PHASES_UNMAPPED,
    POWEROCEAN_SCHEDULE_POWER_MAX_W,
    ocean2_ac_sign_inverted,
    ocean2_include_inv_phases,
)
from ecoflow_energy.ecoflow.frame_capture import WRITE_CLASS_RESERVE

REPO_ROOT = Path(__file__).resolve().parent.parent


def _captured_frames(node: Any) -> Iterator[str]:
    """Yield every stored frame payload, wherever a fixture keeps it.

    Capture fixtures differ in shape by the device family that produced them,
    so the hex string is looked up by key rather than by path. Every fixture
    tracked today uses `hex`; the probe scripts under scripts/probe/ write
    `payload_hex` instead, and a fixture taken from one of those captures
    would otherwise slip past the sweep in silence - the guard below only
    fires when no frame is found anywhere at all.
    """
    if isinstance(node, dict):
        for key in ("hex", "payload_hex", "payload_hex_masked"):
            payload = node.get(key)
            if isinstance(payload, str):
                yield payload
        for value in node.values():
            yield from _captured_frames(value)
    elif isinstance(node, list):
        for value in node:
            yield from _captured_frames(value)


class TestDeltaProfileRouting:
    def test_delta2max_r351_by_name(self):
        assert (
            get_delta_profile("Delta 2 Max", "DAEBK5ZZ12340001") == DELTA_PROFILE_R351
        )

    def test_legacy_delta_max_r331_by_name(self):
        assert get_delta_profile("Delta Max", "RXXX123456789012") == DELTA_PROFILE_R331

    def test_r331_sn_prefix_wins(self):
        assert (
            get_delta_profile("Delta 2 Max", "R331ABCDEF123456") == DELTA_PROFILE_R331
        )

    def test_delta2_without_max_is_r331(self):
        assert get_delta_profile("Delta 2", "DAEBK5ZZ12340001") == DELTA_PROFILE_R331

    def test_unknown_sn_unknown_name_defaults_r351(self):
        assert get_delta_profile("Delta Pro", "XXXX123456789012") == DELTA_PROFILE_R351


class TestDeviceTypeRouting:
    def test_powerstream_is_not_a_stream(self) -> None:
        """ "PowerStream" contains "stream", and the match is by substring.

        A PowerStream microinverter was classified as a Stream battery and
        given its whole entity set. It connected, reported nothing that
        parser understands and settled on stale, so the owner saw a full
        device with 54 readings that could never fill (#188). It has its own
        parser now, and the ordering that used to route the name to
        `unknown` is the same ordering that routes it here (#230): get it
        wrong and the Stream keyword answers first, exactly as before.
        """
        assert get_device_type("PowerStream", "HW51TEST00000001") == "powerstream"
        assert get_device_type("Power Stream", "") == "powerstream"
        assert get_device_type("STREAM AC Pro", "") == "stream"
        assert get_device_type("Power Stream", "HW51TEST00000001") == "powerstream"

    def test_the_delta_pro_is_routed_by_its_prefix(self) -> None:
        """`DCAB` reports an empty product name through the Developer API, and
        the name "DELTA Pro" would reach the "delta" keyword and land on the
        Delta 2 Max set, whose keys this unit does not send (#889)."""
        assert get_device_type("", "DCABTEST00000001") == "delta_pro"
        assert get_device_type("DELTA Pro", "DCABTEST00000001") == "delta_pro"
        assert get_device_name("", "DCABTEST00000001").startswith("DELTA Pro")
        assert DEVICE_TYPE_DISPLAY_NAMES["delta_pro"] == "DELTA Pro"

    def test_the_delta_pro_prefix_leaves_the_other_deltas_alone(self) -> None:
        assert get_device_type("DELTA 2 Max", "R351TEST00000001") == "delta"
        assert get_device_type("DELTA Max", "R331TEST00000001") == "delta"
        assert get_device_type("", "R611TEST00000001") == "delta"
        assert get_device_type("", "Y711TEST00000001") == "delta_pro_ultra"
        # Without the prefix the name still takes the keyword route.
        assert get_device_type("DELTA Pro", "") == "delta"

    def test_both_solar_tracker_prefixes_classify_and_are_named(self) -> None:
        """One product, two account prefixes, and the classification is the
        only thing that connects them.

        The entity tests hardwire `device_type` in their device dict, so they
        never exercise this step: dropping `S02F` from the prefix map left
        them green and only one test failed. That is what this covers. The
        display name matters too, because the app API returns an empty product
        name for every device and the name a user sees comes from the prefix.
        """
        assert get_device_type("", "HZ31TEST00000001") == "solar_tracker"
        assert get_device_type("", "S02FTEST00000002") == "solar_tracker"
        assert get_device_name("", "HZ31TEST00000001") == "Solar Tracker (0001)"
        assert get_device_name("", "S02FTEST00000002") == "Solar Tracker (0002)"

    def test_both_powerpulse2_prefixes_classify_and_are_named(self) -> None:
        """One wallbox, two account prefixes (#7): `C376` from the two
        recordings the parser was built from, `C374` from a third owner's
        recording of 2026-09-11 that carries the same messages, fields and
        scaling. The app API names neither and the prefix table carries no
        name for them, so both fall through to the device type's display
        name, which is the one the two owners on record see.
        """
        for sn in ("C376TEST00000001", "C374TEST00000002"):
            assert get_device_type("", sn) == "powerpulse2", sn
            assert get_device_name("", sn) == "", sn
            assert DEVICE_TYPE_DISPLAY_NAMES[get_device_type("", sn)] == "PowerPulse 2"

    def test_the_real_stream_family_still_routes(self) -> None:
        """The check above must not cost the devices it sits in front of.

        A guard, not a regression detector: it passes on the code before the
        PowerStream fix too. It is here so that a future addition to the
        PowerStream keyword list cannot quietly swallow a real Stream.
        """
        for name in ("Stream AC Pro", "Stream Micro", "Stream Ultra", "STREAM AC"):
            assert get_device_type(name, "") == "stream", name

    def test_stream_detected_by_bk31_prefix(self) -> None:
        assert get_device_type("", "BK31_TEST_DEVICE") == "stream"

    def test_stream_detected_by_bk11_prefix(self) -> None:
        assert get_device_type("", "BK11TEST00000001") == "stream"

    def test_stream_detected_by_bk12_prefix(self) -> None:
        """A Stream Pro with an empty product name is routed by its prefix (#668)."""
        assert get_device_type("", "BK12TEST00000001") == "stream"

    def test_stream_detected_by_bk41_prefix(self) -> None:
        assert get_device_type("", "BK41TEST00000001") == "stream"

    def test_stream_detected_by_bk51_prefix(self) -> None:
        assert get_device_type("", "BK51TEST00000001") == "stream"

    def test_stream_detected_by_bk61_prefix(self) -> None:
        assert get_device_type("", "BK61TEST00000001") == "stream"

    def test_delta3_by_product_name(self) -> None:
        # "DELTA 3 Max Plus" contains "delta" but must route to delta3,
        # not the Delta 2 Max parser (root cause of the #110 report).
        assert get_device_type("DELTA 3 Max Plus", "") == "delta3"

    def test_j32d_powerocean_by_sn_prefix(self) -> None:
        # European PowerOcean variant (#89): app API returns empty
        # product_name, so classification relies on the SN prefix.
        assert get_device_type("", "J32DTEST00000001") == "powerocean"

    def test_j32e_powerocean_by_sn_prefix(self) -> None:
        # Single-phase European PowerOcean variant (#89): same empty
        # product_name behavior as J32D, classified via SN prefix.
        assert get_device_type("", "J32ETEST00000001") == "powerocean"

    def test_j32b_powerocean_by_sn_prefix(self) -> None:
        # PowerOcean variant (#194): a raw capture from the reporter unit
        # carries a cmd_func 96 frame, which is the PowerOcean command
        # family, so the unit is routed to the PowerOcean parser.
        assert get_device_type("", "J32BTEST00000001") == "powerocean"

    def test_j327_powerocean_by_sn_prefix(self) -> None:
        # Single-phase 5 kW hybrid inverter (#225): the reporter capture holds
        # `96/8`, `96/1`, `96/7` and `96/13`, all of which the PowerOcean
        # parser already decodes, so routing delivers live data rather than
        # recognition alone.
        assert get_device_type("", "J327TEST00000001") == "powerocean"

    def test_j329_powerocean_by_sn_prefix(self) -> None:
        """#326: single-phase 6 kW hybrid inverter, the sibling of J327.

        The reporter capture carries `96/1`, `96/7` and `96/8` - the EMS
        heartbeat, the battery pack heartbeat and the EMS change report -
        all three already decoded, so routing delivers live data rather
        than recognition alone. The app API reports no product name for
        this unit, so the prefix is the only classification it has.
        """
        assert get_device_type("", "J329TEST00000001") == "powerocean"

    def test_powerocean_plus_by_sn_prefix(self) -> None:
        # PowerOcean Plus variants (#88): higher-power 3-phase hybrid units,
        # Enhanced mode only, classified via SN prefix like J32D/J32E.
        assert get_device_type("", "R371TEST00000001") == "powerocean"
        assert get_device_type("", "R374TEST00000001") == "powerocean"
        assert get_device_type("", "HJ3CTEST00000001") == "powerocean"

    def test_hj35_powerocean_by_sn_prefix(self) -> None:
        # PowerOcean gateway variant (#165), routed on a third-party report
        # rather than a capture from an owner of this integration.
        assert get_device_type("", "HJ35TEST00000001") == "powerocean"

    def test_hj36_powerocean_by_sn_prefix(self) -> None:
        """#267: three-phase PowerOcean variant.

        The reporter's diagnostics show the Developer API quota parsing
        through the existing PowerOcean parser - all three grid phases, both
        MPPT strings, EMS and one battery pack. The prefix is what carries
        that into Enhanced mode, where the app API reports no product name.
        """
        assert get_device_type("", "HJ36TEST00000001") == "powerocean"

    def test_hj37_powerocean_by_sn_prefix(self) -> None:
        """#245: three-phase PowerOcean variant.

        Two raw captures from the reporter unit carry the EMS heartbeat, the
        battery pack heartbeat, the EMS change report, the energy stream
        report and the PV inverter stream - all five already decoded, so the
        prefix routes live data rather than only creating a device.
        """
        assert get_device_type("", "HJ37TEST00000001") == "powerocean"

    def test_delta3_by_sn_prefix(self) -> None:
        assert get_device_type("", "D3M1TEST00000001") == "delta3"

    def test_delta3_classic_by_p321_sn_prefix(self) -> None:
        assert get_device_type("", "P321TEST00000001") == "delta3"

    def test_p322_delta3_with_empty_product_name(self) -> None:
        """The app API leaves the product name empty on this DELTA 3 Classic."""
        assert get_device_type("", "P322TEST00000001") == "delta3"
        assert get_device_name("", "P322TEST00000001") == "DELTA 3 Classic (0001)"

    def test_base_delta3_by_p231_sn_prefix(self) -> None:
        """#182: the base DELTA 3 pushes the same frames as a Max Plus and
        decodes through the same binding, so it shares the device type."""
        assert get_device_type("", "P231TEST00000001") == "delta3"

    def test_delta3_max_by_d3n1_sn_prefix(self) -> None:
        """#216: the DELTA 3 Max sits in the same product family as the three
        Delta 3 prefixes already routed here.

        The app's own device registry names it `product_ps_delta_delta_3_m`,
        against `_m_p` for the Max Plus, `_c` for the Classic and the bare
        stem for the base unit. All four are the same line.
        """
        assert get_device_type("", "D3N1TEST00000001") == "delta3"

    def test_powerocean_plus_20kw_by_r372_sn_prefix(self) -> None:
        """#205: the 20kW Plus sits between the 15kW R371 and the 30kW R374.

        Same product type and same `product_smart_re_307` family stem as both
        of its neighbours, which are supported.
        """
        assert get_device_type("", "R372TEST00000001") == "powerocean"

    def test_r373_is_powerocean_plus(self) -> None:
        """R373 (#573) is routed like its Plus neighbours; a sibling that no
        one has reported stays unrouted (negative control)."""
        assert get_device_type("", "R373TEST00000001") == "powerocean"
        assert get_device_type("", "R37ZTEST00000001") != "powerocean"

    def test_hc31_is_powerocean_dc_fit(self) -> None:
        """HC31 (#575) is routed to the PowerOcean parser; a neighbouring
        prefix nobody reported stays unrouted (negative control)."""
        assert get_device_type("", "HC31TEST00000001") == "powerocean"
        assert get_device_type("", "HC3ZTEST00000001") != "powerocean"

    def test_base_delta3_display_name(self) -> None:
        # A base DELTA 3 reports an empty product name, same as the BK series.
        assert get_device_name("", "P231TEST00000001") == "DELTA 3 (0001)"
        assert get_device_name("", "P231ABCDXYZ") == "DELTA 3"
        assert get_device_name("DELTA 3 Plus", "P231TEST00000001") == "DELTA 3 Plus"

    def test_stream_display_name_by_bk_prefix(self) -> None:
        assert get_device_name("", "BK11TEST00000001") == "Stream Ultra (0001)"
        assert get_device_name("", "BK12TEST00000001") == "Stream Pro (0001)"
        assert get_device_name("", "BK31TEST00000001") == "Stream AC Pro (0001)"
        assert get_device_name("", "BK41TEST00000001") == "Stream Max (0001)"
        assert get_device_name("", "BK51TEST00000001") == "Stream AC (0001)"
        assert get_device_name("", "BK61TEST00000001") == "Stream Ultra X (0001)"

    def test_device_name_prefers_product_name(self) -> None:
        # A non-empty product name always wins over any prefix-derived name.
        assert get_device_name("Stream Ultra X", "BK61TEST00000001") == "Stream Ultra X"

    def test_device_name_only_for_prefixes_without_a_product_name(self) -> None:
        # The prefix-derived friendly name exists for the families that report
        # an empty product name (Stream, base DELTA 3). Every other device type
        # returns an empty string so callers keep their own fallback.
        assert get_device_name("", "R351TEST00000001") == ""
        assert get_device_name("", "HW52FAKE00000001") == ""
        assert get_device_name("", "J32DTEST00001234") == ""
        assert get_device_name("", "P321TEST00005678") == ""
        assert get_device_name("", "") == ""

    def test_stream_display_name_without_numeric_tail(self) -> None:
        # A non-numeric serial tail drops the suffix rather than guessing.
        assert get_device_name("", "BK11ABCDXYZ") == "Stream Ultra"

    def test_delta3_keyword_wins_over_delta(self) -> None:
        # The delta3 keyword check runs before the generic delta check.
        assert get_device_type("Delta3", "") == "delta3"

    def test_delta2_max_unchanged(self) -> None:
        assert get_device_type("DELTA 2 Max", "R351TEST00000001") == "delta"

    def test_stream_ac5000_by_es22_prefix(self) -> None:
        # STREAM AC 5000 (#177): its own device type, not the BK-series
        # Stream one - it shares no telemetry command with them.
        assert get_device_type("", "ES22TEST00000001") == "stream_ac5000"

    def test_stream_ac5000_display_name(self) -> None:
        # Reports an empty product name through the app API.
        assert get_device_name("", "ES22TEST00000001") == "STREAM AC 5000 (0001)"

    def test_sn_prefix_wins_over_a_matching_product_name(self) -> None:
        # "STREAM AC 5000" contains the BK-series "stream" keyword. The
        # prefix is exact evidence, so it decides even when the product
        # name is populated and would match a different family.
        assert get_device_type("STREAM AC 5000", "ES22TEST00000001") == "stream_ac5000"

    def test_a_known_prefix_wins_over_the_product_name(self) -> None:
        """Stating the cost of that ordering, so the test below has a reason
        to exist.

        The prefix is consulted first, which means the name check only ever
        runs for a serial the prefix map does not know.
        """
        assert get_device_type("PowerStream", "ES22TEST00000001") == "stream_ac5000"

    def test_the_powerstream_prefix_is_mapped(self) -> None:
        """A PowerStream reports HW51, the Smart Plug next to it HW52."""
        assert _SN_PREFIX_MAP["HW51"] == "powerstream"
        assert _SN_PREFIX_MAP["HW52"] == "smartplug"

    def test_the_powerstream_keyword_is_checked_before_the_stream_one(self) -> None:
        """The keyword lists are substring matches with no word boundary, so
        "PowerStream" matches both. Order is the only thing separating them,
        and getting it wrong is #188 verbatim."""
        for powerstream_keyword in _POWERSTREAM_KEYWORDS:
            assert any(
                stream_keyword in powerstream_keyword
                for stream_keyword in _STREAM_KEYWORDS
            ), powerstream_keyword
            assert get_device_type(powerstream_keyword, "") == "powerstream"

    @pytest.mark.parametrize(
        ("prefix", "name"),
        [("BK21", "Smart Meter"), ("ES81", "Smart Meter Dual CT")],
    )
    def test_smart_meter_models_are_reached_by_prefix(
        self, prefix: str, name: str
    ) -> None:
        """An empty app product name still selects the shared Smart Meter path."""
        serial = f"{prefix}TEST00000001"
        assert get_device_type("", serial) == "smart_meter"
        assert _SN_PREFIX_MAP[prefix] == "smart_meter"
        assert get_device_name("", serial) == f"{name} (0001)"

    def test_the_two_smart_meters_differ_in_two_readings(self) -> None:
        def keys(serial: str) -> set[str]:
            return {
                definition.key
                for definition in filter_defs_for_serial(SMARTMETER_SENSORS, serial)
            }

        assert "grid_power_factor" in keys("BK21TEST00000001")
        assert "ct2_solar_w" not in keys("BK21TEST00000001")
        assert keys("ES81TEST00000001") == (
            keys("BK21TEST00000001") - {"grid_power_factor"}
        ) | {
            "ct2_solar_w",
            "ct2_l1_w",
            "ct2_l2_w",
            "ct2_l3_w",
            "ct2_l1_consumed_energy_wh",
            "ct2_l2_consumed_energy_wh",
            "ct2_l3_consumed_energy_wh",
            "ct2_l1_generated_energy_wh",
            "ct2_l2_generated_energy_wh",
            "ct2_l3_generated_energy_wh",
        }

    def test_an_unmapped_bk_prefix_still_stays_unknown(self) -> None:
        # The BK prefixes are enumerated one by one on purpose: a family
        # match would route an unknown model into a parser whose field map
        # it does not share, and a visible skip is worth more than a device
        # full of empty entities.
        assert get_device_type("", "BK99TEST00000001") == "unknown"

    def test_plain_delta_pro_stays_delta(self) -> None:
        # "DELTA Pro" (no "3") keeps its existing Delta behavior.
        assert get_device_type("DELTA Pro", "") == "delta"


def _extract_sensor_keys(var_name: str) -> list[str]:
    """Extract sensor keys from a named list variable.

    Uses runtime import for lists that are dynamically extended (e.g. pack sensors),
    falls back to AST extraction for lists defined purely as literals.
    """
    # Runtime approach - covers dynamically extended lists
    _RUNTIME_MAP = {
        "POWEROCEAN_SENSORS": POWEROCEAN_SENSORS,
        "DELTA2MAX_SENSORS": DELTA2MAX_SENSORS,
        "SMARTPLUG_SENSORS": SMARTPLUG_SENSORS,
        "STREAM_SENSORS": STREAM_SENSORS,
        "STREAM_NUMBERS": STREAM_NUMBERS,
        "STREAM_BINARY_SENSORS": STREAM_BINARY_SENSORS,
        "DELTA2MAX_BINARY_SENSORS": DELTA2MAX_BINARY_SENSORS,
        "DELTA2MAX_SWITCHES": DELTA2MAX_SWITCHES,
        "DELTA2MAX_NUMBERS": DELTA2MAX_NUMBERS,
        "POWEROCEAN_BINARY_SENSORS": POWEROCEAN_BINARY_SENSORS,
        "STREAM_SWITCHES": STREAM_SWITCHES,
        "SMARTPLUG_SWITCHES": SMARTPLUG_SWITCHES,
        "SMARTPLUG_NUMBERS": SMARTPLUG_NUMBERS,
    }
    runtime_list = _RUNTIME_MAP.get(var_name)
    if runtime_list is not None:
        return [item.key for item in runtime_list]

    # Fallback: AST extraction for unknown list names
    source = (REPO_ROOT / "custom_components/ecoflow_energy/const.py").read_text()
    tree = ast.parse(source)
    for node in ast.walk(tree):
        target_name = None
        value = None
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            target_name = node.target.id
            value = node.value
        elif (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
        ):
            target_name = node.targets[0].id
            value = node.value

        if target_name == var_name and isinstance(value, ast.List):
            keys: list[str] = []
            for elt in value.elts:
                if isinstance(elt, ast.Call) and elt.args:
                    first_arg = elt.args[0]
                    if isinstance(first_arg, ast.Constant) and isinstance(
                        first_arg.value, str
                    ):
                        keys.append(first_arg.value)
            return keys
    return []


# EMS and system-level diagnostics, kept apart from the core sensor count so
# that adding one does not silently move the core number.
_PO_EMS_EXTENDED = {
    "ems_charge_upper_limit_pct",
    "ems_discharge_lower_limit_pct",
    "ems_keep_soc_pct",
    "ems_backup_ratio_pct",
    "mppt1_fault_code",
    "mppt2_fault_code",
    "pcs_ac_error_code",
    "pcs_dc_error_code",
    "pcs_ac_warning_code",
    "wifi_status",
    "ethernet_status",
    "cellular_status",
    "ems_led_brightness",
    "ems_work_state",
    "ems_total_battery_capacity_wh",
    "pcs_max_output_power_w",
    "pcs_max_input_power_w",
    "bp_max_charge_power_w",
    "bp_max_discharge_power_w",
    # From the EMS change report cmd_id=17 (run state, fault flags, AFCI)
    # and the two cmd_id=8 fields that had no entity before.
    "mppt1_warning_code",
    "mppt2_warning_code",
    "afci_self_test_result",
    "ems_self_check_state",
    "sys_heat_state",
    "sys_calibration_state",
    "parallel_mode",
    "battery_limit_reason",
    "ems_sg_ready_state",
}


class TestPowerOceanSensors:
    def test_heating_rod_power_is_optional_and_enabled(self):
        sensors = {sensor.key: sensor for sensor in POWEROCEAN_SENSORS}

        heating_rod_power = sensors["heating_rod_power_w"]
        assert heating_rod_power.device_class == "power"
        assert heating_rod_power.state_class == "measurement"
        assert heating_rod_power.disabled_by_default is False
        assert heating_rod_power.unit == "W"
        assert heating_rod_power.entity_category == "diagnostic"
        assert heating_rod_power.suggested_display_precision == 0

    def test_all_four_heating_rod_sensors_are_enabled_accessories(self):
        """Enabled by default (#7): they only exist on a PowerOcean that reports
        a rod, so turning them on clutters nothing."""
        sensors = {sensor.key: sensor for sensor in POWEROCEAN_SENSORS}
        for key in (
            "heating_rod_power_w",
            "heating_rod_water_temp_c",
            "heating_rod_target_power_w",
            "heating_rod_target_temp_c",
        ):
            assert sensors[key].accessory is True, key
            assert sensors[key].disabled_by_default is False, key

    def test_heating_rod_power_sources_and_tank_volume_are_diagnostic_accessories(
        self,
    ):
        """#588: three shares of the rod's power and the tank size, all
        read-only diagnostics that only exist once a rod has reported."""
        sensors = {sensor.key: sensor for sensor in POWEROCEAN_SENSORS}
        for key in (
            "heating_rod_power_from_pv_w",
            "heating_rod_power_from_battery_w",
            "heating_rod_power_from_grid_w",
            "heating_rod_tank_volume_l",
        ):
            assert sensors[key].accessory is True, key
            assert sensors[key].entity_category == "diagnostic", key
            assert sensors[key].disabled_by_default is False, key
        for key in (
            "heating_rod_power_from_pv_w",
            "heating_rod_power_from_battery_w",
            "heating_rod_power_from_grid_w",
        ):
            assert sensors[key].unit == "W", key
            assert sensors[key].device_class == "power", key
            assert sensors[key].state_class == "measurement", key
        assert sensors["heating_rod_tank_volume_l"].unit == "L"
        assert sensors["heating_rod_tank_volume_l"].state_class is None

    def test_keys_unique(self):
        keys = _extract_sensor_keys("POWEROCEAN_SENSORS")
        assert len(keys) > 30, f"Expected 30+ sensors, got {len(keys)}"
        assert len(keys) == len(set(keys)), "Duplicate PowerOcean sensor keys"

    def test_energy_dashboard_sensors_exist(self):
        keys = _extract_sensor_keys("POWEROCEAN_SENSORS")
        for expected in [
            "solar_energy_kwh",
            "home_energy_kwh",
            "grid_import_energy_kwh",
            "grid_export_energy_kwh",
            "batt_charge_energy_kwh",
            "batt_discharge_energy_kwh",
        ]:
            assert expected in keys, f"Missing Energy Dashboard sensor: {expected}"

    def test_mppt_sensor_definitions(self):
        """Four MPPT strings are defined; only the first two are enabled.

        Strings 3 and 4 exist on PowerOcean Plus only. On every other
        PowerOcean the parser never emits those keys, so an enabled entity
        would sit at "unknown" for the lifetime of the installation.
        """
        sensors = {sensor.key: sensor for sensor in POWEROCEAN_SENSORS}
        for index in range(1, 5):
            for suffix in ("power_w", "voltage_v", "current_a"):
                assert f"mppt_pv{index}_{suffix}" in sensors

        for suffix in ("power_w", "voltage_v", "current_a"):
            assert sensors[f"mppt_pv1_{suffix}"].disabled_by_default is False
            assert sensors[f"mppt_pv2_{suffix}"].disabled_by_default is False
            assert sensors[f"mppt_pv3_{suffix}"].disabled_by_default is True
            assert sensors[f"mppt_pv4_{suffix}"].disabled_by_default is True

    def test_existing_sensors_count(self):
        """Core sensor count, excluding optional Plus and extended EMS fields.

        Includes the accessory readings (heating rod, heat pump, wallbox, the 32
        scheduled-charge slots, the 32 feed-to-grid schedule slots and the
        six per-inverter readings of a parallel pair): they are defined on the
        PowerOcean and gated at entity creation, not here.
        """
        keys = _extract_sensor_keys("POWEROCEAN_SENSORS")
        non_pack = [k for k in keys if not k.startswith("pack")]
        mppt_plus = {
            f"mppt_pv{index}_{suffix}"
            for index in (3, 4)
            for suffix in ("power_w", "voltage_v", "current_a")
        }
        ems_extended = _PO_EMS_EXTENDED
        original = [k for k in non_pack if k not in ems_extended and k not in mppt_plus]
        assert len(original) == 156, f"Expected 156 core sensors, got {len(original)}"

    def test_mppt_plus_sensor_count(self):
        """6 PowerOcean Plus MPPT sensors (strings 3 and 4)."""
        keys = _extract_sensor_keys("POWEROCEAN_SENSORS")
        mppt_plus = [k for k in keys if k.startswith(("mppt_pv3_", "mppt_pv4_"))]
        assert len(mppt_plus) == 6, (
            f"Expected 6 Plus MPPT sensors, got {len(mppt_plus)}"
        )

    def test_pack_sensors_count(self):
        """144 pack sensors (6 packs x 24 sensors)."""
        keys = _extract_sensor_keys("POWEROCEAN_SENSORS")
        pack_keys = [k for k in keys if k.startswith("pack")]
        assert len(pack_keys) == 144, f"Expected 144 pack sensors, got {len(pack_keys)}"

    def test_pack_sensors_per_pack(self):
        """Each pack has exactly 24 sensors."""
        keys = _extract_sensor_keys("POWEROCEAN_SENSORS")
        for n in range(1, 7):
            pack_keys = [k for k in keys if k.startswith(f"pack{n}_")]
            assert len(pack_keys) == 24, (
                f"Expected 24 sensors for pack{n}, got {len(pack_keys)}"
            )

    def test_sixth_pack_sensors_exist_and_are_all_disabled(self):
        """Pack 6 has exactly 24 sensors, none enabled by default."""
        pack6 = [s for s in POWEROCEAN_SENSORS if s.key.startswith("pack6_")]
        assert len(pack6) == 24
        assert all(s.disabled_by_default is True for s in pack6)

    def test_pack_count_comes_from_the_parser_constant(self):
        """The sensor list follows the one pack limit of the parser module."""
        from ecoflow_energy.const import POWEROCEAN_MAX_PACKS
        from ecoflow_energy.ecoflow.parsers.powerocean_http import MAX_PACKS

        keys = {s.key for s in POWEROCEAN_SENSORS}
        assert MAX_PACKS == 6
        assert POWEROCEAN_MAX_PACKS == MAX_PACKS
        # The sensor list ends exactly at the shared limit, so a second
        # literal in const.py would show here as a missing or extra pack.
        assert f"pack{MAX_PACKS}_soc" in keys
        assert f"pack{MAX_PACKS + 1}_soc" not in keys

    def test_only_the_first_pack_has_enabled_sensors(self):
        """The enabled pack sensors are exactly the seven Pack 1 core ones."""
        enabled = {
            s.key
            for s in POWEROCEAN_SENSORS
            if s.key.startswith("pack") and not s.disabled_by_default
        }
        assert len(enabled) == 7
        assert all(key.startswith("pack1_") for key in enabled)
        assert "pack1_soc" in enabled
        assert "pack1_power_w" in enabled
        assert "pack1_soh" in enabled
        for n in range(2, 7):
            assert not any(key.startswith(f"pack{n}_") for key in enabled)

    def test_ems_extended_count(self):
        """28 EMS/system extended sensors."""
        keys = _extract_sensor_keys("POWEROCEAN_SENSORS")
        ems_extended = _PO_EMS_EXTENDED
        found = [k for k in keys if k in ems_extended]
        assert len(found) == 28, f"Expected 28 EMS extended sensors, got {len(found)}"

    def test_total_sensor_count(self):
        """Total PowerOcean sensors = 156 + 6 + 144 + 28 = 334."""
        keys = _extract_sensor_keys("POWEROCEAN_SENSORS")
        assert len(keys) == 334, f"Expected 334 total sensors, got {len(keys)}"

    def test_only_soc_has_battery_device_class(self):
        """Only the primary soc_pct should have device_class='battery'.

        Pack SoC and bp_real_soc_pct must NOT use device_class='battery'
        because HA picks battery-class entities for the device header.
        """
        battery_sensors = [s for s in POWEROCEAN_SENSORS if s.device_class == "battery"]
        keys = {s.key for s in battery_sensors}
        assert keys == {"soc_pct"}, (
            f"Expected battery device_class only on {{'soc_pct'}}, but found: {keys}"
        )


class TestDelta2MaxSensors:
    def test_keys_unique(self):
        keys = _extract_sensor_keys("DELTA2MAX_SENSORS")
        assert len(keys) > 40, f"Expected 40+ sensors, got {len(keys)}"
        assert len(keys) == len(set(keys)), "Duplicate Delta sensor keys"

    def test_slave_battery_sensors_exist(self):
        keys = _extract_sensor_keys("DELTA2MAX_SENSORS")
        for pack in (1, 2):
            prefix = f"slave{pack}"
            for suffix in (
                "_soc",
                "_soh",
                "_voltage_v",
                "_current_a",
                "_temp_c",
                "_cycles",
                "_in_w",
                "_out_w",
                "_remain_cap_mah",
                "_full_cap_mah",
                "_max_cell_vol_mv",
                "_min_cell_vol_mv",
                "_max_cell_temp_c",
                "_min_cell_temp_c",
                "_max_mos_temp_c",
                "_err_code",
            ):
                assert f"{prefix}{suffix}" in keys, (
                    f"Missing slave sensor: {prefix}{suffix}"
                )

    def test_slave_sensors_count(self):
        keys = _extract_sensor_keys("DELTA2MAX_SENSORS")
        slave_keys = [k for k in keys if k.startswith("slave")]
        assert len(slave_keys) == 32, (
            f"Expected 32 slave sensors, got {len(slave_keys)}"
        )

    def test_only_soc_sensors_have_battery_device_class(self):
        """Only the primary SoC sensor should have device_class='battery'.

        SoH, secondary SoC variants (bms_precise_soc, ems_lcd_soc,
        ems_precise_soc) and slave-pack SoC must NOT use
        device_class='battery' because HA picks battery-class entities
        for the device header.
        """
        battery_sensors = [s for s in DELTA2MAX_SENSORS if s.device_class == "battery"]
        keys = {s.key for s in battery_sensors}
        assert keys == {"soc"}, (
            f"Expected battery device_class only on {{'soc'}}, but found: {keys}"
        )

    def test_soh_no_battery_device_class(self):
        """SoH sensors (main + slave) must not have device_class='battery'."""
        soh_sensors = [s for s in DELTA2MAX_SENSORS if "soh" in s.key]
        for s in soh_sensors:
            assert s.device_class != "battery", (
                f"{s.key} has device_class='battery' but SoH is not SoC"
            )

    def test_switch_defs_unique(self):
        keys = _extract_sensor_keys("DELTA2MAX_SWITCHES")
        assert len(keys) == 7
        assert len(keys) == len(set(keys))

    def test_number_defs_unique(self):
        keys = _extract_sensor_keys("DELTA2MAX_NUMBERS")
        assert len(keys) == 8
        assert len(keys) == len(set(keys))


class TestSmartPlugEntities:
    def test_sensor_keys_unique(self):
        keys = _extract_sensor_keys("SMARTPLUG_SENSORS")
        assert len(keys) >= 11, f"Expected 11+ sensors, got {len(keys)}"
        assert len(keys) == len(set(keys)), "Duplicate Smart Plug sensor keys"

    def test_number_defs_unique(self):
        keys = _extract_sensor_keys("SMARTPLUG_NUMBERS")
        assert len(keys) == 2
        assert len(keys) == len(set(keys))
        assert "led_brightness" in keys
        assert "max_watts" in keys

    def test_switch_defs_unique(self):
        keys = _extract_sensor_keys("SMARTPLUG_SWITCHES")
        assert len(keys) == 1
        assert "plug_switch" in keys


class TestStreamEntities:
    def test_sensor_keys_unique(self) -> None:
        keys = _extract_sensor_keys("STREAM_SENSORS")
        assert len(keys) >= 10, f"Expected 10+ sensors, got {len(keys)}"
        assert len(keys) == len(set(keys)), "Duplicate Stream sensor keys"

    def test_core_stream_sensors_exist(self) -> None:
        keys = _extract_sensor_keys("STREAM_SENSORS")
        for expected in (
            "soc_pct",
            "batt_w",
            "batt_charge_power_w",
            "batt_discharge_power_w",
            "ac_grid_connection_power_w",
            "ac_voltage_v",
            "ac_frequency_hz",
            "backup_reserve_pct",
        ):
            assert expected in keys, f"Missing Stream sensor: {expected}"

    def test_meter_dependent_stream_sensors_disabled_by_default(self) -> None:
        sensors = {sensor.key: sensor for sensor in STREAM_SENSORS}
        for key in (
            "solar_w",
            "home_w",
            "grid_w",
            "solar_energy_kwh",
            "home_energy_kwh",
        ):
            assert sensors[key].disabled_by_default is True
            assert sensors[key].entity_category == "diagnostic"

    def test_stream_raw_battery_energy_not_exposed(self) -> None:
        keys = _extract_sensor_keys("STREAM_SENSORS")
        assert "batt_charge_energy_wh" not in keys
        assert "batt_discharge_energy_wh" not in keys

    def test_stream_battery_capacity_ah_is_diagnostic(self) -> None:
        sensors = {sensor.key: sensor for sensor in STREAM_SENSORS}
        for key in ("batt_charge_capacity_ah", "batt_discharge_capacity_ah"):
            assert sensors[key].disabled_by_default is True
            assert sensors[key].entity_category == "diagnostic"

    def test_switch_defs_unique(self) -> None:
        keys = _extract_sensor_keys("STREAM_SWITCHES")
        assert keys == ["ac_outlet_1_switch", "ac_outlet_2_switch"]

    def test_binary_sensor_defs_unique(self) -> None:
        keys = _extract_sensor_keys("STREAM_BINARY_SENSORS")
        assert keys == ["ac_outlet_1_enabled", "ac_outlet_2_enabled"]

    def test_number_defs_unique(self) -> None:
        keys = _extract_sensor_keys("STREAM_NUMBERS")
        assert keys == [
            "stream_charge_limit",
            "stream_discharge_limit",
            "led_brightness",
            "backup_reserve",
        ]

    def test_only_soc_has_battery_device_class(self) -> None:
        """Only the primary soc_pct should have device_class='battery'.

        soc_precise_pct and bms_soh_pct are percentages too, but must NOT
        use device_class='battery' because HA picks battery-class entities
        for the device header (Issue #32).
        """
        battery_sensors = [s for s in STREAM_SENSORS if s.device_class == "battery"]
        keys = {s.key for s in battery_sensors}
        assert keys == {"soc_pct"}, (
            f"Expected battery device_class only on {{'soc_pct'}}, but found: {keys}"
        )

    def test_soh_and_precise_soc_no_battery_device_class(self) -> None:
        """SoH and precise-SoC variants must not have device_class='battery'."""
        for s in STREAM_SENSORS:
            if s.key in ("bms_soh_pct", "soc_precise_pct"):
                assert s.device_class != "battery", (
                    f"{s.key} has device_class='battery' but is not the primary SoC"
                )


class TestStreamAC5000GridCharge:
    def test_counter_is_only_integrated_for_stream_ac_5000(self) -> None:
        from ecoflow_energy import const

        power_key = "batt_charge_from_grid_w"
        energy_key = "batt_charge_from_grid_energy_kwh"
        assert const.STREAMAC5000_POWER_TO_ENERGY[power_key] == energy_key
        for name, mapping in vars(const).items():
            if (
                name.endswith("_POWER_TO_ENERGY")
                and name != "STREAMAC5000_POWER_TO_ENERGY"
            ):
                assert energy_key not in mapping.values(), name
            if name.endswith("_ENERGY_FROM_API"):
                assert energy_key not in {target for _, target in mapping}, name

    def test_sensor_definitions(self) -> None:
        from ecoflow_energy.const import STREAMAC5000_SENSORS

        sensors = {sensor.key: sensor for sensor in STREAMAC5000_SENSORS}
        power = sensors["batt_charge_from_grid_w"]
        assert power.name == "Battery Charge From Grid"
        assert power.unit == "W"
        assert power.device_class == "power"
        assert power.state_class == "measurement"
        assert power.entity_category == "diagnostic"
        assert power.disabled_by_default is True
        assert power.icon == "mdi:battery-charging-outline"
        assert power.suggested_display_precision == 0
        assert power.accessory is False

        energy = sensors["batt_charge_from_grid_energy_kwh"]
        assert energy.name == "Battery Charge Energy From Grid"
        assert energy.unit == "kWh"
        assert energy.device_class == "energy"
        assert energy.state_class == "total_increasing"
        assert energy.entity_category is None
        assert energy.disabled_by_default is False
        assert energy.icon == "mdi:transmission-tower-import"
        assert energy.suggested_display_precision == 2
        assert energy.accessory is False


class TestDelta3Energy:
    """Delta 3 Energy Dashboard sensors are integrated from live power keys."""

    ENERGY_KEYS = (
        "solar_energy_kwh",
        "solar2_energy_kwh",
        "ac_in_energy_kwh",
        "out_energy_kwh",
    )

    def test_energy_dashboard_sensors_exist(self) -> None:
        sensors = {s.key: s for s in DELTA3_SENSORS}
        for key in self.ENERGY_KEYS:
            assert key in sensors, f"Missing Delta 3 energy sensor: {key}"
            s = sensors[key]
            assert s.device_class == "energy", f"{key} must be device_class=energy"
            assert s.state_class == "total_increasing", (
                f"{key} must be total_increasing"
            )
            assert s.unit == "kWh", f"{key} must be kWh"

    def test_power_to_energy_mapping(self) -> None:
        assert DELTA3_POWER_TO_ENERGY == {
            "pv1_in_w": "solar_energy_kwh",
            "pv2_in_w": "solar2_energy_kwh",
            "ac_in_w": "ac_in_energy_kwh",
            "pow_out_sum_w": "out_energy_kwh",
        }
        sensor_keys = {s.key for s in DELTA3_SENSORS}
        for power_key, energy_key in DELTA3_POWER_TO_ENERGY.items():
            assert power_key in sensor_keys, f"Source power sensor missing: {power_key}"
            assert energy_key in sensor_keys, (
                f"Target energy sensor missing: {energy_key}"
            )


class TestPowerOceanPerInverterSensors:
    """The six per-inverter readings of a parallel pair (#436)."""

    def test_they_are_enhanced_only_accessories(self):
        """The 96/50 list only arrives on the app channel and only from a
        pair: with developer keys, or on a single unit, they would be created
        and never fill."""
        from ecoflow_energy.const import POWEROCEAN_SENSORS

        defs = [s for s in POWEROCEAN_SENSORS if s.key.startswith("inverter_")]
        assert {d.key for d in defs} == {
            f"inverter_{n}_{suffix}"
            for n in (1, 2)
            for suffix in ("solar_w", "batt_w", "soc_pct")
        }
        for definition in defs:
            assert definition.enhanced_only, definition.key
            assert definition.accessory, definition.key


class TestBatteryDeviceClassSingleton:
    """At most one battery device_class sensor per device type.

    HA uses the battery-class entity for the device-card header; more
    than one makes the header pick arbitrarily.
    """

    def test_at_most_one_battery_device_class_per_device_type(self):
        import re as _re

        from ecoflow_energy import const as _const

        for name in dir(_const):
            if not _re.fullmatch(r"[A-Z0-9]+_SENSORS", name):
                continue
            sensor_list = getattr(_const, name)
            battery_keys = [s.key for s in sensor_list if s.device_class == "battery"]
            assert len(battery_keys) <= 1, (
                f"{name} has multiple battery device_class sensors: "
                f"{battery_keys} - HA uses battery-class for the device header"
            )


class TestEnergySensorPrecision:
    """kWh sensors must keep sub-kWh resolution.

    suggested_display_precision is applied to the state, not only to the
    display, so a precision of 0 stores whole kWh and destroys the resolution
    the device actually reports. On a lifetime counter that makes day-to-day
    deltas unusable: every reading carries up to 0.5 kWh of rounding, and a
    delta across several packs accumulates it.
    """

    def test_no_kwh_sensor_rounds_to_whole_kwh(self):
        import re as _re

        from ecoflow_energy import const as _const

        offenders = []
        for name in dir(_const):
            if not _re.fullmatch(r"[A-Z0-9]+_SENSORS", name):
                continue
            for sensor in getattr(_const, name):
                if sensor.unit == "kWh" and sensor.suggested_display_precision == 0:
                    offenders.append(f"{name}.{sensor.key}")

        assert not offenders, (
            "kWh sensors rounded to whole kWh in the stored state: "
            f"{offenders} - use a precision of at least 2"
        )


# Sensors that carry a numeric value but deliberately hold no precision, with
# the reason. Anything added here is a decision someone made on purpose, which
# is the point: the test below refuses the silent version of that decision.
_PRECISION_WAIVED = {
    "pcs_power_factor": (
        "a ratio between 0 and 1, so any whole-number rounding erases it"
    ),
    "ev_vehicle_id": (
        "the wallbox reports the vehicle as a string, so there is no number "
        "to round - the charger sends '653', not 653"
    ),
    "ev_session_start_ts": (
        "a timestamp entity, rendered as a datetime rather than a number, so "
        "a display precision has nothing to act on"
    ),
    "local_system_alerts": (
        "text, the active alert codes separated by commas or 'none', so there "
        "is no number to round"
    ),
    "fault_codes": (
        "text, the active fault codes in decimal separated by commas or 'none', "
        "so there is no number to round"
    ),
}

# One waiver per schedule slot the device can report. The window is a text
# reading built from the two edges of the task, so there is no number to
# round; the slots are generated from the same cap the parser uses.
_PRECISION_WAIVED.update(
    {
        f"schedule_{_index}_window": (
            "the charge window is text, 'HH:MM-HH:MM', so there is no number to round"
        )
        for _index in range(1, SCHEDULE_MAX_INDEX + 1)
    }
)
_PRECISION_WAIVED.update(
    {
        f"feed_schedule_{_index}_window": (
            "the feed-to-grid window is text, one or two 'HH:MM-HH:MM' spans, "
            "so there is no number to round"
        )
        for _index in range(1, SCHEDULE_MAX_INDEX + 1)
    }
)

# Key endings that can only ever name a whole number: a fault or error code, a
# cycle counter, a cell count, a number of packs. None of them has a fractional
# reading on any device or firmware, so all of them round to 0 places.
_INTEGER_ONLY_SUFFIXES = (
    "_code",
    "_cycles",
    "_count",
    "_alive_num",
    "_online_sum",
)


class TestIntegerSensorPrecision:
    """Whole-number sensors must say so, or they are shown with a decimal.

    The mirror image of the kWh rule above. Every parser in this integration
    converts what it reads to a float (`_safe_float`, or `float(value)` in the
    Delta MQTT path), so a cycle count of 412 reaches the entity as 412.0.
    `_round_value` in sensor.py only casts back to int when a precision of 0
    is set, and without it Home Assistant stores and shows "412.0" for a
    counter that cannot have a fractional part (#220).

    A count is the case where this is most obviously wrong: "3.0 battery
    packs" is not a rounding artefact a user can ignore, it reads as though
    the number could have been 3.5.
    """

    def _sensor_lists(self):
        # Keyed on content, not on the variable name: a list whose elements
        # are sensor definitions is a sensor list. A name pattern would
        # silently skip a future `STREAM_MICRO_SENSORS`-style list, and a
        # silently skipped list is exactly the regression this class exists
        # to refuse.
        from ecoflow_energy import const as _const

        for name in dir(_const):
            value = getattr(_const, name)
            if (
                isinstance(value, list)
                and value
                and all(isinstance(item, _const.EcoFlowSensorDef) for item in value)
            ):
                yield name, value

    def test_discovery_sees_every_known_sensor_list(self):
        """The discovery above must never quietly find nothing.

        If a refactor renames the definition class or turns the lists into
        tuples, `_sensor_lists` would yield an empty set and every test in
        this class would pass vacuously. Pinning the known lists as a floor
        turns that silence into a failure; new lists are picked up without
        being named here.
        """
        found = {name for name, _sensors in self._sensor_lists()}
        expected = {
            "POWEROCEAN_SENSORS",
            "DELTA2MAX_SENSORS",
            "SMARTPLUG_SENSORS",
            "STREAM_SENSORS",
            "STREAMAC5000_SENSORS",
            "DELTA3_SENSORS",
        }
        missing = expected - found
        assert not missing, (
            f"sensor list discovery no longer sees {sorted(missing)}; "
            "the precision rules below are not being checked against them"
        )

    def test_counters_and_codes_round_to_whole_numbers(self):
        """The rule itself, keyed on what the sensor is rather than on a count.

        A new `mppt3_fault_code` or `pack6_cycles` added without the attribute
        fails here, and so does one that regresses to a fractional precision.
        Naming is the only signal available at definition level, but it is a
        reliable one for this family: every key ending this way is a code or a
        tally, and none of them is enum-backed.
        """
        offenders = []
        for list_name, sensors in self._sensor_lists():
            for sensor in sensors:
                if not sensor.key.endswith(_INTEGER_ONLY_SUFFIXES):
                    continue
                if sensor.options:
                    # Resolves to a translated string, so it has no numeric
                    # display for a precision to apply to.
                    continue
                if sensor.suggested_display_precision != 0:
                    offenders.append(
                        f"{list_name}.{sensor.key} "
                        f"(precision={sensor.suggested_display_precision})"
                    )

        assert not offenders, (
            "these sensors can only hold whole numbers but do not round to "
            "one, so Home Assistant shows them with a decimal:\n  "
            + "\n  ".join(offenders)
            + "\n  add suggested_display_precision=0"
        )

    def test_every_numeric_sensor_states_its_precision(self):
        """No numeric sensor may leave its precision to whatever the parser did.

        Broader than the suffix rule and the reason #220 covered 42 definitions
        rather than the three that were reported: an unset precision means the
        stored state is whatever float the parser happened to produce. A sensor
        that genuinely needs fractional digits belongs in _PRECISION_WAIVED with
        its reason, so the next reader can see it was chosen and not forgotten.
        """
        undeclared = []
        for list_name, sensors in self._sensor_lists():
            for sensor in sensors:
                if sensor.suggested_display_precision is not None:
                    continue
                if sensor.options:
                    continue
                if sensor.key in _PRECISION_WAIVED:
                    continue
                undeclared.append(f"{list_name}.{sensor.key}")

        assert not undeclared, (
            "numeric sensors without a display precision:\n  "
            + "\n  ".join(undeclared)
            + "\n  set suggested_display_precision, or waive it in "
            "_PRECISION_WAIVED with a reason"
        )

    def test_the_waiver_list_stays_honest(self):
        """A waiver for a sensor that no longer exists, or that has since been
        given a precision, is a stale exemption that would hide the next one."""
        by_key = {
            sensor.key: sensor
            for _name, sensors in self._sensor_lists()
            for sensor in sensors
        }

        for waived in _PRECISION_WAIVED:
            assert waived in by_key, f"{waived} is waived but no longer defined"
            assert by_key[waived].suggested_display_precision is None, (
                f"{waived} now declares a precision and no longer needs a waiver"
            )


class TestBinarySensors:
    def test_powerocean_binary_sensors(self):
        keys = _extract_sensor_keys("POWEROCEAN_BINARY_SENSORS")
        # PowerOcean has no binary sensors in Standard Mode
        assert isinstance(keys, list)

    def test_delta_binary_sensors(self):
        keys = _extract_sensor_keys("DELTA2MAX_BINARY_SENSORS")
        assert len(keys) >= 4
        assert "ac_enabled" in keys


# ---------------------------------------------------------------------------
# Mode reach
# ---------------------------------------------------------------------------

# Key families the Standard-Mode parsers build with an f-string, so a literal
# search of the source cannot find them. Verified against powerocean_http.py:
# pack{n}_ (line 122, 504), mppt_pv{n}_ (230), grid_phase_{a,b,c}_ (246, 253).
_DYNAMIC_KEY_FAMILIES = ("pack", "mppt_pv", "grid_phase_")

# Sources for the two device families whose Enhanced-only reach was wrong in
# the 1.16.0 betas. Each entry is (definition list, Standard-Mode parser).
_STANDARD_MODE_SOURCES = (
    ("DELTA3_SENSORS", DELTA3_SENSORS, "delta3_http.py"),
    # Controls belong here too. A select that Standard Mode cannot read is the
    # same failure as a sensor it cannot fill, with a write on top.
    ("DELTA3_SELECTS", DELTA3_SELECTS, "delta3_http.py"),
    ("POWEROCEAN_SENSORS", POWEROCEAN_SENSORS, "powerocean_http.py"),
    ("POWEROCEAN_BINARY_SENSORS", POWEROCEAN_BINARY_SENSORS, "powerocean_http.py"),
    ("DELTAPRO_SENSORS", DELTAPRO_SENSORS, "delta_pro_http.py"),
    ("DELTAPRO_BINARY_SENSORS", DELTAPRO_BINARY_SENSORS, "delta_pro_http.py"),
)

_PARSER_DIR = (
    Path(__file__).parent.parent
    / "custom_components"
    / "ecoflow_energy"
    / "ecoflow"
    / "parsers"
)


def _integrator_derived_keys() -> set[str]:
    """Energy keys the Riemann integrator produces, not any parser."""
    import ecoflow_energy.const as const_module

    derived: set[str] = set()
    for name in dir(const_module):
        if name.endswith("_POWER_TO_ENERGY"):
            derived |= set(getattr(const_module, name).values())
    return derived


class TestModeReach:
    """Every entity offered in Standard Mode must have a Standard-Mode source.

    The heating rod shipped reading from a quota that account sign-in never
    polls, and the fix for it left the mirror image in place: 37 definitions
    whose only source is the protobuf push path were offered with developer
    keys, 8 of them enabled by default. Both are the same mistake - an entity
    created against a path that does not run for that user. Nothing failed,
    because a permanently empty sensor looks exactly like a device that has
    not reported yet.

    A definition that this test cannot trace to a Standard-Mode parser is
    either Enhanced-only and needs the flag, or it is reachable in a way the
    test does not know about and belongs in one of the two lists above. Both
    outcomes are a decision someone has to make on purpose.
    """

    def test_every_standard_mode_key_has_a_standard_mode_source(self) -> None:
        derived = _integrator_derived_keys()
        unreachable: list[str] = []

        for list_name, defs, parser_file in _STANDARD_MODE_SOURCES:
            source = (_PARSER_DIR / parser_file).read_text()
            for defn in defs:
                if getattr(defn, "enhanced_only", False):
                    continue
                if getattr(defn, "accessory", False):
                    continue
                if defn.key in derived:
                    continue
                if defn.key.startswith(_DYNAMIC_KEY_FAMILIES):
                    continue
                if defn.key not in source:
                    unreachable.append(f"{list_name}.{defn.key} ({parser_file})")

        assert not unreachable, (
            "these entities are created in Standard Mode but nothing there can "
            "fill them:\n  " + "\n  ".join(unreachable)
        )

    def test_the_flag_is_not_applied_where_a_source_exists(self) -> None:
        """The opposite error: hiding an entity that Standard Mode could fill.

        A guard, not a regression detector: it passes before this change as
        well, because the error it looks for was never made. It earns its
        place by making the next batch of flags cheap to trust.
        """
        wrongly_hidden: list[str] = []

        for list_name, defs, parser_file in _STANDARD_MODE_SOURCES:
            source = (_PARSER_DIR / parser_file).read_text()
            for defn in defs:
                if not getattr(defn, "enhanced_only", False):
                    continue
                if defn.key in source:
                    wrongly_hidden.append(f"{list_name}.{defn.key} ({parser_file})")

        assert not wrongly_hidden, (
            "marked Enhanced-only although the Standard-Mode parser names them:\n  "
            + "\n  ".join(wrongly_hidden)
        )


class TestFrameCaptureFootprint:
    """The stated worst case has to be the one the constants produce.

    The frame capture comments are the only place the memory cost of the
    buffers is written down, and the only reason anyone can audit them. A
    comment that says 30 KiB next to constants that produce 120 KiB is worse
    than no comment, because it is trusted.
    """

    # "20 * 3 * 2048 B = 122 880 B (120 KiB)" - thousands are spaced, so the
    # result is read back with its spaces removed.
    _ARITHMETIC = re.compile(r"(\d+) \* (\d+) \* (\d+) B = ([\d ]+?) B \((\d+) KiB\)")

    def _statements(self) -> list[tuple[int, int, int, int, int]]:
        source = (REPO_ROOT / "custom_components/ecoflow_energy/const.py").read_text()
        return [
            (
                int(keys),
                int(per_key),
                int(budget),
                int(total.replace(" ", "")),
                int(kib),
            )
            for keys, per_key, budget, total, kib in self._ARITHMETIC.findall(source)
        ]

    def test_every_worst_case_multiplies_out(self) -> None:
        statements = self._statements()

        assert statements, "no footprint arithmetic found in const.py"
        for keys, per_key, budget, total, kib in statements:
            assert keys * per_key * budget == total
            assert total == kib * 1024

    def test_every_worst_case_uses_the_real_constants(self) -> None:
        """A comment may only multiply numbers the code actually holds."""
        buffers = {
            (RAW_FRAME_LOG_KEYS_MAX, RAW_FRAME_LOG_PER_KEY_MAX),
            (RAW_FRAME_KEYS_MAX, RAW_FRAME_PER_KEY_MAX),
            (RAW_FRAME_WINDOW_KEYS_MAX, RAW_FRAME_PER_KEY_MAX),
        }
        budgets = {
            RAW_FRAME_MAX_BYTES,
            RAW_FRAME_BUNDLE_MAX_BYTES,
            RAW_FRAME_BUNDLE_HARD_CAP,
        }

        for keys, per_key, budget, _total, _kib in self._statements():
            assert (keys, per_key) in buffers
            assert budget in budgets

    def test_both_buffers_state_their_worst_case(self) -> None:
        """Neither buffer may lose its figure to an edit of the other."""
        stated = {(keys, per_key) for keys, per_key, *_ in self._statements()}

        assert (RAW_FRAME_LOG_KEYS_MAX, RAW_FRAME_LOG_PER_KEY_MAX) in stated
        assert (RAW_FRAME_KEYS_MAX, RAW_FRAME_PER_KEY_MAX) in stated
        assert (RAW_FRAME_WINDOW_KEYS_MAX, RAW_FRAME_PER_KEY_MAX) in stated

    def test_the_window_only_widens_the_buffer(self) -> None:
        """The opt-in window may grow the buffer, never shrink it (#731)."""
        assert RAW_FRAME_WINDOW_KEYS_MAX > RAW_FRAME_LOG_KEYS_MAX
        assert RAW_FRAME_WINDOW_WRITE_RESERVE > WRITE_CLASS_RESERVE

    def test_the_bundle_budget_is_the_larger_one(self) -> None:
        """Inverted, the split would cut exactly the frames it exists for."""
        assert RAW_FRAME_BUNDLE_MAX_BYTES > RAW_FRAME_MAX_BYTES

    # The widest get-all measured on real hardware, in bytes. A PowerOcean
    # (J327, issue #225) bundled 2906 B where the cap stood at 2048, and the
    # eight command types in the tail reached the download as names with no
    # bytes behind them.
    _WIDEST_OBSERVED_BUNDLE = 2906

    def test_the_bundle_budget_carries_the_widest_observed_get_all(self) -> None:
        """The cap is sized by hardware, not by what happens to be committed.

        The tracked fixtures top out at 1465 B, which is the number the 2048 B
        cap was derived from - so a fixture-derived assertion would have passed
        throughout and caught nothing.

        Nor can the frame that outgrew it become a fixture. Not because of its
        serial: masking is length-preserving and a masked bundle fixture
        already exists. Because under the old cap its bytes past 2048 were
        never captured at all - what survives is a 2048 B prefix beside a
        recorded size of 2906. The figure therefore lives here, with its
        provenance, until a download taken under the new cap can replace it.
        """
        assert RAW_FRAME_BUNDLE_MAX_BYTES >= self._WIDEST_OBSERVED_BUNDLE

    # The widest bundle measured on real hardware, in bytes, and how many
    # messages it carried. An Ocean 2 (RE11, issue #145) bundles its battery
    # report as 12 to 14 messages at 4956 to 5899 B; all nine in a 16 hour
    # capture were cut at 4096. Same provenance problem as the figure above:
    # what survives of that frame is a 4096 B prefix beside a recorded size,
    # so it cannot become a fixture until a download taken under this budget
    # replaces it.
    _WIDEST_OBSERVED_BUNDLE_BYTES = 5899
    _WIDEST_OBSERVED_BUNDLE_MESSAGES = 14

    def test_the_cap_is_above_the_floor(self) -> None:
        """Inverted, the cap would undo the floor for every bundle."""
        assert RAW_FRAME_BUNDLE_HARD_CAP > RAW_FRAME_BUNDLE_MAX_BYTES

    def test_the_widest_observed_bundle_survives_whole(self) -> None:
        """Both halves have to hold, not just the cap.

        The width claim carries this frame and the cap has to leave it alone.
        Asserting only against the cap would pass with a message budget of
        one byte.
        """
        budget = min(
            RAW_FRAME_BUNDLE_HARD_CAP,
            max(
                RAW_FRAME_BUNDLE_MAX_BYTES,
                self._WIDEST_OBSERVED_BUNDLE_MESSAGES * RAW_FRAME_MAX_BYTES,
            ),
        )

        assert budget >= self._WIDEST_OBSERVED_BUNDLE_BYTES

    def test_the_bundle_budget_carries_every_tracked_fixture(self) -> None:
        """Whatever a fixture holds must survive the budget whole.

        Judged by the budget the capture path actually grants a frame, from
        the frame's own header count, not by the floor alone: a pair of J32E
        bundles 35 messages into 7791 B (#347), which the floor would cut and
        the per-message budget carries. A frame whose headers do not decode
        counts as one message, the same rule `frame_budget` applies.
        """
        from ecoflow_energy.ecoflow.frame_capture import frame_budget
        from ecoflow_energy.ecoflow.proto.decoder import decode_header_message

        checked = 0
        for path in sorted((REPO_ROOT / "tests/fixtures").rglob("*.json")):
            for frame in _captured_frames(json.loads(path.read_text())):
                raw = bytes.fromhex(frame)
                try:
                    headers, _ = decode_header_message(raw)
                except Exception:  # noqa: BLE001
                    headers = []
                budget = frame_budget(
                    headers or [],
                    RAW_FRAME_MAX_BYTES,
                    RAW_FRAME_BUNDLE_MAX_BYTES,
                    RAW_FRAME_BUNDLE_HARD_CAP,
                )
                checked += 1
                assert len(raw) <= budget, (
                    f"{path.name} holds a {len(raw)} B frame of "
                    f"{len(headers or [])} messages the budget would cut"
                )

        # 245 frames on 2026-09-13; a floor near the count, not at one, so a
        # helper that stops yielding frames cannot pass as a clean sweep.
        assert checked >= 200, f"only {checked} captured frames under tests/fixtures"


class TestTheScheduleChargePowerCeiling:
    """The table mirrors the app's own prompt, so a prefix that moves model
    changes what the slider offers. Nothing on the wire carries this range."""

    def test_every_mapped_prefix_gets_its_own_ceiling(self) -> None:
        from ecoflow_energy.ecoflow.const import schedule_power_max_w

        assert schedule_power_max_w("HJ31TEST00000001") == 10000
        assert schedule_power_max_w("HJ35TEST00000001") == 6000
        assert schedule_power_max_w("HJ36TEST00000001") == 8000
        assert schedule_power_max_w("HJ37TEST00000001") == 12000
        assert schedule_power_max_w("J329TEST00000001") == 6000
        assert schedule_power_max_w("J32DTEST00000001") == 6000
        assert schedule_power_max_w("R372TEST00000001") == 29900

    def test_an_unmapped_prefix_falls_back_to_its_family(self) -> None:
        """A new PowerOcean prefix lands on what its family carries rather
        than on the builder's guard, which is three times the largest ceiling
        any model has."""
        from ecoflow_energy.ecoflow.const import schedule_power_max_w

        assert schedule_power_max_w("HJ39TEST00000001") == 10000
        assert schedule_power_max_w("J32XTEST00000001") == 6000
        assert schedule_power_max_w("R373TEST00000001") == 29900
        assert schedule_power_max_w("R379TEST00000001") == 29900
        assert schedule_power_max_w("ZZZZTEST00000001") == 10000
        assert schedule_power_max_w("") == 10000

    def test_the_lookup_ignores_serial_case(self) -> None:
        from ecoflow_energy.ecoflow.const import schedule_power_max_w

        assert schedule_power_max_w("hj37test00000001") == 12000

    def test_a_parallel_single_phase_pair_doubles_the_ceiling(self) -> None:
        """The app multiplies the single-phase ceiling by the linked units.
        Two J329 inverters (6000 W each) are offered 12000 W, while the
        single-unit default and the three-phase table are unchanged."""
        from ecoflow_energy.ecoflow.const import schedule_power_max_w

        assert schedule_power_max_w("J329TEST00000001", 2) == 12000
        assert schedule_power_max_w("J32ETEST00000001", 2) == 12000
        assert schedule_power_max_w("J329TEST00000001", 1) == 6000
        assert schedule_power_max_w("HJ31TEST00000001", 2) == 10000
        assert schedule_power_max_w("R372TEST00000001", 2) == 29900

    def test_parallel_units_are_counted_from_the_per_inverter_readings(self) -> None:
        """The pair puts inverter_N_{soc_pct,solar_w,batt_w} keys beside the
        system totals; a single unit sends none, and an empty, non-finite, or
        invalid slot does not count."""
        from ecoflow_energy.ecoflow.const import powerocean_parallel_units

        assert powerocean_parallel_units(None) == 1
        assert powerocean_parallel_units({"soc_pct": 89}) == 1
        assert powerocean_parallel_units({"inverter_1_soc_pct": 89}) == 1
        assert (
            powerocean_parallel_units(
                {"soc_pct": 89, "inverter_1_soc_pct": 89, "inverter_2_soc_pct": 84}
            )
            == 2
        )
        assert (
            powerocean_parallel_units(
                {"inverter_1_soc_pct": 89, "inverter_2_soc_pct": None}
            )
            == 1
        )
        assert (
            powerocean_parallel_units(
                {"inverter_1_solar_w": 120, "inverter_2_solar_w": 80}
            )
            == 2
        )
        assert (
            powerocean_parallel_units(
                {
                    "inverter_1_batt_w": 120,
                    "inverter_2_batt_w": 0,
                    "inverter_2_soc_pct": None,
                }
            )
            == 2
        )
        assert (
            powerocean_parallel_units(
                {
                    "inverter_1_soc_pct": 89,
                    "inverter_2_soc_pct": None,
                    "inverter_2_batt_w": 0,
                }
            )
            == 2
        )
        assert (
            powerocean_parallel_units(
                {"inverter_1_soc_pct": True, "inverter_2_soc_pct": 84}
            )
            == 1
        )
        assert (
            powerocean_parallel_units(
                {
                    "inverter_1_solar_w": float("nan"),
                    "inverter_2_batt_w": float("inf"),
                }
            )
            == 1
        )
        assert (
            powerocean_parallel_units(
                {
                    "inverter_0_soc_pct": 80,
                    "inverter_-1_soc_pct": 80,
                    "inverter_1_soc_pct": 89,
                }
            )
            == 1
        )

    def test_the_floor_is_a_hundred_watts_per_online_pack(self) -> None:
        from ecoflow_energy.ecoflow.const import schedule_power_min_w

        assert schedule_power_min_w(1) == 100
        assert schedule_power_min_w(2) == 200
        assert schedule_power_min_w(6) == 600

    def test_an_unreported_pack_count_never_yields_zero(self) -> None:
        """The app cannot send 0 W, so what the device does with it has never
        been seen."""
        from ecoflow_energy.ecoflow.const import schedule_power_min_w

        assert schedule_power_min_w(None) == 100
        assert schedule_power_min_w(0) == 100


class TestDeviceLogTag:
    """PLAN-124: a one-way tag that names a device in a log without
    carrying more of the serial than the four-character prefix already on
    every other line (ADR-019)."""

    def test_fixed_vector(self) -> None:
        """Pinned so a hash-library change is caught, not just a shape change."""
        from ecoflow_energy.ecoflow.const import device_log_tag

        assert device_log_tag("TEST1234567890AB") == "TEST-5076"

    def test_two_serials_sharing_a_prefix_get_different_tags(self) -> None:
        """The reporter's own case: two J32E units, identical at four
        characters on every other line - the tag is the only thing left
        that can tell them apart."""
        from ecoflow_energy.ecoflow.const import device_log_tag

        tag_a = device_log_tag("J32EZEH400000001")
        tag_b = device_log_tag("J32EZEH400000002")
        assert tag_a != tag_b
        assert tag_a.startswith("J32E-")
        assert tag_b.startswith("J32E-")

    def test_the_tag_carries_no_character_of_the_hidden_serial(self) -> None:
        """Decision 1: the hash half must not merely re-spell sn[4:] - it is
        a one-way hash, not a second slice of the serial."""
        from ecoflow_energy.ecoflow.const import device_log_tag

        sn = "TEST1234567890AB"
        tag = device_log_tag(sn)
        _, _, hash_part = tag.partition("-")
        assert hash_part not in sn[4:]

    def test_short_input_is_returned_unchanged(self) -> None:
        """Nothing to protect, nothing to hash, below the four-character floor."""
        from ecoflow_energy.ecoflow.const import device_log_tag

        assert device_log_tag("R35") == "R35"
        assert device_log_tag("") == ""


class TestWave3Sensors:
    """WAVE 3 (AC71, #161, PLAN-047 Phase B) entity list shape."""

    def test_counts_and_unique_keys(self) -> None:
        assert len(WAVE3_SENSORS) == 19
        assert len(WAVE3_BINARY_SENSORS) == 5
        assert len(WAVE3_SWITCHES) == 5
        assert len(WAVE3_NUMBERS) == 6
        assert len(WAVE3_SELECTS) == 5

        sensor_keys = [s.key for s in WAVE3_SENSORS]
        assert len(sensor_keys) == len(set(sensor_keys))

        binary_keys = [b.key for b in WAVE3_BINARY_SENSORS]
        assert len(binary_keys) == len(set(binary_keys))

        # Unique across all five lists: a key shared by two of them would
        # collide on the same entity_id (device_sn + key), one clobbering
        # the other's unique_id registration.
        all_keys = (
            sensor_keys
            + binary_keys
            + [w.key for w in WAVE3_SWITCHES]
            + [n.key for n in WAVE3_NUMBERS]
            + [s.key for s in WAVE3_SELECTS]
        )
        assert len(all_keys) == len(set(all_keys))

    def test_only_battery_soc_has_battery_device_class(self) -> None:
        battery_keys = {s.key for s in WAVE3_SENSORS if s.device_class == "battery"}
        assert battery_keys == {"battery_soc_pct"}

    def test_enum_options_match_the_parser(self) -> None:
        from ecoflow_energy.ecoflow.parsers.wave3_proto import (
            _DISPLAY_TEMPERATURE_SOURCE_NAMES,
            _MOOD_LIGHT_MODE_NAMES,
            _OPERATING_MODE_NAMES,
            _SUBMODE_NAMES,
        )

        by_key = {s.key: s for s in WAVE3_SELECTS}
        assert set(by_key["operating_mode"].options) == set(
            _OPERATING_MODE_NAMES.values()
        )
        assert set(by_key["operating_submode"].options) == set(_SUBMODE_NAMES.values())
        assert set(by_key["display_temperature_source"].options) == set(
            _DISPLAY_TEMPERATURE_SOURCE_NAMES.values()
        )
        assert set(by_key["mood_light_mode"].options) == set(
            _MOOD_LIGHT_MODE_NAMES.values()
        )

    def test_wave3_is_enhanced_only_device_type(self) -> None:
        from ecoflow_energy.ecoflow.const import DEVICE_TYPE_WAVE3

        assert DEVICE_TYPE_WAVE3 in ENHANCED_ONLY_DEVICE_TYPES

    def test_no_wave3_control_has_enhanced_only_flag(self) -> None:
        """The device type gates Enhanced Mode already (see the test above);
        an enhanced_only flag on top would be a second, redundant gate."""
        assert not any(w.enhanced_only for w in WAVE3_SWITCHES)
        assert not any(n.enhanced_only for n in WAVE3_NUMBERS)
        assert not any(s.enhanced_only for s in WAVE3_SELECTS)


@pytest.mark.parametrize(
    "keys",
    [
        _SN_PREFIX_DISPLAY_NAMES,
        POWEROCEAN_SCHEDULE_POWER_MAX_W,
        _SN_PREFIX_EXCLUDED_KEYS,
        STREAM_NUMBER_CONTROLS,
        STREAM_OUTLET_CONTROL_PREFIXES,
        POWERPULSE_CONTROLS,
        STREAM_AC5000_CONTROL_PREFIXES,
        OCEAN2_CONTROLS,
        OCEAN2_AC_SIGN_INVERTED,
        OCEAN2_INV_PHASES_UNMAPPED,
    ],
    ids=[
        "display-names",
        "schedule-power-max",
        "excluded-keys",
        "stream-control",
        "stream-outlet-control",
        "powerpulse-control",
        "stream-ac5000-control",
        "ocean2-control",
        "ocean2-ac-sign-inverted",
        "ocean2-inv-phases-unmapped",
    ],
)
def test_every_table_keyed_by_prefix_names_a_registered_prefix(keys: Any) -> None:
    """The prefix register is the one place a device prefix is declared. A
    table keyed by prefix that carries a key the register lacks describes a
    device nothing can route to, and it stays silent about it."""
    orphans = sorted(set(keys) - set(_SN_PREFIX_MAP))
    assert not orphans, f"prefixes missing from _SN_PREFIX_MAP: {orphans}"


# --- Discussion #910: the Ocean 2 RE16 reads without the inverter phase block


def test_ocean2_inv_phase_keys_equal_the_inverter_phase_sensors() -> None:
    """The exclusion set and the sensor list name the same 15 keys, so a
    renamed or added inverter phase sensor cannot slip past the RE16 filter."""
    declared = {d.key for d in OCEAN2_SENSORS if d.key.startswith("inv_phase_")}
    assert len(declared) == 15
    assert declared == OCEAN2_INV_PHASE_KEYS


def test_re16_routes_as_an_ocean_2_without_inverter_phases() -> None:
    serial = "RE16TEST00000001"
    assert get_device_type("", serial) == DEVICE_TYPE_OCEAN2
    assert _SN_PREFIX_DISPLAY_NAMES["RE16"] == "Ocean 2"
    assert get_device_name("", "RE16TEST00001234") == "Ocean 2 (1234)"
    assert ocean2_ac_sign_inverted(serial) is True
    assert ocean2_include_inv_phases(serial) is False
    assert ocean2_include_inv_phases(serial.lower()) is False
    assert excluded_keys_for_serial(serial) >= OCEAN2_INV_PHASE_KEYS
    # One registration only: the RE16 is not duplicated into the static table.
    assert "RE16" not in _SN_PREFIX_EXCLUDED_KEYS


@pytest.mark.parametrize("prefix", ["RE11", "RE17", "RE41", "RE42", "RE43"])
def test_other_ocean_2_prefixes_keep_the_inverter_phases(prefix: str) -> None:
    serial = f"{prefix}TEST00000001"
    assert ocean2_include_inv_phases(serial) is True
    assert not OCEAN2_INV_PHASE_KEYS & excluded_keys_for_serial(serial)


def test_an_empty_serial_keeps_the_inverter_phases() -> None:
    assert ocean2_include_inv_phases("") is True
    assert excluded_keys_for_serial("") == frozenset()


def test_only_the_heating_rod_power_sensors_write_on_report() -> None:
    """`write_on_report` bypasses the unchanged-value gate (#700). It belongs to
    Heating Rod Power and its three source shares, and to nothing else: any other
    sensor carrying it would write on every frame. Every `*_SENSORS` list of
    const.py is scanned, not only the PowerOcean one."""
    from ecoflow_energy import const as const_module

    lists = {
        name: value
        for name, value in vars(const_module).items()
        if name.endswith("_SENSORS") and isinstance(value, list)
    }
    assert "POWEROCEAN_SENSORS" in lists and "STREAM_SENSORS" in lists
    flagged = sorted(
        definition.key
        for definitions in lists.values()
        for definition in definitions
        if getattr(definition, "write_on_report", False)
    )
    assert flagged == sorted(
        [
            "heating_rod_power_w",
            "heating_rod_power_from_pv_w",
            "heating_rod_power_from_battery_w",
            "heating_rod_power_from_grid_w",
        ]
    )


# --- #725: one table decides which PowerPulse 2 variants may be written to


@pytest.mark.parametrize(
    ("serial", "expected"),
    [
        ("C371TEST00000001", True),
        ("C376TEST00000001", True),
        ("C374TEST00000001", True),
        ("C375TEST00000001", False),
    ],
)
def test_supports_powerpulse_controls_follows_the_table(
    serial: str, expected: bool
) -> None:
    from ecoflow_energy.const import supports_powerpulse_controls

    assert supports_powerpulse_controls(serial) is expected


def test_powerpulse_declared_current_range_is_derived_from_the_table() -> None:
    from ecoflow_energy.const import POWERPULSE2_MAX_CURRENT_RANGE_A

    assert POWERPULSE2_MAX_CURRENT_RANGE_A == (6, 32)


def test_only_the_c371_row_withholds_the_settings_controls() -> None:
    from ecoflow_energy.const import powerpulse_control_allowed

    withheld = {
        prefix
        for prefix, row in POWERPULSE_CONTROLS.items()
        if not row.settings_controls
    }
    assert withheld == {"C371"}
    assert not powerpulse_control_allowed("C371TEST00000001", "ev_plug_and_play")
    assert not powerpulse_control_allowed("C371TEST00000001", "ev_phase_setting")
    assert powerpulse_control_allowed("C371TEST00000001", "ev_max_current_a")
    assert powerpulse_control_allowed("C376TEST00000001", "ev_plug_and_play")
