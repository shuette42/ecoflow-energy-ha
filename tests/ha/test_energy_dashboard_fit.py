"""Does Home Assistant's Energy configuration accept our sensors?

The Energy dashboard grew new fields between 2025.12 and 2026.12 (power next to
energy, an inverted or two-sensor battery power, a battery charge level, a
capacity per battery, energy per direction). These tests set a family up the
normal way, let the recorder book statistics for it, build the energy
preferences from OUR entity ids (found through the entity registry by unique
id) and let Home Assistant's own validation judge them.

Two honest limits, both measured against the installed release:

* ``energy.validate`` checks the energy counters, the grid power sensor and the
  device consumption of a preference. It does not look at the battery power
  fields or the charge level. Those are checked here against the same rule it
  applies to a power sensor, by placing the sensor in a grid power slot, and
  against the picker filters (device class, state class, unit, statistic).
* Fields a later release adds (``entity_capacity`` and the per-direction
  battery keys arrive with 2026.12) are detected from the installed schema and
  skipped with a reason until the schema knows them.

Not asserted here: the sign of Battery Power (positive while charging) against
a parsed frame. The synthetic frame only pins that battery power equals charge
power minus discharge power.

Every skip goes through ``_skip`` and is pinned per family, so a new skip is a
failure. A missing sensor is a failure, never a skip.

The serials are fictional.
"""

from __future__ import annotations

import ast
import dataclasses
import time
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.energy import data as energy_data
from homeassistant.components.energy import validate as energy_validate
from homeassistant.components.recorder import Recorder
from homeassistant.components.recorder.statistics import async_list_statistic_ids
from homeassistant.const import __version__ as HA_VERSION
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
    do_adhoc_statistics,
    get_start_time,
)

from custom_components.ecoflow_energy.const import (
    AUTH_METHOD_APP,
    CONF_AUTH_METHOD,
    CONF_DEVICES,
    CONF_EMAIL,
    CONF_MODE,
    CONF_PASSWORD,
    CONF_USER_ID,
    DEVICE_TYPE_OCEAN2,
    DEVICE_TYPE_POWEROCEAN,
    DEVICE_TYPE_STREAM,
    DEVICE_TYPE_STREAM_AC5000,
    DOMAIN,
    MODE_ENHANCED,
    MQTT_HEALTH_CHECK_INTERVAL_S,
)
from custom_components.ecoflow_energy.sensor import _get_sensor_defs

ENERGY_UNITS = {"Wh", "kWh", "MWh"}


@dataclasses.dataclass(frozen=True)
class Family:
    """One device family and the keys that fill each Energy field.

    A key of ``None`` means the family has no such sensor at all.
    """

    id: str
    device: dict[str, Any]
    frame: dict[str, float]
    grid_import: str | None
    grid_export: str | None
    grid_power: str | None
    solar: str | None
    batt_discharge: str
    batt_charge: str
    batt_power: str
    batt_discharge_power: str
    batt_charge_power: str
    soc: str
    remaining: tuple[str, ...]
    charge_from_grid: str | None = None


def _device(sn: str, device_type: str) -> dict[str, Any]:
    return {
        "sn": sn,
        "name": "",
        "product_name": "",
        "device_type": device_type,
        "online": 1,
    }


# Battery power is charge power minus discharge power (positive while charging).
_COMMON_FRAME = {
    "soc_pct": 55.0,
    "batt_w": 400.0,
    "batt_charge_power_w": 400.0,
    "batt_discharge_power_w": 0.0,
    "batt_charge_energy_kwh": 12.5,
    "batt_discharge_energy_kwh": 9.5,
    "grid_w": -250.0,
    "grid_import_energy_kwh": 30.5,
    "grid_export_energy_kwh": 18.25,
    "solar_energy_kwh": 80.75,
}

POWEROCEAN = Family(
    id="powerocean_cloud",
    device=_device("R371TEST0000001", DEVICE_TYPE_POWEROCEAN),
    frame={
        **_COMMON_FRAME,
        "bp_remain_watth": 3000.0,
        "ems_total_battery_capacity_wh": 10000.0,
    },
    grid_import="grid_import_energy_kwh",
    grid_export="grid_export_energy_kwh",
    grid_power="grid_w",
    solar="solar_energy_kwh",
    batt_discharge="batt_discharge_energy_kwh",
    batt_charge="batt_charge_energy_kwh",
    batt_power="batt_w",
    batt_discharge_power="batt_discharge_power_w",
    batt_charge_power="batt_charge_power_w",
    soc="soc_pct",
    remaining=("bp_remain_watth",),
)
STREAM_ULTRA = Family(
    id="stream_ultra",
    device=_device("BK61TEST00000001", DEVICE_TYPE_STREAM),
    frame={**_COMMON_FRAME},
    grid_import=None,
    grid_export=None,
    grid_power="grid_w",
    solar="solar_energy_kwh",
    batt_discharge="batt_discharge_energy_kwh",
    batt_charge="batt_charge_energy_kwh",
    batt_power="batt_w",
    batt_discharge_power="batt_discharge_power_w",
    batt_charge_power="batt_charge_power_w",
    soc="soc_pct",
    remaining=(),
)
STREAM_AC5000 = Family(
    id="stream_ac5000",
    device=_device("ES22TEST00000001", DEVICE_TYPE_STREAM_AC5000),
    frame={
        **_COMMON_FRAME,
        "batt_charge_from_grid_energy_kwh": 4.5,
        # The clamp counter only exists once the clamp reports a non-zero value.
        "third_party_solar_energy_kwh": 1.0,
    },
    grid_import="grid_import_energy_kwh",
    grid_export="grid_export_energy_kwh",
    grid_power="grid_w",
    solar="third_party_solar_energy_kwh",
    batt_discharge="batt_discharge_energy_kwh",
    batt_charge="batt_charge_energy_kwh",
    batt_power="batt_w",
    batt_discharge_power="batt_discharge_power_w",
    batt_charge_power="batt_charge_power_w",
    soc="soc_pct",
    remaining=(),
    charge_from_grid="batt_charge_from_grid_energy_kwh",
)
OCEAN2 = Family(
    id="ocean2",
    device=_device("RE41TEST00000001", DEVICE_TYPE_OCEAN2),
    frame={**_COMMON_FRAME, "batt_remaining_wh": 3000.0},
    grid_import="grid_import_energy_kwh",
    grid_export="grid_export_energy_kwh",
    grid_power="grid_w",
    solar="solar_energy_kwh",
    batt_discharge="batt_discharge_energy_kwh",
    batt_charge="batt_charge_energy_kwh",
    batt_power="batt_w",
    batt_discharge_power="batt_discharge_power_w",
    batt_charge_power="batt_charge_power_w",
    soc="soc_pct",
    remaining=("batt_remaining_wh",),
)
FAMILIES = [POWEROCEAN, STREAM_ULTRA, STREAM_AC5000, OCEAN2]

# The only skips this module may raise. The first two depend on the family
# table, the last two on the installed Home Assistant schema.
SCHEMA_GATED = {"schema_per_direction", "schema_capacity"}
FAMILY_SKIPS = {
    "powerocean_cloud": {"no_charge_from_grid"},
    "stream_ultra": {"no_charge_from_grid", "no_capacity_key"},
    "stream_ac5000": {"no_capacity_key"},
    "ocean2": {"no_charge_from_grid"},
}


def _family_skip_codes(family: Family) -> set[str]:
    codes: set[str] = set()
    if family.charge_from_grid is None:
        codes.add("no_charge_from_grid")
    if not family.remaining:
        codes.add("no_capacity_key")
    return codes


def _skip(family: Family, code: str, reason: str) -> None:
    """The one place a test skips. A reason that is not pinned is a failure."""
    assert code in _family_skip_codes(family) | SCHEMA_GATED, (
        f"{family.id}: unpinned skip reason {code!r}"
    )
    pytest.skip(reason)


class Fit:
    """A family set up in Home Assistant, with the recorder having booked it."""

    def __init__(self, hass: HomeAssistant, family: Family, entry: MockConfigEntry):
        self.hass = hass
        self.family = family
        self.entry = entry

    def entity_id(self, key: str | None) -> str | None:
        """Entity id of a key, found through the registry by unique id."""
        if key is None:
            return None
        return er.async_get(self.hass).async_get_entity_id(
            "sensor", DOMAIN, f"{self.family.device['sn']}_{key}"
        )

    def usable(self, key: str | None) -> str | None:
        """The entity id when it exists, is enabled and carries a number."""
        entity_id = self.entity_id(key)
        if entity_id is None:
            return None
        state = self.hass.states.get(entity_id)
        if state is None or state.state in ("unavailable", "unknown"):
            return None
        return entity_id

    def state(self, entity_id: str) -> State:
        """The state of an entity the test has already found usable."""
        state = self.hass.states.get(entity_id)
        assert state is not None, entity_id
        return state

    def need(self, key: str | None, slot: str) -> str:
        """The entity id of a slot the test cannot do without, or a failure.

        A renamed, dropped or disabled sensor must turn the run red, never skip.
        """
        entity_id = self.usable(key)
        assert entity_id is not None, (
            f"{self.family.id}: {slot} ({key}) is missing, disabled or has no number"
        )
        return entity_id

    def states(self) -> dict[str, Any]:
        """All of this family's sensor states by definition key."""
        out: dict[str, Any] = {}
        for definition in _get_sensor_defs(self.family.device["device_type"]):
            entity_id = self.usable(definition.key)
            if entity_id is not None:
                out[definition.key] = self.hass.states.get(entity_id)
        return out


async def _run_health_check(hass: HomeAssistant) -> None:
    """Run the coordinator's next health check now instead of waiting for it."""
    async_fire_time_changed(
        hass, dt_util.utcnow() + timedelta(seconds=MQTT_HEALTH_CHECK_INTERVAL_S + 1)
    )
    await hass.async_block_till_done()


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations() -> None:
    """Hold back the shared autouse fixture that builds `hass` too early.

    The recorder fixture asserts that `hass` does not exist yet, and the shared
    autouse fixture of the same name creates it first. The `fit` fixture below
    enables the custom integrations itself, after the recorder. Every test in
    this module that uses `hass` must therefore go through `fit`.
    """


@pytest.fixture(params=FAMILIES, ids=[family.id for family in FAMILIES])
async def fit(
    request: pytest.FixtureRequest,
    recorder_mock: Recorder,
    hass: HomeAssistant,
    enable_custom_integrations: None,
    mock_mqtt_client: MagicMock,
) -> Fit:
    """Set a family up, feed numbers through the coordinator, book statistics."""
    family: Family = request.param
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="EcoFlow Energy",
        data={
            CONF_AUTH_METHOD: AUTH_METHOD_APP,
            CONF_MODE: MODE_ENHANCED,
            CONF_EMAIL: "test@example.com",
            CONF_PASSWORD: "test_password",
            CONF_USER_ID: "user123",
            CONF_DEVICES: [family.device],
        },
        unique_id="test@example.com",
    )
    entry.add_to_hass(hass)
    api = MagicMock()
    api.login = AsyncMock(return_value=True)
    api.user_id = "user123"
    api.unreachable = False
    api.get_mqtt_credentials = AsyncMock(
        return_value={"userName": "app-user", "password": "app-pass"}
    )
    with (
        patch(
            "custom_components.ecoflow_energy.ecoflow.app_api.AppApiClient",
            return_value=api,
        ),
        patch(
            "custom_components.ecoflow_energy.coordinator.EcoFlowDeviceCoordinator"
            ".async_config_entry_first_refresh",
            new_callable=AsyncMock,
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    coordinator = hass.data[DOMAIN][entry.entry_id][family.device["sn"]]
    # The health check runs on a real timer, and on a loaded machine it is due
    # before the first frame is fed. It then reads "no data since connect" and
    # takes the device unavailable. Fire it here, so every run has that order.
    await _run_health_check(hass)
    # What a received frame does before it notifies: without these the sensors
    # stay, or turn, unavailable.
    coordinator._last_mqtt_ts = time.monotonic()
    coordinator._device_available = True
    coordinator.async_set_updated_data(dict(family.frame))
    await hass.async_block_till_done()

    assert await async_setup_component(hass, "energy", {})
    await hass.async_block_till_done()

    do_adhoc_statistics(hass, start=get_start_time(dt_util.utcnow()))
    await async_wait_recording_done(hass)
    return Fit(hass, family, entry)


async def _issues(hass: HomeAssistant, sources: list[dict[str, Any]]) -> dict[str, set]:
    """Save the preferences the way the Energy page does, then validate them.

    The schema is the one the save command applies, so a key shape the
    installed release does not accept fails here as a schema error.
    """
    manager = await energy_data.async_get_manager(hass)
    # The page always sends the grid cost adjustment; the schema requires it.
    sources = [
        {"cost_adjustment_day": 0.0, **source} if source["type"] == "grid" else source
        for source in sources
    ]
    await manager.async_update(
        {
            "energy_sources": energy_data.ENERGY_SOURCE_SCHEMA(sources),
            "device_consumption": [],
        }
    )
    result = await energy_validate.async_validate(hass)
    found: dict[str, set] = {}
    for group in (result.energy_sources, result.device_consumption):
        for issues in group:
            for issue in issues.issues.values():
                found.setdefault(issue.type, set()).update(issue.affected_entities)
    return found


def _schema_keys(schema: Any) -> set[str]:
    """The keys a Home Assistant schema names, whichever library builds it."""
    return {str(marker) for marker in schema.schema}


def _battery(fit: Fit, power: dict[str, Any], **extra: Any) -> dict[str, Any]:
    family = fit.family
    return {
        "type": "battery",
        "stat_energy_from": fit.need(family.batt_discharge, "battery energy out"),
        "stat_energy_to": fit.need(family.batt_charge, "battery energy in"),
        "power_config": power,
        "stat_soc": fit.need(family.soc, "state of charge"),
        **extra,
    }


def _grid_and_solar(fit: Fit) -> list[dict[str, Any]]:
    """The grid and solar sources a family can fill as is (skips the rest)."""
    family = fit.family
    sources: list[dict[str, Any]] = []
    grid_in = fit.usable(family.grid_import)
    grid_out = fit.usable(family.grid_export)
    grid_power = fit.usable(family.grid_power)
    if grid_in or grid_out or grid_power:
        grid: dict[str, Any] = {"type": "grid"}
        if grid_in:
            grid["stat_energy_from"] = grid_in
        if grid_out:
            grid["stat_energy_to"] = grid_out
        if grid_power:
            grid["power_config"] = {"stat_rate": grid_power}
        sources.append(grid)
    if solar := fit.usable(family.solar):
        sources.append({"type": "solar", "stat_energy_from": solar})
    return sources


# ---------------------------------------------------------------------------
# The set-up itself
# ---------------------------------------------------------------------------


async def test_the_numbers_outlast_a_health_check(fit: Fit) -> None:
    """A slow set-up must not blank the sensors before the assertions read them.

    A loaded machine reaches the next health check between the set-up and the
    assertions; here it is fired on purpose.
    """
    coordinator = fit.hass.data[DOMAIN][fit.entry.entry_id][fit.family.device["sn"]]
    before = coordinator._stale_check_unsub
    await _run_health_check(fit.hass)
    assert coordinator._stale_check_unsub is not before
    fit.need(fit.family.batt_charge, "battery energy in")


# ---------------------------------------------------------------------------
# Home Assistant's own validation
# ---------------------------------------------------------------------------


async def test_every_enabled_slot_validates_with_battery_power_inverted(
    fit: Fit,
) -> None:
    """The schema accepts the keys and the energy counters, grid and solar validate.

    Home Assistant's validation does not look at battery power or state of charge.
    """
    sources = _grid_and_solar(fit) + [
        _battery(
            fit,
            {"stat_rate_inverted": fit.need(fit.family.batt_power, "battery power")},
        )
    ]
    assert await _issues(fit.hass, sources) == {}


async def test_every_enabled_slot_validates_with_battery_power_as_a_pair(
    fit: Fit,
) -> None:
    """The schema accepts the keys and the energy counters, grid and solar validate.

    Home Assistant's validation does not look at battery power or state of charge.
    """
    pair = {
        "stat_rate_from": fit.need(
            fit.family.batt_discharge_power, "battery discharge power"
        ),
        "stat_rate_to": fit.need(fit.family.batt_charge_power, "battery charge power"),
    }
    sources = _grid_and_solar(fit) + [_battery(fit, pair)]
    assert await _issues(fit.hass, sources) == {}


async def test_battery_power_sensors_pass_the_power_rule_home_assistant_applies(
    fit: Fit,
) -> None:
    """The installed validation never reads a battery power field.

    A power sensor is judged by one rule (device class power, state class
    measurement, a power unit, a number). The grid power slot applies it, so
    each battery power sensor of ours goes through that slot. The power rule is
    the grid slot's rule, used here as a stand-in for the battery power sensors.
    """
    keys = (
        fit.family.batt_power,
        fit.family.batt_discharge_power,
        fit.family.batt_charge_power,
    )
    probes = [
        {"type": "grid", "stat_rate": fit.need(key, "battery power")} for key in keys
    ]
    assert await _issues(fit.hass, probes) == {}


async def test_a_power_sensor_in_an_energy_slot_is_reported(fit: Fit) -> None:
    """Negative control: the checker is not blind."""
    power = fit.need(fit.family.batt_power, "battery power")
    found = await _issues(fit.hass, [{"type": "solar", "stat_energy_from": power}])
    assert (power, "power") in found["entity_unexpected_device_class"]


async def test_an_energy_counter_in_a_power_slot_is_reported(fit: Fit) -> None:
    """Negative control for the power rule the battery probe relies on."""
    counter = fit.need(fit.family.batt_charge, "battery energy in")
    found = await _issues(fit.hass, [{"type": "grid", "stat_rate": counter}])
    assert (counter, "energy") in found["entity_unexpected_device_class"]


async def test_charge_from_grid_validates_as_a_per_direction_energy_key(
    fit: Fit,
) -> None:
    if fit.family.charge_from_grid is None:
        _skip(
            fit.family,
            "no_charge_from_grid",
            f"{fit.family.id} has no charge-from-grid counter",
        )
    if "stat_energy_from_grid" not in _schema_keys(energy_data.BATTERY_SOURCE_SCHEMA):
        _skip(
            fit.family,
            "schema_per_direction",
            "per-direction battery keys arrive with Home Assistant 2026.12 "
            f"(installed {HA_VERSION})",
        )
    battery = _battery(
        fit,
        {"stat_rate_inverted": fit.need(fit.family.batt_power, "battery power")},
        stat_energy_from_grid=fit.need(fit.family.charge_from_grid, "charge from grid"),
    )
    assert await _issues(fit.hass, [battery]) == {}


async def test_capacity_from_a_sensor_validates(fit: Fit) -> None:
    if "entity_capacity" not in _schema_keys(energy_data.BATTERY_SOURCE_SCHEMA):
        _skip(
            fit.family,
            "schema_capacity",
            "capacity from a sensor arrives with Home Assistant 2026.12 "
            f"(installed {HA_VERSION})",
        )
    capacity_key = next(iter(fit.family.remaining), None)
    if capacity_key is None:
        _skip(
            fit.family,
            "no_capacity_key",
            f"{fit.family.id} has no Wh sensor for the capacity picker",
        )
    assert capacity_key is not None
    battery = _battery(
        fit,
        {"stat_rate_inverted": fit.need(fit.family.batt_power, "battery power")},
        entity_capacity=fit.need(capacity_key, "capacity"),
    )
    assert await _issues(fit.hass, [battery]) == {}


# ---------------------------------------------------------------------------
# What Home Assistant records about the entities (the picker filters)
# ---------------------------------------------------------------------------


async def _statistics(fit: Fit) -> dict[str, dict[str, Any]]:
    return {
        row["statistic_id"]: row
        for row in await async_list_statistic_ids(fit.hass)
        if row["statistic_id"].startswith("sensor.")
    }


async def test_energy_counters_are_energy_sums_with_an_energy_unit_class(
    fit: Fit,
) -> None:
    family = fit.family
    stats = await _statistics(fit)
    keys = [
        family.grid_import,
        family.grid_export,
        family.solar,
        family.batt_discharge,
        family.batt_charge,
        family.charge_from_grid,
    ]
    checked = 0
    for key in keys:
        entity_id = fit.usable(key)
        if entity_id is None:
            continue
        state = fit.state(entity_id)
        assert state.attributes["device_class"] == "energy", key
        assert state.attributes["state_class"] in ("total", "total_increasing"), key
        row = stats[entity_id]
        assert row["has_sum"] is True, key
        assert row["unit_class"] == "energy", key
        checked += 1
    assert checked >= 2


async def test_power_sensors_are_power_measurements(fit: Fit) -> None:
    family = fit.family
    stats = await _statistics(fit)
    checked = 0
    for key in (
        family.grid_power,
        family.batt_power,
        family.batt_discharge_power,
        family.batt_charge_power,
    ):
        entity_id = fit.usable(key)
        if entity_id is None:
            continue
        state = fit.state(entity_id)
        assert state.attributes["device_class"] == "power", key
        assert state.attributes["state_class"] == "measurement", key
        assert stats[entity_id]["unit_class"] == "power", key
        checked += 1
    assert checked >= 3


async def test_state_of_charge_is_a_battery_percentage_with_statistics(
    fit: Fit,
) -> None:
    entity_id = fit.need(fit.family.soc, "state of charge")
    state = fit.state(entity_id)
    assert state.attributes["device_class"] == "battery"
    assert state.attributes["unit_of_measurement"] == "%"
    row = (await _statistics(fit))[entity_id]
    assert row["has_mean"] is True
    assert row["statistics_unit_of_measurement"] == "%"


async def test_capacity_picker_lists_by_unit_only_so_remaining_energy_is_offered(
    fit: Fit,
) -> None:
    """Pins the warning in the documented table: the picker also offers "remaining".

    The capacity picker filters by unit alone, so every Wh, kWh or MWh sensor
    is a candidate, the remaining-energy ones and the plain counters included.
    That unit-only filter is taken from the Home Assistant frontend source, it
    is not tested here.
    """
    states = fit.states()
    offered = {
        key
        for key, state in states.items()
        if state.attributes.get("unit_of_measurement") in ENERGY_UNITS
    }
    assert set(fit.family.remaining) <= offered
    wh_only = {
        key for key in offered if states[key].attributes["unit_of_measurement"] == "Wh"
    }
    if not fit.family.remaining:
        # Nothing here reports a usable capacity in Wh: only kWh counters qualify.
        assert wh_only == set(), (
            f"{fit.family.id}: a new usable-capacity sensor in Wh is a feature, "
            "add it to this pin (the family's remaining keys) and to the "
            "documented table"
        )
    for key in fit.family.remaining:
        assert states[key].attributes["state_class"] == "measurement"


def test_stream_has_no_grid_import_and_export_pair() -> None:
    """Pinned on purpose: a Stream reports no grid energy split.

    A change here is a feature (a counter appeared) and the documented table
    for Stream has to follow it.
    """
    energy_keys = {
        definition.key
        for definition in _get_sensor_defs(DEVICE_TYPE_STREAM)
        if str(definition.device_class) == "energy"
    }
    assert {"batt_charge_energy_kwh", "batt_discharge_energy_kwh"} <= energy_keys
    assert not {key for key in energy_keys if "grid" in key}


def test_the_synthetic_frame_battery_power_is_charge_minus_discharge() -> None:
    """Pins the frame, not the parser: the sign is not checked against a real frame."""
    frame = _COMMON_FRAME
    charge = frame["batt_charge_power_w"]
    discharge = frame["batt_discharge_power_w"]
    assert frame["batt_w"] == charge - discharge
    assert frame["batt_w"] > 0


@pytest.mark.parametrize("family", FAMILIES, ids=[family.id for family in FAMILIES])
def test_the_skip_reasons_of_a_family_are_the_pinned_ones(family: Family) -> None:
    """A new reason to skip is a failure, here and in the module source."""
    assert _family_skip_codes(family) == FAMILY_SKIPS[family.id]


def test_only_the_skip_helper_skips() -> None:
    """No test calls a skip or xfail of its own, so a new skip cannot slip in."""
    tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
    skippers = {"skip", "skipif", "importorskip", "xfail"}
    sites = [
        (function.name, node.attr)
        for function in ast.walk(tree)
        if isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef)
        for node in ast.walk(function)
        if isinstance(node, ast.Attribute) and node.attr in skippers
    ]
    assert {name for name, _ in sites} == {"_skip"}, sites


# What each family leaves unfilled in the dashboard fields, and why. "off" is a
# sensor that exists but is disabled until the owner enables it.
UNFILLED = {
    "powerocean_cloud": {},
    "stream_ultra": {
        "grid_import": "no sensor",
        "grid_export": "no sensor",
        "grid_power": "off",
        "solar": "off",
    },
    "stream_ac5000": {},
    "ocean2": {},
}


async def test_the_unfilled_fields_are_the_documented_ones(fit: Fit) -> None:
    registry = er.async_get(fit.hass)
    slots = {
        "grid_import": fit.family.grid_import,
        "grid_export": fit.family.grid_export,
        "grid_power": fit.family.grid_power,
        "solar": fit.family.solar,
    }
    unfilled: dict[str, str] = {}
    for slot, key in slots.items():
        if fit.usable(key) is not None:
            continue
        entity_id = fit.entity_id(key)
        if entity_id is None:
            unfilled[slot] = "no sensor"
        elif (entry := registry.async_get(entity_id)) and entry.disabled_by:
            unfilled[slot] = "off"
        else:
            unfilled[slot] = "no number"
    assert unfilled == UNFILLED[fit.family.id]
