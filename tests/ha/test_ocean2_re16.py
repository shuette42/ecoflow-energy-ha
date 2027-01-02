"""RE16: the 8 kW three-phase Ocean 2 reads without the inverter phase block.

The frames in `tests/fixtures/ocean2/re16_telemetry_frames.json` are real: two
get_reply bundles and one property push from an owner's two diagnostics
downloads (discussion #910), one taken while the unit charged from the grid,
one while its battery supplied the house. Serials and the time zone city were
masked length-preservingly in the download and no serial survives.

Two things differ from the RE11 path, both decided per serial prefix:

- `4.1` (total AC power) reads with the opposite sign, as on the RE42 and RE43
  (`OCEAN2_AC_SIGN_INVERTED`): +643 W raw while charging, -2,148 W raw while
  supplying the house.
- `4.3` (the inverter phases on every other prefix) follows the grid instead,
  so its 15 `inv_phase_*` readings are neither parsed nor created
  (`OCEAN2_INV_PHASES_UNMAPPED`).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ecoflow_energy import _async_remove_retired_platform_entities
from custom_components.ecoflow_energy.const import (
    AUTH_METHOD_APP,
    CONF_AUTH_METHOD,
    CONF_DEVICES,
    CONF_EMAIL,
    CONF_MODE,
    CONF_PASSWORD,
    CONF_USER_ID,
    DOMAIN,
    MODE_ENHANCED,
    OCEAN2_INV_PHASE_KEYS,
    OCEAN2_SENSORS,
)
from custom_components.ecoflow_energy.coordinator import EcoFlowDeviceCoordinator
from custom_components.ecoflow_energy.coordinator.mqtt_ingest import MqttIngestMixin
from custom_components.ecoflow_energy.ecoflow.const import (
    DEVICE_TYPE_OCEAN2,
    device_log_tag,
    get_device_name,
    get_device_type,
    ocean2_ac_sign_inverted,
    ocean2_include_inv_phases,
)
from custom_components.ecoflow_energy.ecoflow.parsers.ocean2_proto import (
    parse_ocean2_proto_message,
)
from custom_components.ecoflow_energy.number import async_setup_entry as number_setup
from custom_components.ecoflow_energy.sensor import async_setup_entry as sensor_setup
from custom_components.ecoflow_energy.switch import async_setup_entry as switch_setup

from .conftest import add_entities_collector

RE16_SERIAL = "RE16TEST00000001"
FIXTURE = (
    Path(__file__).resolve().parents[1]
    / "fixtures"
    / "ocean2"
    / "re16_telemetry_frames.json"
)
CONTROL_FIXTURE = (
    Path(__file__).resolve().parents[1]
    / "fixtures"
    / "ocean2"
    / "re16_control_frames.json"
)

GET_REPLY_TOPIC = f"/app/user123/{RE16_SERIAL}/thing/property/get_reply"
PROPERTY_TOPIC = f"/app/device/property/{RE16_SERIAL}"

# Raw 4.1 and the corrected AC Power, by fixture tag.
AC_POWER = {
    "re16_charge_123309": 643.22,
    "re16_discharge_124817": -2147.95,
    "re16_property_charge_120335": 652.62,
}


def _frames() -> dict[str, dict[str, Any]]:
    doc = json.loads(FIXTURE.read_text(encoding="utf-8"))
    return {frame["tag"]: frame for frame in doc["frames"]}


def _payload(tag: str) -> bytes:
    return bytes.fromhex(_frames()[tag]["hex"])


def _topic(tag: str) -> str:
    return GET_REPLY_TOPIC if _frames()[tag]["role"] == "get_reply" else PROPERTY_TOPIC


class _Ocean2Host(MqttIngestMixin):
    """Minimal ingest host: the coordinator's serial and device type."""

    device_type = DEVICE_TYPE_OCEAN2

    def __init__(self, serial: str) -> None:
        self.device_sn = serial
        self._bp_sn_to_index: dict[str, int] = {}

    @property
    def device_tag(self) -> str:
        return device_log_tag(self.device_sn)


def _inv_keys(parsed: dict[str, Any]) -> set[str]:
    return {key for key in parsed if key.startswith("inv_phase_")}


def test_the_fixture_carries_no_serial_but_the_mask() -> None:
    for path in (FIXTURE, CONTROL_FIXTURE):
        raw = path.read_text(encoding="utf-8")
        assert "RE16" in raw  # the note names the model, the frames do not
        doc = json.loads(raw)
        for frame in doc["frames"]:
            payload = bytes.fromhex(frame["hex"])
            assert b"RE16" not in payload
            assert len(payload) == frame["size"]


def test_the_control_fixture_snapshot_parses_reserve_ceiling_and_storm_guard() -> None:
    doc = json.loads(CONTROL_FIXTURE.read_text(encoding="utf-8"))
    snapshot = next(
        f for f in doc["frames"] if f["kind"] == "snapshot_reserve_20_ceiling_100"
    )
    parsed = _Ocean2Host(RE16_SERIAL)._parse_message(
        GET_REPLY_TOPIC, bytes.fromhex(snapshot["hex"])
    )
    assert parsed is not None
    assert parsed["backup_reserve_pct"] == 20
    assert parsed["edev_soc_ratio_pct"] == 100
    assert parsed["storm_guard_enabled"] is True
    assert _inv_keys(parsed) == set()


def test_re16_routes_to_the_ocean_2_read_path() -> None:
    assert get_device_type("", RE16_SERIAL) == DEVICE_TYPE_OCEAN2
    assert get_device_name("", "RE16TEST00001234") == "Ocean 2 (1234)"
    assert ocean2_ac_sign_inverted(RE16_SERIAL) is True
    assert ocean2_include_inv_phases(RE16_SERIAL) is False


@pytest.mark.parametrize("tag", list(AC_POWER))
def test_the_raw_frame_keeps_the_device_sign_and_the_4_3_block(tag: str) -> None:
    # Control for the ingest test below: without the two flags the parser
    # returns the device's own sign and the 4.3 readings.
    parsed = parse_ocean2_proto_message(_payload(tag))
    assert parsed is not None
    assert parsed["pcs_ac_power_w"] == pytest.approx(AC_POWER[tag], abs=0.01)
    assert _inv_keys(parsed)


@pytest.mark.parametrize("tag", list(AC_POWER))
def test_ingest_corrects_ac_power_and_drops_the_inverter_phases(tag: str) -> None:
    topic = _topic(tag)
    parsed = _Ocean2Host(RE16_SERIAL)._parse_message(topic, _payload(tag))
    assert parsed is not None
    assert parsed["pcs_ac_power_w"] == pytest.approx(-AC_POWER[tag], abs=0.01)
    assert _inv_keys(parsed) == set()


def test_both_ingest_paths_are_covered() -> None:
    roles = {frame["role"] for frame in _frames().values()}
    assert roles == {"get_reply", "property"}


def test_the_charge_bundle_reads_the_rest_unchanged() -> None:
    parsed = _Ocean2Host(RE16_SERIAL)._parse_message(
        GET_REPLY_TOPIC, _payload("re16_charge_123309")
    )
    assert parsed is not None
    assert parsed["grid_w"] == 2740.0
    assert parsed["backup_reserve_pct"] == 35
    assert parsed["storm_guard_enabled"] is False
    assert parsed["grid_phase_a_voltage_v"] == pytest.approx(231.38, abs=0.01)
    assert parsed["pcs_ac_freq_hz"] == pytest.approx(50.01, abs=0.01)
    assert "module1_soc_pct" in parsed


def test_the_discharge_bundle_reads_ac_power_positive() -> None:
    parsed = _Ocean2Host(RE16_SERIAL)._parse_message(
        GET_REPLY_TOPIC, _payload("re16_discharge_124817")
    )
    assert parsed is not None
    assert parsed["pcs_ac_power_w"] == pytest.approx(2147.95, abs=0.01)
    assert parsed["grid_w"] == 0.0
    assert parsed["backup_reserve_pct"] == 33
    assert parsed["storm_guard_enabled"] is True


@pytest.mark.parametrize(
    ("prefix", "inverted"),
    [
        ("RE11", False),
        ("RE17", False),
        ("RE41", False),
        ("RE42", True),
        ("RE43", True),
    ],
)
def test_other_prefixes_keep_their_flags(prefix: str, inverted: bool) -> None:
    """Mutation control: the RE16 entries change no other Ocean 2 prefix."""
    serial = f"{prefix}TEST00000001"
    assert ocean2_ac_sign_inverted(serial) is inverted
    assert ocean2_include_inv_phases(serial) is True
    parsed = _Ocean2Host(serial)._parse_message(
        GET_REPLY_TOPIC.replace(RE16_SERIAL, serial),
        _payload("re16_charge_123309"),
    )
    assert parsed is not None
    expected = -643.22 if inverted else 643.22
    assert parsed["pcs_ac_power_w"] == pytest.approx(expected, abs=0.01)
    assert _inv_keys(parsed) == OCEAN2_INV_PHASE_KEYS


# --- Home Assistant entity setup


RE16_DEVICE: dict[str, Any] = {
    "sn": RE16_SERIAL,
    "name": "Ocean 2",
    "product_name": "Ocean 2",
    "device_type": DEVICE_TYPE_OCEAN2,
    "online": 1,
}


def _entry() -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        title="EcoFlow Energy",
        data={
            CONF_AUTH_METHOD: AUTH_METHOD_APP,
            CONF_MODE: MODE_ENHANCED,
            CONF_EMAIL: "test@example.com",
            CONF_PASSWORD: "test_password",
            CONF_USER_ID: "user123",
            CONF_DEVICES: [RE16_DEVICE],
        },
        unique_id="test@example.com",
    )


async def _setup(hass: HomeAssistant) -> tuple[list[Any], list[Any], list[Any]]:
    """Ingest the charge bundle, then set up sensors, numbers and switches."""
    entry = _entry()
    entry.add_to_hass(hass)
    coordinator = EcoFlowDeviceCoordinator(hass, entry, RE16_DEVICE)
    coordinator._on_mqtt_message(GET_REPLY_TOPIC, _payload("re16_charge_123309"))
    await hass.async_block_till_done()
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {RE16_SERIAL: coordinator}

    sensors: list[Any] = []
    numbers: list[Any] = []
    switches: list[Any] = []
    await sensor_setup(hass, entry, add_entities_collector(sensors))
    await number_setup(hass, entry, add_entities_collector(numbers))
    await switch_setup(hass, entry, add_entities_collector(switches))
    return sensors, numbers, switches


def _keys(entities: list[Any]) -> set[str]:
    return {
        entity._definition.key for entity in entities if hasattr(entity, "_definition")
    }


async def test_re16_creates_39_system_sensors_and_two_controls(
    hass: HomeAssistant,
) -> None:
    sensors, numbers, switches = await _setup(hass)
    keys = _keys(sensors)

    system = {key for key in keys if not key.startswith("module")}
    module1 = {key for key in keys if key.startswith("module1_")}
    assert len(system) == 39
    assert len(module1) == 13
    assert {"module1_cell_temp_c", "module1_ptc_temp_c"} <= module1
    assert keys == system | module1

    assert {
        "pcs_ac_power_w",
        "grid_phase_a_voltage_v",
        "grid_phase_b_voltage_v",
        "grid_phase_c_voltage_v",
        "pcs_ac_freq_hz",
    } <= keys
    assert "backup_reserve_pct" not in keys
    assert not keys & OCEAN2_INV_PHASE_KEYS
    declared = {d.key for d in OCEAN2_SENSORS if not d.key.startswith("module")}
    assert system == declared - OCEAN2_INV_PHASE_KEYS

    assert _keys(numbers) == {"backup_reserve"}
    (reserve_number,) = numbers
    assert reserve_number.native_min_value == 0
    assert reserve_number.native_max_value == 100
    assert reserve_number.native_value == 35

    assert _keys(switches) == {"storm_guard"}
    (storm_switch,) = switches
    assert storm_switch.entity_category == EntityCategory.CONFIG
    assert storm_switch.is_on is False


async def test_retiring_beta3_backup_reserve_sensor_keeps_number_and_readonly_models(
    hass: HomeAssistant,
) -> None:
    """Promoting RE16 from read-only to controls drops its old beta.3 sensor."""
    entry = _entry()
    entry.add_to_hass(hass)
    registry = er.async_get(hass)

    re16_old_sensor = registry.async_get_or_create(
        "sensor", DOMAIN, f"{RE16_SERIAL}_backup_reserve_pct", config_entry=entry
    ).entity_id
    re16_soc_sensor = registry.async_get_or_create(
        "sensor", DOMAIN, f"{RE16_SERIAL}_soc_pct", config_entry=entry
    ).entity_id
    re16_number = registry.async_get_or_create(
        "number", DOMAIN, f"{RE16_SERIAL}_backup_reserve", config_entry=entry
    ).entity_id
    re17_sensor = registry.async_get_or_create(
        "sensor", DOMAIN, "RE17TEST00000001_backup_reserve_pct", config_entry=entry
    ).entity_id
    re42_sensor = registry.async_get_or_create(
        "sensor", DOMAIN, "RE42TEST00000001_backup_reserve_pct", config_entry=entry
    ).entity_id
    stream_sensor = registry.async_get_or_create(
        "sensor", DOMAIN, "BK31TEST00000001_backup_reserve_pct", config_entry=entry
    ).entity_id

    _async_remove_retired_platform_entities(hass, entry)

    assert registry.async_get(re16_old_sensor) is None
    assert registry.async_get(re16_soc_sensor) is not None
    assert registry.async_get(re16_number) is not None
    assert registry.async_get(re17_sensor) is None
    assert registry.async_get(re42_sensor) is not None
    assert registry.async_get(stream_sensor) is not None


async def test_module_ptc_heater_and_cell_temp_sensor_metadata_and_rounding(
    hass: HomeAssistant,
) -> None:
    """Module PTC heater and cell average sensors expose metadata and rounding."""
    sensors, _, _ = await _setup(hass)
    by_key = {s._definition.key: s for s in sensors if hasattr(s, "_definition")}

    ptc = by_key["module1_ptc_temp_c"]
    assert ptc.entity_registry_enabled_default is False
    assert ptc.entity_category == EntityCategory.DIAGNOSTIC
    assert ptc.device_class == SensorDeviceClass.TEMPERATURE
    assert ptc.icon == "mdi:thermometer"
    assert ptc.suggested_display_precision == 1

    cell = by_key["module1_cell_temp_c"]
    assert cell.entity_registry_enabled_default is False
    assert cell.suggested_display_precision == 1
    # Verify EcoFlowSensor._round_value rounds an unrounded 9-cell mean cleanly.
    cell.coordinator.data["module1_cell_temp_c"] = 145.0 / 9.0
    assert cell.native_value == pytest.approx(16.1)
