"""Stream (BK-series) JSON quota parser for the IoT Developer API.

Standard mode delivers the Stream telemetry as a flat camelCase JSON
object, either from the HTTP quota endpoint or from the `/quota` MQTT
topic. Before this parser existed the coordinator fell through to
`parsed = raw`, so the raw quota keys landed in the device data store
unmapped and no entity ever picked them up (issue #139).

The Enhanced mode protobuf path (`stream_proto.py`) is unaffected: both
paths deliberately emit the same sensor keys, so a device can move
between modes without duplicating sensors or restarting the energy
integration.

Scope is deliberately narrow. Only keys whose meaning follows
unambiguously from the name and the observed values are mapped;
everything else is dropped so no raw camelCase key can leak into
`_device_data`. The raw snapshot stays available via diagnostics.

Field notes:

- `powGetPvSum` is the PV total and maps onto the existing `solar_w`
  key, so Standard and Enhanced feed the same solar sensor and the
  Riemann integration is not duplicated.
- `powGetPv` .. `powGetPv4` are the per-string PV inputs. Units with
  fewer strings simply omit the higher keys (or report 0).
- `powGetBpCms` is the signed battery path. The sign convention follows
  the protobuf path (positive = charging, negative = discharging), so
  the derived charge/discharge split is identical in both modes.
- Values are treated as plain watts. The reference diagnostics list the
  key names but not their values, so unlike the Smart Plug deciwatt case
  this is an assumption, not a verified fact: the Stream protobuf path
  reports plain watts and nothing in the payload suggests a divisor.
  Reporter feedback comparing an entity against the app decides it.
- `cmsBattSoc` is the state of charge of the system, which is what the app
  shows and what a pair of units on a parallel cable reports as one battery.
  `soc` is this unit's own BMS reading and only equals it on a single unit;
  it maps onto `unit_soc_pct` and stands in for the system figure when a
  quota carries no `cmsBattSoc`.
- `plugInInfoPvVol` is the PV input voltage. It is exposed as a
  disabled-by-default diagnostic because the per-string breakdown, not
  the summed voltage, is what users are after.
- Pack temperature, voltage, capacities, cycle count and cell extrema were
  observed on Stream Max MQTT pushes. Both JSON paths require an explicit
  integer `num` of 0 for these pack readings. The feed-in power limit is
  independent of the pack index. `bmsMaxCellTemp` stays unmapped as a second
  source.
- The `gridConnection*` keys, `powGetSchuko2` and `relay2Onoff` /
  `relay3Onoff` are the JSON names of fields the protobuf path already
  maps (`grid_connection_power` 616, `grid_connection_vol` 613,
  `grid_connection_amp` 614, `grid_connection_freq` 615, `relay2_onoff`
  980, `relay3_onoff` 982), so they feed the same keys (#659).
  `gridConnectionPower` and both relays are in the recorded AC Pro and
  Ultra X quotas and in the reporter's Ultra (#659). Voltage, current,
  frequency and the second socket's power are in none of them; they are
  mapped in case the `/quota` push carries them, which the reporter of
  #659 suspects is how voltage and frequency reached him.
  `gridConnectionPower` is field 616, this unit's own signed grid
  connection: negative is drawn from the grid, positive is fed out. The
  protobuf path prefers the system figure in field 992 and falls back to
  616, and no quota carries a 992 counterpart, so on the leading unit of
  a linked group the reading can differ between the two modes.
"""

from __future__ import annotations

import math
import re
from typing import Any

from .stream_proto import SOC_FALLBACK_KEY

# Mapping: flat quota key -> sensor key. Every value in this map is a
# plain number in its native unit (W, V, A, Hz, %); no scaling is applied.
STREAM_HTTP_FIELD_MAP: dict[str, str] = {
    # --- PV (W) ---
    "powGetPvSum": "solar_w",
    "powGetPv": "pv1_w",
    "powGetPv2": "pv2_w",
    "powGetPv3": "pv3_w",
    "powGetPv4": "pv4_w",
    # --- System power paths (W) ---
    "powGetSysLoad": "home_w",
    "powGetSysGrid": "grid_w",
    "powGetBpCms": "batt_w",
    "powGetSysLoadFromPv": "home_from_solar_w",
    "powGetSchuko1": "ac_outlet_1_w",
    "powGetSchuko2": "ac_outlet_2_w",
    "gridConnectionPower": "ac_grid_connection_power_w",
    # --- Voltage (V), current (A), frequency (Hz) ---
    "plugInInfoPvVol": "pv_voltage_v",
    "gridConnectionVol": "ac_voltage_v",
    "gridConnectionAmp": "ac_current_a",
    "gridConnectionFreq": "ac_frequency_hz",
}

# Readings Enhanced Mode takes from protobuf (the feed-in limit is field
# 521 there), so a JSON payload fills them in Standard Mode only. Same unit
# and no scaling, as in the map above.
_STREAM_PROTO_SHARED_FIELD_MAP: dict[str, str] = {
    "feedGridModePowLimit": "feed_grid_power_limit_w",
}

# The battery fields describe the pack identified by `num` in this payload.
# Pack voltage is reported in mV and converted to V when parsed.
_STREAM_BATTERY_FIELD_MAP: dict[str, str] = {
    "temp": "batt_temp_c",
    "vol": "batt_voltage_v",
    "remainCap": "batt_remain_cap_mah",
    "fullCap": "batt_full_cap_mah",
    "cycles": "bms_cycles",
    "maxCellVol": "batt_max_cell_vol_mv",
    "maxCellTemp": "batt_max_cell_temp_c",
    "minCellTemp": "batt_min_cell_temp_c",
    "minCellVol": "batt_min_cell_vol_mv",
    "designCap": "batt_design_cap_mah",
}

# AC socket relays, the same fields the protobuf path reads as 980 and 982.
# The quota sends JSON booleans. That `relay2` is socket 1 and `relay3`
# socket 2 follows the protobuf path and is not yet confirmed by an owner
# switching one socket alone.
STREAM_HTTP_RELAY_MAP: dict[str, str] = {
    "relay2Onoff": "ac_outlet_1_enabled",
    "relay3Onoff": "ac_outlet_2_enabled",
}

# Keys that are reported as clean integers (percent). Kept separate so the
# power path can stay float and match the protobuf output exactly.
STREAM_HTTP_INT_FIELD_MAP: dict[str, str] = {
    # Same split as protobuf fields 262/242: `cmsBattSoc` is the system
    # figure a linked pair reports as one battery, `soc` this unit's own BMS.
    # A Stream Ultra X quota can carry `cmsBattSoc` alone (19 keys in the
    # #139 diagnostics), a Stream Ultra both (#323).
    "cmsBattSoc": "soc_pct",
    "soc": "unit_soc_pct",
    "soh": "bms_soh_pct",
    # The reserve the unit keeps, the same value the protobuf path reads as
    # field 102 (the app's Backup Reserve). Present in every Stream Standard
    # quota seen so far (BK31, BK41, BK61); the spelling `Reverse` is the
    # device's own.
    "backupReverseSoc": "backup_reserve_pct",
}


# `feedGridMode` is the Stream "Feed-in control" setting: 2 lets the system
# feed into the grid, 1 stops it. Read as a switch state, so the parser
# publishes a bool and nothing else: the generic switch read treats any
# non-zero number as "on", which would show a raw 1 as on while feed-in is off.
STREAM_FEED_IN_MODE_KEY = "feedGridMode"
STREAM_FEED_IN_STATE_KEY = "feed_in_control_enabled"
_FEED_IN_MODE_TO_ENABLED: dict[int, bool] = {2: True, 1: False}

# `gridConnectionSta` arrives as the state name in Standard Mode pushes (#702:
# `PANEL_GRID_IN` on a STREAM Max; `PANEL_FEED_GRID` on a STREAM Max and a
# `BK02` Stream Micro). Unrecognized values are reported as unknown.
STREAM_GRID_STATE_KEY = "gridConnectionSta"
_GRID_STATE_NAMES: dict[str, str] = {
    "PANEL_GRID_IN": "grid_in",
    "PANEL_FEED_GRID": "feed_grid",
}


# Every quota key `parse_stream_quota` reads. Anything else in a push is
# dropped there, and `unmapped_stream_quota_keys` names it instead.
_STREAM_READ_KEYS: frozenset[str] = frozenset(
    (
        *STREAM_HTTP_FIELD_MAP,
        *_STREAM_PROTO_SHARED_FIELD_MAP,
        *_STREAM_BATTERY_FIELD_MAP,
        *STREAM_HTTP_INT_FIELD_MAP,
        *STREAM_HTTP_RELAY_MAP,
        STREAM_FEED_IN_MODE_KEY,
        STREAM_GRID_STATE_KEY,
        "num",
    )
)
# A key is reported by name only, and only when it looks like a field name:
# a letter first, at most 64 characters, no spaces or punctuation beyond `_`
# and `.`, at most two dots, no run of four digits. A run of eight upper-case
# letters and digits, or of eight lower-case letters and digits with a digit
# in it, is serial shaped (EcoFlow serials are 16 such characters) and never
# a camelCase field name.
_KEY_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_.]{0,63}")
_DIGIT_RUN = re.compile(r"[0-9]{4,}")
_UPPER_RUN = re.compile(r"[A-Z0-9]{8,}")
_LOWER_RUN = re.compile(r"[a-z0-9]{8,}")
UNMAPPED_KEYS_PER_CALL_MAX = 64


def _reportable_key_name(key: str) -> bool:
    """Return True when a key may be shown by name in a diagnostics download."""
    if not _KEY_NAME.fullmatch(key) or key.count(".") > 2:
        return False
    if _DIGIT_RUN.search(key) or _UPPER_RUN.search(key):
        return False
    return not any(
        any(char.isdigit() for char in run) for run in _LOWER_RUN.findall(key)
    )


def unmapped_stream_quota_keys(raw: Any) -> tuple[list[str], list[str]]:
    """Return the top-level keys of a Stream quota the parser does not read.

    The first list holds at most 64 names that look like field names, sorted.
    The second holds every other unread key: a name that looks like a serial
    or not like a field name, and any name past the 64. That one is for
    counting only and never leaves the process.
    """
    if not isinstance(raw, dict):
        return [], []
    names: list[str] = []
    withheld: list[str] = []
    for key in raw:
        if not isinstance(key, str) or key in _STREAM_READ_KEYS:
            continue
        if len(names) < UNMAPPED_KEYS_PER_CALL_MAX and _reportable_key_name(key):
            names.append(key)
        else:
            withheld.append(key)
    names.sort()
    return names, withheld


# Push keys whose values the diagnostics download shows (#702). This fixed
# list lets a Standard Mode download show battery and grid readings alongside
# their pack index. It excludes `bmsSn` because its value is a serial number.
STREAM_PUSH_PEEK_KEYS: tuple[str, ...] = (
    "vol",
    "temp",
    "amp",
    "remainCap",
    "fullCap",
    "designCap",
    "cycles",
    "cycleSoh",
    "maxCellTemp",
    "minCellTemp",
    "maxCellVol",
    "minCellVol",
    "bmsMaxCellTemp",
    "cellVol",
    "cellTemp",
    "num",
    "f32ShowSoc",
    "gridConnectionSta",
    "gridConnectionAmp",
    "invIl1Rms",
    "feedGridModePowLimit",
)
PEEK_STRING_MAX = 32
PEEK_LIST_HEAD = 4


def _is_number(value: Any) -> bool:
    """Return True for a finite int or float that is not a bool."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(value)


def _peek_value(value: Any) -> Any:
    """Return a value as the peek shows it, or None to drop it.

    Numbers, bools and strings up to 32 characters pass as they are. A list
    becomes its length plus its first four finite numbers. NaN, infinity and
    anything else are dropped.
    """
    if isinstance(value, bool) or _is_number(value):
        return value
    if isinstance(value, str):
        return value if len(value) <= PEEK_STRING_MAX else None
    if isinstance(value, list):
        head = [item for item in value[:PEEK_LIST_HEAD] if _is_number(item)]
        return {"len": len(value), "head": head}
    return None


def peek_stream_quota_values(raw: Any) -> tuple[dict[str, Any], bool, int | None]:
    """Return the allow-listed values of a Stream quota push, for diagnostics.

    Returns the present `STREAM_PUSH_PEEK_KEYS` with their shown values,
    whether `soh` sat in the same payload (the BMS heartbeat it comes from),
    and the payload's integer `num`, or None. `raw` is the payload the parser
    reads, already taken out of `param`/`params`.
    """
    if not isinstance(raw, dict):
        return {}, False, None
    values: dict[str, Any] = {}
    for key in STREAM_PUSH_PEEK_KEYS:
        if key not in raw:
            continue
        shown = _peek_value(raw[key])
        if shown is not None:
            values[key] = shown
    num = raw.get("num")
    if isinstance(num, bool) or not isinstance(num, int):
        num = None
    return values, "soh" in raw, num


def _feed_in_enabled(value: Any) -> bool | None:
    """Return the feed-in state for a `feedGridMode` value, None if unknown.

    `bool` is a subclass of `int` and `True == 1`, so a flag must be rejected
    before the table lookup or it would read as "feed-in off". Strings such as
    "2" are not accepted either: only the integer the device reports counts.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return _FEED_IN_MODE_TO_ENABLED.get(value)


def _numeric(value: Any) -> float | None:
    """Return the value as a float, or None if it is not a real number.

    Booleans are rejected on purpose: `bool` is a subclass of `int` in
    Python and a flag arriving on a power key would otherwise be
    published as 0 W / 1 W. NaN and infinity are not readings.
    """
    return float(value) if _is_number(value) else None


def parse_stream_quota(raw: dict, *, proto_readings: bool = True) -> dict[str, Any]:
    """Parse a Stream JSON quota payload into flat sensor keys.

    Both MQTT pushes and HTTP quota responses use the same field maps.
    The signed battery power also yields separate charge and discharge
    readings, matching the protobuf parser. `proto_readings=False` skips
    the pack readings, feed-in limit and grid connection state, which
    Enhanced Mode reads from protobuf.
    """
    if not isinstance(raw, dict):
        return {}

    result: dict[str, Any] = {}

    for quota_key, sensor_key in STREAM_HTTP_FIELD_MAP.items():
        if quota_key not in raw:
            continue
        value = _numeric(raw[quota_key])
        if value is not None:
            result[sensor_key] = value

    if proto_readings:
        for quota_key, sensor_key in _STREAM_PROTO_SHARED_FIELD_MAP.items():
            value = _numeric(raw.get(quota_key))
            if value is not None:
                result[sensor_key] = value

    if proto_readings and STREAM_GRID_STATE_KEY in raw:
        state = raw[STREAM_GRID_STATE_KEY]
        result["grid_connection_state"] = (
            _GRID_STATE_NAMES.get(state) if isinstance(state, str) else None
        )

    num = raw.get("num")
    if proto_readings and type(num) is int and num == 0:
        for quota_key, sensor_key in _STREAM_BATTERY_FIELD_MAP.items():
            value = _numeric(raw.get(quota_key))
            if value is None:
                continue
            # A zero on the lifetime cycle counter would register as a reset,
            # and a fraction is no count (0.4 would round to that zero).
            if quota_key == "cycles" and (value <= 0 or value != int(value)):
                continue
            if quota_key == "vol":
                result[sensor_key] = value / 1000
            elif quota_key in ("temp", "maxCellTemp", "minCellTemp"):
                result[sensor_key] = value
            else:
                result[sensor_key] = int(round(value))

    for quota_key, sensor_key in STREAM_HTTP_INT_FIELD_MAP.items():
        if quota_key not in raw:
            continue
        value = _numeric(raw[quota_key])
        if value is not None:
            result[sensor_key] = int(round(value))

    # Only a real boolean, or exactly 0 or 1, is a relay state. Anything else
    # is dropped rather than read as on or off.
    for quota_key, sensor_key in STREAM_HTTP_RELAY_MAP.items():
        relay = raw.get(quota_key)
        if isinstance(relay, bool):
            result[sensor_key] = relay
        elif type(relay) is int and relay in (0, 1):
            result[sensor_key] = bool(relay)

    # Absent key = no update. A present key with a value outside 1/2 is
    # published as None (Unknown) so a unit reporting 3 after 2 cannot keep
    # showing "on".
    if STREAM_FEED_IN_MODE_KEY in raw:
        result[STREAM_FEED_IN_STATE_KEY] = _feed_in_enabled(
            raw[STREAM_FEED_IN_MODE_KEY]
        )

    # A single unit is its own system: a quota that carries only `soc`
    # still feeds the battery sensor. Offered on the same private key as the
    # protobuf path and promoted by the coordinator, not here: a `/quota`
    # push is not guaranteed to be a whole snapshot, and a partial one
    # carrying `soc` alone must not overwrite the system figure the last poll
    # delivered.
    if "soc_pct" not in result and "unit_soc_pct" in result:
        result[SOC_FALLBACK_KEY] = result["unit_soc_pct"]

    # Derived battery split, identical to the protobuf path so the energy
    # integration behaves the same in both modes.
    batt_w = result.get("batt_w")
    if batt_w is not None:
        result["batt_charge_power_w"] = batt_w if batt_w > 0 else 0.0
        result["batt_discharge_power_w"] = abs(batt_w) if batt_w < 0 else 0.0

    return result
