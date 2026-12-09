"""Tests for EcoFlow entity platforms - sensor, binary_sensor, switch, number."""

from __future__ import annotations

import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ecoflow_energy.binary_sensor import (
    EcoFlowBinarySensor,
    _get_binary_sensor_defs,
)
from custom_components.ecoflow_energy.const import (
    DELTA2MAX_BINARY_SENSORS,
    DELTA2MAX_NUMBERS,
    DELTA2MAX_SENSORS,
    DELTA2MAX_SWITCHES,
    DEVICE_TYPE_DELTA,
    DEVICE_TYPE_POWEROCEAN,
    DEVICE_TYPE_POWERSTREAM,
    DEVICE_TYPE_SMARTPLUG,
    DEVICE_TYPE_STREAM,
    DEVICE_TYPE_STREAM_AC5000,
    DOMAIN,
    POWEROCEAN_BINARY_SENSORS,
    POWEROCEAN_SCHEDULE_PREFIXES,
    POWEROCEAN_SENSORS,
    POWERSTREAM_SENSORS,
    SCHEDULE_MAX_INDEX,
    SMARTPLUG_NUMBERS,
    STREAM_BINARY_SENSORS,
    STREAM_NUMBERS,
    STREAM_SENSORS,
    STREAM_SWITCHES,
    STREAMAC5000_BINARY_SENSORS,
    STREAMAC5000_SENSORS,
    STREAMFEEDIN_SWITCHES,
    EcoFlowBinarySensorDef,
    EcoFlowNumberDef,
    EcoFlowSensorDef,
    EcoFlowSwitchDef,
)
from custom_components.ecoflow_energy.coordinator import EcoFlowDeviceCoordinator
from custom_components.ecoflow_energy.number import (
    NUMBER_COMMANDS,
    SMARTPLUG_NUMBER_COMMANDS,
    EcoFlowNumber,
    _get_number_defs,
)
from custom_components.ecoflow_energy.sensor import (
    EcoFlowDiagnosticSensor,
    EcoFlowSensor,
    _get_sensor_defs,
)
from custom_components.ecoflow_energy.switch import (
    SWITCH_COMMANDS_R351 as SWITCH_COMMANDS,
)
from custom_components.ecoflow_energy.switch import (
    SWITCH_DECLARATIVE_R351 as SWITCH_DECLARATIVE,
)
from custom_components.ecoflow_energy.switch import (
    EcoFlowSwitch,
    _get_switch_defs,
)

from .conftest import (
    MOCK_DELTA_DEVICE,
    MOCK_POWEROCEAN_DEVICE,
    MOCK_SMARTPLUG_DEVICE,
    MOCK_STREAM_DEVICE,
)
from .device_info_fields import device_info_field

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_coordinator(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    device: dict | None = None,
) -> EcoFlowDeviceCoordinator:
    """Create a coordinator without calling async_setup."""
    return EcoFlowDeviceCoordinator(hass, entry, device or MOCK_DELTA_DEVICE)


# ===========================================================================
# Sensor definitions routing
# ===========================================================================


class TestSensorDefsRouting:
    def test_delta_sensors(self):
        assert _get_sensor_defs(DEVICE_TYPE_DELTA) is DELTA2MAX_SENSORS

    def test_powerocean_sensors(self):
        assert _get_sensor_defs(DEVICE_TYPE_POWEROCEAN) is POWEROCEAN_SENSORS

    def test_stream_sensors(self) -> None:
        assert _get_sensor_defs(DEVICE_TYPE_STREAM) is STREAM_SENSORS

    def test_stream_ac5000_sensors(self) -> None:
        assert _get_sensor_defs(DEVICE_TYPE_STREAM_AC5000) is STREAMAC5000_SENSORS

    def test_powerstream_sensors(self) -> None:
        assert _get_sensor_defs(DEVICE_TYPE_POWERSTREAM) is POWERSTREAM_SENSORS

    def test_unknown_sensors_empty(self):
        assert _get_sensor_defs("unknown") == []


class TestBinarySensorDefsRouting:
    def test_delta_binary_sensors(self):
        assert _get_binary_sensor_defs(DEVICE_TYPE_DELTA) is DELTA2MAX_BINARY_SENSORS

    def test_powerocean_binary_sensors(self):
        assert (
            _get_binary_sensor_defs(DEVICE_TYPE_POWEROCEAN) is POWEROCEAN_BINARY_SENSORS
        )

    def test_stream_binary_sensors(self):
        assert _get_binary_sensor_defs(DEVICE_TYPE_STREAM) is STREAM_BINARY_SENSORS

    def test_stream_ac5000_binary_sensors(self):
        assert (
            _get_binary_sensor_defs(DEVICE_TYPE_STREAM_AC5000)
            is STREAMAC5000_BINARY_SENSORS
        )

    def test_powerstream_has_no_controls_or_binary_sensors(self) -> None:
        """The PowerStream is read-only. EcoFlow documents five settings it
        accepts, none of them confirmed on hardware here, so nothing that
        writes is registered for it (#230)."""
        assert _get_binary_sensor_defs(DEVICE_TYPE_POWERSTREAM) == []
        assert _get_switch_defs(DEVICE_TYPE_POWERSTREAM) == []
        assert _get_switch_defs(DEVICE_TYPE_POWERSTREAM, "HW51TEST00000001") == []
        assert _get_number_defs(DEVICE_TYPE_POWERSTREAM) == []

    def test_unknown_binary_sensors_empty(self):
        assert _get_binary_sensor_defs("unknown") == []


class TestSwitchDefsRouting:
    def test_delta_switches(self):
        assert _get_switch_defs(DEVICE_TYPE_DELTA) is DELTA2MAX_SWITCHES

    def test_stream_switches(self) -> None:
        """The outlet switches sit behind their own gate, which the Stream
        Ultra (BK11) shares with the AC Pro (#677). An empty serial withholds
        them as it does the limits: a write with no serial cannot be
        addressed anyway."""
        assert _get_switch_defs(DEVICE_TYPE_STREAM) == []
        assert (
            _get_switch_defs(DEVICE_TYPE_STREAM, "BK31TEST00000001") is STREAM_SWITCHES
        )
        assert (
            _get_switch_defs(DEVICE_TYPE_STREAM, "BK11TEST00000001") is STREAM_SWITCHES
        )
        # The Stream Pro has the outlets (#761), no Feed-in switch.
        assert (
            _get_switch_defs(DEVICE_TYPE_STREAM, "BK12TEST00000001") is STREAM_SWITCHES
        )
        # The Ultra X has the outlets too (#753), beside its Feed-in switch.
        assert _get_switch_defs(DEVICE_TYPE_STREAM, "BK61TEST00000001") == (
            STREAM_SWITCHES + STREAMFEEDIN_SWITCHES
        )

    def test_powerocean_switches_are_the_schedule_slots(self):
        """The only PowerOcean switches are the one per scheduled task on
        each of the two families (charge schedule, feed-to-grid schedule),
        and each is gated on its slot being reported, so a device with no
        schedule still ends up with none of them."""
        defs = _get_switch_defs(DEVICE_TYPE_POWEROCEAN)

        assert {d.key for d in defs} == {
            f"{prefix}_{index}_enabled"
            for prefix in POWEROCEAN_SCHEDULE_PREFIXES
            for index in range(1, SCHEDULE_MAX_INDEX + 1)
        } | {"ev_plug_and_play", "ev_continuous_charging", "ev_battery_discharge_block"}
        assert all(d.accessory and d.enhanced_only for d in defs)


class TestNumberDefsRouting:
    def test_delta_numbers(self):
        assert _get_number_defs(DEVICE_TYPE_DELTA) is DELTA2MAX_NUMBERS

    def test_smartplug_numbers(self):
        assert _get_number_defs(DEVICE_TYPE_SMARTPLUG) is SMARTPLUG_NUMBERS

    def test_powerocean_numbers(self):
        """Without a serial the LED number is withheld (#638): it exists only
        on the one prefix a write was recorded on."""
        from custom_components.ecoflow_energy.const import POWEROCEAN_NUMBERS

        expected = [d for d in POWEROCEAN_NUMBERS if d.key != "ems_led_brightness"]
        assert len(expected) == len(POWEROCEAN_NUMBERS) - 1
        assert _get_number_defs(DEVICE_TYPE_POWEROCEAN) == expected

    def test_stream_numbers(self) -> None:
        """Without a serial every Stream number is withheld, the Backup
        Reserve included (#561): the gate lists the models a write was
        confirmed on, and an unknown serial is not one of them."""
        assert _get_number_defs(DEVICE_TYPE_STREAM) == []
        assert "backup_reserve" in {d.key for d in STREAM_NUMBERS}


# ===========================================================================
# EcoFlowSensor
# ===========================================================================


class TestEcoFlowSensor:
    async def test_sensor_attributes(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Sensor entity has correct attributes."""
        standard_config_entry.add_to_hass(hass)
        coordinator = _make_coordinator(hass, standard_config_entry)
        defn = EcoFlowSensorDef(
            key="soc",
            name="SoC",
            unit="%",
            device_class="battery",
            state_class="measurement",
            icon="mdi:battery",
        )
        sensor = EcoFlowSensor(coordinator, defn)
        assert sensor.unique_id == "DAEBK5ZZ12340001_soc"
        assert sensor.translation_key == "soc"
        assert sensor.native_unit_of_measurement == "%"
        assert sensor.icon == "mdi:battery"

    async def test_sensor_native_value_from_data(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Sensor returns value from coordinator.data."""
        standard_config_entry.add_to_hass(hass)
        coordinator = _make_coordinator(hass, standard_config_entry)
        coordinator.async_set_updated_data({"soc": 85.0})

        defn = EcoFlowSensorDef(key="soc", name="SoC", unit="%")
        sensor = EcoFlowSensor(coordinator, defn)
        assert sensor.native_value == 85.0

    async def test_sensor_native_value_precision_rounding(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Sensor rounds value based on suggested_display_precision."""
        standard_config_entry.add_to_hass(hass)
        coordinator = _make_coordinator(hass, standard_config_entry)
        coordinator.async_set_updated_data(
            {
                "power_w": 2347.28399,
                "energy_kwh": 15.23456,
                "soc_pct": 76.8,
                "raw_val": 3.14159,
                "int_val": 500,
                "str_val": "online",
            }
        )

        # precision=0 → integer
        defn_w = EcoFlowSensorDef(
            key="power_w", name="Power", suggested_display_precision=0
        )
        assert EcoFlowSensor(coordinator, defn_w).native_value == 2347
        assert isinstance(EcoFlowSensor(coordinator, defn_w).native_value, int)

        # precision=2 → 2 decimal places
        defn_kwh = EcoFlowSensorDef(
            key="energy_kwh", name="Energy", suggested_display_precision=2
        )
        assert EcoFlowSensor(coordinator, defn_kwh).native_value == 15.23

        # precision=1
        defn_soc = EcoFlowSensorDef(
            key="soc_pct", name="SoC", suggested_display_precision=1
        )
        assert EcoFlowSensor(coordinator, defn_soc).native_value == 76.8

        # no precision → raw value
        defn_raw = EcoFlowSensorDef(key="raw_val", name="Raw")
        assert EcoFlowSensor(coordinator, defn_raw).native_value == 3.14159

        # already-int with precision=0 → stays int (no fractional rounding artifacts)
        defn_int = EcoFlowSensorDef(
            key="int_val", name="Int", suggested_display_precision=0
        )
        assert EcoFlowSensor(coordinator, defn_int).native_value == 500
        assert isinstance(EcoFlowSensor(coordinator, defn_int).native_value, int)

        # string value with precision set → passes through unchanged
        defn_str = EcoFlowSensorDef(
            key="str_val", name="Str", suggested_display_precision=0
        )
        assert EcoFlowSensor(coordinator, defn_str).native_value == "online"

    async def test_sensor_native_value_none_when_no_data(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Sensor returns None when coordinator.data is None."""
        standard_config_entry.add_to_hass(hass)
        coordinator = _make_coordinator(hass, standard_config_entry)
        # data is None by default (no refresh yet)

        defn = EcoFlowSensorDef(key="soc", name="SoC")
        sensor = EcoFlowSensor(coordinator, defn)
        assert sensor.native_value is None

    async def test_sensor_device_info(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Sensor provides correct device info."""
        standard_config_entry.add_to_hass(hass)
        coordinator = _make_coordinator(hass, standard_config_entry)
        defn = EcoFlowSensorDef(key="soc", name="SoC")
        sensor = EcoFlowSensor(coordinator, defn)
        info = sensor.device_info
        assert (DOMAIN, "DAEBK5ZZ12340001") in device_info_field(info, "identifiers")
        assert device_info_field(info, "manufacturer") == "EcoFlow"

    async def test_sensor_entity_category(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Sensor with entity_category='diagnostic' maps correctly."""
        standard_config_entry.add_to_hass(hass)
        coordinator = _make_coordinator(hass, standard_config_entry)
        defn = EcoFlowSensorDef(
            key="pd_err_code", name="PD Error", entity_category="diagnostic"
        )
        sensor = EcoFlowSensor(coordinator, defn)
        from homeassistant.const import EntityCategory

        assert sensor.entity_category is EntityCategory.DIAGNOSTIC


# ===========================================================================
# EcoFlowBinarySensor
# ===========================================================================


class TestEcoFlowBinarySensor:
    async def test_binary_sensor_is_on_numeric(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Numeric 1 → True, 0 → False."""
        standard_config_entry.add_to_hass(hass)
        coordinator = _make_coordinator(hass, standard_config_entry)

        defn = EcoFlowBinarySensorDef(key="ac_enabled", name="AC Enabled")

        coordinator.async_set_updated_data({"ac_enabled": 1})
        sensor = EcoFlowBinarySensor(coordinator, defn)
        assert sensor.is_on is True

        coordinator.async_set_updated_data({"ac_enabled": 0})
        assert sensor.is_on is False

    async def test_binary_sensor_is_on_none(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Missing key returns None."""
        standard_config_entry.add_to_hass(hass)
        coordinator = _make_coordinator(hass, standard_config_entry)
        coordinator.async_set_updated_data({})

        defn = EcoFlowBinarySensorDef(key="ac_enabled", name="AC Enabled")
        sensor = EcoFlowBinarySensor(coordinator, defn)
        assert sensor.is_on is None

    async def test_binary_sensor_string_on(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """String 'ON' → True, 'OFF' → False."""
        standard_config_entry.add_to_hass(hass)
        coordinator = _make_coordinator(hass, standard_config_entry)

        defn = EcoFlowBinarySensorDef(key="status", name="Status")

        coordinator.async_set_updated_data({"status": "ON"})
        sensor = EcoFlowBinarySensor(coordinator, defn)
        assert sensor.is_on is True

        coordinator.async_set_updated_data({"status": "OFF"})
        assert sensor.is_on is False


# ===========================================================================
# EcoFlowSwitch
# ===========================================================================


class TestEcoFlowSwitch:
    async def test_switch_is_on_from_state_key(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Switch reads is_on from state_key in coordinator data."""
        standard_config_entry.add_to_hass(hass)
        coordinator = _make_coordinator(hass, standard_config_entry)
        coordinator.async_set_updated_data({"ac_enabled": 1})

        defn = EcoFlowSwitchDef(
            key="ac_switch", name="AC Output", state_key="ac_enabled"
        )
        switch = EcoFlowSwitch(coordinator, defn)
        assert switch.is_on is True

    async def test_switch_optimistic_lock(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """During optimistic lock, is_on returns the locally set value."""
        standard_config_entry.add_to_hass(hass)
        coordinator = _make_coordinator(hass, standard_config_entry)
        coordinator.async_set_updated_data({"ac_enabled": 1})

        defn = EcoFlowSwitchDef(
            key="ac_switch", name="AC Output", state_key="ac_enabled"
        )
        switch = EcoFlowSwitch(coordinator, defn)

        # Simulate optimistic lock (turned off)
        switch._optimistic_value = False
        switch._optimistic_lock_until = time.monotonic() + 10.0  # far in the future
        # Even though coordinator says 1 (on), optimistic lock says off
        assert switch.is_on is False

    async def test_switch_optimistic_lock_expires(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """After optimistic lock expires, is_on returns coordinator value."""
        standard_config_entry.add_to_hass(hass)
        coordinator = _make_coordinator(hass, standard_config_entry)
        coordinator.async_set_updated_data({"ac_enabled": 1})

        defn = EcoFlowSwitchDef(
            key="ac_switch", name="AC Output", state_key="ac_enabled"
        )
        switch = EcoFlowSwitch(coordinator, defn)

        # Expired lock
        switch._optimistic_value = False
        switch._optimistic_lock_until = time.monotonic() - 1.0
        assert switch.is_on is True  # back to coordinator value

    async def test_switch_commands_templates(self) -> None:
        """All switch defs have matching command templates (legacy or declarative)."""
        for defn in DELTA2MAX_SWITCHES:
            has_legacy = defn.key in SWITCH_COMMANDS
            has_declarative = defn.key in SWITCH_DECLARATIVE
            assert has_legacy or has_declarative, f"No command template for {defn.key}"
            if has_legacy:
                assert "on" in SWITCH_COMMANDS[defn.key]
                assert "off" in SWITCH_COMMANDS[defn.key]
            if has_declarative:
                decl = SWITCH_DECLARATIVE[defn.key]
                assert "moduleType" in decl
                assert "operateType" in decl
                assert "param_key" in decl

    async def test_async_turn_on(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """async_turn_on sends ON command and applies optimistic lock."""
        standard_config_entry.add_to_hass(hass)
        coordinator = _make_coordinator(hass, standard_config_entry)

        defn = EcoFlowSwitchDef(
            key="ac_switch", name="AC Output", state_key="ac_enabled"
        )
        switch = EcoFlowSwitch(coordinator, defn)

        with (
            patch.object(
                coordinator, "async_send_set_command", new_callable=AsyncMock
            ) as mock_cmd,
            patch.object(switch, "async_write_ha_state"),
        ):
            await switch.async_turn_on()
            mock_cmd.assert_called_once()
            cmd = mock_cmd.call_args[0][0]
            assert cmd["params"]["enabled"] == 1
            assert switch._optimistic_value is True
            assert switch._optimistic_lock_until > time.monotonic()

    async def test_async_turn_off(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """async_turn_off sends OFF command and applies optimistic lock."""
        standard_config_entry.add_to_hass(hass)
        coordinator = _make_coordinator(hass, standard_config_entry)

        defn = EcoFlowSwitchDef(
            key="dc_switch", name="DC Output", state_key="dc_out_enabled"
        )
        switch = EcoFlowSwitch(coordinator, defn)

        with (
            patch.object(
                coordinator, "async_send_set_command", new_callable=AsyncMock
            ) as mock_cmd,
            patch.object(switch, "async_write_ha_state"),
        ):
            await switch.async_turn_off()
            mock_cmd.assert_called_once()
            cmd = mock_cmd.call_args[0][0]
            assert cmd["params"]["enabled"] == 0
            assert switch._optimistic_value is False

    async def test_send_command_missing_template(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """_send_command with an unknown key reports instead of no-op."""
        standard_config_entry.add_to_hass(hass)
        coordinator = _make_coordinator(hass, standard_config_entry)

        defn = EcoFlowSwitchDef(key="nonexistent_switch", name="Bad", state_key="x")
        switch = EcoFlowSwitch(coordinator, defn)

        with patch.object(
            coordinator, "async_send_set_command", new_callable=AsyncMock
        ) as mock_cmd:
            with pytest.raises(HomeAssistantError):
                await switch._send_command(True)
            mock_cmd.assert_not_called()

    async def test_switch_is_on_none_when_no_data(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Switch returns None when coordinator data is None."""
        standard_config_entry.add_to_hass(hass)
        coordinator = _make_coordinator(hass, standard_config_entry)

        defn = EcoFlowSwitchDef(
            key="ac_switch", name="AC Output", state_key="ac_enabled"
        )
        switch = EcoFlowSwitch(coordinator, defn)
        assert switch.is_on is None

    async def test_beeper_switch_on_sends_inverted(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Beeper ON sends quietCfg enabled=0 (quiet mode OFF)."""
        standard_config_entry.add_to_hass(hass)
        coordinator = _make_coordinator(hass, standard_config_entry)

        defn = EcoFlowSwitchDef(
            key="beeper_switch", name="Beeper", state_key="beep_enabled"
        )
        switch = EcoFlowSwitch(coordinator, defn)

        with (
            patch.object(
                coordinator, "async_send_set_command", new_callable=AsyncMock
            ) as mock_cmd,
            patch.object(switch, "async_write_ha_state"),
        ):
            await switch.async_turn_on()
            mock_cmd.assert_called_once()
            cmd = mock_cmd.call_args[0][0]
            assert cmd["moduleType"] == 1
            assert cmd["operateType"] == "quietCfg"
            assert cmd["params"]["enabled"] == 0  # inverted: ON = quiet OFF

    async def test_beeper_switch_off_sends_inverted(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Beeper OFF sends quietCfg enabled=1 (quiet mode ON)."""
        standard_config_entry.add_to_hass(hass)
        coordinator = _make_coordinator(hass, standard_config_entry)

        defn = EcoFlowSwitchDef(
            key="beeper_switch", name="Beeper", state_key="beep_enabled"
        )
        switch = EcoFlowSwitch(coordinator, defn)

        with (
            patch.object(
                coordinator, "async_send_set_command", new_callable=AsyncMock
            ) as mock_cmd,
            patch.object(switch, "async_write_ha_state"),
        ):
            await switch.async_turn_off()
            mock_cmd.assert_called_once()
            cmd = mock_cmd.call_args[0][0]
            assert cmd["params"]["enabled"] == 1  # inverted: OFF = quiet ON

    async def test_xboost_switch_on(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """X-Boost ON sends acOutCfg xboost=1."""
        standard_config_entry.add_to_hass(hass)
        coordinator = _make_coordinator(hass, standard_config_entry)

        defn = EcoFlowSwitchDef(
            key="xboost_switch", name="X-Boost", state_key="ac_xboost"
        )
        switch = EcoFlowSwitch(coordinator, defn)

        with (
            patch.object(
                coordinator, "async_send_set_command", new_callable=AsyncMock
            ) as mock_cmd,
            patch.object(switch, "async_write_ha_state"),
        ):
            await switch.async_turn_on()
            cmd = mock_cmd.call_args[0][0]
            assert cmd["moduleType"] == 3
            assert cmd["operateType"] == "acOutCfg"
            assert cmd["params"]["xboost"] == 1

    async def test_ac_auto_on_switch_on(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """AC Auto Restart ON sends extra_params."""
        standard_config_entry.add_to_hass(hass)
        coordinator = _make_coordinator(hass, standard_config_entry)

        defn = EcoFlowSwitchDef(
            key="ac_auto_on_switch", name="AC Auto Restart", state_key="ac_auto_on"
        )
        switch = EcoFlowSwitch(coordinator, defn)

        with (
            patch.object(
                coordinator, "async_send_set_command", new_callable=AsyncMock
            ) as mock_cmd,
            patch.object(switch, "async_write_ha_state"),
        ):
            await switch.async_turn_on()
            cmd = mock_cmd.call_args[0][0]
            assert cmd["params"]["enabled"] == 1
            assert cmd["params"]["minAcSoc"] == 5

    async def test_backup_reserve_switch_off(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Backup Reserve OFF sends isConfig=0 with extra_params."""
        standard_config_entry.add_to_hass(hass)
        coordinator = _make_coordinator(hass, standard_config_entry)

        defn = EcoFlowSwitchDef(
            key="backup_reserve_switch",
            name="Backup Reserve",
            state_key="backup_reserve_enabled",
        )
        switch = EcoFlowSwitch(coordinator, defn)

        with (
            patch.object(
                coordinator, "async_send_set_command", new_callable=AsyncMock
            ) as mock_cmd,
            patch.object(switch, "async_write_ha_state"),
        ):
            await switch.async_turn_off()
            cmd = mock_cmd.call_args[0][0]
            assert cmd["moduleType"] == 1
            assert cmd["operateType"] == "watthConfig"
            assert cmd["params"]["isConfig"] == 0
            assert cmd["params"]["bpPowerSoc"] == 50
            assert cmd["params"]["minChgSoc"] == 0
            assert cmd["params"]["minDsgSoc"] == 0


# ===========================================================================
# EcoFlowNumber
# ===========================================================================


class TestEcoFlowNumber:
    async def test_number_native_value(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Number reads value from state_key."""
        standard_config_entry.add_to_hass(hass)
        coordinator = _make_coordinator(hass, standard_config_entry)
        coordinator.async_set_updated_data({"ac_chg_rated_power_w": 1200})

        defn = EcoFlowNumberDef(
            key="ac_charge_speed",
            name="AC Charge Speed",
            state_key="ac_chg_rated_power_w",
            unit="W",
            min_value=200,
            max_value=2400,
            step=100,
        )
        number = EcoFlowNumber(coordinator, defn)
        assert number.native_value == 1200.0

    async def test_number_none_when_missing(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Number returns None when state_key not in data."""
        standard_config_entry.add_to_hass(hass)
        coordinator = _make_coordinator(hass, standard_config_entry)
        coordinator.async_set_updated_data({})

        defn = EcoFlowNumberDef(
            key="ac_charge_speed",
            name="AC Charge Speed",
            state_key="ac_chg_rated_power_w",
        )
        number = EcoFlowNumber(coordinator, defn)
        assert number.native_value is None

    async def test_number_non_numeric_returns_none(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Number returns None for non-numeric values."""
        standard_config_entry.add_to_hass(hass)
        coordinator = _make_coordinator(hass, standard_config_entry)
        coordinator.async_set_updated_data({"ac_chg_rated_power_w": "error"})

        defn = EcoFlowNumberDef(
            key="ac_charge_speed",
            name="AC Charge Speed",
            state_key="ac_chg_rated_power_w",
        )
        number = EcoFlowNumber(coordinator, defn)
        assert number.native_value is None

    async def test_number_attributes(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Number entity has correct min/max/step."""
        standard_config_entry.add_to_hass(hass)
        coordinator = _make_coordinator(hass, standard_config_entry)
        defn = EcoFlowNumberDef(
            key="max_charge_soc",
            name="Max Charge SoC",
            state_key="max_charge_soc",
            unit="%",
            min_value=50,
            max_value=100,
            step=1,
        )
        number = EcoFlowNumber(coordinator, defn)
        assert number.native_min_value == 50
        assert number.native_max_value == 100
        assert number.native_step == 1
        assert number.native_unit_of_measurement == "%"

    async def test_number_command_templates(self) -> None:
        """All number defs have matching command templates."""
        for defn in DELTA2MAX_NUMBERS:
            assert defn.key in NUMBER_COMMANDS, f"No command for {defn.key}"
            cmd = NUMBER_COMMANDS[defn.key]
            assert "moduleType" in cmd
            assert "operateType" in cmd
            assert "param_key" in cmd

    async def test_set_native_value_builds_command(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
        mock_iot_api,
        mock_mqtt_client,
        mock_http_client,
    ) -> None:
        """async_set_native_value sends the correct SET command."""
        standard_config_entry.add_to_hass(hass)
        coordinator = _make_coordinator(hass, standard_config_entry)
        await coordinator.async_setup()

        defn = EcoFlowNumberDef(
            key="max_charge_soc",
            name="Max Charge SoC",
            state_key="max_charge_soc",
            unit="%",
            min_value=50,
            max_value=100,
            step=1,
        )
        number = EcoFlowNumber(coordinator, defn)

        with (
            patch.object(
                coordinator, "async_send_set_command", new_callable=AsyncMock
            ) as mock_cmd,
            patch.object(number, "async_write_ha_state"),
        ):
            await number.async_set_native_value(90.0)
            mock_cmd.assert_called_once()
            cmd = mock_cmd.call_args[0][0]
            assert cmd["moduleType"] == 2
            assert cmd["operateType"] == "upsConfig"
            assert cmd["params"]["maxChgSoc"] == 90

    async def test_failed_set_raises_and_keeps_device_value(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
        mock_iot_api,
        mock_mqtt_client,
        mock_http_client,
    ) -> None:
        """A SET that never reached the device is reported, not swallowed.

        Issue #185: the write failed silently, so Home Assistant kept
        showing the requested value while the device stayed on the old
        one. The optimistic value must not be applied on failure.
        """
        standard_config_entry.add_to_hass(hass)
        coordinator = _make_coordinator(hass, standard_config_entry)
        await coordinator.async_setup()
        coordinator.data = {"max_charge_soc": 60}

        defn = EcoFlowNumberDef(
            key="max_charge_soc",
            name="Max Charge SoC",
            state_key="max_charge_soc",
            unit="%",
            min_value=50,
            max_value=100,
            step=1,
        )
        number = EcoFlowNumber(coordinator, defn)

        with (
            patch.object(
                coordinator,
                "async_send_set_command",
                new_callable=AsyncMock,
                return_value=False,
            ),
            patch.object(number, "async_write_ha_state"),
            pytest.raises(HomeAssistantError),
        ):
            await number.async_set_native_value(50.0)

        assert coordinator.data["max_charge_soc"] == 60

    async def test_unsupported_number_key_raises(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """A number without a command template reports instead of no-op."""
        standard_config_entry.add_to_hass(hass)
        coordinator = _make_coordinator(hass, standard_config_entry)

        defn = EcoFlowNumberDef(
            key="not_a_real_control",
            name="Nope",
            state_key="not_a_real_control",
            unit="%",
            min_value=0,
            max_value=100,
            step=1,
        )
        number = EcoFlowNumber(coordinator, defn)

        with pytest.raises(HomeAssistantError):
            await number.async_set_native_value(42.0)

    async def test_ac_charge_speed_reads_configured_speed(self) -> None:
        """Regression #95: the number binds to the configured charge speed,
        not the static rated power."""
        defn = next(d for d in DELTA2MAX_NUMBERS if d.key == "ac_charge_speed")
        assert defn.state_key == "ac_slow_chg_watts"

    async def test_ac_charge_speed_set_builds_command(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
        mock_iot_api,
        mock_mqtt_client,
        mock_http_client,
    ) -> None:
        """Regression #95: acChgCfg sends the requested watts as both
        slowChgWatts and fastChgWatts (no hardcoded 400 W fallback)."""
        standard_config_entry.add_to_hass(hass)
        coordinator = _make_coordinator(hass, standard_config_entry)
        await coordinator.async_setup()

        defn = next(d for d in DELTA2MAX_NUMBERS if d.key == "ac_charge_speed")
        number = EcoFlowNumber(coordinator, defn)

        with (
            patch.object(
                coordinator, "async_send_set_command", new_callable=AsyncMock
            ) as mock_cmd,
            patch.object(number, "async_write_ha_state"),
        ):
            await number.async_set_native_value(800.0)
            mock_cmd.assert_called_once()
            cmd = mock_cmd.call_args[0][0]
            assert cmd["moduleType"] == 3
            assert cmd["operateType"] == "acChgCfg"
            assert cmd["params"]["slowChgWatts"] == 800
            assert cmd["params"]["fastChgWatts"] == 800
            assert cmd["params"]["chgPauseFlag"] == 0

    async def test_smartplug_number_command_templates(self) -> None:
        """All Smart Plug number defs have matching command templates."""
        for defn in SMARTPLUG_NUMBERS:
            assert defn.key in SMARTPLUG_NUMBER_COMMANDS, f"No command for {defn.key}"
            cmd = SMARTPLUG_NUMBER_COMMANDS[defn.key]
            assert "cmdCode" in cmd
            assert "param_key" in cmd

    async def test_smartplug_led_brightness_set(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Smart Plug LED brightness sends cmdCode format command (% -> raw)."""
        standard_config_entry.add_to_hass(hass)
        coordinator = _make_coordinator(
            hass, standard_config_entry, MOCK_SMARTPLUG_DEVICE
        )
        coordinator.async_set_updated_data({"led_brightness": 50.0})  # 50%

        defn = EcoFlowNumberDef(
            key="led_brightness",
            name="LED Brightness",
            state_key="led_brightness",
            min_value=0,
            max_value=100,
            step=5,
            unit="%",
        )
        number = EcoFlowNumber(coordinator, defn)

        with (
            patch.object(
                coordinator, "async_send_set_command", new_callable=AsyncMock
            ) as mock_cmd,
            patch.object(number, "async_write_ha_state"),
        ):
            await number.async_set_native_value(80.0)  # 80%
            mock_cmd.assert_called_once()
            cmd = mock_cmd.call_args[0][0]
            assert cmd["cmdCode"] == "WN511_SOCKET_SET_BRIGHTNESS_PACK"
            # 80% * 1023/100 = 818.4 -> int = 818
            assert cmd["params"]["brightness"] == 818
            assert cmd["sn"] == coordinator.device_sn

    async def test_smartplug_max_watts_set(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Smart Plug max watts sends cmdCode format command."""
        standard_config_entry.add_to_hass(hass)
        coordinator = _make_coordinator(
            hass, standard_config_entry, MOCK_SMARTPLUG_DEVICE
        )
        coordinator.async_set_updated_data({"max_power_w": 2500})

        defn = EcoFlowNumberDef(
            key="max_watts",
            name="Max Power Limit",
            state_key="max_power_w",
            unit="W",
            min_value=0,
            max_value=2500,
            step=100,
        )
        number = EcoFlowNumber(coordinator, defn)

        with (
            patch.object(
                coordinator, "async_send_set_command", new_callable=AsyncMock
            ) as mock_cmd,
            patch.object(number, "async_write_ha_state"),
        ):
            await number.async_set_native_value(2000.0)
            mock_cmd.assert_called_once()
            cmd = mock_cmd.call_args[0][0]
            assert cmd["cmdCode"] == "WN511_SOCKET_SET_MAX_WATTS"
            assert cmd["params"]["maxWatts"] == 2000
            assert cmd["sn"] == coordinator.device_sn

    async def test_smartplug_number_optimistic_update(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Smart Plug number entity updates state optimistically after SET."""
        standard_config_entry.add_to_hass(hass)
        coordinator = _make_coordinator(
            hass, standard_config_entry, MOCK_SMARTPLUG_DEVICE
        )
        coordinator.async_set_updated_data({"led_brightness": 0})

        defn = EcoFlowNumberDef(
            key="led_brightness",
            name="LED Brightness",
            state_key="led_brightness",
            min_value=0,
            max_value=100,
            step=5,
            unit="%",
        )
        number = EcoFlowNumber(coordinator, defn)
        assert number.native_value == 0.0

        with (
            patch.object(coordinator, "async_send_set_command", new_callable=AsyncMock),
            patch.object(number, "async_write_ha_state"),
        ):
            await number.async_set_native_value(50.0)  # 50%
            # Optimistic update persists in device_data (survives coordinator refresh)
            assert coordinator.device_data["led_brightness"] == 50.0

    async def test_screen_brightness_command(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Screen brightness sends lcdCfg with brighLevel and delayOff=0."""
        standard_config_entry.add_to_hass(hass)
        coordinator = _make_coordinator(hass, standard_config_entry)
        coordinator.async_set_updated_data({"screen_brightness": 50})

        defn = EcoFlowNumberDef(
            key="screen_brightness",
            name="Screen Brightness",
            state_key="screen_brightness",
            unit="%",
            min_value=0,
            max_value=100,
            step=10,
        )
        number = EcoFlowNumber(coordinator, defn)

        with (
            patch.object(
                coordinator, "async_send_set_command", new_callable=AsyncMock
            ) as mock_cmd,
            patch.object(number, "async_write_ha_state"),
        ):
            await number.async_set_native_value(80.0)
            cmd = mock_cmd.call_args[0][0]
            assert cmd["moduleType"] == 1
            assert cmd["operateType"] == "lcdCfg"
            assert cmd["params"]["brighLevel"] == 80
            assert cmd["params"]["delayOff"] == 0

    async def test_screen_timeout_command(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Screen timeout sends lcdCfg with delayOff and brighLevel=255."""
        standard_config_entry.add_to_hass(hass)
        coordinator = _make_coordinator(hass, standard_config_entry)
        coordinator.async_set_updated_data({"screen_timeout_sec": 30})

        defn = EcoFlowNumberDef(
            key="screen_timeout",
            name="Screen Timeout",
            state_key="screen_timeout_sec",
            unit="s",
            min_value=0,
            max_value=1800,
            step=10,
        )
        number = EcoFlowNumber(coordinator, defn)

        with (
            patch.object(
                coordinator, "async_send_set_command", new_callable=AsyncMock
            ) as mock_cmd,
            patch.object(number, "async_write_ha_state"),
        ):
            await number.async_set_native_value(300.0)
            cmd = mock_cmd.call_args[0][0]
            assert cmd["params"]["delayOff"] == 300
            assert cmd["params"]["brighLevel"] == 255

    async def test_backup_reserve_soc_command(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Backup reserve level sends watthConfig with extra_params."""
        standard_config_entry.add_to_hass(hass)
        coordinator = _make_coordinator(hass, standard_config_entry)
        coordinator.async_set_updated_data({"backup_reserve_soc": 50})

        defn = EcoFlowNumberDef(
            key="backup_reserve_soc",
            name="Backup Reserve Level",
            state_key="backup_reserve_soc",
            unit="%",
            min_value=5,
            max_value=100,
            step=5,
        )
        number = EcoFlowNumber(coordinator, defn)

        with (
            patch.object(
                coordinator, "async_send_set_command", new_callable=AsyncMock
            ) as mock_cmd,
            patch.object(number, "async_write_ha_state"),
        ):
            await number.async_set_native_value(75.0)
            cmd = mock_cmd.call_args[0][0]
            assert cmd["moduleType"] == 1
            assert cmd["operateType"] == "watthConfig"
            assert cmd["params"]["bpPowerSoc"] == 75
            assert cmd["params"]["isConfig"] == 1
            assert cmd["params"]["minChgSoc"] == 0
            assert cmd["params"]["minDsgSoc"] == 0

    async def test_car_standby_timeout_command(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """12V port timeout sends standbyTime to moduleType 5."""
        standard_config_entry.add_to_hass(hass)
        coordinator = _make_coordinator(hass, standard_config_entry)
        coordinator.async_set_updated_data({"car_standby_min": 120})

        defn = EcoFlowNumberDef(
            key="car_standby_timeout",
            name="12V Port Timeout",
            state_key="car_standby_min",
            unit="min",
            min_value=0,
            max_value=720,
            step=30,
        )
        number = EcoFlowNumber(coordinator, defn)

        with (
            patch.object(
                coordinator, "async_send_set_command", new_callable=AsyncMock
            ) as mock_cmd,
            patch.object(number, "async_write_ha_state"),
        ):
            await number.async_set_native_value(240.0)
            cmd = mock_cmd.call_args[0][0]
            assert cmd["moduleType"] == 5
            assert cmd["operateType"] == "standbyTime"
            assert cmd["params"]["standbyMins"] == 240

    async def test_stream_backup_reserve_set(
        self,
        hass: HomeAssistant,
    ) -> None:
        """Stream backup reserve uses the WSS protobuf SET path.

        JSON SET does not work on the /app/ WSS topic, so the value is sent
        as a protobuf ConfigWrite frame (cmd_func=254, cmd_id=17, field 102)
        built by build_stream_backup_reserve_payload.
        """
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="EcoFlow Energy",
            data={
                "auth_method": "app",
                "mode": "enhanced",
                "email": "stream-test@example.invalid",
                "password": "test_password",
                "user_id": "user123",
                "devices": [MOCK_STREAM_DEVICE],
            },
            unique_id="stream-test@example.invalid",
        )
        entry.add_to_hass(hass)
        coordinator = _make_coordinator(hass, entry, MOCK_STREAM_DEVICE)
        coordinator.async_set_updated_data({"backup_reserve_pct": 20})

        defn = EcoFlowNumberDef(
            key="backup_reserve",
            name="Backup Reserve",
            state_key="backup_reserve_pct",
            unit="%",
            min_value=3,
            max_value=95,
            step=1,
        )
        number = EcoFlowNumber(coordinator, defn)

        with (
            patch.object(
                coordinator,
                "async_send_proto_set_command",
                new_callable=AsyncMock,
                return_value=True,
            ) as mock_cmd,
            patch.object(number, "async_write_ha_state"),
        ):
            await number.async_set_native_value(80.0)

        mock_cmd.assert_awaited_once()
        payload = mock_cmd.call_args.args[0]
        assert isinstance(payload, bytes)
        # The protobuf frame must decode back to the requested value: the
        # outer envelope carries cmd_func=254 / cmd_id=17 with field 102=80.
        # cmd_id=17 is the ConfigWrite SET (#98); cmd_id=18 is the device
        # reply/ack id, so a SET emitted on 18 was silently ignored.
        from custom_components.ecoflow_energy.ecoflow.proto.decoder import (
            decode_header_message,
        )

        headers, _ = decode_header_message(payload)
        assert headers, "expected a decodable header frame"
        header = headers[0]
        assert int(header["cmd_func"]) == 254
        assert int(header["cmd_id"]) == 17
        assert int(header["cmd_id"]) != 18  # regression guard for #98
        pdata = bytes.fromhex(header["pdata"])
        # field 102, wire-type 0 (varint): tag = (102 << 3) | 0 = 816 -> b"\xb0\x06"
        assert b"\xb0\x06\x50" in pdata  # field 102 = 0x50 = 80
        assert coordinator.device_data["backup_reserve_pct"] == 80.0

    async def test_stream_ac_outlet_switch_set(
        self,
        hass: HomeAssistant,
    ) -> None:
        """Stream AC outlet switches use confirmed ConfigWrite fields 380/381."""
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="EcoFlow Energy",
            data={
                "auth_method": "app",
                "mode": "enhanced",
                "email": "stream-test@example.invalid",
                "password": "test_password",
                "user_id": "user123",
                "devices": [MOCK_STREAM_DEVICE],
            },
            unique_id="stream-test@example.invalid",
        )
        entry.add_to_hass(hass)
        coordinator = _make_coordinator(hass, entry, MOCK_STREAM_DEVICE)
        coordinator.async_set_updated_data({"ac_outlet_1_enabled": 0})

        defn = EcoFlowSwitchDef(
            key="ac_outlet_1_switch",
            name="AC Outlet 1",
            state_key="ac_outlet_1_enabled",
            icon="mdi:power-socket-eu",
        )
        switch = EcoFlowSwitch(coordinator, defn)

        with (
            patch.object(
                coordinator,
                "async_send_proto_set_command",
                new_callable=AsyncMock,
                return_value=True,
            ) as mock_cmd,
            patch.object(switch, "async_write_ha_state"),
        ):
            await switch.async_turn_on()

        mock_cmd.assert_awaited_once()
        payload = mock_cmd.call_args.args[0]
        from custom_components.ecoflow_energy.ecoflow.proto.decoder import (
            decode_header_message,
        )

        headers, _ = decode_header_message(payload)
        assert headers, "expected a decodable header frame"
        header = headers[0]
        assert int(header["cmd_func"]) == 254
        assert int(header["cmd_id"]) == 17
        assert header["from"] == "ios"
        pdata = bytes.fromhex(header["pdata"])
        assert b"\xe0\x17\x01" in pdata


# ===========================================================================
# EcoFlowDiagnosticSensor
# ===========================================================================


class TestEcoFlowDiagnosticSensor:
    async def test_diagnostic_sensor_mqtt_status(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Diagnostic sensor returns mqtt_status from coordinator."""
        standard_config_entry.add_to_hass(hass)
        coordinator = _make_coordinator(hass, standard_config_entry)
        sensor = EcoFlowDiagnosticSensor(coordinator, "mqtt_status")

        assert sensor.unique_id == "DAEBK5ZZ12340001_mqtt_status"
        assert sensor.translation_key == "mqtt_status"
        assert sensor.native_value == "not_configured"
        assert sensor.entity_registry_enabled_default is False

    async def test_diagnostic_sensor_connection_mode(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Diagnostic sensor returns connection_mode from coordinator."""
        standard_config_entry.add_to_hass(hass)
        coordinator = _make_coordinator(hass, standard_config_entry)
        sensor = EcoFlowDiagnosticSensor(coordinator, "connection_mode")

        assert sensor.unique_id == "DAEBK5ZZ12340001_connection_mode"
        assert sensor.native_value == "standard"

    async def test_diagnostic_sensor_entity_category(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Diagnostic sensors have entity_category=DIAGNOSTIC."""
        standard_config_entry.add_to_hass(hass)
        coordinator = _make_coordinator(hass, standard_config_entry)
        sensor = EcoFlowDiagnosticSensor(coordinator, "mqtt_status")
        from homeassistant.const import EntityCategory

        assert sensor.entity_category is EntityCategory.DIAGNOSTIC

    async def test_diagnostic_sensor_device_info(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Diagnostic sensor provides correct device info."""
        standard_config_entry.add_to_hass(hass)
        coordinator = _make_coordinator(hass, standard_config_entry)
        sensor = EcoFlowDiagnosticSensor(coordinator, "mqtt_status")
        info = sensor.device_info
        assert (DOMAIN, "DAEBK5ZZ12340001") in device_info_field(info, "identifiers")

    async def test_diagnostic_sensor_unknown_key(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Unknown diagnostic key returns None."""
        standard_config_entry.add_to_hass(hass)
        coordinator = _make_coordinator(hass, standard_config_entry)
        sensor = EcoFlowDiagnosticSensor(coordinator, "nonexistent")
        assert sensor.native_value is None

    async def test_diagnostic_sensor_mqtt_receiving(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """mqtt_status sensor reflects 'receiving' when connected with fresh data."""
        import time

        standard_config_entry.add_to_hass(hass)
        coordinator = _make_coordinator(hass, standard_config_entry)
        mock_mqtt = MagicMock()
        mock_mqtt.is_connected.return_value = True
        coordinator._mqtt_client = mock_mqtt
        coordinator._last_mqtt_ts = time.monotonic()

        sensor = EcoFlowDiagnosticSensor(coordinator, "mqtt_status")
        assert sensor.native_value == "receiving"

    async def test_diagnostic_sensor_mqtt_connected_stale(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """mqtt_status sensor reflects 'connected_stale' when connected but no recent
        data."""
        standard_config_entry.add_to_hass(hass)
        coordinator = _make_coordinator(hass, standard_config_entry)
        mock_mqtt = MagicMock()
        mock_mqtt.is_connected.return_value = True
        coordinator._mqtt_client = mock_mqtt

        sensor = EcoFlowDiagnosticSensor(coordinator, "mqtt_status")
        assert sensor.native_value == "connected_stale"

    async def test_diagnostic_sensor_enhanced_mode(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """connection_mode sensor returns 'enhanced' for Enhanced Mode."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = _make_coordinator(
            hass, enhanced_config_entry, device=MOCK_POWEROCEAN_DEVICE
        )
        sensor = EcoFlowDiagnosticSensor(coordinator, "connection_mode")
        assert sensor.native_value == "enhanced"


# ===========================================================================
# Availability propagation
# ===========================================================================


class TestAvailabilityPropagation:
    """Switch and Number entities propagate coordinator.device_available."""

    async def test_switch_unavailable_when_device_unavailable(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        standard_config_entry.add_to_hass(hass)
        coordinator = _make_coordinator(hass, standard_config_entry)
        coordinator.async_set_updated_data({"ac_enabled": 1})

        defn = EcoFlowSwitchDef(
            key="ac_switch", name="AC Output", state_key="ac_enabled"
        )
        switch = EcoFlowSwitch(coordinator, defn)

        assert switch.available is True

        coordinator._device_available = False
        assert switch.available is False

        coordinator._device_available = True
        assert switch.available is True

    async def test_number_unavailable_when_device_unavailable(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        standard_config_entry.add_to_hass(hass)
        coordinator = _make_coordinator(hass, standard_config_entry)
        coordinator.async_set_updated_data({"min_discharge_soc": 10})

        defn = EcoFlowNumberDef(
            key="min_discharge_soc",
            name="Min Discharge SoC",
            state_key="min_discharge_soc",
            min_value=0,
            max_value=100,
            step=1,
            unit="%",
        )
        number = EcoFlowNumber(coordinator, defn)

        assert number.available is True

        coordinator._device_available = False
        assert number.available is False

        coordinator._device_available = True
        assert number.available is True


# ===========================================================================
# Explicit None in coordinator data (parser-side clear)
# ===========================================================================


class TestSensorExplicitNoneClear:
    """A key present with value None shows unknown; a missing key restores."""

    async def test_present_none_returns_none(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        standard_config_entry.add_to_hass(hass)
        coordinator = _make_coordinator(hass, standard_config_entry)
        coordinator.async_set_updated_data({"chg_remain_time_min": None})

        defn = EcoFlowSensorDef(key="chg_remain_time_min", name="Charge Remaining")
        sensor = EcoFlowSensor(coordinator, defn)
        sensor._restored_value = 720
        assert sensor.native_value is None

    async def test_missing_key_falls_back_to_restored(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        standard_config_entry.add_to_hass(hass)
        coordinator = _make_coordinator(hass, standard_config_entry)
        coordinator.async_set_updated_data({"soc": 85.0})

        defn = EcoFlowSensorDef(key="chg_remain_time_min", name="Charge Remaining")
        sensor = EcoFlowSensor(coordinator, defn)
        sensor._restored_value = 720
        assert sensor.native_value == 720

    async def test_present_value_beats_restored(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        standard_config_entry.add_to_hass(hass)
        coordinator = _make_coordinator(hass, standard_config_entry)
        coordinator.async_set_updated_data({"chg_remain_time_min": 55})

        defn = EcoFlowSensorDef(key="chg_remain_time_min", name="Charge Remaining")
        sensor = EcoFlowSensor(coordinator, defn)
        sensor._restored_value = 720
        assert sensor.native_value == 55
