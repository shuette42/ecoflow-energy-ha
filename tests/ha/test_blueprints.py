"""The automation blueprints under ``blueprints/automation/ecoflow_energy/``.

A blueprint is YAML that Home Assistant only reads when a user imports it, so
a typo ships silently. These tests pin four things:

1. every file parses and passes Home Assistant's own blueprint schema,
2. every key is one that Home Assistant 2025.6.0 knows (the minimum release
   in ``hacs.json``). The installed Home Assistant is newer, so its schema
   alone would let a newer key such as ``visible`` through,
3. every entity selector aimed at this integration names a platform the
   integration really has, and no file writes an entity id of ours,
4. each blueprint, filled with dummy inputs, becomes a valid automation
   through Home Assistant's own automation validation, and the two that
   write to a device do what the description says.

The checker checks: the allowlist walker and the entity id pattern each run
against a sample they must reject or catch before the real files are read, and
the expected file names are asserted so a missing or extra file fails.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
from collections import Counter
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
import voluptuous as vol
from homeassistant.components.automation.config import (
    AUTOMATION_BLUEPRINT_SCHEMA,
    async_validate_config_item,
)
from homeassistant.components.blueprint.schemas import BLUEPRINT_SCHEMA
from homeassistant.core import CoreState, HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.template import Template
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from homeassistant.util.yaml import load_yaml
from pytest_homeassistant_custom_component.common import (
    async_fire_time_changed,
    async_mock_service,
)

from custom_components.ecoflow_energy import PLATFORMS

REPO_ROOT = Path(__file__).resolve().parents[2]
BLUEPRINT_DIR = REPO_ROOT / "blueprints" / "automation" / "ecoflow_energy"
EXPECTED_FILES = {
    "charge_when_power_is_cheap.yaml",
    "ready_before_the_storm.yaml",
    "surplus_solar_to_the_car.yaml",
}
SOURCE_URL = (
    "https://github.com/shuette42/ecoflow-energy-ha/blob/main/"
    "blueprints/automation/ecoflow_energy/{name}"
)

# What Home Assistant 2025.6.0 accepts, read from its schemas.py and selector.py
# at that tag. A key outside these sets either does not exist there or is a
# newer addition ("visible", "reorder").
BLUEPRINT_KEYS = {
    "name",
    "domain",
    "description",
    "source_url",
    "author",
    "homeassistant",
    "input",
}
MIN_VERSION_KEYS = {"min_version"}
INPUT_KEYS = {"name", "description", "default", "selector"}
SECTION_KEYS = {"name", "icon", "description", "collapsed", "input"}
SELECTOR_KEYS: dict[str, set[str]] = {
    "entity": {"filter", "multiple"},
    "number": {"min", "max", "step", "unit_of_measurement", "mode"},
    "select": {"options", "multiple", "custom_value", "mode"},
    "boolean": set(),
}
FILTER_KEYS = {"integration", "domain", "device_class"}
# The singular forms are still accepted, but the blueprints use the plural.
SINGULAR_TOP_LEVEL = {"trigger", "condition", "action"}

INTEGRATION = "ecoflow_energy"
OUR_DOMAINS = sorted(str(p) for p in PLATFORMS)
OUR_ENTITY_ID = re.compile(r"\b(?:" + "|".join(OUR_DOMAINS) + r")\.ecoflow_")

# Every entity selector aimed at this integration, by file and input, with the
# domain (and device class) the input is meant for. "One of our platforms" would
# let a schedule switch input drift to a sensor.
_OURS = {"integration": INTEGRATION}
EXPECTED_OUR_FILTERS: dict[str, dict[str, dict[str, str]]] = {
    "charge_when_power_is_cheap.yaml": {
        "schedule_switches": {**_OURS, "domain": "switch"},
    },
    "ready_before_the_storm.yaml": {
        "backup_reserve": {**_OURS, "domain": "number"},
        "storm_guard": {**_OURS, "domain": "switch"},
    },
    "surplus_solar_to_the_car.yaml": {
        "grid_export_power": {**_OURS, "domain": "sensor", "device_class": "power"},
        "battery_charge_power": {**_OURS, "domain": "sensor", "device_class": "power"},
        "battery_soc": {**_OURS, "domain": "sensor", "device_class": "battery"},
        "solar_power": {**_OURS, "domain": "sensor", "device_class": "power"},
    },
}


def _blueprint_files() -> list[Path]:
    return sorted(BLUEPRINT_DIR.glob("*.yaml"))


def _load(path: Path) -> dict[str, Any]:
    data = load_yaml(str(path))
    assert isinstance(data, dict)
    return data


def _flat_inputs(blueprint: dict[str, Any]) -> dict[str, Any]:
    """Return every input of a blueprint, sections flattened."""
    flat: dict[str, Any] = {}
    for key, value in blueprint["blueprint"]["input"].items():
        if value and "input" in value:
            flat.update(value["input"])
        else:
            flat[key] = value
    return flat


def _unknown_keys(data: dict[str, Any]) -> list[str]:
    """Return every key of a blueprint that 2025.6.0 does not know."""
    found: list[str] = []
    meta = data["blueprint"]
    found.extend(f"blueprint.{k}" for k in meta if k not in BLUEPRINT_KEYS)
    found.extend(
        f"blueprint.homeassistant.{k}"
        for k in meta.get("homeassistant", {})
        if k not in MIN_VERSION_KEYS
    )
    found.extend(f"top.{k}" for k in data if k in SINGULAR_TOP_LEVEL)

    def check_input(name: str, value: dict[str, Any] | None) -> None:
        for key in value or {}:
            if key not in INPUT_KEYS:
                found.append(f"input {name}.{key}")
        selector = (value or {}).get("selector") or {}
        for kind, config in selector.items():
            if kind not in SELECTOR_KEYS:
                found.append(f"input {name} selector {kind}")
                continue
            for key in config or {}:
                if key not in SELECTOR_KEYS[kind]:
                    found.append(f"input {name} selector {kind}.{key}")
            if kind == "entity":
                filters = (config or {}).get("filter", [])
                if isinstance(filters, dict):
                    filters = [filters]
                for entry in filters:
                    found.extend(
                        f"input {name} filter.{k}"
                        for k in entry
                        if k not in FILTER_KEYS
                    )

    for key, value in meta.get("input", {}).items():
        if value and "input" in value:
            found.extend(f"section {key}.{k}" for k in value if k not in SECTION_KEYS)
            for inner_key, inner in value["input"].items():
                check_input(inner_key, inner)
        else:
            check_input(key, value)
    return found


def _our_filters_by_input(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Return the entity selector filter that names this integration, per input."""
    out: dict[str, dict[str, Any]] = {}
    for name, value in _flat_inputs(data).items():
        config = ((value or {}).get("selector") or {}).get("entity")
        if config is None:
            continue
        filters = config.get("filter", [])
        if isinstance(filters, dict):
            filters = [filters]
        ours = [f for f in filters if f.get("integration") == INTEGRATION]
        assert len(ours) <= 1, name
        if ours:
            out[name] = ours[0]
    return out


def _our_filters(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Return every entity selector filter that names this integration."""
    return list(_our_filters_by_input(data).values())


# --- the checkers, against samples they must catch ---------------------------


def test_walker_rejects_a_visible_key_and_a_reorder_key() -> None:
    sample = {
        "blueprint": {
            "name": "x",
            "domain": "automation",
            "input": {
                "a": {
                    "name": "a",
                    "visible": True,
                    "selector": {"entity": {"reorder": True}},
                }
            },
        }
    }
    assert "input a.visible" in _unknown_keys(sample)
    assert "input a selector entity.reorder" in _unknown_keys(sample)


def test_walker_rejects_a_visible_key_on_a_section() -> None:
    sample = {
        "blueprint": {
            "name": "x",
            "domain": "automation",
            "input": {"s": {"name": "s", "visible": False, "input": {}}},
        }
    }
    assert _unknown_keys(sample) == ["section s.visible"]


def test_entity_pattern_catches_ours_and_leaves_others() -> None:
    assert OUR_ENTITY_ID.search("entity_id: switch.ecoflow_powerocean_schedule_1")
    assert OUR_ENTITY_ID.search("sensor.ecoflow_x")
    assert not OUR_ENTITY_ID.search("sensor.power_price")
    assert not OUR_ENTITY_ID.search("number.wallbox_current")


def test_expected_files_are_exactly_these() -> None:
    assert {p.name for p in _blueprint_files()} == EXPECTED_FILES


# --- the files ---------------------------------------------------------------


@pytest.mark.parametrize("path", _blueprint_files(), ids=lambda p: p.name)
def test_blueprint_passes_the_home_assistant_schema(path: Path) -> None:
    data = _load(path)
    BLUEPRINT_SCHEMA(data)
    AUTOMATION_BLUEPRINT_SCHEMA(data)
    assert data["blueprint"]["domain"] == "automation"
    assert data["blueprint"]["author"] == "shuette42"


@pytest.mark.parametrize("path", _blueprint_files(), ids=lambda p: p.name)
def test_blueprint_uses_only_keys_of_the_minimum_release(path: Path) -> None:
    assert _unknown_keys(_load(path)) == []


@pytest.mark.parametrize("path", _blueprint_files(), ids=lambda p: p.name)
def test_blueprint_states_the_repo_minimum_and_its_own_url(path: Path) -> None:
    minimum = json.loads((REPO_ROOT / "hacs.json").read_text())["homeassistant"]
    meta = _load(path)["blueprint"]
    assert meta["homeassistant"]["min_version"] == minimum
    assert meta["source_url"] == SOURCE_URL.format(name=path.name)


@pytest.mark.parametrize("path", _blueprint_files(), ids=lambda p: p.name)
def test_every_input_has_a_name_and_a_description(path: Path) -> None:
    for key, value in _flat_inputs(_load(path)).items():
        assert value.get("name"), key
        assert value.get("description"), key


@pytest.mark.parametrize("path", _blueprint_files(), ids=lambda p: p.name)
def test_our_entity_selectors_name_a_platform_we_have(path: Path) -> None:
    filters = _our_filters(_load(path))
    for entry in filters:
        assert entry.get("domain") in OUR_DOMAINS, entry


@pytest.mark.parametrize("path", _blueprint_files(), ids=lambda p: p.name)
def test_each_input_aimed_at_us_names_the_domain_it_is_meant_for(path: Path) -> None:
    """Exactly these inputs, each with its domain: a missing or extra one fails."""
    assert _our_filters_by_input(_load(path)) == EXPECTED_OUR_FILTERS[path.name]


def test_the_expected_filters_cover_every_blueprint() -> None:
    assert set(EXPECTED_OUR_FILTERS) == EXPECTED_FILES
    assert sum(len(v) for v in EXPECTED_OUR_FILTERS.values()) == 7


@pytest.mark.parametrize(
    ("name", "mode"),
    [
        ("surplus_solar_to_the_car.yaml", "queued"),
        ("ready_before_the_storm.yaml", "single"),
    ],
)
def test_a_run_that_cannot_start_is_dropped_quietly(name: str, mode: str) -> None:
    data = _load(BLUEPRINT_DIR / name)
    assert data["mode"] == mode
    assert data["max_exceeded"] == "silent"
    if mode == "queued":
        assert data["max"] == 10


@pytest.mark.parametrize("path", _blueprint_files(), ids=lambda p: p.name)
def test_no_file_writes_an_entity_id_of_ours(path: Path) -> None:
    assert OUR_ENTITY_ID.search(path.read_text()) is None


def test_storm_conditions_are_conditions_home_assistant_has() -> None:
    from homeassistant.components import weather

    known = {
        getattr(weather, name)
        for name in dir(weather)
        if name.startswith("ATTR_CONDITION_") and name != "ATTR_CONDITION_CLASS"
    }
    data = _load(BLUEPRINT_DIR / "ready_before_the_storm.yaml")
    storm = _flat_inputs(data)["storm_conditions"]
    options = {o["value"] for o in storm["selector"]["select"]["options"]}
    assert options <= known
    assert set(storm["default"]) <= options


# --- the files through Home Assistant's own automation validation ------------

DUMMY_INPUTS: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {
    "charge_when_power_is_cheap.yaml": (
        {
            "price_sensor": "sensor.power_price",
            "price_threshold": 0.15,
            "schedule_switches": ["switch.schedule_1", "switch.schedule_2"],
        },
        {},
    ),
    "surplus_solar_to_the_car.yaml": (
        {
            "grid_export_power": "sensor.export",
            "battery_charge_power": "sensor.charge",
            "battery_soc": "sensor.soc",
            "solar_power": "sensor.solar",
            "wallbox_power": "sensor.car_power",
            "wallbox_switch": "switch.car_charging",
        },
        {"wallbox_current": "number.car_current"},
    ),
    "ready_before_the_storm.yaml": (
        {"weather_entity": "weather.home"},
        {"backup_reserve": "number.reserve", "storm_guard": "switch.storm_guard"},
    ),
}


@pytest.fixture
def expected_lingering_timers() -> bool:
    """The blueprints' time patterns keep a timer until the test ends."""
    return True


@pytest.fixture
async def blueprints_installed(hass: HomeAssistant) -> None:
    """Copy the files where Home Assistant looks for imported blueprints."""
    target = Path(hass.config.path("blueprints", "automation", "ecoflow_energy"))
    target.mkdir(parents=True, exist_ok=True)
    for path in _blueprint_files():
        shutil.copy(path, target / path.name)


def _instance(name: str, inputs: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {
        "use_blueprint": {"path": f"ecoflow_energy/{name}", "input": inputs},
        **extra,
    }


@pytest.mark.parametrize("with_optional", [False, True], ids=["required", "all"])
@pytest.mark.parametrize("name", sorted(EXPECTED_FILES))
async def test_blueprint_becomes_a_valid_automation(
    hass: HomeAssistant,
    blueprints_installed: None,
    name: str,
    with_optional: bool,
) -> None:
    required, optional = DUMMY_INPUTS[name]
    inputs = {**required, **(optional if with_optional else {})}
    assert await async_setup_component(hass, "automation", {})
    result = await async_validate_config_item(
        hass, "x", _instance(name, inputs, alias="dummy")
    )
    assert result is not None
    assert result.validation_error is None
    assert result.validation_status == "ok"
    # The automation really has triggers and actions after substitution.
    assert result["triggers"]
    assert result["actions"]


async def test_a_broken_action_is_refused(
    hass: HomeAssistant, blueprints_installed: None
) -> None:
    """The validation above can fail: an action of the wrong shape is refused."""
    broken = {
        "alias": "broken",
        "triggers": [{"trigger": "homeassistant", "event": "start"}],
        "actions": [{"action": "not a service name"}],
    }
    assert await async_setup_component(hass, "automation", {})
    with pytest.raises((vol.Invalid, HomeAssistantError)):
        await async_validate_config_item(hass, "x", broken)


# --- what the automations do -------------------------------------------------


async def _setup(hass: HomeAssistant, name: str, inputs: dict[str, Any]) -> None:
    assert await async_setup_component(
        hass,
        "automation",
        {"automation": [_instance(name, inputs, alias="under test")]},
    )
    await hass.async_block_till_done()


@pytest.mark.parametrize(
    ("price", "service", "expected"),
    [
        ("0.05", "turn_on", ["switch.schedule_2"]),
        ("0.30", "turn_off", ["switch.schedule_1"]),
        ("0.15", "turn_off", ["switch.schedule_1"]),
    ],
    ids=["below", "above", "equal"],
)
async def test_cheap_power_switches_only_the_ones_that_differ(
    hass: HomeAssistant,
    blueprints_installed: None,
    price: str,
    service: str,
    expected: list[str],
) -> None:
    hass.states.async_set("switch.schedule_1", "on")
    hass.states.async_set("switch.schedule_2", "off")
    # Start on the far side of the threshold so the move crosses it.
    hass.states.async_set("sensor.power_price", "0.30" if price == "0.05" else "0.01")
    turn_on = async_mock_service(hass, "switch", "turn_on")
    turn_off = async_mock_service(hass, "switch", "turn_off")
    await _setup(hass, *_cheap_args())
    hass.states.async_set("sensor.power_price", price)
    await hass.async_block_till_done()

    calls = turn_on if service == "turn_on" else turn_off
    other = turn_off if service == "turn_on" else turn_on
    assert [c.data["entity_id"] for c in calls] == [expected]
    assert other == []


def _cheap_args() -> tuple[str, dict[str, Any]]:
    return "charge_when_power_is_cheap.yaml", DUMMY_INPUTS[
        "charge_when_power_is_cheap.yaml"
    ][0]


async def test_cheap_power_ignores_an_unavailable_price_and_switch(
    hass: HomeAssistant, blueprints_installed: None
) -> None:
    hass.states.async_set("switch.schedule_1", "unavailable")
    hass.states.async_set("switch.schedule_2", "off")
    hass.states.async_set("sensor.power_price", "0.30")
    turn_on = async_mock_service(hass, "switch", "turn_on")
    await _setup(hass, *_cheap_args())
    hass.states.async_set("sensor.power_price", "unavailable")
    await hass.async_block_till_done()
    assert turn_on == []
    hass.states.async_set("sensor.power_price", "0.01")
    await hass.async_block_till_done()
    assert [c.data["entity_id"] for c in turn_on] == [["switch.schedule_2"]]


async def test_cheap_power_does_nothing_when_every_switch_already_matches(
    hass: HomeAssistant, blueprints_installed: None
) -> None:
    hass.states.async_set("switch.schedule_1", "on")
    hass.states.async_set("switch.schedule_2", "on")
    hass.states.async_set("sensor.power_price", "0.30")
    turn_on = async_mock_service(hass, "switch", "turn_on")
    turn_off = async_mock_service(hass, "switch", "turn_off")
    await _setup(hass, *_cheap_args())
    hass.states.async_set("sensor.power_price", "0.05")
    await hass.async_block_till_done()
    assert turn_on == []
    assert turn_off == []


async def test_start_with_an_unavailable_price_changes_nothing(
    hass: HomeAssistant, blueprints_installed: None
) -> None:
    hass.states.async_set("switch.schedule_1", "off")
    hass.states.async_set("switch.schedule_2", "off")
    hass.states.async_set("sensor.power_price", "unavailable")
    turn_on = async_mock_service(hass, "switch", "turn_on")
    turn_off = async_mock_service(hass, "switch", "turn_off")
    hass.set_state(CoreState.not_running)
    await _setup(hass, *_cheap_args())
    await hass.async_start()
    await hass.async_block_till_done()
    assert turn_on == []
    assert turn_off == []


@pytest.mark.parametrize(
    ("price", "service", "expected"),
    [
        ("0.05", "turn_on", ["switch.schedule_2"]),
        ("0.30", "turn_off", ["switch.schedule_1"]),
    ],
    ids=["cheap", "expensive"],
)
async def test_start_with_a_known_price_sets_the_right_switches(
    hass: HomeAssistant,
    blueprints_installed: None,
    price: str,
    service: str,
    expected: list[str],
) -> None:
    hass.states.async_set("switch.schedule_1", "on")
    hass.states.async_set("switch.schedule_2", "off")
    hass.states.async_set("sensor.power_price", price)
    turn_on = async_mock_service(hass, "switch", "turn_on")
    turn_off = async_mock_service(hass, "switch", "turn_off")
    hass.set_state(CoreState.not_running)
    await _setup(hass, *_cheap_args())
    await hass.async_start()
    await hass.async_block_till_done()
    calls = turn_on if service == "turn_on" else turn_off
    other = turn_off if service == "turn_on" else turn_on
    assert [c.data["entity_id"] for c in calls] == [expected]
    assert other == []


@pytest.mark.parametrize("gone", ["unavailable", "unknown"])
async def test_a_switch_that_comes_back_gets_the_wanted_state(
    hass: HomeAssistant, blueprints_installed: None, gone: str
) -> None:
    hass.states.async_set("switch.schedule_1", gone)
    hass.states.async_set("switch.schedule_2", "on")
    hass.states.async_set("sensor.power_price", "0.30")
    turn_on = async_mock_service(hass, "switch", "turn_on")
    await _setup(hass, *_cheap_args())
    hass.states.async_set("sensor.power_price", "0.05")
    await hass.async_block_till_done()
    assert turn_on == []  # switch 1 was gone at the crossing, switch 2 is on
    hass.states.async_set("switch.schedule_1", "off")
    await hass.async_block_till_done()
    assert [c.data["entity_id"] for c in turn_on] == [["switch.schedule_1"]]


async def test_two_switches_that_come_back_in_one_tick_both_get_the_wanted_state(
    hass: HomeAssistant, blueprints_installed: None
) -> None:
    """The automation restarts on the second return, so the first switch may be
    asked in two calls. What counts is that each switch is asked at least once,
    not how many calls carried the asking."""
    hass.states.async_set("switch.schedule_1", "unavailable")
    hass.states.async_set("switch.schedule_2", "unavailable")
    hass.states.async_set("sensor.power_price", "0.05")
    turn_on = async_mock_service(hass, "switch", "turn_on")
    await _setup(hass, *_cheap_args())
    hass.states.async_set("switch.schedule_1", "off")
    hass.states.async_set("switch.schedule_2", "off")  # no await in between
    await hass.async_block_till_done()
    asked: Counter[str] = Counter()
    for call in turn_on:
        ids = call.data["entity_id"]
        asked.update([ids] if isinstance(ids, str) else ids)
    assert set(asked) == {"switch.schedule_1", "switch.schedule_2"}


async def test_a_schedule_switched_by_hand_is_not_fought(
    hass: HomeAssistant, blueprints_installed: None
) -> None:
    hass.states.async_set("switch.schedule_1", "on")
    hass.states.async_set("switch.schedule_2", "on")
    hass.states.async_set("sensor.power_price", "0.05")
    turn_on = async_mock_service(hass, "switch", "turn_on")
    await _setup(hass, *_cheap_args())
    hass.states.async_set("switch.schedule_1", "off")  # by hand, no "came back"
    await hass.async_block_till_done()
    assert turn_on == []


STORM_FORECAST = [{"condition": "cloudy"}, {"condition": "lightning-rainy"}]
CLEAR_FORECAST = [{"condition": "sunny"}, {"condition": "cloudy"}]


async def _run_storm(
    hass: HomeAssistant,
    forecast: list[dict[str, str]],
    reserve: str,
    guard: str,
    *,
    weather: str = "cloudy",
    forecast_calls: list[ServiceCall] | None = None,
    **inputs: Any,
) -> tuple[list[ServiceCall], list[ServiceCall], list[ServiceCall]]:
    async def _forecast(call: ServiceCall) -> dict[str, Any]:
        if forecast_calls is not None:
            forecast_calls.append(call)
        return {"weather.home": {"forecast": forecast}}

    hass.services.async_register(
        "weather", "get_forecasts", _forecast, supports_response=SupportsResponse.ONLY
    )
    hass.states.async_set("weather.home", weather)
    hass.states.async_set("number.reserve", reserve)
    hass.states.async_set("switch.storm_guard", guard)
    set_value = async_mock_service(hass, "number", "set_value")
    turn_on = async_mock_service(hass, "switch", "turn_on")
    turn_off = async_mock_service(hass, "switch", "turn_off")
    name = "ready_before_the_storm.yaml"
    await _setup(
        hass,
        name,
        {
            **DUMMY_INPUTS[name][0],
            **DUMMY_INPUTS[name][1],
            "forecast_entries": 2,
            **inputs,
        },
    )
    await hass.services.async_call(
        "automation",
        "trigger",
        {"entity_id": "automation.under_test", "skip_condition": False},
        blocking=True,
    )
    await hass.async_block_till_done()
    return set_value, turn_on, turn_off


async def test_storm_raises_the_reserve_and_switches_storm_guard_on(
    hass: HomeAssistant, blueprints_installed: None
) -> None:
    set_value, turn_on, turn_off = await _run_storm(hass, STORM_FORECAST, "10", "off")
    assert [(c.data["entity_id"], c.data["value"]) for c in set_value] == [
        (["number.reserve"], 80)
    ]
    assert [c.data["entity_id"] for c in turn_on] == [["switch.storm_guard"]]
    assert turn_off == []


async def test_storm_never_lowers_a_reserve_that_is_already_higher(
    hass: HomeAssistant, blueprints_installed: None
) -> None:
    set_value, turn_on, _ = await _run_storm(hass, STORM_FORECAST, "95", "on")
    assert set_value == []
    assert turn_on == []


async def test_clear_forecast_lowers_a_reserve_that_sits_at_the_storm_level(
    hass: HomeAssistant, blueprints_installed: None
) -> None:
    """The documented behaviour: "equals the storm level" is the whole test.

    A reserve the owner set by hand to exactly 80 % is lowered too, and the
    value it goes to is the normal level, not an earlier one.
    """
    set_value, _, turn_off = await _run_storm(
        hass, CLEAR_FORECAST, "80", "on", storm_guard_off_again=True
    )
    assert [c.data["value"] for c in set_value] == [10]
    assert len(turn_off) == 1


async def test_storm_guard_stays_on_by_default_when_the_forecast_clears(
    hass: HomeAssistant, blueprints_installed: None
) -> None:
    _, _, turn_off = await _run_storm(hass, CLEAR_FORECAST, "10", "on")
    assert turn_off == []


async def test_clear_forecast_leaves_a_hand_set_reserve_alone(
    hass: HomeAssistant, blueprints_installed: None
) -> None:
    set_value, _, _ = await _run_storm(hass, CLEAR_FORECAST, "55", "off")
    assert set_value == []


async def test_storm_guard_stays_on_when_the_owner_says_so(
    hass: HomeAssistant, blueprints_installed: None
) -> None:
    _, _, turn_off = await _run_storm(
        hass, CLEAR_FORECAST, "10", "on", storm_guard_off_again=False
    )
    assert turn_off == []


async def test_an_empty_forecast_changes_nothing(
    hass: HomeAssistant, blueprints_installed: None
) -> None:
    set_value, turn_on, turn_off = await _run_storm(hass, [], "80", "on")
    assert set_value == turn_on == turn_off == []


async def test_only_the_first_entries_are_looked_at(
    hass: HomeAssistant, blueprints_installed: None
) -> None:
    late_storm = [{"condition": "sunny"}, {"condition": "sunny"}, *STORM_FORECAST]
    set_value, _, _ = await _run_storm(hass, late_storm, "10", "off")
    assert set_value == []


def _automation_problems(caplog: pytest.LogCaptureFixture) -> list[str]:
    """Return warnings and errors that Home Assistant logged for the run."""
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelno >= logging.WARNING
        and r.name.startswith(
            ("homeassistant.components.automation", "homeassistant.helpers.script")
        )
    ]


@pytest.mark.parametrize(
    "forecast", [STORM_FORECAST, CLEAR_FORECAST], ids=["storm", "clear"]
)
async def test_storm_with_neither_reserve_nor_storm_guard_does_nothing(
    hass: HomeAssistant,
    blueprints_installed: None,
    caplog: pytest.LogCaptureFixture,
    forecast: list[dict[str, str]],
) -> None:
    set_value, turn_on, turn_off = await _run_storm(
        hass, forecast, "10", "off", backup_reserve=[], storm_guard=[]
    )
    assert set_value == turn_on == turn_off == []
    assert _automation_problems(caplog) == []


@pytest.mark.parametrize(
    "forecast", [STORM_FORECAST, CLEAR_FORECAST], ids=["storm", "clear"]
)
async def test_storm_with_both_devices_unavailable_does_nothing(
    hass: HomeAssistant,
    blueprints_installed: None,
    caplog: pytest.LogCaptureFixture,
    forecast: list[dict[str, str]],
) -> None:
    set_value, turn_on, turn_off = await _run_storm(
        hass, forecast, "unavailable", "unavailable", storm_guard_off_again=True
    )
    assert set_value == turn_on == turn_off == []
    assert _automation_problems(caplog) == []


async def test_storm_with_only_the_reserve_leaves_the_switches_alone(
    hass: HomeAssistant, blueprints_installed: None, caplog: pytest.LogCaptureFixture
) -> None:
    set_value, turn_on, turn_off = await _run_storm(
        hass, STORM_FORECAST, "10", "off", storm_guard=[]
    )
    assert [c.data["value"] for c in set_value] == [80]
    assert turn_on == turn_off == []
    assert _automation_problems(caplog) == []


async def test_storm_with_only_storm_guard_leaves_the_reserve_alone(
    hass: HomeAssistant, blueprints_installed: None, caplog: pytest.LogCaptureFixture
) -> None:
    set_value, turn_on, _ = await _run_storm(
        hass, STORM_FORECAST, "10", "off", backup_reserve=[]
    )
    assert set_value == []
    assert [c.data["entity_id"] for c in turn_on] == [["switch.storm_guard"]]
    assert _automation_problems(caplog) == []


@pytest.mark.parametrize(
    ("weather", "asked"), [("cloudy", 1), ("unavailable", 0), ("unknown", 0)]
)
async def test_an_unavailable_weather_entity_is_not_asked_for_a_forecast(
    hass: HomeAssistant, blueprints_installed: None, weather: str, asked: int
) -> None:
    asks: list[ServiceCall] = []
    set_value, turn_on, _ = await _run_storm(
        hass, STORM_FORECAST, "10", "off", weather=weather, forecast_calls=asks
    )
    assert len(asks) == asked
    assert (len(set_value), len(turn_on)) == (asked, asked)


# --- surplus: the budget and the current -------------------------------------


async def _run_regulate(
    hass: HomeAssistant,
    *,
    solar: str,
    export: str,
    charge: str,
    soc: str,
    car: str,
    switch: str,
    current: str,
    with_current: bool = True,
) -> list[ServiceCall]:
    name = "surplus_solar_to_the_car.yaml"
    for entity, value in {
        "sensor.solar": solar,
        "sensor.export": export,
        "sensor.charge": charge,
        "sensor.soc": soc,
        "sensor.car_power": car,
        "switch.car_charging": switch,
        "number.car_current": current,
    }.items():
        hass.states.async_set(entity, value)
    set_value = async_mock_service(hass, "number", "set_value")
    optional = DUMMY_INPUTS[name][1] if with_current else {}
    await _setup(hass, name, {**DUMMY_INPUTS[name][0], **optional})
    now = dt_util.utcnow()
    async_fire_time_changed(
        hass,
        now.replace(second=0, microsecond=0) + timedelta(minutes=1, seconds=30),
    )
    await hass.async_block_till_done()
    return set_value


async def test_current_follows_the_budget_with_the_battery_handed_over(
    hass: HomeAssistant, blueprints_installed: None
) -> None:
    # 1000 export + 2000 battery (soc 85 >= 80) + 1500 car = 4500 W, 4500 / 690 = 6 A
    calls = await _run_regulate(
        hass, solar="5000", export="1000", charge="2000", soc="85",
        car="1500", switch="on", current="10",
    )  # fmt: skip
    assert [c.data["value"] for c in calls] == [6]


async def test_battery_share_stays_out_below_the_hand_over_level(
    hass: HomeAssistant, blueprints_installed: None
) -> None:
    # Soc 70 < 80: 5000 export + 0 + 3000 car = 8000 W, 8000 / 690 = 11 A
    calls = await _run_regulate(
        hass, solar="9000", export="5000", charge="3000", soc="70",
        car="3000", switch="on", current="6",
    )  # fmt: skip
    assert [c.data["value"] for c in calls] == [11]


async def test_dark_roof_drops_the_current_to_the_minimum(
    hass: HomeAssistant, blueprints_installed: None
) -> None:
    calls = await _run_regulate(
        hass, solar="200", export="5000", charge="3000", soc="95",
        car="3000", switch="on", current="16",
    )  # fmt: skip
    assert [c.data["value"] for c in calls] == [6]


async def test_current_is_capped_at_the_maximum(
    hass: HomeAssistant, blueprints_installed: None
) -> None:
    # 12000 W / 690 = 17 A, above the 16 A maximum.
    capped = await _run_regulate(
        hass, solar="9000", export="12000", charge="0", soc="50",
        car="0", switch="on", current="10",
    )  # fmt: skip
    assert [c.data["value"] for c in capped] == [16]


@pytest.mark.parametrize(
    ("export", "current"),
    [("4500", "6"), ("12000", "16"), ("8000", "11")],
    ids=["at the minimum", "at the cap", "in between"],
)
async def test_a_current_that_is_already_right_is_not_written_again(
    hass: HomeAssistant, blueprints_installed: None, export: str, current: str
) -> None:
    # 4500 / 690 = 6 A, 12000 / 690 = 17 A capped to 16 A, 8000 / 690 = 11 A.
    calls = await _run_regulate(
        hass, solar="9000", export=export, charge="0", soc="50",
        car="0", switch="on", current=current,
    )  # fmt: skip
    assert calls == []


@pytest.mark.parametrize(
    ("soc", "expected"),
    [("79", 7), ("80", 11)],
    ids=["one below", "equal"],
)
async def test_the_battery_hands_over_at_exactly_the_hand_over_level(
    hass: HomeAssistant, blueprints_installed: None, soc: str, expected: int
) -> None:
    # Soc 79: 5000 / 690 = 7 A. Soc 80 adds the 3000 W battery: 8000 / 690 = 11 A.
    calls = await _run_regulate(
        hass, solar="9000", export="5000", charge="3000", soc=soc,
        car="0", switch="on", current="6",
    )  # fmt: skip
    assert [c.data["value"] for c in calls] == [expected]


@pytest.mark.parametrize(
    ("solar", "expected"),
    [("299", 6), ("300", 7)],
    ids=["just dark", "exactly 300 W"],
)
async def test_solar_counts_from_exactly_300_watts(
    hass: HomeAssistant, blueprints_installed: None, solar: str, expected: int
) -> None:
    # Below 300 W the budget is zero (6 A, the minimum). At 300 W: 5000 / 690 = 7 A.
    calls = await _run_regulate(
        hass, solar=solar, export="5000", charge="0", soc="50",
        car="0", switch="on", current="10",
    )  # fmt: skip
    assert [c.data["value"] for c in calls] == [expected]


def _last_triggered(hass: HomeAssistant) -> Any:
    state = hass.states.get("automation.under_test")
    assert state is not None
    return state.attributes["last_triggered"]


@pytest.mark.parametrize(
    ("switch", "current", "with_current", "counts"),
    [
        ("off", "10", True, False),
        ("on", "unavailable", True, False),
        ("on", "unknown", True, False),
        ("on", "10", False, False),
        ("on", "10", True, True),
    ],
    ids=[
        "wallbox off",
        "current unavailable",
        "current unknown",
        "no current number",
        "something to regulate",
    ],
)
async def test_a_tick_only_counts_as_a_run_when_there_is_something_to_regulate(
    hass: HomeAssistant,
    blueprints_installed: None,
    switch: str,
    current: str,
    with_current: bool,
    counts: bool,
) -> None:
    calls = await _run_regulate(
        hass, solar="9000", export="9000", charge="0", soc="50",
        car="0", switch=switch, current=current, with_current=with_current,
    )  # fmt: skip
    assert (_last_triggered(hass) is not None) is counts
    assert bool(calls) is counts


async def test_nothing_is_written_while_the_wallbox_is_off(
    hass: HomeAssistant, blueprints_installed: None
) -> None:
    calls = await _run_regulate(
        hass, solar="9000", export="9000", charge="0", soc="50",
        car="0", switch="off", current="10",
    )  # fmt: skip
    assert calls == []


async def _surplus_states(
    hass: HomeAssistant,
    *,
    export: str,
    switch: str,
    with_current: bool = True,
    starting: bool = False,
) -> tuple[list[ServiceCall], list[ServiceCall], list[ServiceCall]]:
    """Set the states and the automation up. ``starting`` leaves Home Assistant
    in its start-up, so the caller starts it with ``hass.async_start()``."""
    name = "surplus_solar_to_the_car.yaml"
    for entity, value in {
        "sensor.solar": "9000",
        "sensor.export": export,
        "sensor.charge": "0",
        "sensor.soc": "50",
        "sensor.car_power": "0",
        "switch.car_charging": switch,
        "number.car_current": "10",
    }.items():
        hass.states.async_set(entity, value)
    set_value = async_mock_service(hass, "number", "set_value")
    turn_on = async_mock_service(hass, "switch", "turn_on")
    turn_off = async_mock_service(hass, "switch", "turn_off")
    optional = DUMMY_INPUTS[name][1] if with_current else {}
    if starting:
        hass.set_state(CoreState.not_running)
    await _setup(hass, name, {**DUMMY_INPUTS[name][0], **optional})
    return set_value, turn_on, turn_off


async def _wait(hass: HomeAssistant, minutes: float) -> None:
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=minutes))
    await hass.async_block_till_done()


async def _spin() -> None:
    """Let ready tasks run without waiting for a run that sits in a delay."""
    for _ in range(40):
        await asyncio.sleep(0)


async def _tick(hass: HomeAssistant, minutes: float) -> None:
    """Move the clock like ``_wait``, but never block on a run in a delay."""
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=minutes))
    await _spin()


async def test_the_car_starts_only_after_the_start_delay(
    hass: HomeAssistant, blueprints_installed: None
) -> None:
    set_value, turn_on, _ = await _surplus_states(hass, export="0", switch="off")
    hass.states.async_set("sensor.export", "5000")  # budget 5000 W >= 4400 W
    await hass.async_block_till_done()
    await _wait(hass, 2)
    assert turn_on == []
    await _wait(hass, 3.1)
    assert [c.data["entity_id"] for c in turn_on] == [["switch.car_charging"]]
    # The current is set to the minimum before the switch goes on.
    assert [c.data["value"] for c in set_value] == [6]


async def test_a_short_cloud_does_not_start_the_car(
    hass: HomeAssistant, blueprints_installed: None
) -> None:
    _, turn_on, _ = await _surplus_states(hass, export="0", switch="off")
    hass.states.async_set("sensor.export", "5000")
    await hass.async_block_till_done()
    await _wait(hass, 2)
    hass.states.async_set("sensor.export", "0")
    await hass.async_block_till_done()
    await _wait(hass, 4)
    assert turn_on == []


async def test_the_car_stops_only_after_the_stop_delay(
    hass: HomeAssistant, blueprints_installed: None
) -> None:
    _, _, turn_off = await _surplus_states(hass, export="5000", switch="on")
    hass.states.async_set("sensor.export", "0")  # budget 0 W < 3800 W
    await hass.async_block_till_done()
    await _wait(hass, 4)
    assert turn_off == []
    await _wait(hass, 5.1)
    assert [c.data["entity_id"] for c in turn_off] == [["switch.car_charging"]]


@pytest.mark.parametrize(
    ("export", "starts"), [("4399", False), ("4400", True)], ids=["one below", "equal"]
)
async def test_the_car_starts_at_exactly_the_start_threshold(
    hass: HomeAssistant, blueprints_installed: None, export: str, starts: bool
) -> None:
    _, turn_on, _ = await _surplus_states(hass, export="0", switch="off")
    hass.states.async_set("sensor.export", export)  # budget = export, car draws 0
    await hass.async_block_till_done()
    await _wait(hass, 2)
    await _wait(hass, 3.1)
    assert bool(turn_on) is starts


@pytest.mark.parametrize(
    ("export", "stops"), [("3800", False), ("3799", True)], ids=["equal", "one below"]
)
async def test_the_car_stops_only_below_the_stop_threshold(
    hass: HomeAssistant, blueprints_installed: None, export: str, stops: bool
) -> None:
    _, _, turn_off = await _surplus_states(hass, export="5000", switch="on")
    hass.states.async_set("sensor.export", export)
    await hass.async_block_till_done()
    await _wait(hass, 4)
    await _wait(hass, 5.1)
    assert bool(turn_off) is stops


async def test_without_a_current_number_the_car_is_only_switched(
    hass: HomeAssistant, blueprints_installed: None
) -> None:
    set_value, turn_on, _ = await _surplus_states(
        hass, export="0", switch="off", with_current=False
    )
    hass.states.async_set("sensor.export", "5000")
    await hass.async_block_till_done()
    await _wait(hass, 2)
    await _wait(hass, 3.1)
    assert [c.data["entity_id"] for c in turn_on] == [["switch.car_charging"]]
    assert set_value == []


async def test_a_stop_during_a_slow_current_write_is_not_dropped(
    hass: HomeAssistant, blueprints_installed: None
) -> None:
    """One run holds the regulate tick inside number.set_value, the stop waits."""
    started = asyncio.Event()
    release = asyncio.Event()

    async def _slow(call: ServiceCall) -> None:
        started.set()
        await release.wait()

    _, _, turn_off = await _surplus_states(hass, export="9000", switch="on")
    hass.services.async_register("number", "set_value", _slow)  # replaces the mock
    try:
        await _tick(hass, 1.5)  # 9000 / 690 = 13 A against 10 A: a write begins
        await asyncio.wait_for(started.wait(), 5)
        hass.states.async_set("sensor.export", "0")
        await _spin()
        await _tick(hass, 6)  # the stop delay passes while the write is stuck
        assert turn_off == []
        release.set()
        await _spin()
        assert [c.data["entity_id"] for c in turn_off] == [["switch.car_charging"]]
    finally:
        release.set()
        await hass.async_block_till_done()


async def test_a_stuck_current_write_does_not_swallow_the_stop_edge(
    hass: HomeAssistant, blueprints_installed: None
) -> None:
    """A regulate tick passes every 30 s. While one write is stuck the later
    ticks must drop themselves instead of filling the queue, so the one-shot
    stop edge six minutes later still gets a place."""
    writes: list[ServiceCall] = []
    started = asyncio.Event()
    release = asyncio.Event()

    async def _slow(call: ServiceCall) -> None:
        writes.append(call)
        started.set()
        await release.wait()

    _, _, turn_off = await _surplus_states(hass, export="9000", switch="on")
    hass.services.async_register("number", "set_value", _slow)  # replaces the mock
    first = dt_util.utcnow().replace(second=0, microsecond=0) + timedelta(minutes=1)
    try:
        async_fire_time_changed(hass, first)  # 9000 / 690 = 13 A against 10 A
        await asyncio.wait_for(started.wait(), 5)
        hass.states.async_set("sensor.export", "0")  # the stop delay begins
        await _spin()
        for step in range(1, 13):  # six minutes of ticks, one by one
            async_fire_time_changed(hass, first + timedelta(seconds=30 * step))
            await _spin()
        assert turn_off == []  # held behind the stuck write
        release.set()
        await _spin()
        assert [c.data["entity_id"] for c in turn_off] == [["switch.car_charging"]]
        assert len(writes) == 1  # no tick was queued behind the stuck run
    finally:
        release.set()
        await hass.async_block_till_done()


@pytest.mark.parametrize("event", ["start", "reload"])
async def test_a_restart_stops_a_charging_car_that_has_no_surplus_left(
    hass: HomeAssistant, blueprints_installed: None, event: str
) -> None:
    # The stop trigger needs a change to fire. The budget was low before the
    # restart and stays low, so only the restart branch can stop the car.
    _, _, turn_off = await _surplus_states(
        hass, export="0", switch="on", starting=event == "start"
    )
    if event == "start":
        await hass.async_start()  # the real start-up, on every Home Assistant
    else:
        hass.bus.async_fire("automation_reloaded")
    await _spin()
    await _tick(hass, 4)
    assert turn_off == []
    await _tick(hass, 5.1)
    assert [c.data["entity_id"] for c in turn_off] == [["switch.car_charging"]]


async def test_a_restart_judges_the_budget_after_the_delay_not_before(
    hass: HomeAssistant, blueprints_installed: None
) -> None:
    _, _, turn_off = await _surplus_states(hass, export="0", switch="on")
    hass.bus.async_fire("automation_reloaded")
    await _spin()
    hass.states.async_set("sensor.export", "9000")  # the sun comes back
    await _spin()
    await _tick(hass, 5.1)
    assert turn_off == []


async def test_a_restart_leaves_a_wallbox_that_is_off_alone(
    hass: HomeAssistant, blueprints_installed: None
) -> None:
    _, _, turn_off = await _surplus_states(hass, export="0", switch="off")
    hass.bus.async_fire("automation_reloaded")
    await _spin()
    await _tick(hass, 5.1)
    assert turn_off == []


async def test_a_restart_with_the_wallbox_off_holds_no_run(
    hass: HomeAssistant, blueprints_installed: None
) -> None:
    """A reload fires on every save of any automation. With the wallbox off it
    must not sit in the stop delay, or a start edge would wait behind it."""
    set_value, turn_on, _ = await _surplus_states(hass, export="0", switch="off")
    hass.bus.async_fire("automation_reloaded")
    await _spin()
    state = hass.states.get("automation.under_test")
    assert state is not None
    assert state.attributes["current"] == 0
    hass.states.async_set("sensor.export", "5000")  # budget 5000 W >= 4400 W
    await _spin()
    await _tick(hass, 3.1)  # past the 3 min start delay, short of the 5 min stop delay
    assert [c.data["entity_id"] for c in turn_on] == [["switch.car_charging"]]
    assert [c.data["value"] for c in set_value] == [6]


async def test_a_tick_with_the_wallbox_switch_missing_is_quiet(
    hass: HomeAssistant,
    blueprints_installed: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A state condition on a missing entity logs an error at every tick."""
    set_value, turn_on, turn_off = await _surplus_states(
        hass, export="9000", switch="on"
    )
    hass.states.async_remove("switch.car_charging")
    await _spin()
    caplog.clear()
    first = dt_util.utcnow().replace(second=0, microsecond=0) + timedelta(minutes=1)
    async_fire_time_changed(hass, first)
    await _spin()
    async_fire_time_changed(hass, first + timedelta(seconds=30))
    await _spin()
    assert _automation_problems(caplog) == []
    assert _last_triggered(hass) is None
    assert set_value == turn_on == turn_off == []


# The same sensor states must give the same budget in all four places it is
# written: the run's variable, the start trigger, the stop trigger and the
# re-check after a restart.
BUDGET_CASES = [
    (5000, 1000, 2000, 85, 1500),
    (9000, 5000, 3000, 70, 3000),
    (200, 5000, 3000, 95, 3000),
    (300, 1000, 2000, 80, 500),
    (299, 1000, 2000, 80, 500),
    (3000, -500, 1000, 90, 200),
]


def _budget_templates() -> dict[str, str]:
    data = _load(BLUEPRINT_DIR / "surplus_solar_to_the_car.yaml")
    restart = next(
        o
        for o in data["actions"][0]["choose"]
        if o.get("alias") == "Check the stop after a restart"
    )
    fresh = next(
        s["variables"]["fresh_budget"] for s in restart["sequence"] if "variables" in s
    )
    return {
        "variable": data["variables"]["budget"],
        "start": data["triggers"][0]["value_template"],
        "stop": data["triggers"][1]["value_template"],
        "fresh": fresh,
    }


@pytest.mark.parametrize("case", BUDGET_CASES, ids=lambda c: "-".join(map(str, c)))
async def test_the_budget_is_the_same_in_all_four_copies(
    hass: HomeAssistant, case: tuple[int, int, int, int, int]
) -> None:
    solar, export, charge, soc, car = case
    for entity, value in {
        "sensor.solar": solar,
        "sensor.export": export,
        "sensor.charge": charge,
        "sensor.soc": soc,
        "sensor.car_power": car,
    }.items():
        hass.states.async_set(entity, str(value))
    variables: dict[str, Any] = {
        "solar_entity": "sensor.solar",
        "export_entity": "sensor.export",
        "charge_entity": "sensor.charge",
        "soc_entity": "sensor.soc",
        "car_entity": "sensor.car_power",
        "handover": 80,
    }
    templates = _budget_templates()

    def render(key: str, **extra: Any) -> Any:
        return Template(templates[key], hass).async_render({**variables, **extra})

    budget = float(render("variable"))  # the base of the regulated current
    assert float(render("fresh")) == budget
    assert render("start", start_w=budget) is True
    assert render("start", start_w=budget + 1) is False
    assert render("stop", stop_w=budget) is False
    assert render("stop", stop_w=budget + 1) is True
