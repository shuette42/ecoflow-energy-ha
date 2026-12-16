"""The Stream Ultra (BK11) SoC limit numbers are withheld by its table row.

The two numbers were offered by the 1.30.0 pre-releases only, and their write
with an Ultra as main unit has not been tried yet. The shipped BK11 row does
not admit them, so the unit gets no limit numbers in either mode and
registered ones are retired at the next start. The LED number, the read-only
SoC sensors, and the limits of an Ultra X (BK61) and an AC Pro (BK31) stay.

These tests run on the shipped table. The system-setting mechanism itself is
tested in `test_stream_system_soc_limits_entities_753.py` through a fixture
that admits the row again. The last test here proves the way back: one word in
the row, and the retirement leaves the numbers alone.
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
    CONF_DEVICES,
    DOMAIN,
    MODE_ENHANCED,
    MODE_STANDARD,
    STREAM_NUMBER_CONTROLS,
)

from .test_stream_system_soc_limits_entities_753 import CHARGE, DISCHARGE, _setup

LIMITS = (CHARGE, DISCHARGE)
BK11 = "BK11TEST00000001"
BK31 = "BK31TEST00000001"
BK61 = "BK61TEST00000001"


def _unique_ids(created: list[Any]) -> set[str]:
    return {entity.unique_id for entity in created}


@pytest.mark.parametrize("mode", [MODE_ENHANCED, MODE_STANDARD])
async def test_an_ultra_as_main_gets_no_limit_numbers_in_either_mode(
    hass: HomeAssistant, mode: str
) -> None:
    _, _, created = await _setup(hass, [("BK11", "main")], mode)

    unique_ids = _unique_ids(created)

    for key in LIMITS:
        assert f"{BK11}_{key}" not in unique_ids
    # The rest of the row is untouched: the LED is Enhanced Mode only.
    assert (f"{BK11}_led_brightness" in unique_ids) is (mode == MODE_ENHANCED)


async def test_the_other_models_keep_their_limit_numbers(
    hass: HomeAssistant,
) -> None:
    """An AC Pro and an Ultra X, side by side with an Ultra, keep theirs."""
    _, _, created = await _setup(
        hass, [("BK11", "main"), ("BK31", "main"), ("BK61", "main")]
    )

    unique_ids = _unique_ids(created)

    for key in LIMITS:
        assert f"{BK11}_{key}" not in unique_ids
        # `_setup` numbers the units in the order given.
        assert f"BK31TEST00000002_{key}" in unique_ids
        assert f"BK61TEST00000003_{key}" in unique_ids


async def test_registered_ultra_limits_are_gone_after_setup_the_rest_stays(
    hass: HomeAssistant,
    standard_config_entry: MockConfigEntry,
    mock_iot_api: Any,
    mock_mqtt_client: Any,
    mock_http_client: Any,
) -> None:
    """A real setup runs the retirement; only the Ultra limit numbers go."""
    standard_config_entry.add_to_hass(hass)
    registry = er.async_get(hass)

    def register(domain: str, unique_id: str) -> str:
        return registry.async_get_or_create(
            domain, DOMAIN, unique_id, config_entry=standard_config_entry
        ).entity_id

    gone = [register("number", f"{BK11}_{key}") for key in LIMITS]
    stays = [
        register("number", f"{BK11}_led_brightness"),
        register("sensor", f"{BK11}_max_charge_soc_pct"),
        register("sensor", f"{BK11}_min_discharge_soc_pct"),
    ]
    for serial in (BK31, BK61):
        stays += [register("number", f"{serial}_{key}") for key in LIMITS]

    with patch(
        "custom_components.ecoflow_energy.coordinator.EcoFlowDeviceCoordinator.async_config_entry_first_refresh",
        new_callable=AsyncMock,
    ):
        assert await hass.config_entries.async_setup(standard_config_entry.entry_id)
        await hass.async_block_till_done()

    assert [registry.async_get(entity_id) for entity_id in gone] == [None, None]
    assert all(registry.async_get(entity_id) for entity_id in stays)


@pytest.mark.parametrize("admitted", [False, True])
async def test_the_retirement_follows_the_row_not_a_list_of_models(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, admitted: bool
) -> None:
    """Writing `soc_limits=True` into the row again is the whole way back."""
    if admitted:
        monkeypatch.setitem(
            STREAM_NUMBER_CONTROLS,
            "BK11",
            dataclasses.replace(STREAM_NUMBER_CONTROLS["BK11"], soc_limits=True),
        )
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_DEVICES: []})
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    entity_ids = [
        registry.async_get_or_create(
            "number", DOMAIN, f"{BK11}_{key}", config_entry=entry
        ).entity_id
        for key in LIMITS
    ]

    _async_remove_retired_platform_entities(hass, entry)

    assert [entity_id in registry.entities for entity_id in entity_ids] == [
        admitted,
        admitted,
    ]
