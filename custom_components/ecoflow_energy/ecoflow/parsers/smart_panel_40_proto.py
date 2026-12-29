"""Protobuf telemetry parser for the EcoFlow OCEAN Smart Electrical Panel 40 (`HR61`).

Two frames on cmd_func 254: the property push on cmd_id 21
(`DisplayPropertyUpload`) carries grid/load/PV/battery totals, the grid L1/L2
breakdown and the 40 circuit blocks; the safety push on cmd_id 25
(`SafetyParamSet`) carries the grid code and the nominal voltage/frequency the
panel was commissioned with.

Unlike the Ocean 2 parser (`ocean2_proto.py`), a `254/21` push from this
device is **incremental**: a live push changes 52-75 of the roughly 550
declared paths against the ~3 kB full state a `get_reply` bundle carries, and
a field missing from a push is unchanged, not zero. `parse_hr61_proto_message`
returns only what a frame carries; the coordinator's own
`_device_data.update()` is the one merge that keeps the rest, as for every
other device.

Decoding reuses the declared-path walker (`_compile`/`_walk`) that
`stream_ac5000_proto` implements, the way `ocean2_proto` already does for the
same shape, rather than a second copy of it. The circuit power/voltage
readings (fields 1015-1054, one message per circuit, sub `.1` voltage, `.2`
power, `.3` current) sit flat inside that tree like any other block. The
circuit on/name/link block (`LoadChSta`, fields 794-805 for circuits 1-12 and
920-947 for circuits 13-40) carries a name string in its own sub-field, which
the walker's scalar decoder cannot hold - so, like Ocean 2's PV string and
inverter phase blocks, it is read directly with `_iter_fields` instead.

The circuit message's schema marks all three sub-fields with explicit
presence tracking, so an absent field is not implied by a default-value
convention - and yet a 46-frame capture (issue #434) shows the panel omitting
`.2` (power) whenever a circuit's reading is exactly 0 W: 280 of 431 circuit
messages seen, 38 of them a circuit that had reported a nonzero power moments
before and, unfixed, would keep showing it. `.3` (current) does the same and
was already read that way. `.1` (voltage) carries the identical presence
tracking but was never once absent from a present circuit message in that
capture - an energized panel leg does not read 0 V - so it keeps the plain
rule instead: absent means unchanged, not zero. See `_CIRCUIT_ZERO_FILL`.

The same distinction applies to any field outside the circuit blocks: a field
this device tracks presence on but never omits at zero (every one of
515/516/517/518/956/957/962-967 checked against all 9 full-state frames in
the capture) needs no fill and keeps the incremental merge below. Absence can
only be read as zero on a full-state `get_reply` frame that would otherwise
have to carry the field, never on an incremental push, where a field's
absence never means anything but "unchanged since the last frame that
carried it".

Field assignments come from a 46-frame capture of a live installation
(issue #434): grid/PV/battery close
the load balance exactly on multiple frames (`load = grid + pv - battery`),
grid L1 and L2 power sum to the grid total within the meter's own instant-lag
(observed up to ~6 W apart), and the circuit sign was confirmed against the
two circuits labelled "OCEAN Pro" in the capture - a generation source, whose
raw power is positive while every consuming circuit's raw power is negative.

Circuits are created on report, never pre-declared: fields 1055-1062 (which
would be circuits 41-48) are schema-present but this unit never sends them,
so they are not in the field map at all, and a circuit only gets keys once
its message is actually seen on the wire.

Not parsed: 960/961 (frequency, encoding unresolved), 1005 (a second battery
source), 254/22, 254/23, 240/x and the kWh counters - none of those are
settled well enough yet to publish.
"""

from __future__ import annotations

import struct
from collections.abc import Mapping
from dataclasses import dataclass
from math import isfinite
from types import MappingProxyType
from typing import Any

from ..proto.decoder import decode_header_message
from .stream_ac5000_proto import (
    _TYPE_FLOAT,
    _TYPE_INT,
    _compile,
    _decode_scalar,
    _iter_fields,
    _read_varint,
    _walk,
)
from .stream_proto import _pdata_candidates

# The two frames this device sends on cmd_func 254.
_CMD_FUNC = 254
_CMD_ID_PROPERTY = 21
_CMD_ID_SAFETY = 25

#: JSON-safe coordinator store keys for HR61 controllability metadata.
PANEL_MODULE_MASK_KEY = "_panel_module_mask"
PANEL_CONTROLLABILITY_READY_KEY = "_panel_controllability_ready"
PANEL_EXCLUDED_CIRCUITS_KEY = "_panel_excluded_circuits"
#: Transient hand-off keys popped by coordinator._apply_data and never stored.
PANEL_ACCESS_DEV_SLOTS_KEY = "_panel_access_dev_slots"
PANEL_FULL_STATE_KEY = "_panel_full_state"
PANEL_CONTROLLABILITY_INVALID_KEY = "_panel_controllability_invalid"

#: DisplayPropertyUpload field for the 5-bit installed relay module mask.
_MODULE_ACCESS_MASK_FIELD = 1223
#: DisplayPropertyUpload fields for access_dev_1..10_info (slot 1..10).
_ACCESS_DEV_FIELD_TO_SLOT: Mapping[int, int] = MappingProxyType(
    {
        807: 1,
        808: 2,
        809: 3,
        810: 4,
        894: 5,
        895: 6,
        896: 7,
        897: 8,
        898: 9,
        899: 10,
    }
)
_ACCESS_DEV_TYPE_FIELD = 1
_ACCESS_DEV_CH_FIELD = 3
_ACCESS_DEV_CFG_CH_FIELD = 4

#: mA -> A. `956`/`957` (voltage) and `962`-`967` (power/reactive/apparent) are
#: already in their published unit; only the L1/L2 current pair is scaled -
#: `958`/`959` exist too but round to whole amps and are deliberately not
#: read here.
_MILLIAMP_TO_AMP = 0.001

#: The six `254/21` fields every OCEAN system unit that speaks
#: `DisplayPropertyUpload` shares with the same meaning: the HR61 panel and the
#: HR51 inverter (`ocean_pro_proto`) both read them from this one table, so a
#: field assignment is registered once. Read-only view: neither parser can
#: change the other's table.
CMS_CORE_FIELD_MAP: Mapping[str, tuple[str, str, float]] = MappingProxyType(
    {
        # --- system totals, positive = import/charging ---
        "515": ("grid_power_w", _TYPE_FLOAT, 1),
        "516": ("load_power_w", _TYPE_FLOAT, 1),
        "517": ("pv_power_w", _TYPE_FLOAT, 1),
        "518": ("battery_power_w", _TYPE_FLOAT, 1),
        "262": ("battery_soc_pct", _TYPE_FLOAT, 1),
        # Full-state constant on every frame seen (50); still read live rather
        # than hardcoded, the same way the ES22 grid ceiling is read live.
        "461": ("backup_reserve_pct", _TYPE_INT, 1),
    }
)

_HR61_FIELD_MAP: dict[str, tuple[str, str, float]] = {
    **CMS_CORE_FIELD_MAP,
    # --- grid L1/L2 breakdown ---
    "956": ("grid_l1_voltage_v", _TYPE_FLOAT, 1),
    "957": ("grid_l2_voltage_v", _TYPE_FLOAT, 1),
    "1485": ("grid_l1_current_a", _TYPE_INT, _MILLIAMP_TO_AMP),
    "1486": ("grid_l2_current_a", _TYPE_INT, _MILLIAMP_TO_AMP),
    "962": ("grid_l1_power_w", _TYPE_FLOAT, 1),
    "963": ("grid_l2_power_w", _TYPE_FLOAT, 1),
    "964": ("grid_l1_reactive_power_var", _TYPE_FLOAT, 1),
    "965": ("grid_l2_reactive_power_var", _TYPE_FLOAT, 1),
    "966": ("grid_l1_apparent_power_va", _TYPE_FLOAT, 1),
    "967": ("grid_l2_apparent_power_va", _TYPE_FLOAT, 1),
}

#: Circuit count this device schema carries (1055-1062 would be circuits
#: 41-48 and are never sent by this unit, so they stay out of the map - see
#: the module docstring).
CIRCUIT_COUNT = 40
#: Circuit `n`'s power/voltage/current message sits on field `1014 + n`.
_CIRCUIT_POWER_BASE_FIELD = 1014

for _n in range(1, CIRCUIT_COUNT + 1):
    _field = _CIRCUIT_POWER_BASE_FIELD + _n
    _HR61_FIELD_MAP[f"{_field}.1"] = (f"circuit_{_n}_voltage_v", _TYPE_FLOAT, 1)
    # Raw negative is the device's own "consumption" sign; the app and every
    # entity in this integration expect the opposite: positive draws power
    # from the panel, negative feeds it (the two "OCEAN Pro" circuits in the
    # capture, a generation source, report positive raw and so end up
    # negative here).
    _HR61_FIELD_MAP[f"{_field}.2"] = (f"circuit_{_n}_power_w", _TYPE_FLOAT, -1)
    _HR61_FIELD_MAP[f"{_field}.3"] = (f"circuit_{_n}_current_a", _TYPE_INT, 1)
del _n, _field

_HR61_TREE: dict[int, Any] = _compile(_HR61_FIELD_MAP)

#: group path ("1015", ..., "1054") -> ((key, zero value), ...) for the two
#: sub-fields (`.2` power, `.3` current) whose own absence inside a present
#: circuit message decodes as zero, the same reasoning `_ZERO_FILL_PATHS` in
#: `stream_ac5000_proto` applies to its own fields - see the module docstring
#: for the capture evidence. Voltage (`.1`) is deliberately not here: it
#: keeps the plain "message present, field absent -> state unchanged" merge.
#:
#: It only fires when the group itself was seen: a circuit whose whole
#: message is absent from this push reports nothing, so the coordinator merge
#: (or `state` here) keeps whatever it read last. And it creates the key on
#: the circuit's first sighting the same way as any later one - a circuit
#: that only ever reports 0 W (circuit 1 in the fixture) still gets a
#: `circuit_1_power_w` key, rather than never getting one at all.
_CIRCUIT_ZERO_FILL: dict[str, tuple[tuple[str, int | float], ...]] = {
    str(_CIRCUIT_POWER_BASE_FIELD + n): (
        (f"circuit_{n}_power_w", 0.0),
        (f"circuit_{n}_current_a", 0),
    )
    for n in range(1, CIRCUIT_COUNT + 1)
}

_SAFETY_FIELD_MAP: dict[str, tuple[str, str, float]] = {
    "112": ("grid_code", _TYPE_INT, 1),
    "113": ("grid_nominal_voltage_v", _TYPE_FLOAT, 1),
    "114": ("grid_nominal_frequency_hz", _TYPE_FLOAT, 1),
}
_SAFETY_TREE: dict[int, Any] = _compile(_SAFETY_FIELD_MAP)

# `LoadChSta`: one message per circuit, at a field number that does not
# follow the power block's `1014 + n` numbering. `.1` is the on/off state,
# `.5` the owner's app label, and `.2` (`splitphase`) carries `.1`
# (`link_mark`) and `.2` (`link_ch`) for circuits wired across breaker slots.
_LOAD_CH_STA_ON_FIELD = 1
_LOAD_CH_STA_SPLITPHASE_FIELD = 2
_LOAD_CH_STA_LINK_MARK_FIELD = 1
_LOAD_CH_STA_LINK_FIELD = 2
_LOAD_CH_STA_NAME_FIELD = 5
# `LOAD_CH_STA`: 1 = POWER_ON_GRID, 2 = POWER_ON_BACK (backup power during an
# outage). 0 (POWER_OFF), 3 (EM_STOP), and 4 (UNKNOWN_STA) report off.
_LOAD_CH_STA_ENERGIZED = (1, 2)


def _load_ch_sta_circuit(field: int) -> int | None:
    """Circuit number for a `LoadChSta` field, or None outside the two ranges."""
    if 794 <= field <= 805:
        return field - 793
    if 920 <= field <= 947:
        return field - 907
    return None


def _iter_packed_varints(raw: bytes) -> list[int]:
    """Decode a packed repeated uint32 buffer into ints."""
    mv = memoryview(raw)
    pos = 0
    end = len(raw)
    values: list[int] = []
    while pos < end:
        value, pos = _read_varint(mv, pos)
        values.append(value)
    return values


def _decode_access_dev_info(raw: bytes) -> tuple[int, frozenset[int]]:
    """Decode one `AccessDevInfo` message into ``(dev_type, circuit_slots)``.

    Raises ``ValueError`` on unexpected wire types or out-of-range channel
    numbers so the caller fails closed instead of accepting a truncated or
    malformed equipment entry as an empty exclusion set.
    """
    dev_type = 0
    channels: set[int] = set()
    for sub_num, sub_wire, sub_raw in _iter_fields(raw):
        if sub_num == _ACCESS_DEV_TYPE_FIELD:
            if sub_wire != 0:
                raise ValueError("unexpected wire type for AccessDevInfo.dev_type")
            decoded = _decode_scalar(0, sub_raw, _TYPE_INT)
            if not isinstance(decoded, int):
                raise ValueError("malformed AccessDevInfo.dev_type")
            dev_type = decoded
        elif sub_num in (_ACCESS_DEV_CH_FIELD, _ACCESS_DEV_CFG_CH_FIELD):
            if sub_wire == 0:
                decoded = _decode_scalar(0, sub_raw, _TYPE_INT)
                if not isinstance(decoded, int) or not (1 <= decoded <= CIRCUIT_COUNT):
                    raise ValueError("out-of-range AccessDevInfo channel")
                channels.add(decoded)
            elif sub_wire == 2:
                for value in _iter_packed_varints(sub_raw):
                    if not (1 <= value <= CIRCUIT_COUNT):
                        raise ValueError("out-of-range packed AccessDevInfo channel")
                    channels.add(value)
            else:
                raise ValueError("unexpected wire type for AccessDevInfo channel list")
    return dev_type, frozenset(channels)


def _expected_module_circuits(module_mask: int) -> frozenset[int]:
    """Return every circuit slot (1..40) belonging to installed relay modules."""
    circuits: set[int] = set()
    for bit in range(5):
        if module_mask & (1 << bit):
            base = bit * 8 + 1
            circuits.update(range(base, base + 8))
    return frozenset(circuits)


def _decode_panel_controllability(
    pdata: bytes, *, full_state: bool
) -> tuple[dict[str, Any], bool]:
    """Decode ``f1223`` module mask and ``access_dev_1..10_info`` slots.

    Returns ``(metadata, valid)``. Always extracts ``f1223`` independently so a
    simultaneous module removal is never dropped even if an ``AccessDevInfo``
    submessage is corrupt. If any ``AccessDevInfo`` submessage is malformed,
    marks ``PANEL_CONTROLLABILITY_INVALID_KEY = True`` and withholds
    ``PANEL_FULL_STATE_KEY`` and ``PANEL_ACCESS_DEV_SLOTS_KEY`` so the
    coordinator fails closed until a clean snapshot arrives.
    """
    module_mask: int | None = None
    slots: dict[int, frozenset[int]] = {}
    circuit_slots_present: set[int] = set()
    valid = True
    for field_num, wire_type, raw in _iter_fields(pdata):
        if field_num == _MODULE_ACCESS_MASK_FIELD and wire_type == 0:
            decoded = _decode_scalar(0, raw, _TYPE_INT)
            if isinstance(decoded, int):
                module_mask = decoded
        elif wire_type == 2:
            circuit_num = _load_ch_sta_circuit(field_num)
            if circuit_num is not None:
                circuit_slots_present.add(circuit_num)
            elif field_num in _ACCESS_DEV_FIELD_TO_SLOT:
                try:
                    dev_type, channels = _decode_access_dev_info(raw)
                except (IndexError, ValueError):
                    valid = False
                    continue
                slot = _ACCESS_DEV_FIELD_TO_SLOT[field_num]
                slots[slot] = channels if dev_type != 0 else frozenset()
        elif field_num in _ACCESS_DEV_FIELD_TO_SLOT:
            valid = False
            continue

    out: dict[str, Any] = {}
    if module_mask is not None:
        out[PANEL_MODULE_MASK_KEY] = module_mask

    if not valid:
        out[PANEL_CONTROLLABILITY_INVALID_KEY] = True
        return out, False

    # Only treat a get_reply as a complete controllability snapshot when the
    # module mask (f1223) has at least one installed module bit AND every
    # circuit belonging to every installed module bit is present in the frame.
    # A reply with f1223=0 still propagates PANEL_MODULE_MASK_KEY=0 (disabling
    # any existing switches) without clearing exclusions or marking state fresh.
    expected = (
        _expected_module_circuits(module_mask)
        if module_mask is not None
        else frozenset()
    )
    is_complete_snapshot = (
        full_state and bool(expected) and expected.issubset(circuit_slots_present)
    )
    if is_complete_snapshot or slots:
        out[PANEL_ACCESS_DEV_SLOTS_KEY] = slots
    if is_complete_snapshot:
        out[PANEL_FULL_STATE_KEY] = True
    return out, True


def _decode_circuit_states(payload: bytes) -> dict[str, Any]:
    """Decode every `LoadChSta` message present in `payload`.

    Read with `_iter_fields` rather than through the declared-path tree: the
    name is a string, which `_decode_scalar` has no type for, the same reason
    Ocean 2's PV string and inverter phase blocks are read this way instead
    of being force-fit into the tree.
    """
    out: dict[str, Any] = {}
    for field_num, wire_type, raw in _iter_fields(payload):
        if wire_type != 2:
            continue
        n = _load_ch_sta_circuit(field_num)
        if n is None:
            continue
        on_raw: int | None = None
        name: str | None = None
        saw_splitphase = False
        link_mark = False
        link_ch: int | None = None
        for sub_num, sub_wire, sub_raw in _iter_fields(raw):
            if sub_num == _LOAD_CH_STA_ON_FIELD and sub_wire == 0:
                decoded = _decode_scalar(0, sub_raw, _TYPE_INT)
                if isinstance(decoded, int):
                    on_raw = decoded
            elif sub_num == _LOAD_CH_STA_NAME_FIELD and sub_wire == 2:
                try:
                    name = sub_raw.decode("utf-8")
                except UnicodeDecodeError:
                    name = None
            elif sub_num == _LOAD_CH_STA_SPLITPHASE_FIELD and sub_wire == 2:
                saw_splitphase = True
                for ssub_num, ssub_wire, ssub_raw in _iter_fields(sub_raw):
                    if ssub_num == _LOAD_CH_STA_LINK_MARK_FIELD and ssub_wire == 0:
                        decoded = _decode_scalar(0, ssub_raw, _TYPE_INT)
                        if isinstance(decoded, int):
                            link_mark = decoded == 1
                    elif ssub_num == _LOAD_CH_STA_LINK_FIELD and ssub_wire == 0:
                        decoded = _decode_scalar(0, ssub_raw, _TYPE_INT)
                        if isinstance(decoded, int):
                            link_ch = decoded
        # The panel omits zero values, so a present message without the
        # state field is an open breaker (0), not "unchanged". Both grid-fed
        # (1) and backup-fed (2) breakers are energized. The name is always
        # published, empty when the owner left it blank, so an entity that
        # waits for it is never held back by a circuit without one.
        out[f"circuit_{n}_on"] = on_raw in _LOAD_CH_STA_ENERGIZED
        out[f"circuit_{n}_name"] = (name or "").strip()
        if link_mark:
            out[f"circuit_{n}_link"] = link_ch if link_ch is not None else 0
        elif saw_splitphase:
            out[f"circuit_{n}_link"] = None
    return out


def _parse_property(pdata: bytes, *, full_state: bool = False) -> dict[str, Any]:
    """Decode one `254/21` payload into flat sensor keys.

    Returns only what this frame carries - the incremental case leaves most
    of the ~550 declared paths out entirely, and that absence is the caller's
    signal to keep whatever `state` already holds for those keys.
    """
    walked: dict[str, Any] = {}
    seen: set[str] = set()
    _walk(pdata, _HR61_TREE, walked, seen)

    # A NaN or an infinity reaching a sensor raises inside Home Assistant's
    # rounding and aborts the rest of that update; `_walk` itself has no
    # notion of this, the same guard every sibling parser applies.
    not_finite = [
        key
        for key, value in walked.items()
        if isinstance(value, float) and not isfinite(value)
    ]
    for key in not_finite:
        del walked[key]

    # A field the panel sent as NaN was sent, just unreadable: it keeps its
    # last value rather than being taken for an omitted zero.
    for group, fills in _CIRCUIT_ZERO_FILL.items():
        if group not in seen:
            continue
        for key, zero in fills:
            if key not in walked and key not in not_finite:
                walked[key] = zero

    meta, _valid = _decode_panel_controllability(pdata, full_state=full_state)
    walked.update(_decode_circuit_states(pdata))
    walked.update(meta)
    return walked


def _parse_safety(pdata: bytes) -> dict[str, Any]:
    """Decode one `254/25` payload into flat sensor keys."""
    walked: dict[str, Any] = {}
    _walk(pdata, _SAFETY_TREE, walked, set())
    return walked


def parse_hr61_proto_message(
    payload: bytes, *, full_state: bool = False
) -> dict[str, Any] | None:
    """Parse one HR61 frame into the keys it carries.

    A property push is incremental, so the result holds only what this frame
    carries; the coordinator's `_device_data.update(parsed)` keeps the rest.
    A frame with nothing this parser recognises (only `240/x`, `254/22`,
    `254/23`, ...) returns None, the same "nothing to merge" signal
    `ocean2_proto` gives its caller.

    A `get_reply` bundle carries several headers in one envelope - `254/21`
    (the full state), `254/25` (the grid-code block) and others this parser
    does not read - and both of the ones it does read are combined into one
    result, in header order. Pass ``full_state=True`` only for `get_reply`
    snapshots so absent module-mask or equipment fields can be read as zero
    or empty without corrupting incremental pushes.
    """
    try:
        headers, _ = decode_header_message(payload)
    except (IndexError, ValueError, struct.error):
        return None
    if not headers:
        return None

    result: dict[str, Any] = {}
    updated = False
    for header in headers:
        if header.get("cmd_func") != _CMD_FUNC:
            continue
        cmd_id = header.get("cmd_id")
        if cmd_id not in (_CMD_ID_PROPERTY, _CMD_ID_SAFETY):
            continue
        for pdata in _pdata_candidates(header):
            try:
                decoded = (
                    _parse_property(pdata, full_state=full_state)
                    if cmd_id == _CMD_ID_PROPERTY
                    else _parse_safety(pdata)
                )
            except (IndexError, ValueError, struct.error):
                # Only a payload that is not valid protobuf falls through to
                # the next candidate; a clean decode ends the attempt whether
                # it produced fields or not.
                continue
            if decoded:
                result.update(decoded)
                updated = True
            break

    return result if updated else None


@dataclass(frozen=True)
class Hr61CircuitTarget:
    """Validated controllable HR61 circuit target (1-pole or primary 2-pole)."""

    primary: int
    channels: tuple[int, ...]


def resolve_hr61_circuit_target(
    data: Mapping[str, Any], circuit: int
) -> Hr61CircuitTarget | None:
    """Resolve whether ``circuit`` is a controllable HR61 switch target.

    Fails closed when full-state controllability metadata has not arrived,
    the circuit's relay module bit is not set in ``f1223``, the circuit or its
    two-pole partner is reserved by an ``access_dev`` entry, the circuit is
    the secondary leg of a two-pole pair, or pairing metadata is asymmetric,
    multi-pole (``link_ch > 40``), or collides with a third circuit.
    """
    if type(circuit) is not int or not 1 <= circuit <= CIRCUIT_COUNT:
        return None
    if data.get(PANEL_CONTROLLABILITY_READY_KEY) is not True:
        return None

    mask = data.get(PANEL_MODULE_MASK_KEY)
    if type(mask) is not int or not (mask & (1 << ((circuit - 1) // 8))):
        return None

    if not isinstance(data.get(f"circuit_{circuit}_on"), bool):
        return None
    if not isinstance(data.get(f"circuit_{circuit}_name"), str):
        return None

    excluded = data.get(PANEL_EXCLUDED_CIRCUITS_KEY)
    if not isinstance(excluded, (list, tuple, set, frozenset)):
        return None
    if circuit in excluded:
        return None

    link = data.get(f"circuit_{circuit}_link")
    if link is None:
        for other in range(1, CIRCUIT_COUNT + 1):
            if other != circuit and data.get(f"circuit_{other}_link") == circuit:
                return None
        return Hr61CircuitTarget(primary=circuit, channels=(circuit,))

    if type(link) is not int or not 1 <= link <= CIRCUIT_COUNT or link == circuit:
        return None
    if not isinstance(data.get(f"circuit_{link}_on"), bool):
        return None
    if data.get(f"circuit_{link}_link") != circuit:
        return None

    for other in range(1, CIRCUIT_COUNT + 1):
        if other not in (circuit, link) and data.get(f"circuit_{other}_link") in (
            circuit,
            link,
        ):
            return None

    if not (mask & (1 << ((link - 1) // 8))):
        return None
    if link in excluded:
        return None

    if circuit < link:
        return Hr61CircuitTarget(primary=circuit, channels=(circuit, link))
    return None
