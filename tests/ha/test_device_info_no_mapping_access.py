"""The coordinators build their DeviceInfo in one constructor call.

Newer Home Assistant versions turned ``DeviceInfo`` into a dataclass and report
item assignment on it as deprecated. The stand-in below refuses every mapping
access, so a property that still assigns a field afterwards fails here on any
Home Assistant version.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ecoflow_energy.const import DOMAIN
from custom_components.ecoflow_energy.coordinator import EcoFlowDeviceCoordinator

from .conftest import MOCK_DELTA_DEVICE
from .device_info_fields import ABSENT
from .test_local_modbus_coordinator import SERIAL, _local_entry, _with_stub


@dataclass(frozen=True, slots=True, kw_only=True)
class StrictDeviceInfo:
    """A DeviceInfo without any mapping access: fields are set by keyword only."""

    identifiers: Any
    manufacturer: Any = ABSENT
    model: Any = ABSENT
    name: Any = ABSENT
    configuration_url: Any = ABSENT
    sw_version: Any = ABSENT


@pytest.fixture
def strict_device_info(monkeypatch: pytest.MonkeyPatch) -> type[StrictDeviceInfo]:
    """Make both coordinator modules build their DeviceInfo as the strict type."""
    for module in ("core", "local_modbus"):
        monkeypatch.setattr(
            f"custom_components.ecoflow_energy.coordinator.{module}.DeviceInfo",
            StrictDeviceInfo,
        )
    return StrictDeviceInfo


async def test_cloud_device_info_carries_the_firmware_when_reported(
    hass: HomeAssistant,
    standard_config_entry: MockConfigEntry,
    strict_device_info: type[StrictDeviceInfo],
) -> None:
    """With a reported firmware the version is part of the constructed info."""
    standard_config_entry.add_to_hass(hass)
    device = dict(MOCK_DELTA_DEVICE, sw_version="1.0.66")
    coordinator = EcoFlowDeviceCoordinator(hass, standard_config_entry, device)

    info = coordinator.device_info

    assert isinstance(info, strict_device_info)
    assert info.sw_version == "1.0.66"
    assert info.identifiers == {(DOMAIN, coordinator.device_sn)}
    assert info.manufacturer == "EcoFlow"
    assert info.model == coordinator.product_name
    assert info.name == f"EcoFlow {coordinator.device_name}"
    assert info.configuration_url == "https://developer.ecoflow.com"


async def test_cloud_device_info_leaves_the_firmware_out_when_unknown(
    hass: HomeAssistant,
    standard_config_entry: MockConfigEntry,
    strict_device_info: type[StrictDeviceInfo],
) -> None:
    """Without a firmware the field is not passed, so the registry keeps its own."""
    standard_config_entry.add_to_hass(hass)
    coordinator = EcoFlowDeviceCoordinator(
        hass, standard_config_entry, MOCK_DELTA_DEVICE
    )

    info = coordinator.device_info

    assert isinstance(info, strict_device_info)
    assert info.sw_version is ABSENT
    assert info.identifiers == {(DOMAIN, coordinator.device_sn)}
    assert info.manufacturer == "EcoFlow"
    assert info.model == coordinator.product_name
    assert info.name == f"EcoFlow {coordinator.device_name}"
    assert info.configuration_url == "https://developer.ecoflow.com"


async def test_local_device_info_carries_the_firmware_when_read(
    hass: HomeAssistant,
    strict_device_info: type[StrictDeviceInfo],
) -> None:
    """With a firmware read from the device the version is part of the info."""
    coordinator, _ = _with_stub(hass, _local_entry(), [])
    coordinator._sw_version = "5.1.37.10"

    info = coordinator.device_info

    assert isinstance(info, strict_device_info)
    assert info.sw_version == "5.1.37.10"
    assert info.identifiers == {(DOMAIN, SERIAL)}
    assert info.manufacturer == "EcoFlow"
    assert info.model == coordinator.product_name
    assert info.name == f"EcoFlow {coordinator.device_name}"
    assert info.configuration_url is ABSENT


async def test_local_device_info_leaves_the_firmware_out_before_it_is_read(
    hass: HomeAssistant,
    strict_device_info: type[StrictDeviceInfo],
) -> None:
    """Before the first poll no firmware is known and the field is not passed."""
    coordinator, _ = _with_stub(hass, _local_entry(), [])

    info = coordinator.device_info

    assert isinstance(info, strict_device_info)
    assert info.sw_version is ABSENT
    assert info.identifiers == {(DOMAIN, SERIAL)}
    assert info.manufacturer == "EcoFlow"
    assert info.model == coordinator.product_name
    assert info.name == f"EcoFlow {coordinator.device_name}"
    assert info.configuration_url is ABSENT
