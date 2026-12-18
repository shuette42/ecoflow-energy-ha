"""Max Charge SoC and Min Discharge SoC on a Stream Ultra / Ultra X, entity side (#753).

The two numbers are a system setting: offered on the unit that reports itself
as main, created once and then only ever unavailable, never removed by role.
The unique id belongs to the unit. The AC Pro (BK31) keeps its numbers in every
role and its own range.
"""

from __future__ import annotations

import dataclasses
import logging
import re
import textwrap
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
import yaml
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import script
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ecoflow_energy.const import (
    AUTH_METHOD_APP,
    CONF_ACCESS_KEY,
    CONF_AUTH_METHOD,
    CONF_DEVICES,
    CONF_MODE,
    CONF_SECRET_KEY,
    DEVICE_TYPE_STREAM,
    DOMAIN,
    MODE_ENHANCED,
    MODE_STANDARD,
    STREAM_NUMBER_CONTROLS,
    STREAM_NUMBERS,
)
from custom_components.ecoflow_energy.coordinator import EcoFlowDeviceCoordinator
from custom_components.ecoflow_energy.number import (
    EcoFlowNumber,
    _get_number_defs,
)
from custom_components.ecoflow_energy.number import (
    async_setup_entry as number_setup,
)

from .conftest import add_entities_collector

ROLE = "linked_system_role"
CHARGE = "stream_charge_limit"
DISCHARGE = "stream_discharge_limit"
LIMIT_KEYS = (CHARGE, DISCHARGE)
REPORTED = {"max_charge_soc_pct": 95, "min_discharge_soc_pct": 20}


def admit_bk11_soc_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    """Admit the two limits on the BK11 row, as the table did in the betas.

    The shipped row withholds them until a write with an Ultra as main unit is
    confirmed, so the system-setting mechanism is tested through the one-word
    return: `soc_limits` set again. The shipped state is tested in
    `test_stream_ultra_soc_limits_withdrawn.py`, without this fixture.
    """
    monkeypatch.setitem(
        STREAM_NUMBER_CONTROLS,
        "BK11",
        dataclasses.replace(STREAM_NUMBER_CONTROLS["BK11"], soc_limits=True),
    )


@pytest.fixture(autouse=True)
def _bk11_row_admits_the_soc_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    admit_bk11_soc_limits(monkeypatch)


def _device(prefix: str, index: int = 1) -> dict[str, Any]:
    return {
        "sn": f"{prefix}TEST0000000{index}",
        "name": f"Stream {prefix} {index}",
        "product_name": "Stream",
        "device_type": DEVICE_TYPE_STREAM,
        "online": 1,
    }


def _entry(devices: list[dict[str, Any]], mode: str = MODE_ENHANCED) -> MockConfigEntry:
    data: dict[str, Any] = {CONF_MODE: mode, CONF_DEVICES: devices}
    if mode == MODE_ENHANCED:
        data[CONF_AUTH_METHOD] = AUTH_METHOD_APP
    else:
        data.update({CONF_ACCESS_KEY: "test_ak", CONF_SECRET_KEY: "test_sk"})
    return MockConfigEntry(domain=DOMAIN, data=data, unique_id="test_753_entities")


def _unit(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    device: dict[str, Any],
    role: str | None,
) -> EcoFlowDeviceCoordinator:
    coordinator = EcoFlowDeviceCoordinator(hass, entry, device)
    values: dict[str, Any] = dict(REPORTED)
    if role is not None:
        values[ROLE] = role
    coordinator._device_data = dict(values)
    coordinator.async_set_updated_data(dict(values))
    return coordinator


async def _setup(
    hass: HomeAssistant,
    units: list[tuple[str, str | None]],
    mode: str = MODE_ENHANCED,
    registered: tuple[str, ...] = (),
) -> tuple[MockConfigEntry, dict[str, EcoFlowDeviceCoordinator], list[Any]]:
    """Set the number platform up for `units` (prefix, role), nothing else."""
    devices = [_device(prefix, i + 1) for i, (prefix, _) in enumerate(units)]
    entry = _entry(devices, mode)
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    for unique_id in registered:
        registry.async_get_or_create("number", DOMAIN, unique_id, config_entry=entry)
    coordinators = {
        device["sn"]: _unit(hass, entry, device, role)
        for device, (_, role) in zip(devices, units, strict=True)
    }
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinators
    created: list[Any] = []
    await number_setup(hass, entry, add_entities_collector(created))
    return entry, coordinators, created


def _limit_ids(created: list[Any]) -> set[str]:
    return {
        entity.unique_id
        for entity in created
        if getattr(getattr(entity, "_definition", None), "key", None) in LIMIT_KEYS
    }


def _limit(created: list[Any], sn: str, key: str) -> EcoFlowNumber:
    (entity,) = (e for e in created if e.unique_id == f"{sn}_{key}")
    return entity


async def _report(
    hass: HomeAssistant, coordinator: EcoFlowDeviceCoordinator, role: str | None
) -> None:
    coordinator.set_device_value(ROLE, role)
    coordinator.async_set_updated_data(dict(coordinator.device_data))
    await hass.async_block_till_done()


def _number(
    hass: HomeAssistant, prefix: str, role: str | None, key: str
) -> EcoFlowNumber:
    entry = _entry([_device(prefix)])
    entry.add_to_hass(hass)
    coordinator = _unit(hass, entry, _device(prefix), role)
    definition = next(item for item in STREAM_NUMBERS if item.key == key)
    return EcoFlowNumber(coordinator, definition)


@pytest.mark.parametrize("key", LIMIT_KEYS)
@pytest.mark.parametrize("prefix", ["BK11", "BK61"])
class TestAvailability:
    async def test_main_is_available(
        self, hass: HomeAssistant, prefix: str, key: str
    ) -> None:
        assert _number(hass, prefix, "main", key).available is True

    @pytest.mark.parametrize("role", ["secondary", "not_leading", "unexpected", None])
    async def test_any_other_role_or_none_is_unavailable(
        self, hass: HomeAssistant, prefix: str, key: str, role: str | None
    ) -> None:
        assert _number(hass, prefix, role, key).available is False

    async def test_a_role_that_was_never_reported_is_unavailable(
        self, hass: HomeAssistant, prefix: str, key: str
    ) -> None:
        number = _number(hass, prefix, "main", key)
        del number.coordinator.data[ROLE]

        assert number.available is False


@pytest.mark.parametrize("role", ["main", "secondary", "not_leading", None])
@pytest.mark.parametrize("key", LIMIT_KEYS)
async def test_the_ac_pro_numbers_never_look_at_the_role(
    hass: HomeAssistant, role: str | None, key: str
) -> None:
    assert _number(hass, "BK31", role, key).available is True


class TestBounds:
    @pytest.mark.parametrize("prefix", ["BK11", "BK61"])
    async def test_a_main_only_number_offers_the_narrow_range(
        self, hass: HomeAssistant, prefix: str
    ) -> None:
        charge = _number(hass, prefix, "main", CHARGE)
        discharge = _number(hass, prefix, "main", DISCHARGE)

        assert (charge.native_min_value, charge.native_max_value) == (50, 100)
        assert (discharge.native_min_value, discharge.native_max_value) == (0, 30)

    async def test_the_ac_pro_keeps_its_own_range(self, hass: HomeAssistant) -> None:
        charge = _number(hass, "BK31", "main", CHARGE)
        discharge = _number(hass, "BK31", "main", DISCHARGE)

        assert (charge.native_min_value, charge.native_max_value) == (3, 100)
        assert (discharge.native_min_value, discharge.native_max_value) == (0, 95)


@pytest.mark.parametrize("prefix", ["BK11", "BK61"])
class TestCreation:
    async def test_the_main_unit_gets_both_numbers_at_load(
        self, hass: HomeAssistant, prefix: str
    ) -> None:
        _, _, created = await _setup(hass, [(prefix, "main")])

        assert _limit_ids(created) == {
            f"{prefix}TEST00000001_{key}" for key in LIMIT_KEYS
        }

    @pytest.mark.parametrize("role", ["secondary", "not_leading", None])
    async def test_a_unit_that_never_was_main_gets_none(
        self, hass: HomeAssistant, prefix: str, role: str | None
    ) -> None:
        _, _, created = await _setup(hass, [(prefix, role)])

        assert _limit_ids(created) == set()

    async def test_the_numbers_appear_with_the_first_main_report(
        self, hass: HomeAssistant, prefix: str
    ) -> None:
        _, coordinators, created = await _setup(hass, [(prefix, None)])
        assert _limit_ids(created) == set()

        await _report(hass, coordinators[f"{prefix}TEST00000001"], "main")

        assert _limit_ids(created) == {
            f"{prefix}TEST00000001_{key}" for key in LIMIT_KEYS
        }

    async def test_a_known_unique_id_is_created_at_load_and_stays_unavailable(
        self, hass: HomeAssistant, prefix: str
    ) -> None:
        known = f"{prefix}TEST00000001_{CHARGE}"
        _, _, created = await _setup(hass, [(prefix, None)], registered=(known,))

        assert _limit_ids(created) == {known}
        assert _limit(created, f"{prefix}TEST00000001", CHARGE).available is False

    async def test_standard_mode_has_no_limit_number_and_no_backup_reserve(
        self, hass: HomeAssistant, prefix: str
    ) -> None:
        _, _, created = await _setup(hass, [(prefix, "main")], mode=MODE_STANDARD)

        assert _limit_ids(created) == set()
        keys = {
            d.key
            for d in _get_number_defs(
                DEVICE_TYPE_STREAM, f"{prefix}TEST1", enhanced_mode=False
            )
        }
        assert "backup_reserve" not in keys

    async def test_enhanced_mode_reserve_is_the_ultra_x_alone(
        self, hass: HomeAssistant, prefix: str
    ) -> None:
        """The Ultra has no reserve number; the Ultra X has one (single unit only)."""
        keys = {
            d.key
            for d in _get_number_defs(
                DEVICE_TYPE_STREAM, f"{prefix}TEST00000001", enhanced_mode=True
            )
        }

        expected = {CHARGE, DISCHARGE, "led_brightness"}
        if prefix == "BK61":
            expected.add("backup_reserve")
        assert keys == expected


async def test_the_main_unit_moves_and_the_numbers_follow_without_losing_one(
    hass: HomeAssistant,
) -> None:
    first, second = "BK11TEST00000001", "BK61TEST00000002"
    registered = tuple(f"{first}_{key}" for key in LIMIT_KEYS)
    _, coordinators, created = await _setup(
        hass, [("BK11", "main"), ("BK61", "secondary")], registered=registered
    )
    assert _limit_ids(created) == {f"{first}_{key}" for key in LIMIT_KEYS}
    before = {entity.unique_id: entity for entity in created}

    await _report(hass, coordinators[first], "secondary")
    await _report(hass, coordinators[second], "main")

    assert _limit_ids(created) == {
        f"{sn}_{key}" for sn in (first, second) for key in LIMIT_KEYS
    }
    for key in LIMIT_KEYS:
        assert _limit(created, first, key).available is False
        assert _limit(created, second, key).available is True
        assert _limit(created, first, key) is before[f"{first}_{key}"]
    registry = er.async_get(hass)
    for key in LIMIT_KEYS:
        assert registry.async_get_entity_id("number", DOMAIN, f"{first}_{key}")


async def test_a_lost_connection_makes_the_number_unavailable_until_the_next_role(
    hass: HomeAssistant,
) -> None:
    sn = "BK11TEST00000001"
    _, coordinators, created = await _setup(hass, [("BK11", "main")])
    coordinator = coordinators[sn]
    number = _limit(created, sn, CHARGE)
    assert number.available is True

    coordinator._on_mqtt_status("disconnected", 7, "Disconnected (rc=7)")
    await hass.async_block_till_done()

    assert number.available is False
    await _report(hass, coordinator, "main")
    assert number.available is True


async def test_a_report_in_flight_at_a_disconnect_does_not_leave_a_role_behind(
    hass: HomeAssistant,
) -> None:
    """Reports are posted to the loop in order and the disconnect clear is
    posted after them, so an old report cannot outlive the clear."""
    sn = "BK11TEST00000001"
    _, coordinators, created = await _setup(hass, [("BK11", "secondary")])
    coordinator = coordinators[sn]
    # A report of the old connection is already on its way to the loop ...
    hass.loop.call_soon_threadsafe(coordinator._apply_data, {ROLE: "main"})
    # ... when the network thread reports the disconnect.
    coordinator._on_mqtt_status("disconnected", 7, "Disconnected (rc=7)")
    await hass.async_block_till_done()

    assert coordinator.device_data[ROLE] is None
    assert (coordinator.data or {}).get(ROLE) is None
    for key in LIMIT_KEYS:
        assert _limit(created, sn, key).available is False


@pytest.fixture
def _custom(enable_custom_integrations: Any) -> None:
    return


async def _platform(
    hass: HomeAssistant,
    units: list[tuple[str, str | None]],
    names: list[str] | None = None,
) -> dict[str, Any]:
    """The number platform in the real state machine, `units` = (prefix, role)."""
    devices = [_device(prefix, i + 1) for i, (prefix, _) in enumerate(units)]
    for device, name in zip(devices, names or [], strict=False):
        device["name"] = name
    entry = _entry(devices)
    entry.add_to_hass(hass)
    coordinators = {
        device["sn"]: _unit(hass, entry, device, role)
        for device, (_, role) in zip(devices, units, strict=True)
    }
    for coordinator in coordinators.values():
        coordinator.async_send_proto_set_command = AsyncMock(return_value=True)
        coordinator._device_available = True
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinators
    entry.mock_state(hass, ConfigEntryState.LOADED)
    await hass.config_entries.async_forward_entry_setups(entry, ["number"])
    await hass.async_block_till_done()
    return coordinators


def _entity_id(hass: HomeAssistant, sn: str, key: str) -> str:
    found = er.async_get(hass).async_get_entity_id("number", DOMAIN, f"{sn}_{key}")
    assert found
    return found


def _state(hass: HomeAssistant, entity_id: str) -> str:
    found = hass.states.get(entity_id)
    assert found is not None
    return found.state


async def _set_value(hass: HomeAssistant, entity_id: str, value: float) -> None:
    await hass.services.async_call(
        "number", "set_value", {"entity_id": entity_id, "value": value}, blocking=True
    )


async def _apply(hass: HomeAssistant, coordinator: Any, **values: Any) -> None:
    coordinator._apply_data(values)
    await hass.async_block_till_done()


@pytest.mark.usefixtures("_custom")
@pytest.mark.parametrize("cause", ["disconnect", "role"])
async def test_the_hold_lets_an_availability_change_through(
    hass: HomeAssistant, cause: str
) -> None:
    """Within the 5 s after a write the number still follows a lost connection
    or a lost role at once, not after the next report."""
    (unit,) = (await _platform(hass, [("BK11", "main")])).values()
    entity_id = _entity_id(hass, unit.device_sn, CHARGE)
    await _set_value(hass, entity_id, 90)
    assert _state(hass, entity_id) == "90"

    if cause == "disconnect":
        unit._on_mqtt_status("disconnected", 7, "Disconnected (rc=7)")
        await hass.async_block_till_done()
    else:
        await _apply(hass, unit, **{ROLE: "secondary"})

    assert _state(hass, entity_id) == "unavailable"


@pytest.mark.usefixtures("_custom")
async def test_the_hold_still_keeps_the_value(hass: HomeAssistant) -> None:
    """A report during the hold that changes nothing about availability leaves
    the value just written on screen."""
    (unit,) = (await _platform(hass, [("BK11", "main")])).values()
    entity_id = _entity_id(hass, unit.device_sn, CHARGE)
    await _set_value(hass, entity_id, 90)

    await _apply(hass, unit, max_charge_soc_pct=95, **{ROLE: "main"})

    assert _state(hass, entity_id) == "90"


_STREAM_PAGE = Path(__file__).parents[2] / "documentation" / "entities" / "stream.md"


def _documented_automation() -> list[dict[str, Any]]:
    """The YAML block the Stream page shows, as the actions of a script."""
    found = re.search(r"```yaml\n(.*?)```", _STREAM_PAGE.read_text(), re.DOTALL)
    assert found, "the Stream page no longer shows the automation"
    action = yaml.safe_load(textwrap.dedent(found.group(1)))
    return [action, {"event": "after_the_call"}]


async def _run_documented_automation(hass: HomeAssistant) -> bool:
    """Run it; True when the step after the call was reached."""
    reached: list[Any] = []
    hass.bus.async_listen("after_the_call", reached.append)
    actions = await script.async_validate_actions_config(
        hass, cv.SCRIPT_SCHEMA(_documented_automation())
    )
    await script.Script(hass, actions, "stream_page", "test").async_run(
        context=Context()
    )
    await hass.async_block_till_done()
    return bool(reached)


@pytest.mark.usefixtures("_custom")
async def test_one_list_of_entity_ids_follows_the_main_unit(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """The automation on the Stream page, run as written: a former main, the
    main and a unit that never was main, then the role moves to the third."""
    units = await _platform(
        hass, [("BK11", "main"), ("BK61", None)], names=["Garage", "Cellar"]
    )
    garage, cellar = units.values()
    assert hass.states.get("number.ecoflow_garage_max_charge_soc")
    assert hass.states.get("number.ecoflow_cellar_max_charge_soc") is None

    # The first unit is main, the second has no number yet: it is only logged.
    caplog.clear()
    assert await _run_documented_automation(hass)
    garage.async_send_proto_set_command.assert_called_once()
    cellar.async_send_proto_set_command.assert_not_called()
    assert "are missing or not currently available" in caplog.text

    # The main unit moves to the unit that never was main: no change by hand.
    await _apply(hass, garage, **{ROLE: "secondary"})
    await _apply(hass, cellar, **{ROLE: "main"})
    assert await _run_documented_automation(hass)
    cellar.async_send_proto_set_command.assert_called_once()
    garage.async_send_proto_set_command.assert_called_once()

    # Nobody is main: the run goes on, nothing is sent, the log says so.
    await _apply(hass, cellar, **{ROLE: "not_leading"})
    caplog.clear()
    assert await _run_documented_automation(hass)
    cellar.async_send_proto_set_command.assert_called_once()
    garage.async_send_proto_set_command.assert_called_once()
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert "are missing or not currently available" in " ".join(
        r.getMessage() for r in warnings
    )
