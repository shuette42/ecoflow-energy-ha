"""State icon contract: `icons.json` and the entity definitions in const.py.

An entity gets its icon from exactly one place. Where the icon follows the
state (a battery that charges, an outlet that is off, a work mode), it lives
in `icons.json` as `entity.<platform>.<key>.default` plus `state`, and the
definition in const.py carries no Python icon. Where it does not, the
definition keeps its icon or Home Assistant takes the one of the device class.
A definition with both would be a second source that silently wins over the
file, so the tests below fail on it.

Every check is a function that takes the data as an argument, so each rule has
a test that feeds it a broken copy and expects the failure: the checker is shown
to fire before the real files are read.

The definitions come from every module-level list in const.py, plus the
read-only binary sensors and sensors that `readback_binary_defs_for_serial` and
`readback_sensor_defs_for_serial` derive from switches and numbers, for every
serial prefix with an exclusion entry. A derived definition copies the icon of
the switch it replaces, so a switch that moved to `icons.json` must leave the
derived key covered there too.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from ecoflow_energy import const as C

ICONS_PATH = Path("custom_components/ecoflow_energy/icons.json")
STRINGS_PATH = Path("custom_components/ecoflow_energy/strings.json")

PLATFORM_OF: dict[type, str] = {
    C.EcoFlowSensorDef: "sensor",
    C.EcoFlowBinarySensorDef: "binary_sensor",
    C.EcoFlowSwitchDef: "switch",
    C.EcoFlowNumberDef: "number",
    C.EcoFlowSelectDef: "select",
    C.EcoFlowButtonDef: "button",
}

# Options that deliberately stay on the entity's default icon: no verified
# Material Design icon fits them. Pinned, so a new option cannot be forgotten
# and a pinned one cannot quietly gain an icon without leaving this set.
ON_DEFAULT: dict[tuple[str, str], frozenset[str]] = {
    ("sensor", "ems_work_mode"): frozenset({"drm", "fcr", "kraken", "debug"}),
}

# Platforms whose state is on/off rather than a list of options.
ON_OFF_PLATFORMS = frozenset({"switch", "binary_sensor"})

Defs = list[tuple[str, str, Any]]  # (platform, source label, definition)


def _label(definition: Any) -> str:
    """The translation key the entity is named and icon-mapped by."""
    return getattr(definition, "translation_key", None) or definition.key


def _module_lists() -> list[tuple[str, list[Any]]]:
    return [
        (name, list(value))
        for name in sorted(dir(C))
        if isinstance(value := getattr(C, name), (list, tuple))
        and value
        and all(type(item) in PLATFORM_OF for item in value)
    ]


def _collect_definitions() -> Defs:
    """Every definition of every module-level list, plus the readback ones."""
    lists = _module_lists()
    defs: Defs = [
        (PLATFORM_OF[type(item)], name, item) for name, items in lists for item in items
    ]
    switch_lists = [(n, v) for n, v in lists if isinstance(v[0], C.EcoFlowSwitchDef)]
    number_lists = [(n, v) for n, v in lists if isinstance(v[0], C.EcoFlowNumberDef)]
    for prefix in sorted(C._SN_PREFIX_EXCLUDED_KEYS):
        serial = f"{prefix}TEST00000000"
        for name, switches in switch_lists:
            for item in C.readback_binary_defs_for_serial(switches, serial):
                defs.append(("binary_sensor", f"readback:{prefix}:{name}", item))
        for name, numbers in number_lists:
            for item in C.readback_sensor_defs_for_serial(numbers, [], serial):
                defs.append(("sensor", f"readback:{prefix}:{name}", item))
    return defs


DEFINITIONS = _collect_definitions()
ICONS: dict[str, dict[str, Any]] = json.loads(ICONS_PATH.read_text(encoding="utf-8"))[
    "entity"
]
STRINGS_ENTITY: dict[str, dict[str, Any]] = json.loads(
    STRINGS_PATH.read_text(encoding="utf-8")
)["entity"]


def _labels_by_platform(defs: Defs) -> dict[str, set[str]]:
    labels: dict[str, set[str]] = {}
    for platform, _source, definition in defs:
        labels.setdefault(platform, set()).add(_label(definition))
    return labels


def _options_by_key(defs: Defs) -> dict[tuple[str, str], set[str]]:
    """Union of the options of every definition that shares a platform and key."""
    options: dict[tuple[str, str], set[str]] = {}
    for platform, _source, definition in defs:
        found = set(getattr(definition, "options", None) or ())
        options.setdefault((platform, _label(definition)), set()).update(found)
    return options


# --- the checks: each takes its data as an argument -------------------------


def check_file_rules(icons: dict[str, Any]) -> list[str]:
    """Rules of hassfest 2025.6 for an icons file, as far as this file uses them."""
    problems: list[str] = []
    for platform, entries in icons.items():
        for key, entry in entries.items():
            where = f"{platform}.{key}"
            default = entry.get("default")
            if not isinstance(default, str):
                problems.append(f"{where}: no default icon")
                continue
            values = [default, *entry.get("state", {}).values()]
            problems += [
                f"{where}: {value!r} does not start with mdi:"
                for value in values
                if not (isinstance(value, str) and value.startswith("mdi:"))
            ]
            problems += [
                f"{where}: state {state!r} repeats the default icon"
                for state, value in entry.get("state", {}).items()
                if value == default
            ]
    return problems


def check_keys_exist(
    icons: dict[str, Any],
    labels: dict[str, set[str]],
    strings_entity: dict[str, Any],
) -> list[str]:
    """Every icon entry belongs to a definition and a translated entity."""
    problems: list[str] = []
    for platform, entries in icons.items():
        for key in entries:
            if key not in labels.get(platform, set()):
                problems.append(f"{platform}.{key}: no definition on that platform")
            if key not in strings_entity.get(platform, {}):
                problems.append(f"{platform}.{key}: not in strings.json")
    return problems


def check_state_keys(
    icons: dict[str, Any],
    options: dict[tuple[str, str], set[str]],
    on_default: dict[tuple[str, str], frozenset[str]],
) -> list[str]:
    """State keys are real options, and an option without an icon is pinned."""
    problems: list[str] = []
    for platform, entries in icons.items():
        for key, entry in entries.items():
            states = set(entry.get("state", {}))
            if platform in ON_OFF_PLATFORMS:
                problems += [
                    f"{platform}.{key}: state {s!r} is not on or off"
                    for s in sorted(states - {"on", "off"})
                ]
                continue
            real = options.get((platform, key), set())
            problems += [
                f"{platform}.{key}: state {s!r} is not an option"
                for s in sorted(states - real)
            ]
            pinned = on_default.get((platform, key), frozenset())
            problems += [
                f"{platform}.{key}: option {o!r} has no state icon and is not pinned"
                for o in sorted(real - states - pinned)
            ]
            problems += [
                f"{platform}.{key}: pinned {o!r} is not on the default icon"
                for o in sorted(pinned & states)
            ] + [
                f"{platform}.{key}: pinned {o!r} is not an option"
                for o in sorted(pinned - real)
            ]
    return problems


def check_one_source(defs: Defs, icons: dict[str, Any]) -> list[str]:
    """No definition has an icon in two places, or in none."""
    problems: list[str] = []
    for platform, source, definition in defs:
        label = _label(definition)
        in_file = label in icons.get(platform, {})
        icon = getattr(definition, "icon", None)
        where = f"{source} {platform}.{label}"
        if in_file and icon is not None:
            problems.append(f"{where}: icon {icon!r} next to an icons.json entry")
        if (
            icon is None
            and not in_file
            and not getattr(definition, "device_class", None)
        ):
            problems.append(f"{where}: no icon from any source")
    return problems


def check_battery_level(defs: Defs, icons: dict[str, Any]) -> list[str]:
    """Battery level sensors take the icon of the battery device class."""
    problems: list[str] = []
    for platform, source, definition in defs:
        if not (
            platform == "sensor"
            and definition.device_class == "battery"
            and definition.unit == "%"
        ):
            continue
        where = f"{source} {_label(definition)}"
        if definition.icon is not None:
            problems.append(f"{where}: Python icon {definition.icon!r}")
        if _label(definition) in icons.get("sensor", {}):
            problems.append(f"{where}: has an icons.json entry")
    return problems


# --- the real files ---------------------------------------------------------


def test_discovery_sees_the_known_definitions() -> None:
    """The collection reaches module lists and the readback derivation."""
    by_source = {source for _platform, source, _definition in DEFINITIONS}
    assert {"STREAM_SWITCHES", "DELTA3_SWITCHES", "POWEROCEAN_SELECTS"} <= by_source
    readback = [
        (platform, definition.key)
        for platform, source, definition in DEFINITIONS
        if source.startswith("readback:R655:")
    ]
    assert ("binary_sensor", "ac_out_flow") in readback


def test_icons_file_follows_the_file_rules() -> None:
    assert check_file_rules(ICONS) == []


def test_every_icon_entry_belongs_to_a_translated_definition() -> None:
    assert (
        check_keys_exist(ICONS, _labels_by_platform(DEFINITIONS), STRINGS_ENTITY) == []
    )


def test_state_icons_cover_the_options() -> None:
    assert check_state_keys(ICONS, _options_by_key(DEFINITIONS), ON_DEFAULT) == []


def test_every_entity_has_exactly_one_icon_source() -> None:
    assert check_one_source(DEFINITIONS, ICONS) == []


def test_battery_level_sensors_use_the_device_class_icon() -> None:
    assert check_battery_level(DEFINITIONS, ICONS) == []


def test_the_icons_this_plan_moves_are_in_the_file() -> None:
    """The entries the change is about, pinned by name against a silent emptying."""
    assert set(ICONS["switch"]) == {
        "ac_switch",
        "ac_out_switch",
        "ac2_out_switch",
        "ac_outlet_1_switch",
        "ac_outlet_2_switch",
    }
    assert {"ac_out_flow", "backup_socket_enabled", "backup_reserve_enabled"} == set(
        ICONS["binary_sensor"]
    )
    assert {
        "batt_charge_discharge_state",
        "chg_dsg_state",
        "ems_chg_state",
        "work_mode",
        "ems_work_mode",
    } == set(ICONS["sensor"])
    assert set(ICONS["select"]) == {"work_mode"}


def test_backup_switches_keep_their_python_icon() -> None:
    """The backup switches are not part of the change and stay as they were."""
    kept = {
        definition.key
        for platform, _source, definition in DEFINITIONS
        if platform == "switch"
        and definition.key
        in {"backup_reserve_switch", "energy_backup_switch", "backup_socket_switch"}
        and definition.icon
    }
    assert kept == {
        "backup_reserve_switch",
        "energy_backup_switch",
        "backup_socket_switch",
    }


# --- negative controls: every check fires on a broken copy ------------------


def _broken(mutate: Any) -> dict[str, Any]:
    icons = copy.deepcopy(ICONS)
    mutate(icons)
    return icons


def test_file_rules_fire_on_a_missing_default() -> None:
    icons = _broken(lambda i: i["switch"]["ac_switch"].pop("default"))
    assert any("no default" in p for p in check_file_rules(icons))


def test_file_rules_fire_on_a_state_that_repeats_the_default() -> None:
    icons = _broken(
        lambda i: i["switch"]["ac_switch"]["state"].update(off="mdi:power-plug")
    )
    assert any("repeats the default" in p for p in check_file_rules(icons))


def test_file_rules_fire_on_a_value_without_the_mdi_prefix() -> None:
    icons = _broken(
        lambda i: i["switch"]["ac_switch"]["state"].update(off="power-plug-off")
    )
    assert any("mdi:" in p for p in check_file_rules(icons))


def test_key_check_fires_on_an_unknown_key_and_on_a_missing_string() -> None:
    icons = _broken(lambda i: i["switch"].update(no_such_switch={"default": "mdi:x"}))
    problems = check_keys_exist(icons, _labels_by_platform(DEFINITIONS), STRINGS_ENTITY)
    assert any("no definition" in p for p in problems)
    assert any("not in strings.json" in p for p in problems)


def test_state_check_fires_on_a_foreign_state_key() -> None:
    icons = _broken(
        lambda i: i["sensor"]["work_mode"]["state"].update(bogus="mdi:robot")
    )
    problems = check_state_keys(icons, _options_by_key(DEFINITIONS), ON_DEFAULT)
    assert any("'bogus' is not an option" in p for p in problems)


def test_state_check_fires_on_an_option_without_icon_that_is_not_pinned() -> None:
    icons = _broken(lambda i: i["sensor"]["work_mode"]["state"].pop("custom"))
    problems = check_state_keys(icons, _options_by_key(DEFINITIONS), ON_DEFAULT)
    assert any("'custom' has no state icon and is not pinned" in p for p in problems)


def test_state_check_fires_on_a_pinned_option_that_gained_an_icon() -> None:
    icons = _broken(
        lambda i: i["sensor"]["ems_work_mode"]["state"].update(kraken="mdi:x")
    )
    problems = check_state_keys(icons, _options_by_key(DEFINITIONS), ON_DEFAULT)
    assert any("pinned 'kraken'" in p for p in problems)


def test_state_check_fires_on_a_switch_state_other_than_on_off() -> None:
    icons = _broken(lambda i: i["switch"]["ac_switch"]["state"].update(standby="mdi:x"))
    problems = check_state_keys(icons, _options_by_key(DEFINITIONS), ON_DEFAULT)
    assert any("'standby' is not on or off" in p for p in problems)


def test_one_source_fires_on_an_icon_next_to_a_file_entry() -> None:
    both = C.EcoFlowSwitchDef("ac_switch", "AC", "ac_enabled", "mdi:power-plug")
    assert check_one_source([("switch", "SAMPLE", both)], ICONS)


def test_one_source_fires_on_a_derived_binary_sensor_that_keeps_the_icon() -> None:
    """A read-only variant copies the switch icon: a moved switch must not keep one."""
    switch = C.EcoFlowSwitchDef("ac_out_switch", "AC", "ac_out_flow", "mdi:power-plug")
    (derived,) = C.readback_binary_defs_for_serial([switch], "R655TEST00000000")
    assert derived.key == "ac_out_flow"
    assert check_one_source([("binary_sensor", "readback", derived)], ICONS)


def test_one_source_fires_on_a_definition_with_no_icon_at_all() -> None:
    bare = C.EcoFlowSwitchDef("not_in_file_switch", "Bare", "bare_state")
    assert check_one_source([("switch", "SAMPLE", bare)], ICONS)
    keyed = C.EcoFlowSwitchDef("ac_switch", "AC", "ac_enabled")
    assert check_one_source([("switch", "SAMPLE", keyed)], ICONS) == []


def test_battery_check_fires_on_a_python_icon_and_on_a_file_entry() -> None:
    sensor = C.EcoFlowSensorDef(
        "soc_pct", "SoC", "%", "battery", "measurement", "mdi:battery"
    )
    assert check_battery_level([("sensor", "SAMPLE", sensor)], ICONS)
    clean = C.EcoFlowSensorDef("soc_pct", "SoC", "%", "battery", "measurement")
    assert check_battery_level([("sensor", "SAMPLE", clean)], ICONS) == []
    icons = _broken(lambda i: i["sensor"].update(soc_pct={"default": "mdi:battery"}))
    assert check_battery_level([("sensor", "SAMPLE", clean)], icons)


@pytest.mark.parametrize("platform", sorted(ICONS))
def test_every_platform_block_is_sorted(platform: str) -> None:
    """Keys stay in alphabetical order so a diff shows what changed."""
    assert list(ICONS[platform]) == sorted(ICONS[platform])
