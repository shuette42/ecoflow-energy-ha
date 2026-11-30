"""PowerOcean LED Brightness number, HJ31 in Enhanced Mode only (Discussion #638).

Frames are built in code from the values quoted in the discussion, never read
from a stored recording: a 96/8 report with field 152 and the 96/119 write
payload `08 01 10 <level>`.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ecoflow_energy.const import (
    AUTH_METHOD_APP,
    CONF_AUTH_METHOD,
    CONF_DEVICES,
    CONF_EMAIL,
    CONF_MODE,
    CONF_PASSWORD,
    CONF_USER_ID,
    DEVICE_TYPE_POWEROCEAN,
    DOMAIN,
    MODE_ENHANCED,
    POWEROCEAN_SENSORS,
)
from custom_components.ecoflow_energy.coordinator import EcoFlowDeviceCoordinator
from custom_components.ecoflow_energy.ecoflow.proto.decoder import (
    decode_header_message,
)
from custom_components.ecoflow_energy.ecoflow.proto.ecocharge_pb2 import (
    JTS1EmsChangeReport,
)
from custom_components.ecoflow_energy.ecoflow.proto_encoding import (
    encode_field_bytes,
    encode_field_varint,
)
from custom_components.ecoflow_energy.number import EcoFlowNumber
from custom_components.ecoflow_energy.number import (
    async_setup_entry as number_setup,
)

from .conftest import add_entities_collector

_KEY = "ems_led_brightness"


def _setup(
    hass: HomeAssistant, serial: str, *, enhanced: bool = True
) -> tuple[EcoFlowDeviceCoordinator, MockConfigEntry, MagicMock]:
    device = {
        "sn": serial,
        "name": "",
        "product_name": "",
        "device_type": DEVICE_TYPE_POWEROCEAN,
        "online": 1,
    }
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="EcoFlow Energy",
        data={
            CONF_AUTH_METHOD: AUTH_METHOD_APP,
            CONF_MODE: MODE_ENHANCED,
            CONF_EMAIL: "test@example.com",
            CONF_PASSWORD: "test_password",
            CONF_USER_ID: "user123",
            CONF_DEVICES: [device],
        },
        unique_id=f"test-{serial}",
    )
    entry.add_to_hass(hass)
    coordinator = EcoFlowDeviceCoordinator(hass, entry, device)
    coordinator._enhanced_mode = enhanced
    coordinator.data = {}
    mqtt = MagicMock()
    mqtt.is_connected.return_value = True
    mqtt.send_proto_set.return_value = True
    coordinator._mqtt_client = mqtt
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {serial: coordinator}
    return coordinator, entry, mqtt


async def _led_numbers(
    hass: HomeAssistant, coordinator: EcoFlowDeviceCoordinator, entry: Any
) -> list[EcoFlowNumber]:
    created: list[Any] = []
    await number_setup(hass, entry, add_entities_collector(created))
    return [e for e in created if e._definition.key == _KEY]


def _wire(entity: EcoFlowNumber) -> None:
    entity.async_write_ha_state = MagicMock()  # type: ignore[method-assign,misc]
    entity.entity_id = "number.powerocean_ems_led_brightness"


def _push_96_8(coordinator: EcoFlowDeviceCoordinator, pdata: bytes) -> None:
    """Deliver a 96/8 report built in code, the way the MQTT client does."""
    header = (
        encode_field_bytes(1, pdata)
        + encode_field_varint(8, 96)
        + encode_field_varint(9, 8)
    )
    topic = f"/app/device/property/{coordinator.device_sn}"
    coordinator._on_mqtt_message(topic, encode_field_bytes(1, header))


def test_sensor_definition_is_unchanged() -> None:
    (defn,) = [d for d in POWEROCEAN_SENSORS if d.key == _KEY]
    assert defn.name == "EMS LED Brightness"
    assert defn.unit is None


async def test_hj31_enhanced_gets_the_number(hass: HomeAssistant) -> None:
    coordinator, entry, _ = _setup(hass, "HJ31")
    (number,) = await _led_numbers(hass, coordinator, entry)
    assert number.native_min_value == 10
    assert number.native_max_value == 100
    assert number.native_step == 1
    assert number.native_unit_of_measurement == "%"
    assert number.entity_category == EntityCategory.CONFIG


@pytest.mark.parametrize(
    ("serial", "enhanced"), [("HJ31", False), ("HJ37", True), ("R371", True)]
)
async def test_no_number_outside_hj31_enhanced(
    hass: HomeAssistant, serial: str, enhanced: bool
) -> None:
    coordinator, entry, _ = _setup(hass, serial, enhanced=enhanced)
    assert await _led_numbers(hass, coordinator, entry) == []


async def test_setting_40_sends_the_quoted_payload(hass: HomeAssistant) -> None:
    coordinator, entry, mqtt = _setup(hass, "HJ31")
    (number,) = await _led_numbers(hass, coordinator, entry)
    _wire(number)
    await number.async_set_native_value(40.0)
    payload = mqtt.send_proto_set.call_args.args[0]
    headers, _ = decode_header_message(payload)
    assert headers[0]["cmd_id"] == 119
    assert headers[0]["pdata"] == "08011028"
    assert number.native_value == 40


async def test_failed_send_raises(hass: HomeAssistant) -> None:
    coordinator, entry, mqtt = _setup(hass, "HJ31")
    mqtt.send_proto_set.return_value = False
    (number,) = await _led_numbers(hass, coordinator, entry)
    _wire(number)
    with pytest.raises(HomeAssistantError):
        await number.async_set_native_value(40.0)


async def test_fraction_is_rejected_before_sending(hass: HomeAssistant) -> None:
    coordinator, entry, mqtt = _setup(hass, "HJ31")
    (number,) = await _led_numbers(hass, coordinator, entry)
    _wire(number)
    with pytest.raises(HomeAssistantError):
        await number.async_set_native_value(10.5)
    mqtt.send_proto_set.assert_not_called()


async def test_store_keeps_the_level_across_a_report_without_152(
    hass: HomeAssistant,
) -> None:
    """The level comes from the store, not from the last frame."""
    coordinator, entry, _ = _setup(hass, "HJ31")
    (number,) = await _led_numbers(hass, coordinator, entry)
    _push_96_8(
        coordinator, JTS1EmsChangeReport(ems_ctrl_led_bright=60).SerializeToString()
    )
    await hass.async_block_till_done()
    assert coordinator.data[_KEY] == 60
    assert number.native_value == 60
    _push_96_8(coordinator, JTS1EmsChangeReport(sys_grid_sta=1).SerializeToString())
    await hass.async_block_till_done()
    assert coordinator.data["grid_status"] is not None
    assert coordinator.data[_KEY] == 60
    assert number.native_value == 60


async def test_an_acknowledged_write_leaves_the_reported_level_alone(
    hass: HomeAssistant,
) -> None:
    """Only a 96/8 report moves the shared level; the write is a test whose
    proof is the read-back, so the sensor must not show the requested value."""
    coordinator, entry, _ = _setup(hass, "HJ31")
    coordinator.set_device_value(_KEY, 20)
    coordinator.data[_KEY] = 20
    (number,) = await _led_numbers(hass, coordinator, entry)
    _wire(number)

    await number.async_set_native_value(40.0)

    assert number.native_value == 40
    assert coordinator.device_data[_KEY] == 20
    assert coordinator.data[_KEY] == 20
    number._optimistic_lock_until = 0.0
    number._handle_coordinator_update()
    assert number.native_value == 20
