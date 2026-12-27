"""End-to-end checks for the DELTA Pro (`DCAB`) in Standard Mode (#889).

The parser tests prove the field map against both owners' quotas. These run
the pass-through quota through the coordinator's own HTTP path and the
platforms, and the Standard Mode `/quota` push through the MQTT callback.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ecoflow_energy.binary_sensor import (
    async_setup_entry as binary_sensor_setup,
)
from custom_components.ecoflow_energy.const import (
    CONF_ACCESS_KEY,
    CONF_DEVICES,
    CONF_MODE,
    CONF_SECRET_KEY,
    DELTAPRO_BINARY_SENSORS,
    DELTAPRO_POWER_TO_ENERGY,
    DELTAPRO_SENSORS,
    DEVICE_TYPE_DELTA_PRO,
    DEVICE_TYPE_UNKNOWN,
    DOMAIN,
    MODE_STANDARD,
)
from custom_components.ecoflow_energy.coordinator import EcoFlowDeviceCoordinator
from custom_components.ecoflow_energy.number import async_setup_entry as number_setup
from custom_components.ecoflow_energy.select import async_setup_entry as select_setup
from custom_components.ecoflow_energy.sensor import async_setup_entry as sensor_setup
from custom_components.ecoflow_energy.switch import async_setup_entry as switch_setup

from .conftest import add_entities_collector, posts_from_this_thread

FIXTURES = Path(__file__).parent.parent / "fixtures" / "delta_pro"
PASSTHROUGH = FIXTURES / "dcab_passthrough_quota.json"

MOCK_DELTA_PRO_DEVICE: dict[str, Any] = {
    "sn": "DCABTEST00000001",
    "name": "DELTA Pro",
    "product_name": "",
    "device_type": DEVICE_TYPE_DELTA_PRO,
    "online": 1,
}
QUOTA_TOPIC = "/open/test_account/DCABTEST00000001/quota"


@pytest.fixture
def delta_pro_entry() -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        title="EcoFlow Energy",
        data={
            CONF_ACCESS_KEY: "test_ak",
            CONF_SECRET_KEY: "test_sk",
            CONF_MODE: MODE_STANDARD,
            CONF_DEVICES: [MOCK_DELTA_PRO_DEVICE],
        },
        unique_id="test_ak",
    )


@pytest.fixture
def coordinator(
    hass: HomeAssistant, delta_pro_entry: MockConfigEntry
) -> EcoFlowDeviceCoordinator:
    delta_pro_entry.add_to_hass(hass)
    instance = EcoFlowDeviceCoordinator(hass, delta_pro_entry, MOCK_DELTA_PRO_DEVICE)
    instance._http_client = MagicMock()
    instance._http_client.get_quota_all = AsyncMock(
        return_value=json.loads(PASSTHROUGH.read_text())
    )
    hass.data.setdefault(DOMAIN, {})[delta_pro_entry.entry_id] = {
        MOCK_DELTA_PRO_DEVICE["sn"]: instance
    }
    return instance


async def _created(
    hass: HomeAssistant, entry: MockConfigEntry, setup: Any
) -> list[Any]:
    created: list[Any] = []
    await setup(hass, entry, add_entities_collector(created))
    return [entity for entity in created if hasattr(entity, "_definition")]


class TestTheStandardModePoll:
    async def test_the_quota_reaches_the_device_data(
        self, coordinator: EcoFlowDeviceCoordinator
    ) -> None:
        data = await coordinator._async_update_data()

        assert data["soc"] == 89.0
        assert data["ac_in_w"] == 40.0
        assert data["ac_out_vol_v"] == pytest.approx(117.877)
        assert data["ac_cfg_out_freq_hz"] == 60.0
        assert data["beep_enabled"] == 1
        assert coordinator.snapshot.source == "http"

    async def test_no_raw_quota_key_reaches_the_store(
        self, coordinator: EcoFlowDeviceCoordinator
    ) -> None:
        data = await coordinator._async_update_data()

        assert not [key for key in data if "." in key]

    async def test_the_raw_quota_is_kept_without_the_pack_serial(
        self, coordinator: EcoFlowDeviceCoordinator
    ) -> None:
        await coordinator._async_update_data()

        assert coordinator.raw_quota_captured_at > 0
        assert len(coordinator.raw_quota) == 241
        assert "bmsMaster.packSn" not in coordinator.raw_quota
        assert coordinator.raw_quota["mppt.inWatts"] == 0

    async def test_the_energy_map_is_the_delta_pro_one(
        self, coordinator: EcoFlowDeviceCoordinator
    ) -> None:
        assert coordinator._power_to_energy == DELTAPRO_POWER_TO_ENERGY


class TestThePlatforms:
    async def test_the_sensor_platform_creates_the_whole_set(
        self, hass: HomeAssistant, coordinator: EcoFlowDeviceCoordinator
    ) -> None:
        entities = await _created(hass, coordinator._entry, sensor_setup)
        keys = [entity._definition.key for entity in entities]

        assert len(keys) == 45
        assert set(keys) == {definition.key for definition in DELTAPRO_SENSORS}

    async def test_exactly_one_battery_device_class(
        self, hass: HomeAssistant, coordinator: EcoFlowDeviceCoordinator
    ) -> None:
        entities = await _created(hass, coordinator._entry, sensor_setup)

        assert [
            entity._definition.key
            for entity in entities
            if entity._definition.device_class == "battery"
        ] == ["soc"]

    async def test_the_ac_energy_sensors_fit_the_energy_dashboard(
        self, hass: HomeAssistant, coordinator: EcoFlowDeviceCoordinator
    ) -> None:
        entities = await _created(hass, coordinator._entry, sensor_setup)
        by_key = {entity._definition.key: entity._definition for entity in entities}

        for key in ("ac_in_energy_kwh", "ac_out_energy_kwh"):
            definition = by_key[key]
            assert definition.device_class == "energy"
            assert definition.state_class == "total_increasing"
            assert definition.unit == "kWh"

    async def test_the_binary_sensor_platform_creates_the_whole_set(
        self, hass: HomeAssistant, coordinator: EcoFlowDeviceCoordinator
    ) -> None:
        entities = await _created(hass, coordinator._entry, binary_sensor_setup)
        keys = [entity._definition.key for entity in entities]

        assert len(keys) == 7
        assert set(keys) == {d.key for d in DELTAPRO_BINARY_SENSORS}

    @pytest.mark.parametrize("setup", [switch_setup, number_setup, select_setup])
    async def test_no_control_is_created(
        self,
        hass: HomeAssistant,
        coordinator: EcoFlowDeviceCoordinator,
        setup: Any,
    ) -> None:
        """Read-only: no confirmed read-back loop for a write on this model."""
        created: list[Any] = []
        await setup(hass, coordinator._entry, add_entities_collector(created))

        assert created == []

    async def test_the_readings_reach_the_entities(
        self, hass: HomeAssistant, coordinator: EcoFlowDeviceCoordinator
    ) -> None:
        await coordinator.async_refresh()

        sensors = {
            entity._definition.key: entity.native_value
            for entity in await _created(hass, coordinator._entry, sensor_setup)
        }
        binaries = {
            entity._definition.key: entity.is_on
            for entity in await _created(hass, coordinator._entry, binary_sensor_setup)
        }

        assert sensors["soc"] == 89.0
        assert sensors["ac_charge_power_limit_w"] == 400.0
        assert sensors["ac_timeout_min"] == 0.0
        assert binaries["ac_enabled"] is True
        assert binaries["ac_xboost"] is False
        assert binaries["beep_enabled"] is True


class TestTheStandardModePush:
    async def test_a_string_quota_push_updates_the_soc(
        self, coordinator: EcoFlowDeviceCoordinator
    ) -> None:
        """The Developer Portal documents flat `params` with string values."""
        payload = json.dumps({"params": {"pd.soc": "89", "pd.beepState": "0"}}).encode()

        with posts_from_this_thread(coordinator.hass) as dispatch:
            coordinator._on_mqtt_message(QUOTA_TOPIC, payload)

        dispatch.assert_called_once()
        assert dispatch.call_args.args[0] == coordinator._apply_data
        assert dispatch.call_args.args[1] == {"soc": 89.0, "beep_enabled": 1}

    async def test_the_push_lands_in_the_device_data(
        self, coordinator: EcoFlowDeviceCoordinator
    ) -> None:
        await coordinator._async_update_data()
        parsed = coordinator._parse_message(
            QUOTA_TOPIC, json.dumps({"params": {"pd.soc": "75"}}).encode()
        )
        assert parsed == {"soc": 75.0}

        coordinator._apply_data(parsed)

        assert coordinator.device_data["soc"] == 75.0

    async def test_a_push_with_nothing_we_read_is_dropped(
        self, coordinator: EcoFlowDeviceCoordinator
    ) -> None:
        bodies: list[dict[str, Any]] = [
            {"params": {"pd.somethingNew": 1}},
            {"params": {}},
            {},
        ]
        for body in bodies:
            assert (
                coordinator._parse_message(QUOTA_TOPIC, json.dumps(body).encode())
                is None
            )


class TestDetection:
    async def test_the_serial_alone_routes_the_device(
        self, hass: HomeAssistant, delta_pro_entry: MockConfigEntry
    ) -> None:
        """An entry that stored the unit as unknown is reclassified on load."""
        delta_pro_entry.add_to_hass(hass)
        device = dict(MOCK_DELTA_PRO_DEVICE)
        device["device_type"] = DEVICE_TYPE_UNKNOWN

        instance = EcoFlowDeviceCoordinator(hass, delta_pro_entry, device)

        assert instance.device_type == DEVICE_TYPE_DELTA_PRO
