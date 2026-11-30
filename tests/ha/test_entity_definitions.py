"""Entity definition reachability tests.

Guards the contract between the definition blocks in const.py and the
platform dispatchers that hand them to Home Assistant:

1. No orphaned definition block. Every module-level list in const.py named
   ``<FAMILY>_<PLATFORM>`` is returned by at least one dispatcher for at
   least one (device type, serial, platform) combination, and every single
   definition inside it is reachable for at least one serial.
2. No device type without any entity. Every ``DEVICE_TYPE_*`` constant
   yields at least one sensor. Sensors are the invariant rather than every
   platform: the Smart Meter measures and reports, it stores nothing and
   switches nothing, so it legitimately has no switches and no numbers
   (see the device type block in ``ecoflow/const.py``).

Not covered here, because it is covered elsewhere and duplicating it would
give one failure two owners: the translation-key contract lives in
``tests/test_entity_translations.py``, strings.json / en.json drift in
``tests/test_translations.py``.

A block counts as dispatched when a dispatcher returned the block object
itself, returned a non-empty selection whose definitions are all members of
that block, or returned a list that contains every definition of the block
(the Local entry's list is the shared PowerOcean definitions plus its own).
The comparison is by definition-object identity rather than by key, because
several device families name the same reading with the same key: a new block
copied from an existing one would otherwise inherit that key's reachability
and read as covered while nothing dispatches it.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from homeassistant.util import slugify

from custom_components.ecoflow_energy import const as C
from custom_components.ecoflow_energy.binary_sensor import _get_binary_sensor_defs
from custom_components.ecoflow_energy.ecoflow import const as EC
from custom_components.ecoflow_energy.number import _get_number_defs
from custom_components.ecoflow_energy.select import _get_select_defs
from custom_components.ecoflow_energy.sensor import _get_sensor_defs
from custom_components.ecoflow_energy.switch import _get_switch_defs

COMPONENT_DIR = Path(__file__).resolve().parent.parent.parent / "custom_components"
CONST_PY = COMPONENT_DIR / "ecoflow_energy" / "const.py"
BUTTON_PY = COMPONENT_DIR / "ecoflow_energy" / "button.py"
SENSOR_PY = COMPONENT_DIR / "ecoflow_energy" / "sensor.py"

PLATFORM_SUFFIXES = (
    "SENSORS",
    "BINARY_SENSORS",
    "SWITCHES",
    "NUMBERS",
    "SELECTS",
    "BUTTONS",
)
DEF_LIST_NAME = re.compile(rf"[A-Z0-9]+_({'|'.join(PLATFORM_SUFFIXES)})")
# The same names as DEF_LIST_NAME would match, plus the ones that carry an
# extra underscore and are therefore invisible to it.
DEF_LIST_NAME_LOOSE = re.compile(
    rf"^([A-Z0-9_]+_(?:{'|'.join(PLATFORM_SUFFIXES)}))\s*[:=]", re.MULTILINE
)

# The device type that stands for "not classified". It reaches no parser and
# therefore no definition list; `_get_sensor_defs` returns [] for it.
UNCLASSIFIED_DEVICE_TYPE = EC.DEVICE_TYPE_UNKNOWN


def _button_defs(device_type: str, device_sn: str) -> list[Any]:
    """Mirror the button platform's device-type branch.

    ``button.py`` has no ``_get_button_defs`` helper - it selects the list
    inline in ``async_setup_entry`` (the PowerPulse 2 branch). This shim
    reproduces that one branch, and `test_button_platform_branch_is_the_only_one`
    below fails if the platform ever grows a second one, so the shim cannot
    drift away from it unnoticed.
    """
    if device_type == EC.DEVICE_TYPE_POWERPULSE2:
        return C.POWERPULSE2_BUTTONS
    return []


def _local_sensor_defs() -> list[Any]:
    """Mirror the sensor platform's Local branch.

    A Local (Modbus/TCP) entry does not go through `_get_sensor_defs`:
    ``sensor.py`` selects its list inline in ``async_setup_entry``. The
    four sensors that exist only there would read as unreachable without this
    shim, and `test_sensor_platform_local_branch_is_the_only_one` below fails
    if the platform ever names a different list, so the shim cannot drift
    away from it unnoticed.
    """
    return C.POWEROCEAN_LOCAL_SENSOR_DEFS


def _local_control_defs() -> list[list[Any]]:
    """Mirror the switch, number, binary sensor and select platforms' Local branch.

    Each of those platforms hands a Local entry exactly one list, named inline
    in ``async_setup_entry`` and returned by no device-type dispatcher. The
    controls that exist only there would read as unreachable without this
    shim, and `test_control_platform_local_branches_are_the_only_ones` below
    fails if a platform ever names a different list.
    """
    return [
        C.POWEROCEANLOCALONLY_SWITCHES,
        C.POWEROCEANLOCALONLY_NUMBERS,
        C.POWEROCEANLOCALONLY_BINARY_SENSORS,
        C.POWEROCEANLOCALONLY_SELECTS,
    ]


# Platform file -> the one Local-only block it may name.
LOCAL_CONTROL_LISTS: dict[str, str] = {
    "switch.py": "POWEROCEANLOCALONLY_SWITCHES",
    "number.py": "POWEROCEANLOCALONLY_NUMBERS",
    "binary_sensor.py": "POWEROCEANLOCALONLY_BINARY_SENSORS",
    "select.py": "POWEROCEANLOCALONLY_SELECTS",
}


# Every dispatcher is called as (device_type, device_sn); the two that ignore
# the serial are wrapped so the call site stays uniform.
DISPATCHERS: dict[str, Callable[[str, str], list[Any]]] = {
    "SENSORS": lambda device_type, device_sn: _get_sensor_defs(device_type),
    "BINARY_SENSORS": lambda device_type, device_sn: _get_binary_sensor_defs(
        device_type
    ),
    "SWITCHES": _get_switch_defs,
    "NUMBERS": _get_number_defs,
    "SELECTS": _get_select_defs,
    "BUTTONS": _button_defs,
}

# Dummy serials: a four-character prefix and filler, never a real serial.
_FILLER = "0000000000000000"
# The serial classes the dispatchers actually consult, plus the two cases in
# no table at all: no serial (both control gates close on it) and a prefix on
# no allowlist.
SERIALS: tuple[str, ...] = ("", "ZZZZ" + _FILLER) + tuple(
    prefix + _FILLER
    for prefix in sorted(
        C.STREAM_AC5000_CONTROL_PREFIXES
        | set(C.STREAM_NUMBER_CONTROLS)
        | C.STREAM_OUTLET_CONTROL_PREFIXES
        | C.STREAM_FEED_IN_CONTROL_PREFIXES
        | C.DELTA3_USB_CONTROL_PREFIXES
        | set(C.OCEAN2_CONTROLS)
        | set(EC.POWEROCEAN_LED_WRITE_PREFIXES)
    )
)

DEVICE_TYPES: dict[str, str] = {
    name: getattr(EC, name)
    for name in dir(EC)
    if name.startswith("DEVICE_TYPE_") and isinstance(getattr(EC, name), str)
}


def _definition_blocks() -> dict[str, list[Any]]:
    """Return every module-level definition list in const.py, by name."""
    return {
        name: getattr(C, name)
        for name in dir(C)
        if DEF_LIST_NAME.fullmatch(name) and isinstance(getattr(C, name), list)
    }


def _dispatcher_outputs() -> list[list[Any]]:
    """Every list any dispatcher returns, over the full combination space."""
    outputs: list[list[Any]] = []
    for device_type in sorted(set(DEVICE_TYPES.values())):
        for device_sn in SERIALS:
            for dispatch in DISPATCHERS.values():
                outputs.append(dispatch(device_type, device_sn))
    outputs.append(_local_sensor_defs())
    outputs.extend(_local_control_defs())
    return outputs


BLOCKS = _definition_blocks()
OUTPUTS = _dispatcher_outputs()
REACHED_DEF_IDS = {id(definition) for output in OUTPUTS for definition in output}


def _is_dispatched(block: list[Any]) -> bool:
    """Whether any dispatcher hands this block, or a selection of it, to HA."""
    member_ids = {id(definition) for definition in block}
    for output in OUTPUTS:
        if output is block:
            return True
        # `if output` first: the empty list every dispatcher returns for an
        # unknown device type is a subset of everything, and would otherwise
        # mark every block reachable.
        if output and member_ids.issuperset({id(item) for item in output}):
            return True
        # The other direction: a composed list that carries the whole block,
        # as the Local entry's list does (shared definitions plus its own).
        # `member_ids` first, so an empty block is not reached by everything.
        if member_ids and member_ids.issubset({id(item) for item in output}):
            return True
    return False


def test_definition_block_names_follow_the_convention() -> None:
    """A definition block carries one family token, then the platform.

    Discovery here and in `tests/test_entity_translations.py` walks
    `dir(const)` with `[A-Z0-9]+_<PLATFORM>`, which matches one family token
    and no more: `STREAMAC5000_SENSORS` is spelled without the underscore for
    exactly this reason. A block named `STREAM_AC5000_SENSORS` would be
    skipped by every one of those tests without failing any of them, so the
    naming itself is checked before anything is built on it.
    """
    offenders = sorted(
        name
        for name in DEF_LIST_NAME_LOOSE.findall(CONST_PY.read_text())
        if not DEF_LIST_NAME.fullmatch(name)
    )
    assert not offenders, (
        "Entity definition blocks whose name carries more than one family "
        f"token: {offenders}. Convention-based discovery cannot see them, so "
        "they are checked by no reachability and no translation test. Join "
        "the family into one token, as STREAMAC5000_SENSORS does."
    )


def test_source_declarations_match_runtime_discovery() -> None:
    """The reflection above sees every block const.py declares.

    Positive control for the two tests below: they walk `dir(const)`, and a
    block the walk cannot see is a block they silently never check.
    """
    declared = {
        name
        for name in DEF_LIST_NAME_LOOSE.findall(CONST_PY.read_text())
        if DEF_LIST_NAME.fullmatch(name)
    }
    assert declared == set(BLOCKS), (
        "const.py declares definition blocks the runtime walk does not see, or "
        f"the other way round. Only in source: {sorted(declared - set(BLOCKS))}. "
        f"Only in runtime: {sorted(set(BLOCKS) - declared)}"
    )


def test_every_platform_suffix_has_a_dispatcher() -> None:
    """No block family without a dispatcher to check it against."""
    suffixes = set()
    for name in BLOCKS:
        match = DEF_LIST_NAME.fullmatch(name)
        assert match is not None
        suffixes.add(match.group(1))
    missing = sorted(suffixes - set(DISPATCHERS))
    assert not missing, f"Definition blocks with no dispatcher in this test: {missing}"


def test_button_platform_branch_is_the_only_one() -> None:
    """`_button_defs` mirrors button.py, so button.py may name only that list."""
    named = set(re.findall(r"\b[A-Z0-9]+_BUTTONS\b", BUTTON_PY.read_text()))
    assert named == {"POWERPULSE2_BUTTONS"}, (
        "button.py selects button definitions inline and this test file mirrors "
        f"that branch in `_button_defs`. button.py now names {sorted(named)} - "
        "update the shim, or the new list is never checked for reachability."
    )


def test_sensor_platform_local_branch_is_the_only_one() -> None:
    """`_local_sensor_defs` mirrors sensor.py, so sensor.py may name only that list."""
    named = set(re.findall(r"\b[A-Z0-9]+_LOCAL_SENSOR_DEFS\b", SENSOR_PY.read_text()))
    assert named == {"POWEROCEAN_LOCAL_SENSOR_DEFS"}, (
        "sensor.py selects the Local entry's sensor definitions inline and this "
        f"test file mirrors that branch in `_local_sensor_defs`. sensor.py now "
        f"names {sorted(named)} - update the shim, or the new list is never "
        "checked for reachability."
    )


def test_control_platform_local_branches_are_the_only_ones() -> None:
    """`_local_control_defs` mirrors four platforms, each naming one Local list.

    switch.py, number.py and binary_sensor.py pick the Local entry's
    definitions inline; this file mirrors those picks. A platform that starts
    naming another `POWEROCEANLOCALONLY_*` list leaves it unchecked for
    reachability until the shim is updated.
    """
    for filename, expected in LOCAL_CONTROL_LISTS.items():
        text = (COMPONENT_DIR / "ecoflow_energy" / filename).read_text()
        named = set(re.findall(r"\bPOWEROCEANLOCALONLY_[A-Z_]+\b", text))
        assert named == {expected}, (
            f"{filename} names {sorted(named)} for the Local entry; this test "
            f"file mirrors only {expected} in `_local_control_defs`."
        )


def test_reachability_check_tells_dispatched_from_undispatched() -> None:
    """Control for the two tests below: the check can say no, and can say yes.

    A block no dispatcher returns must read as orphaned, and the Local-only
    block - reachable only through a composed list - must read as dispatched.
    Without both, a green `test_no_orphaned_definition_block` proves nothing.
    """
    stranger = [C.EcoFlowSensorDef("never_dispatched_probe", "Never Dispatched")]
    assert not _is_dispatched(stranger)
    assert _is_dispatched(C.POWEROCEANLOCALONLY_SENSORS)


def test_no_orphaned_definition_block() -> None:
    """Every definition block reaches Home Assistant through some dispatcher."""
    orphans = [
        f"{name}: no dispatcher returns it for any of {len(DEVICE_TYPES)} "
        f"device types x {len(SERIALS)} serials"
        for name, block in sorted(BLOCKS.items())
        if not _is_dispatched(block)
    ]
    assert not orphans, "Orphaned entity definition blocks in const.py:\n" + "\n".join(
        orphans
    )


def test_no_unreachable_definition_inside_a_block() -> None:
    """Every single definition is reachable for at least one serial.

    A definition can be dispatched-but-unreachable: the Stream number gate
    returns no Stream numbers for a serial outside STREAM_NUMBER_CONTROLS (see
    the Stream branch of `_get_number_defs`), so the block is compared
    definition by definition rather than as a whole.
    """
    unreachable: list[str] = []
    for name, block in sorted(BLOCKS.items()):
        missing = [
            definition.key
            for definition in block
            if id(definition) not in REACHED_DEF_IDS
        ]
        if missing:
            unreachable.append(f"{name}: {sorted(missing)}")
    assert not unreachable, "Entity definitions no dispatcher ever returns:\n" + (
        "\n".join(unreachable)
    )


@pytest.mark.parametrize(
    "constant",
    sorted(
        name
        for name, value in DEVICE_TYPES.items()
        if value != UNCLASSIFIED_DEVICE_TYPE
    ),
)
def test_every_device_type_has_sensors(constant: str) -> None:
    """Every classified device type produces at least one sensor."""
    device_type = DEVICE_TYPES[constant]
    defs = _get_sensor_defs(device_type)
    assert defs, (
        f"{constant} ({device_type!r}) yields no sensor definitions. A device "
        "type with no sensor produces a device entry with nothing in it - "
        "either wire it into _get_sensor_defs or remove the type."
    )


# The Local controls and status sensors: platform, the English name (title case,
# like every other entity name here) and the German name (German capitalises its
# nouns, so the German forms are not the English ones with other words).
LOCAL_CONTROL_NAMES = {
    "modbus_control": ("switch", "Modbus Control", "Modbus-Steuerung"),
    "local_battery_setpoint_w": (
        "number",
        "Battery Power Setpoint",
        "Sollwert Batterieleistung",
    ),
    "local_battery_mode": ("select", "Battery Mode", "Batteriemodus"),
    "local_backup_reserve": ("number", "Backup Reserve", "Backup-Reserve"),
    "local_indicator_brightness": (
        "number",
        "Indicator Brightness",
        "Anzeigehelligkeit",
    ),
    "modbus_control_active": (
        "binary_sensor",
        "Modbus Control Active",
        "Modbus-Steuerung aktiv",
    ),
    "local_off_grid": ("binary_sensor", "Off-Grid", "Inselbetrieb"),
    "local_system_abnormal": (
        "binary_sensor",
        "System Abnormal",
        "Systemstörung",
    ),
    "local_bms_connected": (
        "binary_sensor",
        "Battery Connection",
        "Batterieverbindung",
    ),
}
# The Local-only sensor with its own name gate: platform, English, German.
LOCAL_ALERT_SENSOR_NAMES = {
    "local_system_alerts": ("sensor", "System Alerts", "Systemmeldungen"),
}


def test_the_local_control_names_are_title_case_in_every_file() -> None:
    """Definition, strings.json, en.json and de.json agree on every name."""
    definitions = {
        definition.key: definition.name
        for block in (
            C.POWEROCEANLOCALONLY_SWITCHES,
            C.POWEROCEANLOCALONLY_NUMBERS,
            C.POWEROCEANLOCALONLY_BINARY_SENSORS,
            C.POWEROCEANLOCALONLY_SELECTS,
        )
        for definition in block
    }
    assert set(definitions) == set(LOCAL_CONTROL_NAMES)

    component = COMPONENT_DIR / "ecoflow_energy"
    files = {
        "strings.json": json.loads((component / "strings.json").read_text("utf-8")),
        "translations/en.json": json.loads(
            (component / "translations" / "en.json").read_text("utf-8")
        ),
        "translations/de.json": json.loads(
            (component / "translations" / "de.json").read_text("utf-8")
        ),
    }
    for key, (platform, english, german) in LOCAL_CONTROL_NAMES.items():
        assert definitions[key] == english, key
        for name, data in files.items():
            expected = german if name.endswith("de.json") else english
            assert data["entity"][platform][key]["name"] == expected, (name, key)


def test_the_system_alerts_sensor_has_the_same_name_in_every_file() -> None:
    """Definition, strings.json, en.json and de.json agree on the sensor name."""
    definitions = {
        definition.key: definition
        for definition in C.POWEROCEANLOCALONLY_SENSORS
        if definition.key in LOCAL_ALERT_SENSOR_NAMES
    }
    assert set(definitions) == set(LOCAL_ALERT_SENSOR_NAMES)
    # The shared sensor list is where a Local entry reads it from.
    assert {d.key for d in C.POWEROCEAN_LOCAL_SENSOR_DEFS} >= set(definitions)

    component = COMPONENT_DIR / "ecoflow_energy"
    files = {
        "strings.json": json.loads((component / "strings.json").read_text("utf-8")),
        "translations/en.json": json.loads(
            (component / "translations" / "en.json").read_text("utf-8")
        ),
        "translations/de.json": json.loads(
            (component / "translations" / "de.json").read_text("utf-8")
        ),
    }
    for key, (platform, english, german) in LOCAL_ALERT_SENSOR_NAMES.items():
        assert definitions[key].name == english, key
        # A plain text state: no unit, no device class, no state class.
        assert definitions[key].unit is None, key
        assert definitions[key].device_class is None, key
        assert definitions[key].state_class is None, key
        assert definitions[key].entity_category == "diagnostic", key
        for name, data in files.items():
            expected = german if name.endswith("de.json") else english
            assert data["entity"][platform][key]["name"] == expected, (name, key)


@pytest.mark.parametrize("language", ["en", "de"])
def test_no_local_sensor_shares_a_name_with_a_cloud_powerocean_sensor(language):
    """A local sensor named like a cloud one gets an entity id ending in _2.

    Switching a PowerOcean from the cloud to Local keeps the cloud entities in
    the registry, so a new local sensor whose label equals one of theirs is
    registered beside it with a suffixed id. Shared keys are the same entity
    and are exempt; every other local label must be free.
    """
    component = COMPONENT_DIR / "ecoflow_energy"
    sensors = json.loads(
        (component / "translations" / f"{language}.json").read_text("utf-8")
    )["entity"]["sensor"]

    def label(definition: Any) -> str:
        # Entity ids come from the slugified name, so "Off-Grid" and "Off Grid"
        # would clash as well: compare what the id is built from.
        return slugify(sensors[definition.translation_key or definition.key]["name"])

    cloud = {
        label(d): d.key
        for d in C.POWEROCEAN_SENSORS
        if d.key not in C.POWEROCEAN_LOCAL_KEYS
    }
    clashes = {
        d.key: cloud[label(d)]
        for d in C.POWEROCEANLOCALONLY_SENSORS
        if label(d) in cloud
    }
    assert clashes == {}
