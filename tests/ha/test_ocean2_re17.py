"""RE17: the 12 kW three-phase Ocean 2 with Backup Reserve control (discussion #892)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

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
    OCEAN2_SENSORS,
)
from custom_components.ecoflow_energy.coordinator import EcoFlowDeviceCoordinator
from custom_components.ecoflow_energy.ecoflow.const import DEVICE_TYPE_OCEAN2
from custom_components.ecoflow_energy.number import async_setup_entry as number_setup
from custom_components.ecoflow_energy.sensor import async_setup_entry as sensor_setup
from custom_components.ecoflow_energy.switch import async_setup_entry as switch_setup

from .conftest import add_entities_collector

RE17_SERIAL = "RE17TEST00000001"
CONTROL_FIXTURE = (
    Path(__file__).resolve().parents[1]
    / "fixtures"
    / "ocean2"
    / "re17_control_frames.json"
)
GET_REPLY_TOPIC = f"/app/user123/{RE17_SERIAL}/thing/property/get_reply"
RE17_DEVICE = {
    "sn": RE17_SERIAL,
    "deviceName": "Ocean 2",
    "productName": "Ocean 2",
    "device_type": DEVICE_TYPE_OCEAN2,
}


def _control_frames() -> dict[str, dict[str, Any]]:
    doc = json.loads(CONTROL_FIXTURE.read_text(encoding="utf-8"))
    return {frame["kind"]: frame for frame in doc["frames"]}


def _entry() -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_MODE: MODE_ENHANCED,
            CONF_AUTH_METHOD: AUTH_METHOD_APP,
            CONF_EMAIL: "test@example.com",
            CONF_PASSWORD: "secret",
            CONF_USER_ID: "user123",
            CONF_DEVICES: [RE17_DEVICE],
        },
        unique_id="test@example.com",
    )


def _keys(entities: list[Any]) -> set[str]:
    return {
        entity._definition.key for entity in entities if hasattr(entity, "_definition")
    }


def test_re17_control_fixture_has_no_unmasked_serials_and_exact_sizes() -> None:
    doc = json.loads(CONTROL_FIXTURE.read_text(encoding="utf-8"))
    assert doc["serial_mask"] == "XXXXXXXXXXXXXXXX"
    assert len(doc["frames"]) == 17
    for frame in doc["frames"]:
        raw = bytes.fromhex(frame["hex"])
        assert len(raw) == frame["size"]
        assert b"RE17" not in raw


async def test_re17_creates_54_system_sensors_backup_reserve_number_and_no_switch(
    hass: HomeAssistant,
) -> None:
    entry = _entry()
    entry.add_to_hass(hass)
    coordinator = EcoFlowDeviceCoordinator(hass, entry, RE17_DEVICE)
    snapshot = bytes.fromhex(_control_frames()["snapshot_reserve_8_ceiling_13"]["hex"])
    coordinator._on_mqtt_message(GET_REPLY_TOPIC, snapshot)
    await hass.async_block_till_done()
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {RE17_SERIAL: coordinator}

    sensors: list[Any] = []
    numbers: list[Any] = []
    switches: list[Any] = []
    await sensor_setup(hass, entry, add_entities_collector(sensors))
    await number_setup(hass, entry, add_entities_collector(numbers))
    await switch_setup(hass, entry, add_entities_collector(switches))

    sensor_keys = _keys(sensors)
    system = {key for key in sensor_keys if not key.startswith("module")}
    declared = {d.key for d in OCEAN2_SENSORS if not d.key.startswith("module")}
    assert len(system) == 54
    assert system == declared
    assert "backup_reserve_pct" not in sensor_keys

    assert _keys(numbers) == {"backup_reserve"}
    (reserve_number,) = numbers
    assert reserve_number.native_min_value == 0
    assert reserve_number.native_max_value == 100
    assert reserve_number.native_value == 8

    assert switches == []


async def test_retiring_re17_readonly_backup_reserve_sensor_keeps_number_and_re42(
    hass: HomeAssistant,
) -> None:
    """Promoting RE17 retires its v1.32.0 sensor while keeping the number and RE42."""
    entry = _entry()
    entry.add_to_hass(hass)
    registry = er.async_get(hass)

    re17_old_sensor = registry.async_get_or_create(
        "sensor", DOMAIN, f"{RE17_SERIAL}_backup_reserve_pct", config_entry=entry
    ).entity_id
    re17_soc_sensor = registry.async_get_or_create(
        "sensor", DOMAIN, f"{RE17_SERIAL}_soc_pct", config_entry=entry
    ).entity_id
    re17_number = registry.async_get_or_create(
        "number", DOMAIN, f"{RE17_SERIAL}_backup_reserve", config_entry=entry
    ).entity_id
    re42_sensor = registry.async_get_or_create(
        "sensor", DOMAIN, "RE42TEST00000001_backup_reserve_pct", config_entry=entry
    ).entity_id

    _async_remove_retired_platform_entities(hass, entry)

    assert registry.async_get(re17_old_sensor) is None
    assert registry.async_get(re17_soc_sensor) is not None
    assert registry.async_get(re17_number) is not None
    assert registry.async_get(re42_sensor) is not None
