"""The Stream Ultra X (BK61) Backup Reserve number is withheld by its table row.

The number was offered by the 1.30.0 pre-releases only and no write of it has
been confirmed on a unit. The shipped row has no reserve offset, so a lone
Ultra X reporting main gets no number and a registered one is retired at the
next start; the read-only Backup Reserve sensor of the same serial stays.

These tests run on the shipped table. The single-unit mechanism itself is
tested in `test_stream_ultra_x_reserve_single_unit.py` through a fixture that
admits the row again. The last test here proves the way back: one word in the
row, and the retirement leaves the number alone.
"""

from __future__ import annotations

import dataclasses
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ecoflow_energy import _async_remove_retired_platform_entities
from custom_components.ecoflow_energy.const import (
    AUTH_METHOD_APP,
    CONF_AUTH_METHOD,
    CONF_DEVICES,
    CONF_MODE,
    DEVICE_TYPE_STREAM,
    DOMAIN,
    MODE_ENHANCED,
    STREAM_BACKUP_RESERVE_MARGIN,
    STREAM_NUMBER_CONTROLS,
)
from custom_components.ecoflow_energy.coordinator import EcoFlowDeviceCoordinator
from custom_components.ecoflow_energy.number import async_setup_entry as number_setup

from .conftest import add_entities_collector

SERIAL = "BK61TEST00000001"
RESERVE_NUMBER = f"{SERIAL}_backup_reserve"
RESERVE_SENSOR = f"{SERIAL}_backup_reserve_pct"


async def _lone_ultra_x_numbers(hass: HomeAssistant) -> list[Any]:
    """Set the number platform up for a lone Ultra X that reports main."""
    device = {
        "sn": SERIAL,
        "name": "Ultra X",
        "product_name": "",
        "device_type": DEVICE_TYPE_STREAM,
        "online": 1,
    }
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_MODE: MODE_ENHANCED,
            CONF_AUTH_METHOD: AUTH_METHOD_APP,
            CONF_DEVICES: [device],
        },
        unique_id="test_ultra_x_reserve_withdrawn",
    )
    entry.add_to_hass(hass)
    coordinator = EcoFlowDeviceCoordinator(hass, entry, device)
    values = {"linked_system_role": "main"}
    coordinator._device_data = dict(values)
    coordinator.async_set_updated_data(dict(values))
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {SERIAL: coordinator}
    created: list[Any] = []
    await number_setup(hass, entry, add_entities_collector(created))
    return created


def _keys(created: list[Any]) -> set[str]:
    return {
        getattr(getattr(entity, "_definition", None), "key", "") for entity in created
    }


async def test_a_lone_ultra_x_reporting_main_gets_no_reserve_number(
    hass: HomeAssistant,
) -> None:
    keys = _keys(await _lone_ultra_x_numbers(hass))

    assert "backup_reserve" not in keys
    # The rest of the row is untouched.
    assert {"led_brightness", "stream_charge_limit", "stream_discharge_limit"} <= keys


async def test_a_registered_reserve_number_is_gone_after_setup_its_sensor_stays(
    hass: HomeAssistant,
    standard_config_entry: MockConfigEntry,
    mock_iot_api: Any,
    mock_mqtt_client: Any,
    mock_http_client: Any,
) -> None:
    """A real setup runs the retirement; only the number of the pre-release goes."""
    standard_config_entry.add_to_hass(hass)
    registry = er.async_get(hass)
    number = registry.async_get_or_create(
        "number", DOMAIN, RESERVE_NUMBER, config_entry=standard_config_entry
    )
    sensor = registry.async_get_or_create(
        "sensor", DOMAIN, RESERVE_SENSOR, config_entry=standard_config_entry
    )
    led = registry.async_get_or_create(
        "number",
        DOMAIN,
        f"{SERIAL}_led_brightness",
        config_entry=standard_config_entry,
    )

    with patch(
        "custom_components.ecoflow_energy.coordinator.EcoFlowDeviceCoordinator.async_config_entry_first_refresh",
        new_callable=AsyncMock,
    ):
        assert await hass.config_entries.async_setup(standard_config_entry.entry_id)
        await hass.async_block_till_done()

    assert registry.async_get(number.entity_id) is None
    assert registry.async_get(sensor.entity_id) is not None
    assert registry.async_get(led.entity_id) is not None


@pytest.mark.parametrize("admitted", [False, True])
async def test_the_retirement_follows_the_row_not_a_list_of_models(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, admitted: bool
) -> None:
    """Writing the reserve offset into the row again is the whole way back."""
    if admitted:
        monkeypatch.setitem(
            STREAM_NUMBER_CONTROLS,
            "BK61",
            dataclasses.replace(
                STREAM_NUMBER_CONTROLS["BK61"],
                reserve_floor_offset=STREAM_BACKUP_RESERVE_MARGIN,
            ),
        )
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_DEVICES: []})
    entry.add_to_hass(hass)
    entity_id = (
        er.async_get(hass)
        .async_get_or_create("number", DOMAIN, RESERVE_NUMBER, config_entry=entry)
        .entity_id
    )

    _async_remove_retired_platform_entities(hass, entry)

    assert (entity_id in er.async_get(hass).entities) is admitted
