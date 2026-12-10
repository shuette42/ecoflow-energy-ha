"""Entities for the Ocean 2 power saving write (#771, RE11 only).

One select (the mode) and two numbers (the Deep entry and exit thresholds).
They share keys, state keys and unique id strings with the three read-only
sensors, which stay as they are: one registry entry per domain. The write is
covered in `test_ocean2_power_saving_coordinator.py`; these tests prove who gets
the entities, what they show, and what each outcome of the write says to the
user. Nothing is applied by the entities: they show only what the unit reports.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import EntityCategory
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ecoflow_energy.const import (
    AUTH_METHOD_APP,
    CONF_AUTH_METHOD,
    CONF_DEVICES,
    CONF_MODE,
    DEVICE_TYPE_OCEAN2,
    DOMAIN,
    MODE_ENHANCED,
    MODE_STANDARD,
    OCEAN2_NUMBERS,
    OCEAN2_SELECTS,
    supports_ocean2_power_saving,
)
from custom_components.ecoflow_energy.coordinator import EcoFlowDeviceCoordinator
from custom_components.ecoflow_energy.coordinator.set_commands import (
    DeviceValueNotReported,
)
from custom_components.ecoflow_energy.number import (
    _get_number_defs,
)
from custom_components.ecoflow_energy.number import (
    async_setup_entry as number_setup,
)
from custom_components.ecoflow_energy.select import (
    _get_select_defs,
)
from custom_components.ecoflow_energy.select import (
    async_setup_entry as select_setup,
)
from custom_components.ecoflow_energy.sensor import async_setup_entry as sensor_setup
from custom_components.ecoflow_energy.switch import _get_switch_defs

from .conftest import add_entities_collector

SERIAL = "RE11TEST00000001"
KEYS = ("power_saving_mode", "power_saving_entry_w", "power_saving_exit_w")
REPORT: dict[str, Any] = {
    "power_saving_mode": "deep",
    "power_saving_entry_w": 700.0,
    "power_saving_exit_w": 1500.0,
}
NOT_CONFIRMED = "ocean2_power_saving_not_confirmed"


def _device(serial: str) -> dict[str, Any]:
    return {
        "sn": serial,
        "name": "Ocean 2",
        "product_name": "Ocean 2",
        "device_type": DEVICE_TYPE_OCEAN2,
        "online": 1,
    }


def _coordinator(
    hass: HomeAssistant, serial: str = SERIAL, mode: str = MODE_ENHANCED
) -> tuple[EcoFlowDeviceCoordinator, MockConfigEntry]:
    device = _device(serial)
    data: dict[str, Any] = {CONF_MODE: mode, CONF_DEVICES: [device]}
    if mode == MODE_ENHANCED:
        data[CONF_AUTH_METHOD] = AUTH_METHOD_APP
    else:
        data.update(access_key="test_access", secret_key="test_secret")
    entry = MockConfigEntry(domain=DOMAIN, data=data, unique_id="test_power_saving")
    entry.add_to_hass(hass)
    coordinator = EcoFlowDeviceCoordinator(hass, entry, device)
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {serial: coordinator}
    return coordinator, entry


def _report(
    coordinator: EcoFlowDeviceCoordinator, report: dict[str, Any] | None = None
) -> None:
    for key, value in (report or REPORT).items():
        coordinator.set_device_value(key, value)
    coordinator.async_set_updated_data(dict(coordinator.device_data))


async def _load(
    hass: HomeAssistant, entry: MockConfigEntry
) -> dict[str, dict[str, Any]]:
    """Run the three platforms; return the power saving entities by domain."""
    created: dict[str, list[Any]] = {"sensor": [], "select": [], "number": []}
    await sensor_setup(hass, entry, add_entities_collector(created["sensor"]))
    await select_setup(hass, entry, add_entities_collector(created["select"]))
    await number_setup(hass, entry, add_entities_collector(created["number"]))
    return {
        domain: {
            e._definition.key: e
            for e in entities
            if getattr(getattr(e, "_definition", None), "key", "") in KEYS
        }
        for domain, entities in created.items()
    }


def _select(created: dict[str, dict[str, Any]]) -> Any:
    entity = created["select"]["power_saving_mode"]
    entity.entity_id = "select.ocean_2_power_saving_mode"
    entity.async_write_ha_state = MagicMock()
    return entity


def _number(created: dict[str, dict[str, Any]], key: str) -> Any:
    entity = created["number"][key]
    entity.entity_id = f"number.ocean_2_{key}"
    entity.async_write_ha_state = MagicMock()
    return entity


class TestWhoGetsTheControls:
    async def test_the_re11_gets_them_once_the_unit_has_reported(
        self, hass: HomeAssistant
    ) -> None:
        coordinator, entry = _coordinator(hass)
        created = await _load(hass, entry)
        assert created["select"] == {}
        assert created["number"] == {}

        _report(coordinator)
        await hass.async_block_till_done()
        created_after = await _load(hass, entry)

        assert set(created_after["select"]) == {"power_saving_mode"}
        assert set(created_after["number"]) == {
            "power_saving_entry_w",
            "power_saving_exit_w",
        }
        select = created_after["select"]["power_saving_mode"]
        assert select.unique_id == f"{SERIAL}_power_saving_mode"
        assert select.options == ["deep", "standard", "off"]
        assert select.entity_category is EntityCategory.CONFIG
        assert select.current_option == "deep"
        for key, expected in (
            ("power_saving_entry_w", 700),
            ("power_saving_exit_w", 1500),
        ):
            number = created_after["number"][key]
            assert number.unique_id == f"{SERIAL}_{key}"
            assert number.entity_category is EntityCategory.CONFIG
            assert number.native_unit_of_measurement == "W"
            assert number.native_step == 1
            assert number.mode == "box"
            assert number.native_value == expected

    async def test_the_late_report_adds_them_without_a_reload(
        self, hass: HomeAssistant
    ) -> None:
        coordinator, entry = _coordinator(hass)
        created: list[Any] = []
        await select_setup(hass, entry, add_entities_collector(created))
        await number_setup(hass, entry, add_entities_collector(created))
        assert created == []

        _report(coordinator)
        await hass.async_block_till_done()

        assert sorted(e._definition.key for e in created) == sorted(KEYS)

    @pytest.mark.parametrize("serial", ["RE41", "RE43", "RE17", "RE42"])
    async def test_no_other_model_gets_a_power_saving_control(
        self, hass: HomeAssistant, serial: str
    ) -> None:
        full = f"{serial}TEST00000001"
        assert supports_ocean2_power_saving(full) is False
        assert _get_select_defs(DEVICE_TYPE_OCEAN2, full) == []
        assert not {d.key for d in _get_number_defs(DEVICE_TYPE_OCEAN2, full)} & set(
            KEYS
        )

        coordinator, entry = _coordinator(hass, full)
        _report(coordinator)
        created = await _load(hass, entry)
        assert created["select"] == {}
        assert created["number"] == {}

    def test_the_other_models_keep_their_reserve_and_storm_guard_controls(
        self,
    ) -> None:
        assert [d.key for d in _get_number_defs(DEVICE_TYPE_OCEAN2, "RE41T1")] == [
            "backup_reserve"
        ]
        assert [d.key for d in _get_number_defs(DEVICE_TYPE_OCEAN2, "RE43T1")] == [
            "backup_reserve"
        ]
        assert [d.key for d in _get_number_defs(DEVICE_TYPE_OCEAN2, "RE17T1")] == []
        assert [d.key for d in _get_number_defs(DEVICE_TYPE_OCEAN2, "RE42T1")] == []
        assert [d.key for d in _get_number_defs(DEVICE_TYPE_OCEAN2, SERIAL)] == [
            "backup_reserve",
            "power_saving_entry_w",
            "power_saving_exit_w",
        ]
        assert [d.key for d in _get_switch_defs(DEVICE_TYPE_OCEAN2, "RE41T1")] == [
            "storm_guard"
        ]
        assert [d.key for d in _get_switch_defs(DEVICE_TYPE_OCEAN2, SERIAL)] == [
            "storm_guard"
        ]
        assert [d.key for d in OCEAN2_SELECTS] == ["power_saving_mode"]
        assert {d.key for d in OCEAN2_NUMBERS} == {
            "backup_reserve",
            "power_saving_entry_w",
            "power_saving_exit_w",
        }

    async def test_standard_mode_gets_none_of_them(self, hass: HomeAssistant) -> None:
        coordinator, entry = _coordinator(hass, mode=MODE_STANDARD)
        _report(coordinator)
        created = await _load(hass, entry)
        assert created["select"] == {}
        assert created["number"] == {}


class TestTheSensorsStay:
    @pytest.mark.parametrize("serial", [SERIAL, "RE41TEST00000001"])
    async def test_the_three_sensors_keep_ids_and_names(
        self, hass: HomeAssistant, serial: str
    ) -> None:
        coordinator, entry = _coordinator(hass, serial)
        _report(coordinator)
        await hass.async_block_till_done()
        created = await _load(hass, entry)

        sensors = created["sensor"]
        assert set(sensors) == set(KEYS)
        names = {
            "power_saving_mode": "Power Saving Mode",
            "power_saving_entry_w": "Power Saving Entry Threshold",
            "power_saving_exit_w": "Power Saving Exit Threshold",
        }
        for key, sensor in sensors.items():
            assert sensor.unique_id == f"{serial}_{key}"
            assert sensor._definition.name == names[key]
            assert sensor.entity_category is EntityCategory.DIAGNOSTIC
            assert sensor.native_value == REPORT[key]

    async def test_one_unique_id_string_is_one_registry_entry_per_domain(
        self, hass: HomeAssistant
    ) -> None:
        registry = er.async_get(hass)
        sensor_entry = registry.async_get_or_create(
            "sensor", DOMAIN, f"{SERIAL}_power_saving_mode"
        )
        select_entry = registry.async_get_or_create(
            "select", DOMAIN, f"{SERIAL}_power_saving_mode"
        )
        number_entry = registry.async_get_or_create(
            "number", DOMAIN, f"{SERIAL}_power_saving_entry_w"
        )

        assert sensor_entry.entity_id != select_entry.entity_id
        assert (
            registry.async_get_entity_id(
                "sensor", DOMAIN, f"{SERIAL}_power_saving_mode"
            )
            == sensor_entry.entity_id
        )
        assert number_entry.entity_id.startswith("number.")


class TestNumbersShowTheDeepPair:
    async def test_each_number_reads_its_own_threshold_and_range(
        self, hass: HomeAssistant
    ) -> None:
        coordinator, entry = _coordinator(hass)
        _report(coordinator)
        created = await _load(hass, entry)

        entry_number = _number(created, "power_saving_entry_w")
        exit_number = _number(created, "power_saving_exit_w")
        assert entry_number._definition.state_key == "power_saving_entry_w"
        assert exit_number._definition.state_key == "power_saving_exit_w"
        assert entry_number.native_value == 700
        assert exit_number.native_value == 1500
        assert (entry_number.native_min_value, entry_number.native_max_value) == (
            0,
            9700,
        )
        assert (exit_number.native_min_value, exit_number.native_max_value) == (
            300,
            10000,
        )

    async def test_the_numbers_show_the_deep_pair_in_every_mode(
        self, hass: HomeAssistant
    ) -> None:
        coordinator, entry = _coordinator(hass)
        _report(coordinator, {**REPORT, "power_saving_mode": "off"})
        created = await _load(hass, entry)

        assert created["number"]["power_saving_entry_w"].native_value == 700
        assert created["number"]["power_saving_exit_w"].native_value == 1500
        assert created["select"]["power_saving_mode"].current_option == "off"


class TestNothingIsAppliedByTheEntities:
    async def test_a_confirmed_select_write_changes_nothing_on_its_own(
        self, hass: HomeAssistant
    ) -> None:
        coordinator, entry = _coordinator(hass)
        _report(coordinator)
        created = await _load(hass, entry)
        entity = _select(created)
        coordinator.async_set_ocean2_power_saving = AsyncMock(  # type: ignore[method-assign]
            return_value=True
        )

        await entity.async_select_option("off")

        coordinator.async_set_ocean2_power_saving.assert_awaited_once_with(
            "power_saving_mode", "off"
        )
        assert entity.current_option == "deep"
        assert coordinator.device_data["power_saving_mode"] == "deep"
        assert (coordinator.data or {})["power_saving_mode"] == "deep"
        entity.async_write_ha_state.assert_not_called()

    async def test_a_confirmed_number_write_changes_nothing_on_its_own(
        self, hass: HomeAssistant
    ) -> None:
        coordinator, entry = _coordinator(hass)
        _report(coordinator)
        created = await _load(hass, entry)
        entity = _number(created, "power_saving_entry_w")
        coordinator.async_set_ocean2_power_saving = AsyncMock(  # type: ignore[method-assign]
            return_value=True
        )

        await entity.async_set_native_value(650.0)

        coordinator.async_set_ocean2_power_saving.assert_awaited_once_with(
            "power_saving_entry_w", 650.0
        )
        assert entity.native_value == 700
        assert coordinator.device_data["power_saving_entry_w"] == 700.0
        assert (coordinator.data or {})["power_saving_entry_w"] == 700.0
        assert entity._local_optimistic_value is None
        entity.async_write_ha_state.assert_not_called()


class TestEachOutcomeSaysTheRightThing:
    @staticmethod
    def _expectations() -> list[tuple[Any, str, bool]]:
        """(what the coordinator does, translation key, reason in the text)."""
        return [
            (False, "set_command_failed", False),
            (
                DeviceValueNotReported("Ocean 2 power saving"),
                "set_command_not_ready",
                False,
            ),
            (
                ValueError("thresholds must be at least 300 W apart"),
                "set_value_rejected",
                True,
            ),
            (
                HomeAssistantError(
                    translation_domain=DOMAIN, translation_key=NOT_CONFIRMED
                ),
                NOT_CONFIRMED,
                False,
            ),
        ]

    @pytest.mark.parametrize("index", range(4))
    async def test_number_outcomes(self, hass: HomeAssistant, index: int) -> None:
        outcome, key, has_reason = self._expectations()[index]
        coordinator, entry = _coordinator(hass)
        _report(coordinator)
        created = await _load(hass, entry)
        entity = _number(created, "power_saving_exit_w")
        mock = (
            AsyncMock(side_effect=outcome)
            if isinstance(outcome, Exception)
            else AsyncMock(return_value=outcome)
        )
        coordinator.async_set_ocean2_power_saving = mock  # type: ignore[method-assign]

        with pytest.raises(HomeAssistantError) as raised:
            await entity.async_set_native_value(1200.0)

        assert raised.value.translation_key == key
        if has_reason:
            assert (
                raised.value.translation_placeholders is not None
                and "300 W apart" in raised.value.translation_placeholders["reason"]
            )
        assert entity._local_optimistic_value is None
        assert entity.native_value == 1500
        entity.async_write_ha_state.assert_not_called()

    @pytest.mark.parametrize("index", range(4))
    async def test_select_outcomes(self, hass: HomeAssistant, index: int) -> None:
        outcome, key, has_reason = self._expectations()[index]
        coordinator, entry = _coordinator(hass)
        _report(coordinator)
        created = await _load(hass, entry)
        entity = _select(created)
        mock = (
            AsyncMock(side_effect=outcome)
            if isinstance(outcome, Exception)
            else AsyncMock(return_value=outcome)
        )
        coordinator.async_set_ocean2_power_saving = mock  # type: ignore[method-assign]

        with pytest.raises(HomeAssistantError) as raised:
            await entity.async_select_option("standard")

        assert raised.value.translation_key == key
        if has_reason:
            assert raised.value.translation_placeholders is not None
            assert "300 W apart" in raised.value.translation_placeholders["reason"]
        assert entity.current_option == "deep"
        entity.async_write_ha_state.assert_not_called()
