"""Protobuf telemetry parser for the EcoFlow STREAM AC 5000 (ES22).

Derived from a 1239-frame capture of a live ES22 in app-auth MQTT mode
(2026-08-03) plus the reporter diagnostics on issue #177. Every field is
checked against the frames themselves or against the EcoFlow app. Nothing
here rests on an inferred position: `12.8` would be solar to home by the
order of its neighbours, was never observed, and is therefore left out of
the map rather than mapped on the strength of that order. The fixtures come
from a unit with no PV wired to the EcoFlow, so a field being absent from
them is not evidence that it is never sent.

Despite the product name this cannot share `stream_proto.py`: an ES22
sends no `254/21` frame, its telemetry is `254/39` and `254/40`, and it
nests power readings where the BK series uses flat scalars. Only `32/50`
is common to both, and its key names are kept identical here.

Data shape:

- ``f11`` node totals in half-watt units, except `f11.9` (solar) which is
  already watts. A unit with a Smart Meter Dual CT solar clamp sends its
  solar on `f11.8` in half-watts instead, edges `f12.14`/`f12.15`/`f12.16`
  (#596).
  `f11.2` and `f11.4`/`f11.6` are unsigned magnitudes and are not mapped;
  the signed sources below are unambiguous. `f11.6` is not a battery
  magnitude on every unit: on the #458 unit, with a load on the AC
  socket, it tracks that load. `f11.7` is the socket output node
  and is mapped.
- ``f12`` flow matrix, one field per source-to-destination edge, watts.
  House consumption equals the sum of the edges into home within 2 W over
  651 frames.
- ``f15`` Tibber Pulse meter, signed total in `.3`, positive on import
  (seen down to -419 W). ``f16`` is the EcoFlow P1 variant with per-phase
  readings and the net in `.16`. A unit reports one or the other.
- Battery power is derived from the ``f12`` edges, positive is charge.
- ``f40`` the device's whole scheduled-task list, one ``f40.1`` per task.
  A frame that carries it carries every task, so it repeats, and each
  task is decoded on its own: see `_REPEATED_GROUPS`.
- ``f40.1.9.1`` discharge task setpoint. It followed every value written
  during a control test (600, 500, 0, 200, 700, 900, 300, 600 W), so it
  is a readback and not a static config echo.
- ``f40.1.8.3.3`` charge task setpoint, a readback on the same evidence:
  it carried 691 W and then 598 W within two seconds of each being
  written, on a whole-day window ending at minute 1439, which only this
  integration writes. It is absent when the task is set to 0 W, which is
  a real setpoint on this device rather than an absence: see the task
  zero fill.
- What a task does is read from which of those two containers it carries,
  never from ``f40.1.2``: see `_TASK_BLOCKS`.

- ``f50`` the MPPT block, one ``f50.1`` entry per linked unit, each stamped
  with that unit's serial in `.1` - the same shape as ``f54``. On a linked
  pair the master's connection carries both units' entries in one frame
  (issue #401), so the block is decoded one entry at a time and handed to
  the coordinator keyed by serial: see `_decode_pv_entry`.

The own-pack BMS keys come only from ``32/50`` with ``num`` 0. Expansion
SoC comes from ``f38.1[1].1`` and defaults to zero when the entry carries
capacity in ``.5`` and omits SoC. Expansion temperature comes only from
``32/50`` with ``num`` 1 (#751). The first ``f38.1`` entry, ``f38.1.3``
and ``f44`` publish no readings.

Not mapped: ``f50.1.4`` latches at rest (see the field map) and only lends
its sign to the unsigned per-unit ``f54.1.4``. The scheduled charge power
reads back on ``f40.1.8.3.3`` while ``f33.9`` sat at 600 throughout.
``50/2`` thresholds do not track the app limits and ``53/77`` is a constant.
"""

from __future__ import annotations

import logging
import struct
from math import isfinite
from typing import Any

from ..proto.decoder import decode_header_message
from ..stream_ac5000_commands import MAX_TASK_POWER_W, ChargeTaskMember

_LOGGER = logging.getLogger(__name__)

_TYPE_INT = "int"
_TYPE_FLOAT = "float"
# A varint carried inside a length-delimited field rather than as a scalar.
# The scheduled-task window is the only field that arrives this way.
_TYPE_PACKED = "packed"
_FLOAT_ZERO_EPS = 1e-6

# The telemetry command that carries the per-unit block below.
_CMD_TELEMETRY = (254, 39)
_BMS_HEARTBEAT = (32, 50)
_BMS_PACK_NUM_FIELD = 1
_EXPANSION_TEMP_FIELD = 9
_MAX_EXPANSION_PACK = 1  # Only pack 1 has an app reading to compare (#751).
# `f54` holds one `.1` entry per linked unit: `.1` the unit serial, `.2` its
# state of charge in percent, `.4` its battery power in half-watts.
_UNIT_BLOCK_FIELD = 54
_UNIT_ENTRY_FIELD = 1
_UNIT_SERIAL_FIELD = 1
_UNIT_POWER_FIELD = 4
_UNIT_POWER_SCALE = 0.5
# Key the coordinator consumes and removes: the serial decides which unit a
# reading belongs to, and only the coordinator knows which serial it is.
# The Dual CT solar clamp node (`f11.8`, #596) on its own, kept beside the
# `solar_w` sum it also feeds so its energy counter integrates only the
# measured figure.
SOLAR_CLAMP_POWER_KEY = "solar_clamp_w"
UNIT_POWER_BY_SN_KEY = "_unit_batt_w_by_sn"
# `f54.1.4` is a magnitude: a unit discharging 7 W reads 14, the same as one
# charging 7 W. The direction comes from the same message only; see
# `_sign_unit_entries`. Internal, consumed in `_finalize`.
_UNIT_DIRECTION_BY_SN_KEY = "_unit_batt_direction_by_sn"
_PV_BATT_FIELD = 4
# The same for the MPPT block: serial -> the five PV keys of that unit.
UNIT_PV_BY_SN_KEY = "_unit_pv_by_sn"
# Inside each `f50.1` entry: the state of charge the entry carries in `.2`,
# whole percent. Never published; the coordinator records it next to the
# unit's own precise state of charge so a diagnostics download shows
# whether the entry stamped with this unit's serial is this unit's reading
# (#401: with serials masked, that is the one identity the export can prove).
UNIT_PV_ENTRY_SOC_KEY = "_unit_pv_entry_soc_pct"

# f11 node totals arrive in half-watt units.
_HALF_WATT = 0.5

# cmd_func/cmd_id -> dotted field path -> (sensor_key, scalar_type, scale)
#
# A path is followed only where this map declares it, which keeps the
# walker off length-delimited fields that are not submessages: `f23.3`
# holds "Europe/Amsterdam", `f15.2` a meter UUID, `32/50 f33` a packed
# cell-voltage array. Descending blindly into that array invented a field
# `33.405` holding 4.43e-185.
_ES22_FIELD_MAP: dict[tuple[int, int], dict[str, tuple[str, str, float]]] = {
    (254, 39): {
        # Pack summaries in wire order. Only the expansion SoC is published.
        "38.1.1": ("_pack_soc_pct", _TYPE_INT, 1),
        "38.1.5": ("_pack_capacity_wh", _TYPE_INT, 1),
        # --- node totals (half-watt) ---
        "11.1": ("home_w", _TYPE_FLOAT, _HALF_WATT),
        "11.5": ("soc_pct", _TYPE_INT, 1),
        # The AC socket output node, half-watts. Issue #458: on a unit with a
        # load on the socket `f11.7` halved equals `f12.18` plus `f12.19` in
        # 6 of 6 frames, and the 351 W it read matched the app's "AC output"
        # of 352 W. A unit with nothing on the socket never sends it.
        "11.7": ("ac_output_power_w", _TYPE_FLOAT, _HALF_WATT),
        # Watts, not half-watts. Absent on a unit with no PV wired to the
        # EcoFlow, apart from rare frames where it attributes part of a
        # house export to a solar node.
        "11.9": ("solar_w", _TYPE_FLOAT, 1),
        # A second solar node, in half-watts like the other node totals.
        # Issue #596: an ES22 whose solar is measured by a Smart Meter Dual CT
        # (ES81) solar clamp sends no `.9` at all and carries its solar here,
        # with the edges `f12.14` and `f12.16` below: `.8` halved equals `.14`
        # plus `.16` in all 4 frames that carry both groups (172 / 132 / 98 /
        # 72 against 86 / 66 / 49 / 29 + 7). Internal: `_finalize` adds it to
        # `solar_w`, since the two nodes have separate edges in one matrix.
        "11.8": ("_solar_node_2_w", _TYPE_FLOAT, _HALF_WATT),
        # --- flow matrix edges (watts) ---
        # The MPPT-to-battery edge, and the only `f12` field that belongs
        # to the string block rather than to the third-party solar node.
        # It exists only on a unit with PV wired to the EcoFlow: field 2
        # appears in no `f12` of the four ES22 captures, while `.9` and
        # `.10` carry the third-party node on both models. On the ES21
        # capture the battery node closes on it in all 5 frames that have
        # it, `.2` plus `.9` plus `.7` less `.4` and `.5` against `f11.4`
        # halved: 203+81+1 = 285 = 570/2, 173+78+1 = 252 = 504/2, and
        # 308+130 = 438 = 876/2. Left out, a PV owner loses the whole
        # solar charge from the battery reading: two of those frames read
        # 34 W and 28 W into the pack and reported 0.
        # `.1` and `.3` are the other two edges out of the same MPPT node, to
        # home and to grid. Together with `.2` they close it, `f11.3` halved:
        # 314+103 = 417 = 834/2 and 449+2391+14 = 2854 = 5708/2 on the ES21
        # pair captures, 133+34+20 = 187 = 374/2 on an ES22 linked to a Stream
        # Ultra that carries the PV. The home node closes on `.1` (plus `.4`
        # and `.6`) against `f11.1` halved in every frame of those captures,
        # and `.3` (plus `.5`) closes the grid node against `f11.2` halved
        # within the 0.5 W the half-watt rounding allows.
        "12.1": ("home_from_solar_w", _TYPE_FLOAT, 1),
        "12.2": ("_mppt_to_batt_w", _TYPE_FLOAT, 1),
        "12.3": ("_mppt_to_grid_w", _TYPE_FLOAT, 1),
        "12.4": ("home_from_batt_w", _TYPE_FLOAT, 1),
        "12.5": ("_batt_to_grid_w", _TYPE_FLOAT, 1),
        "12.6": ("home_from_grid_w", _TYPE_FLOAT, 1),
        "12.7": ("_grid_to_batt_w", _TYPE_FLOAT, 1),
        # The grid-to-AC-socket edge. Issue #458: it closes the grid node
        # exactly, `f11.2` halved equals `.6` plus `.7` plus `.18` in 6 of 6
        # frames on a unit with a load on the socket (549 W against 200 W
        # without it). Left out, `grid_import_power_w` under-reads by the
        # whole socket load. Internal: it feeds the import total in
        # `_finalize` and is not published on its own.
        "12.18": ("_grid_to_socket_w", _TYPE_FLOAT, 1),
        # The battery-to-AC-socket edge. Issue #458, second download: with the
        # grid cut and 45 W on the socket, `.19` read 45 while the system
        # battery reading in `f50.1.4` was -45.0; with the grid on, `.18` = 41
        # and `.19` = 4 against a socket of 45 and a battery reading of -4.0.
        # It is a battery outflow and belongs in `batt_w` next to `.4` and
        # `.5`. A unit with PV and a socket load is not on file; if `.19` also
        # carried solar, discharge would read too high there. Internal, not
        # published on its own.
        "12.19": ("_batt_to_socket_w", _TYPE_FLOAT, 1),
        # Field 8 is deliberately absent from this map. It would be solar to
        # home by position, and it appears in none of the 1239 captured frames:
        # an inferred position reaching an accessory entity is a wrong reading
        # Home Assistant keeps forever. Map it when a capture shows it.
        #
        # 12.9 below is the opposite case, and the two paragraphs are about
        # different fields.
        # Confirmed on PV hardware in issue #177, three readings: 1552 against
        # `f11.4` = 3104 halved, 1482, and 46 in the 12:19 frame where the
        # battery took 47 W out of 2.86 kW of solar. Absent from the fixtures
        # because that unit has no PV. Internal, not published: publishing it
        # would create a solar entity on every frame and defeat the accessory
        # gating. It feeds the battery term in `_finalize`.
        "12.9": ("_solar_to_batt_w", _TYPE_FLOAT, 1),
        "12.10": ("_solar_to_grid_w", _TYPE_FLOAT, 1),
        # The edges of the `f11.8` solar node (issue #596). `.14` is solar to
        # home: the home node closes on `.4` + `.6` + `.14` against `f11.1`
        # halved in all 4 frames, within the 1 W the half-watt total allows
        # (309 = 216 + 7 + 86, 319 = 249 + 4 + 66, 197 against 147 + 49,
        # 197 = 168 + 29). `.16` is solar to grid: the one
        # frame that carries it reads 7 with `f11.2` = 13 halved and no `.6`.
        # `.15` is solar to battery (verified on 8 of 8 recorded frames,
        # balance closes within 2 W). All three are internal and folded into
        # home, battery and export sums in `_finalize`.
        "12.14": ("_solar_2_to_home_w", _TYPE_FLOAT, 1),
        "12.15": ("_solar_2_to_batt_w", _TYPE_FLOAT, 1),
        "12.16": ("_solar_2_to_grid_w", _TYPE_FLOAT, 1),
        # --- meter block, Tibber Pulse variant (source id 4) ---
        "15.3": ("_meter_net_w", _TYPE_FLOAT, 1),
        # --- meter block, EcoFlow P1 variant (source id 8) ---
        # From the #177 reporter's diagnostics, where the net equals the sum
        # of the three phases in every frame. Our unit sends this empty.
        "16.4": ("grid_phase_a_active_power_w", _TYPE_FLOAT, 1),
        "16.5": ("grid_phase_b_active_power_w", _TYPE_FLOAT, 1),
        "16.6": ("grid_phase_c_active_power_w", _TYPE_FLOAT, 1),
        "16.7": ("grid_phase_a_voltage_v", _TYPE_FLOAT, 1),
        "16.8": ("grid_phase_b_voltage_v", _TYPE_FLOAT, 1),
        "16.9": ("grid_phase_c_voltage_v", _TYPE_FLOAT, 1),
        "16.10": ("grid_phase_a_current_a", _TYPE_FLOAT, 1),
        "16.11": ("grid_phase_b_current_a", _TYPE_FLOAT, 1),
        "16.12": ("grid_phase_c_current_a", _TYPE_FLOAT, 1),
        "16.15": ("ac_frequency_hz", _TYPE_FLOAT, 1),
        "16.16": ("_meter_net_w", _TYPE_FLOAT, 1),
        # --- PV strings, direct MPPT reading (`f50.1`) ---
        # A different quantity from `solar_w` (`f11.9`), not a second source
        # for it: the EcoFlow app shows the unit's own strings and a separate
        # third-party figure side by side and adds them for its solar total.
        # In the 07:21:30 frame of the ES21 capture the strings total 195.91 W
        # while `f11.9` reads 81, against an app showing 34, 50 and 102 for
        # the strings and 80 for the third-party figure, totalling 265. Key
        # and display names follow the BK series (Stream Ultra / Ultra X):
        # `pvN_w` / "PV N Power".
        #
        # From the ES21 recording of 2026-08-16 on issue #231. `.3` equals the sum of
        # `.9` through `.12` exactly in all 7 of its frames that carry `.3`,
        # totals 28.52 W to 310.96 W. The reporter noted his app at the end of
        # that capture and the two frames either side of the moment bracket
        # every value he read: strings 2, 3 and 4 at 36.57 / 55.32 / 104.02
        # and at 27.39 / 49.02 / 98.07 against 34 / 50 / 102 in the app.
        #
        # `.9` carries a reading of its own, but is not anchored to the app.
        # In the 16.08. capture it was absent from every frame, where `.10`
        # through `.12` alone already equalled `.3` exactly and the app showed
        # string 1 at 0 W throughout. The 17.08. capture from the same unit
        # has one frame that carries it: `.9` = 38.126 with `.10` to `.12` at
        # 102.023 / 167.662 / 38.802, summing to 346.613 against `.3` =
        # 346.613, exact. So the field is a real fourth term of the total
        # rather than a position inferred from its neighbours. What is still
        # missing is an app reading taken at that moment, which is what would
        # say the term belongs to string 1 rather than to another of the four.
        #
        # `.1` is the unit serial, and on a linked pair it is what tells the
        # entries apart: the master's frames carry one `f50.1` per unit
        # (issue #401, two entries in every full frame, each with its own
        # `.1`), so the block is read per entry and the coordinator keeps the
        # entry stamped with its own serial, exactly as it does for `f54`.
        # `.2`, `.4`, `.5`, `.6` and `.8` are unmapped. `.4` is worth a
        # note: it equals `.3` minus `.7` in all 6 frames that carry it,
        # including the 00:27 night frame where it reads 1999 against `.7`
        # = -1999 with `.3` absent. That is the arithmetic saying an absent
        # `.3` is zero rather than unknown, which is what
        # `_PV_ZERO_FILL_PATHS` below acts on.
        #
        # `.7` is the unit's AC power at its grid connection, positive out of
        # the unit, negative into it, the sign the Stream's AC Grid
        # Connection Power has. The same identity holds in every entry of the
        # recordings the tests replay, ES21 and ES22: battery `.4` = solar
        # `.3` - `.7` (- `.8`, the AC socket, where one is loaded).
        # Discharging into the house it reads +535.2 against `.4` = -535.2;
        # charging from the grid -599.6 against +599.6; a Stream Ultra feeding
        # 153 W of its 187 W solar out with 34 W into its pack reads 153; with
        # 352 W on the socket passed through from the grid it reads -352 and
        # `.8` 353. `.6` tracks it within a few watts while the inverter runs
        # but is absent in that pass-through, so `.7` is the one mapped. An
        # entry without it is a unit at rest: see `_decode_pv_entry`. Only the
        # unit's own entry publishes it: see `_claim_pv_entry`.
        "50.1.7": ("ac_grid_connection_power_w", _TYPE_FLOAT, 1),
        #
        # `f11.3` is the same MPPT total in half-watts (203 / 173 / 34 / 28 /
        # 308 against 195.91 / 174.48 / 34.24 / 28.52 / 310.96 in the same
        # frames) and stays unmapped for that reason: two wire fields feeding
        # one key would make it flap.
        "50.1.3": ("pv_total_w", _TYPE_FLOAT, 1),
        "50.1.9": ("pv1_w", _TYPE_FLOAT, 1),
        "50.1.10": ("pv2_w", _TYPE_FLOAT, 1),
        "50.1.11": ("pv3_w", _TYPE_FLOAT, 1),
        "50.1.12": ("pv4_w", _TYPE_FLOAT, 1),
        # --- configuration readback ---
        # The two power limits the app calls "Max grid-tied output power" and
        # "Max grid input power". `.5` and `.6` hold values that look like
        # these and are not: neither has ever followed a user change.
        "10.1": ("max_grid_output_power_w", _TYPE_INT, 1),
        "10.2": ("max_grid_input_power_w", _TYPE_INT, 1),
        # `.4` and `.5` are unexplained, and read here because the app sends
        # them back alongside `.1` on every write to this field. Their values
        # differ per unit (21 and 800 on an ES21, 5 and 600 then 4 and 800 on
        # an ES22), so a write reproduces what this device last reported
        # rather than a constant lifted from somebody else's capture. Kept
        # private: a number nobody can explain is not an entity.
        "10.4": ("_grid_output_field_4", _TYPE_INT, 1),
        "10.5": ("_grid_output_field_5", _TYPE_INT, 1),
        # `.6` is the ceiling the output setpoint may not exceed. Across the
        # frames on file that carry this field, from both model numbers, `.1`
        # is at or below `.6` every time, and `.6` moved once, from 600 to
        # 2500, between a capture at 13:31 UTC and one at 20:21 UTC the same
        # day, with `.1` following it upwards. It is not a user setting:
        # nothing in the app changed it. Private for now, and used only to
        # bound the control.
        #
        # That invariant is what makes `.6` usable as the control's upper
        # end, so it is held by TestGridOutputCeiling in
        # tests/test_stream_5000.py, which recomputes it and the count above
        # from the fixtures rather than trusting this comment.
        "10.6": ("_grid_output_ceiling_w", _TYPE_INT, 1),
        "25": ("_work_mode_raw", _TYPE_INT, 1),
        # The app's backup socket control, written on config field 19.
        "19.1": ("_backup_socket_enabled_raw", _TYPE_INT, 1),
        "30.1": ("_backup_reserve_enabled_raw", _TYPE_INT, 1),
        "30.2": ("backup_reserve_pct", _TYPE_INT, 1),
        "33.6": ("soc_precise_pct", _TYPE_FLOAT, 1),
        # `f33.7` and `f33.8` are a third copy of the SoC limits, reading 90
        # and 20 in the same get-all that carries them on `32/2` and on `f29`.
        # Deliberately unmapped: `32/2` is the source, and this file has
        # already had the limits taken from the wrong one of three.
        # --- scheduled task readback ---
        # Tasks are written on config field 39 and read back here on `f40`.
        # The grammar is identical on both sides, only the top-level number
        # differs, and it is the one config field that changes number between
        # write and readback.
        # `f40` is the list and `40.1` is one task in it, so `40.1` repeats and
        # is decoded a task at a time. `.1` echoes the last operation and `.4`
        # flips every few seconds with no change to the task, so neither is
        # mapped.
        #
        # `.2` is the task's number in the app's own list on the evidence there
        # is, not what the task does. Nothing here interprets it. It is carried
        # through to a removal or an update unchanged, because those frames have
        # to name the task the device knows rather than one numbered from the
        # kind. See `_TASK_BLOCKS` for the frames that settled it.
        "40.1.2": ("_task_slot_raw", _TYPE_INT, 1),
        "40.1.3": ("_task_enabled_raw", _TYPE_INT, 1),
        # `.5` is the repeat (1 daily, 2 weekly, 3 monthly, 4 once) and `.6`
        # its parameter, the date of a once task. Kept raw and undecoded: an
        # update sends both back exactly as reported, so a power write keeps
        # the owner's repeat (#653).
        "40.1.5": ("_task_time_mode_raw", _TYPE_INT, 1),
        "40.1.6": ("_task_time_param_raw", _TYPE_INT, 1),
        "40.1.7": ("_task_window_raw", _TYPE_PACKED, 1),
        # `.2` is the task's target SoC, shown in the app as "Charge limit".
        # A power write has to carry it back unchanged or it would reset the
        # task to charge to 100%.
        "40.1.8.3.2": ("_task_charge_soc_target", _TYPE_INT, 1),
        # `.8.1` is the charging source: 1 is solar and grid, the task the app
        # shows with a power; 0 is "Solar only", which has no power to set and
        # arrives with `.1` omitted (#653, the 2026-10-30 recording).
        "40.1.8.1": ("_task_charge_source_raw", _TYPE_INT, 1),
        "40.1.8.3.3": ("_task_charge_power_w", _TYPE_INT, 1),
        "40.1.9.1": ("_task_discharge_power_w", _TYPE_INT, 1),
        # `f50.1.4` (signed battery power) is not mapped: the whole `f50` block
        # stops being sent when the unit idles, so it latches at its last
        # active value. `_finalize` derives the battery term from the edges.
        #
        # `f29.1`/`f29.2` (the SoC limits) are not mapped either: this block
        # rides only in the full-state frame, while `32/2` below carries the
        # same pair in every frame it sends.
    },
    # `254/40 f60`, `f61` and `f62` are not mapped, on either model. An earlier
    # version of this comment called `f60` and `f62` ES21-only, on the strength
    # of the one ES21 frame available and no check against what was already
    # here. The ES22 captures carry 30 frames of `254/40` holding all three,
    # with values that move across two decades, so the difference was never
    # real.
    #
    # Movement is not the missing piece either. Correlating those 30 frames
    # against every reading this parser already produces yields only artefacts:
    # `f60.34` through `f60.41` sit at a constant 1584, and a constant divided
    # by a near-constant battery voltage returns a stable ratio that means
    # nothing. What is missing is an anchor - a value read off the app or an
    # independent meter at a known moment - which is how the flow model in this
    # file was settled in the first place.
    #
    # The ES21 reporter expected the solar strings among them. They are not
    # here: they sit on `254/39 f50.1` and are mapped above, found by asking
    # that reporter for a capture from a unit with PV wired directly to it
    # and an app reading to anchor it against. What is left in these three
    # blocks is still unidentified.
    #
    # `254/40 f22` looks like a pair of power limits in milliwatts (600000 and
    # 1200000) and is deliberately not mapped: both stayed exactly there while
    # the account limit was raised to 2500 W, while the output limit was set
    # to 2400 W, and while the discharge task ran at 1400 W. They are neither
    # the limits nor the task powers, so their meaning is unknown.
    #
    # `32/2 f1.7` and `f1.21` carry the same field numbers as the Delta 3 CMS
    # heartbeat, where that pair stays unmapped because its meaning was never
    # seen away from the default. On an ES22 both follow the app, so here they
    # are the SoC limits.
    (32, 2): {
        "1.7": ("max_charge_soc_pct", _TYPE_INT, 1),
        "1.21": ("min_discharge_soc_pct", _TYPE_INT, 1),
    },
    # Field numbers and key names match the (32, 50) block in
    # `stream_proto.py`: it is the same BMS heartbeat.
    _BMS_HEARTBEAT: {
        "7": ("_batt_voltage_mv", _TYPE_INT, 1),
        "8": ("_bms_current_ma", _TYPE_INT, 1),
        "9": ("batt_temp_c", _TYPE_INT, 1),
        "11": ("batt_design_cap_mah", _TYPE_INT, 1),
        "12": ("batt_remain_cap_mah", _TYPE_INT, 1),
        "13": ("batt_full_cap_mah", _TYPE_INT, 1),
        # Charge cycles, the `cycles` field of the BMS heartbeat the Delta 3
        # reads from the same message. It agrees with the lifetime charge
        # counter `50` over the full capacity `13`: 1,472,930 / 314,000 mAh =
        # 4.7 against 4 on an ES22, 14,166,121 / 100,000 = 141.7 against 141
        # on the Stream Ultra beside it. It holds still within a capture,
        # unlike `f38.1.3` and `f44.2`.
        "14": ("bms_cycles", _TYPE_INT, 1),
        "15": ("bms_soh_pct", _TYPE_INT, 1),
        "16": ("batt_max_cell_vol_mv", _TYPE_INT, 1),
        "17": ("batt_min_cell_vol_mv", _TYPE_INT, 1),
        "18": ("batt_max_cell_temp_c", _TYPE_INT, 1),
        "19": ("batt_min_cell_temp_c", _TYPE_INT, 1),
        "20": ("batt_max_mos_temp_c", _TYPE_INT, 1),
        # Not soc_precise_pct: this is the BMS pack SoC and runs about two
        # points above the system SoC the app shows (20.93 vs 18.63 in the
        # same second).
        "25": ("bms_soc_precise_pct", _TYPE_FLOAT, 1),
    },
}

# Paths whose absence inside a present `f12` decodes as zero.
#
# This is reading proto3, not inventing a value: an omitted scalar in a
# message that was sent is zero by definition, and none of 1024 observed
# `f12` subfields was ever an explicit zero. Without it an idle battery edge
# would keep reporting its last power forever. It applies only when the group
# is present; an absent `f12`, which is 116 of 355 pushes, means unchanged.
#
# `11.9` is filled for the same reason and needs one more step. It is the
# solar node total, and holding it out of the fill was how the solar entity
# was kept off units without PV. But the fill is also the only thing that
# turns an omitted scalar into a real zero, and nothing deletes a key that
# stops arriving, so on a unit with PV the reading held its last daylight
# value all night. It is filled here, and `solar_w` carries
# `accessory_needs_nonzero` in const.py so the entity still waits for a
# reading that is actually solar.
_ZERO_FILL_PATHS: dict[tuple[int, int], tuple[str, ...]] = {
    # `40.1.3` is deliberately absent here. It is the task's enabled flag, and
    # it used to be filled at frame level, back when a frame carried one task.
    # With `40.1` collected as repeated blocks the fill can no longer reach the
    # task it was written for: `_walk` marks the group seen before the
    # repeated-collect branch, so a frame-level entry would deposit
    # `_task_enabled_raw` in the output instead, and nothing pops it again. The
    # reading itself is unchanged and now runs per task, in
    # `_TASK_ZERO_FILL_PATHS`, where an absent flag inside a present task is
    # still what "disabled" looks like on the wire.
    (254, 39): (
        # `.9` also carries the night zero for the second solar node `.8`
        # inside `solar_w` (#596). The same holds for `12.14` against `12.1`
        # below.
        "11.9",
        # `.8` is filled as well because it also feeds the clamp's own energy
        # counter (`solar_clamp_w`, #596): proto3 drops the float 0 at night,
        # and unfilled the counter would keep adding the last daylight watts.
        # A unit with no solar clamp gets the same 0 W; the coordinator drops
        # it there until the unit has reported the clamp once.
        "11.8",
        # Issue #458: on the unit with a load on the socket all 6 frames that
        # carry `f11` carry `.7`, and the idle unit sends it in none of its 5.
        # Filled so the reading falls to 0 when the load is unplugged instead
        # of holding its last value; `ac_output_power_w` carries
        # `accessory_needs_nonzero` so the entity still waits for a load.
        "11.7",
        # `.1` is absent whenever no solar flows to the house, which is a
        # real zero like `.2`; unfilled, solar to home would hold its last
        # daylight reading through the night. `.3` needs no fill: Grid Export
        # Power treats an absent solar-to-grid edge as 0 W already.
        "12.1",
        "12.2",
        "12.4",
        "12.5",
        "12.6",
        "12.7",
        "12.15",
        # Issue #458: on the unit with a load on the socket every frame that
        # carries `f12` carries `.18` (14 of 16 frames; the other two carry no
        # `f12` at all). A unit with nothing on the socket omits it, and that
        # absence is a real zero, not an unknown.
        "12.18",
        # Issue #458: absent with nothing running from the battery on the
        # socket, which is a real zero for the same reason as `.18`.
        "12.19",
        # `50.1` is deliberately absent here for the reason `40.1.3` is: the
        # block is collected per entry, so its fill runs per entry, in
        # `_PV_ZERO_FILL_PATHS`.
    ),
}

# The same rule inside one `f50.1` entry, applied per entry, and checked
# against the entry's own total (PLAN-145). On the unit's own copy an absent
# string is an idle string: on every daylight entry on file that misses one
# (8 of 8 across two ES21 captures) the present strings sum to `.3` exactly,
# and the app showed 0 W for the missing one. On the copy a neighbour relays
# it is not always so: the linked pair's 07:36:38 frame carries entry 2 with
# `.3` = 239 and `.9`/`.10`/`.11` = 72 / 71 / 74, no `.12` at all, so the
# fourth string was producing about 22 W and simply left out of that frame.
# Filling it to 0 there would publish 0 W for a live string. The total is the
# discriminator: an absent string is filled to 0 only while the present ones
# account for `.3` within `_PV_TOTAL_SLACK_W`, the rounding the relayed copy
# carries (1 to 2 W on all 14 relayed entries with four strings, 0.0 on the
# own copy); otherwise the key stays out and the sensor keeps its reading.
#
# The entry arrives on every unit, with or without PV, so filling on it
# hands a PV-less ES22 five keys reading 0 W. That is what
# `accessory_needs_nonzero` on all five definitions is for: the keys exist,
# the entities do not, until a string has actually produced. Filling on the
# entry rather than on `.3` is what closes the night: at 22:15 and again at
# 00:27 the capture carries `f50.1` with neither `.3` nor a string in it, in
# a full get-all as well as in a delta, so keying the fill on `.3` would
# leave all five holding their last daylight reading until dawn. The same
# 00:25 and 04:14 night frames of the linked-pair capture carry neither `.3`
# nor a string on either serial and must still fill all five to 0.
_PV_ZERO_FILL_PATHS: tuple[str, ...] = (
    "50.1.3",
    "50.1.9",
    "50.1.10",
    "50.1.11",
    "50.1.12",
)
# How far `.3` may sit from the sum of the strings present before an absent
# string stops being read as idle. Measured on the relayed copy of a linked
# pair: 1 W or 2 W on every entry that carries all four (14 of 14), 22 W on
# the two entries that dropped a live string.
_PV_TOTAL_SLACK_W = 2.5
_PV_TOTAL_KEY = "pv_total_w"

# The same rule inside one task, applied per task rather than per frame: a
# container in one task says nothing about the next.
#
# `40.1.3` is the task's enabled flag, and disabling a task in the app made it
# disappear rather than read 0. The two power fields behave the same way and
# matter more. A charge task set to 0 W sends its `.8` container with the
# serial and the target SoC in it and no `.3.3` at all, seen between 19:52 and
# 19:55 on 2026-08-08 with the device sitting idle under exactly that task.
# Reading that as "no power reported" is what hid a parked charge task: the
# write path removes the opposite task only when its power is a known number,
# so an unseen task was never removed and every later write landed on top of
# it. The discharge side has been seen sending its zero explicitly, so there
# the fill is a no-op, because an explicit value wins over a `setdefault`.
#
# `40.1.8.1` is the charging source, and "Solar only" is its zero: the
# 2026-10-30 readback carried that task's `.8` container with no `.1` (#653).
_TASK_ZERO_FILL_PATHS: tuple[str, ...] = (
    "40.1.3",
    "40.1.8.1",
    "40.1.8.3.3",
    "40.1.9.1",
)

# Declared groups that can arrive more than once in one message, and the key
# each occurrence's raw bytes are collected under.
#
# Decoded flat, two tasks leave only the last: the frame of 2026-08-03 22:21:59
# carried an 1800 W charge task at 03:00-17:00 and a 1400 W discharge task at
# 18:00-02:00, and the parser reported the discharge task alone for the four
# minutes both stood. A task the parser cannot see is a task the write path
# never removes, and two whole-day tasks are the overlap this device answers by
# doing nothing at all.
#
# Collecting the bytes rather than splitting the decode inline also gives each
# task its own set of seen groups, which the kind rule below depends on.
#
# `50.1` repeats the same way on a linked pair: the master's frames carry one
# entry per unit, and decoded flat the last one wins. On the #401 frames that
# was the neighbour's, so unit 0166 published 0085's four strings and its
# total, and 0085, whose own connection carries the block empty, got none.
_TASK_LIST_PATH = "40"
_TASK_CHARGE_MEMBER_PATH = "40.1.8.3"
_REPEATED_GROUPS: dict[tuple[int, int], dict[str, str]] = {
    (254, 39): {
        "38.1": "_pack_blocks",
        _TASK_LIST_PATH: "_task_lists",
        "50.1": "_pv_blocks",
    },
}

# kind -> the container that carries that kind's power. What a task does is
# read from which container it carries, never from `40.1.2`.
#
# `40.1.2` does not say: on 2026-08-03 the app held a charge task numbered 1
# and a discharge task numbered 2, and on 2026-08-08 at 16:01 one app frame
# removed the charge task numbered 1 and added a discharge task numbered 1 in
# the same breath. Read as a kind, that second one filed an 800 W discharge
# task under charge, found no charge power in it and published no power at all,
# while the charge setpoint went on reporting a task that no longer existed.
# Across the captures `.2` reads 1 on 75 charge tasks and on 5 discharge ones.
#
# It is the container and not the watts inside it because a task at 0 W omits
# the watts: see `_TASK_ZERO_FILL_PATHS`.
_TASK_BLOCKS: tuple[tuple[str, str], ...] = (
    ("charge", "40.1.8"),
    ("discharge", "40.1.9"),
)

# Work mode as written and read back on config field 25. Values outside this
# table decode to None so an unknown mode can never reach an enum sensor as a
# raw integer.
_WORK_MODE = {
    0: "self_powered",
    1: "intelligent_plus",
    2: "custom",
}


def _compile(field_map: dict[str, tuple[str, str, float]]) -> dict[int, Any]:
    """Turn dotted paths into a nested lookup tree keyed by field number."""
    root: dict[int, Any] = {}
    for path, mapping in field_map.items():
        parts = [int(part) for part in path.split(".")]
        node = root
        for part in parts[:-1]:
            child = node.get(part)
            if not isinstance(child, dict):
                child = {}
                node[part] = child
            node = child
        node[parts[-1]] = mapping
    return root


_ES22_TREE: dict[tuple[int, int], dict[int, Any]] = {
    cmd: _compile(field_map) for cmd, field_map in _ES22_FIELD_MAP.items()
}


def _zero_fill_keys(
    cmd: tuple[int, int], paths: tuple[str, ...]
) -> dict[str, tuple[tuple[str, Any], ...]]:
    """group path -> (sensor key, zero value) for every filled path under it.

    The zero keeps the field's own type: an int field filled with 0.0 would
    read as a float everywhere downstream.
    """
    return {
        group: tuple(
            (
                _ES22_FIELD_MAP[cmd][path][0],
                0 if _ES22_FIELD_MAP[cmd][path][1] == _TYPE_INT else 0.0,
            )
            for path in paths
            if path.rsplit(".", 1)[0] == group
        )
        for group in {path.rsplit(".", 1)[0] for path in paths}
    }


_ZERO_FILL_KEYS: dict[tuple[int, int], dict[str, tuple[tuple[str, Any], ...]]] = {
    cmd: _zero_fill_keys(cmd, paths) for cmd, paths in _ZERO_FILL_PATHS.items()
}
_TASK_ZERO_FILL_KEYS = _zero_fill_keys((254, 39), _TASK_ZERO_FILL_PATHS)

# The subtree one task block is decoded against, and the prefix its paths keep,
# so a path inside a task reads the same here as in the field map. Navigated
# out of the compiled tree rather than compiled again, so it cannot drift.
_TASK_TREE: dict[int, Any] = _ES22_TREE[(254, 39)][40][1]
_TASK_PREFIX = "40.1."

_PACK_TREE: dict[int, Any] = _ES22_TREE[_CMD_TELEMETRY][38][1]
_PACK_PREFIX = "38.1."

# The same for one `f50.1` entry.
_PV_ZERO_FILL_KEYS = _zero_fill_keys((254, 39), _PV_ZERO_FILL_PATHS)
_PV_TREE: dict[int, Any] = _ES22_TREE[(254, 39)][50][1]
_PV_PREFIX = "50.1."
# The serial inside one entry, read off the raw bytes as `f54.1.1` is: the
# field map holds numbers, and a string has no scale.
_PV_SERIAL_FIELD = 1
# `f50.1.2`, a float: the state of charge of the unit the entry belongs to.
# Read beside the serial rather than through the tree so it stays out of the
# published keys.
_PV_SOC_FIELD = 2


def _read_varint(mv: memoryview, pos: int) -> tuple[int, int]:
    """Decode one protobuf varint from ``mv`` starting at ``pos``.

    Raises ``ValueError`` on an oversized (>64-bit) varint and ``IndexError``
    on truncated input; both are caught by the outer parse guard.
    """
    shift = 0
    value = 0
    while True:
        byte = mv[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, pos
        shift += 7
        if shift > 63:
            raise ValueError("oversized varint")


def _decode_scalar(wire_type: int, raw: bytes, scalar_type: str) -> float | int | None:
    """Decode one scalar field value, or None if the wire type cannot hold one."""
    if wire_type == 0:
        value = 0
        shift = 0
        for byte in raw:
            value |= (byte & 0x7F) << shift
            shift += 7
        # Protobuf stores a negative varint as its 64-bit two's complement
        # (e.g. the signed BMS current below zero).
        if value >= 1 << 63:
            value -= 1 << 64
        return float(value) if scalar_type == _TYPE_FLOAT else int(value)

    if wire_type == 5:
        if len(raw) != 4:
            return None
        fval = struct.unpack("<f", raw)[0]
        if scalar_type == _TYPE_FLOAT:
            return fval
        # inf and NaN have no integer: skip the field instead of raising
        # OverflowError/ValueError and losing the whole message with it.
        return int(round(fval)) if isfinite(fval) else None

    if wire_type == 1:
        if len(raw) != 8:
            return None
        dval = struct.unpack("<d", raw)[0]
        if scalar_type == _TYPE_FLOAT:
            return dval
        return int(round(dval)) if isfinite(dval) else None

    if wire_type == 2 and scalar_type == _TYPE_PACKED:
        if not raw:
            return None
        try:
            value, pos = _read_varint(memoryview(raw), 0)
        except (IndexError, ValueError):
            return None
        return value if pos == len(raw) else None

    return None


def _read_field(mv: memoryview, pos: int, wire_type: int) -> tuple[bytes, int]:
    """Return the raw bytes of one field and the position just past it."""
    if wire_type == 0:
        start = pos
        _, pos = _read_varint(mv, pos)
        return mv[start:pos].tobytes(), pos
    if wire_type == 1:
        return _take(mv, pos, 8)
    if wire_type == 2:
        length, pos = _read_varint(mv, pos)
        return _take(mv, pos, length)
    if wire_type == 5:
        return _take(mv, pos, 4)
    raise ValueError(f"unsupported wire type {wire_type}")


def _take(mv: memoryview, pos: int, length: int) -> tuple[bytes, int]:
    """Return ``length`` bytes at ``pos``, or raise IndexError if fewer remain.

    A slice past the end would hand back a shorter value as if it were whole:
    a name cut short, a float32 of two bytes. The outer parse guard treats the
    IndexError as "this payload is not valid protobuf".
    """
    end = pos + length
    if end > len(mv):
        raise IndexError("truncated field")
    return mv[pos:end].tobytes(), end


def _walk(
    payload: bytes,
    node: dict[int, Any],
    result: dict[str, Any],
    seen_groups: set[str],
    prefix: str = "",
    repeated: dict[str, str] | None = None,
) -> None:
    """Decode the declared paths of ``payload`` into ``result``.

    Undeclared fields are skipped by length and never entered, so a string
    or a packed array cannot be mistaken for a submessage.

    A group named in ``repeated`` is collected as raw bytes rather than
    decoded here. One flat result can only hold the last occurrence of a
    path, and one shared set of seen groups cannot say which occurrence
    carried which container, so a group that repeats is decoded one
    occurrence at a time by the caller.
    """
    repeated = repeated or {}
    mv = memoryview(payload)
    pos = 0
    while pos < len(mv):
        tag, pos = _read_varint(mv, pos)
        field_num = tag >> 3
        wire_type = tag & 0x07
        raw, pos = _read_field(mv, pos, wire_type)

        child = node.get(field_num)
        if child is None:
            continue

        if isinstance(child, dict):
            path = f"{prefix}{field_num}"
            collect = repeated.get(path)
            if wire_type != 2:
                # Keep invalid schedule occurrences so a partial list or
                # membership cannot look complete to a write consumer.
                if collect is not None and path in (
                    _TASK_LIST_PATH,
                    _TASK_CHARGE_MEMBER_PATH,
                ):
                    result.setdefault(collect, []).append(None)
                continue
            seen_groups.add(path)
            if collect is not None:
                result.setdefault(collect, []).append(raw)
                continue
            _walk(raw, child, result, seen_groups, f"{path}.", repeated)
            continue

        sensor_key, scalar_type, scale = child
        if sensor_key == "_task_charge_source_raw":
            # Only an omitted source means Solar only. Keep an invalid
            # occurrence unknown even if another copy decodes as a varint.
            if wire_type != 0:
                result[sensor_key] = None
            if result.get(sensor_key, 0) is None:
                continue
        value = _decode_scalar(wire_type, raw, scalar_type)
        if value is None:
            continue
        result[sensor_key] = value * scale if scale != 1 else value


def _decode_charge_member(block: bytes) -> ChargeTaskMember | None:
    """Decode one charge member without borrowing values from its neighbours."""
    serial = None
    soc = None
    power = 0  # The device omits this field at 0 W.
    seen = set()
    for field, wire_type, value in _iter_fields(block):
        if field not in (1, 2, 3):
            continue
        if field in seen or wire_type != (2 if field == 1 else 0):
            return None
        seen.add(field)
        if field == 1:
            serial = _serial_text(value)
        elif field == 2:
            soc, _ = _read_varint(memoryview(value), 0)
        else:
            power, _ = _read_varint(memoryview(value), 0)
    if serial is None or soc is None or not 0 <= soc <= 100:
        return None
    if not 0 <= power <= MAX_TASK_POWER_W:
        return None
    return ChargeTaskMember(serial, soc, power)


def _decode_task(block: bytes, device_sn: str | None) -> dict[str, Any]:
    """Decode one `40.1` task block on its own.

    Its own result and its own set of seen groups: a power container in one
    task says nothing about the next, and sharing either is what made a frame
    carrying two tasks report one. The prefix is kept so the paths read the
    same as everywhere else in this file.

    The seen set starts holding `40.1` because that block is what is being
    decoded, which is what lets the enabled flag fill.

    A block that will not decode costs its own task and no more, the same way
    a bad header does not take the rest of a bundle with it.
    """
    task: dict[str, Any] = {}
    seen: set[str] = {"40.1"}
    try:
        _walk(
            block,
            _TASK_TREE,
            task,
            seen,
            _TASK_PREFIX,
            repeated={_TASK_CHARGE_MEMBER_PATH: "_charge_blocks"},
        )
        occurrences = task.pop("_charge_blocks", [])
        blocks = [raw for raw in occurrences if raw is not None]
        if "40.1.8" in seen and (not blocks or len(blocks) != len(occurrences)):
            task["_charge_members"] = ()
        if len(blocks) == 1:
            _walk(
                blocks[0], _TASK_TREE[8][3], task, seen, f"{_TASK_CHARGE_MEMBER_PATH}."
            )
            member = _decode_charge_member(blocks[0])
            member_serial = (
                member.serial
                if member is not None
                else next(
                    (
                        _serial_text(raw)
                        for field, wire_type, raw in _iter_fields(blocks[0])
                        if (field, wire_type) == (1, 2)
                    ),
                    None,
                )
            )
            if member is None:
                task["_charge_members"] = ()
            elif device_sn is not None and "_charge_members" not in task:
                # The complete block identifies a replacement even if the
                # report reaches a unit that was removed from the task.
                task["_charge_member"] = member
            if device_sn is not None and member_serial not in (None, device_sn):
                # This task names another unit. A local write must never
                # replace that unit's block with ours.
                task["_charge_members"] = ()
                task.pop("_task_charge_soc_target", None)
                task.pop("_task_charge_power_w", None)
                seen.discard(_TASK_CHARGE_MEMBER_PATH)
        elif len(blocks) > 1:
            members = tuple(_decode_charge_member(raw) for raw in blocks)
            valid_members = tuple(member for member in members if member is not None)
            task["_charge_members"] = ()
            if len({member.serial for member in valid_members}) == len(occurrences):
                task["_charge_members"] = valid_members
                own = next(
                    (member for member in valid_members if member.serial == device_sn),
                    None,
                )
                if own is not None:
                    task["_task_charge_soc_target"] = own.soc_target
                    task["_task_charge_power_w"] = own.power_w
            # A grouped task without a matching member has no local setpoint.
            seen.discard(_TASK_CHARGE_MEMBER_PATH)
    except (IndexError, ValueError):
        return {}
    for group, defaults in _TASK_ZERO_FILL_KEYS.items():
        if group not in seen:
            continue
        for key, zero in defaults:
            task.setdefault(key, zero)
    task["_task_kinds"] = tuple(kind for kind, group in _TASK_BLOCKS if group in seen)
    return task


def _decode_pv_entry(block: bytes) -> tuple[str | None, dict[str, Any]]:
    """Decode one `50.1` entry on its own: (unit serial, its five PV keys).

    Its own result and its own fill, for the reason `_decode_task` gives: a
    string present in one unit's entry says nothing about the other's, and
    an entry that arrives without strings is that unit reporting none. The
    serial is read the way `_read_unit_entries` reads it from `f54`, and an
    entry without one returns ``None`` for it - the coordinator cannot claim
    such an entry, and it is not published.

    An absent string is filled to 0 when the entry carries nothing at all
    (the night shape) or when the strings present account for the total
    within `_PV_TOTAL_SLACK_W` - the unit's own copy omits an idle string and
    its total says so exactly. When they do not, the missing string was
    producing and left out of this frame (the relayed 07:36:38 entry: 217 W
    present against 239 stated), and its key stays out so the sensor keeps
    its last reading rather than showing 0 W (PLAN-145).

    A block that will not decode costs its own entry and no more.
    """
    entry: dict[str, Any] = {}
    seen: set[str] = {"50.1"}
    try:
        _walk(block, _PV_TREE, entry, seen, _PV_PREFIX)
    except (IndexError, ValueError):
        return None, {}
    serial = None
    for num, wire, value in _iter_fields(block):
        if num == _PV_SERIAL_FIELD and wire == 2:
            serial = _serial_text(value)
        elif num == _PV_SOC_FIELD and wire == 5:
            entry[UNIT_PV_ENTRY_SOC_KEY] = _decode_scalar(5, value, _TYPE_FLOAT)
    for _group, defaults in _PV_ZERO_FILL_KEYS.items():
        present = [key for key, _zero in defaults if key in entry]
        if present and not _pv_total_accounts_for(entry, defaults):
            continue
        for key, zero in defaults:
            entry.setdefault(key, zero)
    # The AC power is filled on its own rather than with the strings above,
    # whose fill is checked against their total. An entry without `.7` is a
    # unit moving nothing through its grid connection (the `{.5}`-only idle
    # entries on file), so it reads 0 W.
    entry.setdefault("ac_grid_connection_power_w", 0.0)
    return serial, entry


def _pv_total_accounts_for(
    entry: dict[str, Any], defaults: tuple[tuple[str, Any], ...]
) -> bool:
    """Whether the strings in `entry` add up to its total, within the slack.

    Without a total nothing can vouch for an absent string, so the answer is
    no; with one, the present strings are summed and compared.
    """
    total = entry.get(_PV_TOTAL_KEY)
    if not isinstance(total, (int, float)):
        return False
    strings = sum(
        float(entry[key])
        for key, _zero in defaults
        if key in entry and key != _PV_TOTAL_KEY
    )
    return abs(float(total) - strings) <= _PV_TOTAL_SLACK_W


# Every key one task list readback can produce, in the order the two kinds are
# built below, so an empty task list can clear all of them.
_TASK_KEYS: tuple[str, ...] = (
    "scheduled_charge_power_w",
    "scheduled_charge_soc_target",
    "scheduled_charge_enabled",
    "scheduled_charge_start_min",
    "scheduled_charge_end_min",
    "scheduled_charge_task_slot",
    "scheduled_charge_time_mode",
    "scheduled_charge_time_param",
    "scheduled_discharge_power_w",
    "scheduled_discharge_enabled",
    "scheduled_discharge_start_min",
    "scheduled_discharge_end_min",
    "scheduled_discharge_task_slot",
    "scheduled_discharge_time_mode",
    "scheduled_discharge_time_param",
)

# What the list holds, written whenever a list arrives. Never cleared to None:
# an arrived list always knows how many tasks it carries, and the write path
# refuses to act until it has seen one (#653).
_TASK_COUNT_KEYS: tuple[str, ...] = (
    "scheduled_charge_task_count",
    "scheduled_charge_settable_count",
    "scheduled_discharge_task_count",
    "scheduled_discharge_settable_count",
    "scheduled_task_slot_max",
)

# The key of the one published task list: every task of the unit with its
# on/off state, as read back from the device (#681).
TASK_LIST_KEY = "scheduled_tasks"

# What a write has to send back unchanged when it switches one task on or off,
# per slot, from the same list as `scheduled_tasks` (#681). No entity reads it,
# and it stays out of the list entries so the task list sensor is unchanged.
TASK_ECHO_KEY = "scheduled_task_echo"
TASK_REPLY_SEQ_KEY = "_stream_task_reply_seq"

# Charging source on `40.1.8.1`: 1 charges from solar and grid at a set power,
# 0 is "Solar only" and carries no power in the app.
TASK_CHARGE_SOURCE_GRID = 1


def _task_is_settable(task: dict[str, Any], kind: str) -> bool:
    """Whether a power write may change this task.

    A discharge task always carries a power. A charge task carries one only
    when it charges from solar and grid; "Solar only" has no power in the app,
    and writing one into it changes its source as well (#653).
    """
    if kind != "charge":
        return True
    return task.get("_task_charge_source_raw") == TASK_CHARGE_SOURCE_GRID


def _minutes_text(minutes: int) -> str:
    """Minutes since midnight as "HH:MM"."""
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _task_entry(task: dict[str, Any], kind: str) -> dict[str, Any]:
    """One decoded task as the entry of the published `scheduled_tasks` list.

    A "Solar only" charge task carries no power in the app: its 0 is a zero
    fill, not a setting, so `power_w` is None there. `source` and `soc_target`
    exist for charge tasks only. The repeat setting is not decoded (#681).
    """
    enabled_raw = task.get("_task_enabled_raw")
    slot = task.get("_task_slot_raw")
    window_raw = task.get("_task_window_raw")
    entry: dict[str, Any] = {
        "slot": slot if isinstance(slot, int) else None,
        "kind": kind,
        "enabled": bool(enabled_raw) if isinstance(enabled_raw, int) else None,
        "start": None,
        "end": None,
    }
    if isinstance(window_raw, int):
        # One varint: start in the low 16 bits, end in the high 16, both
        # minutes since midnight.
        entry["start"] = _minutes_text(window_raw & 0xFFFF)
        entry["end"] = _minutes_text((window_raw >> 16) & 0xFFFF)
    power = task.get(f"_task_{kind}_power_w")
    if kind == "charge":
        grid = _task_is_settable(task, kind)
        source = None
        if task.get("_task_charge_source_raw") is not None:
            source = "grid" if grid else "solar_only"
        entry["source"] = source
        entry["power_w"] = power if grid and isinstance(power, int) else None
        soc_target = task.get("_task_charge_soc_target")
        entry["soc_target"] = soc_target if isinstance(soc_target, int) else None
    else:
        entry["power_w"] = power if isinstance(power, int) else None
    return entry


def _task_echo(task: dict[str, Any]) -> dict[str, Any]:
    """The raw fields a task's on/off write sends back as the device holds them.

    The device omits zeros: an absent repeat parameter is 0. The charging
    source is zero filled with its container (`_TASK_ZERO_FILL_PATHS`), so a
    "Solar only" charge task reads 0, which is what the app wrote for task 2
    on #681 and its acknowledgement left out; a discharge task has none. An
    absent repeat stays None: the app reads it as weekly, whose parameter is
    not decoded.
    """
    time_mode = task.get("_task_time_mode_raw")
    time_param = task.get("_task_time_param_raw")
    window_raw = task.get("_task_window_raw")
    echo = {
        "time_mode": time_mode if isinstance(time_mode, int) else None,
        "time_param": time_param if isinstance(time_param, int) else 0,
        "start_min": window_raw & 0xFFFF if isinstance(window_raw, int) else None,
        "end_min": (window_raw >> 16) & 0xFFFF if isinstance(window_raw, int) else None,
        "charge_source": task.get("_task_charge_source_raw"),
    }
    if "_charge_members" in task:
        echo["charge_members"] = task["_charge_members"]
    if "_charge_member" in task:
        echo["charge_member"] = task["_charge_member"]
    return echo


def _task_blocks(task_lists: list[bytes | None]) -> list[bytes] | None:
    """Return all task blocks, or None if the reported list is unreadable."""
    blocks: list[bytes] = []
    for raw in task_lists:
        if raw is None:
            return None
        if not raw:
            continue
        try:
            entries = [
                (wire_type, value)
                for field, wire_type, value in _iter_fields(raw)
                if field == 1
            ]
        except (IndexError, ValueError):
            return None
        if not entries or any(wire_type != 2 for wire_type, _ in entries):
            return None
        blocks.extend(value for _, value in entries)
    return blocks


def _finalize_task(result: dict[str, Any], device_sn: str | None) -> None:
    """Turn one task list readback into the keys the control side writes back.

    `f40` is the device's task list and each `40.1` inside it is one task. The
    blocks are decoded one at a time because two flattened into one result
    leave only the last, and because the containers inside them are how a
    task's kind is read.

    That kind comes from which power container the task carries, never from
    `40.1.2`. See `_TASK_BLOCKS` for what `.2` turned out to be.

    The setpoint keys describe one task: the only *settable* task of its kind
    (`_task_is_settable`). The write path changes exactly that task in place,
    so reading any other one would show a value the next write does not touch.
    That is what #653 showed: with a grid charge task and a "Solar only" one,
    the last in the list was read (0 W) and then overwritten. With no settable
    task, or several, the setpoint keys are cleared and the counts say why, so
    the write path can refuse rather than pick one.

    A task at 0 W omits its watts and sends the container alone, so the
    container is also what the zero fill keys off.

    Each kind gets its own keys and the coordinator's own merge keeps them
    across the frames that carry no `f40` at all, which is most of them. That
    merge is why every key is written whenever a list arrives: deleting a task
    in the app stops the readback rather than zeroing it, so the setpoint
    entities would otherwise keep reporting a task the device no longer has.

    The start, end, enabled and slot keys have no entity. The write path reads
    them back into the task it updates, so a power write keeps the owner's
    window and on/off state.
    """
    task_lists = result.pop("_task_lists", None)
    if task_lists is None:
        # No `f40` in this frame. Most `254/39` frames are deltas that carry
        # none even while tasks stand, so absence says nothing at all and the
        # coordinator merge keeps whatever the setpoints held.
        return

    blocks = _task_blocks(task_lists)
    tasks = [_decode_task(block, device_sn) for block in blocks or ()]
    # A block that does not decode, or that carries neither power container,
    # leaves the frame unable to say what the list holds. No setpoint is
    # published or cleared from it: one corrupt block would otherwise wipe a
    # live task's setpoint. The counts and the task list are withdrawn instead,
    # because the merged ones from the last good list may no longer be true,
    # and a write acting on them could add a task next to one it cannot see.
    # Writes then refuse as "not ready" until a list decodes in full.
    if blocks is None or any(not task.get("_task_kinds") for task in tasks):
        for key in _TASK_COUNT_KEYS:
            result[key] = None
        result[TASK_LIST_KEY] = None
        result[TASK_ECHO_KEY] = None
        return

    slots = [
        slot for task in tasks if isinstance(slot := task.get("_task_slot_raw"), int)
    ]
    # The next task this integration adds takes the number after the highest
    # one in use, the way the app numbered its own add on 2026-10-30.
    result["scheduled_task_slot_max"] = max(slots, default=0)

    # The one published list. Every setpoint key below is read from its
    # entries, so the display and the write path cannot disagree about a task.
    paired = [
        (_task_entry(task, kind), task)
        for task in tasks
        for kind, _group in _TASK_BLOCKS
        if kind in task["_task_kinds"]
    ]
    result[TASK_LIST_KEY] = [entry for entry, _task in paired]
    result[TASK_ECHO_KEY] = {
        slot: _task_echo(task)
        for task in tasks
        if isinstance(slot := task.get("_task_slot_raw"), int)
    }

    for kind, _group in _TASK_BLOCKS:
        prefix = f"scheduled_{kind}_"
        for key in _TASK_KEYS:
            if key.startswith(prefix):
                result[key] = None
        of_kind = [(entry, task) for entry, task in paired if entry["kind"] == kind]
        settable = [
            (entry, task)
            for entry, task in of_kind
            if kind != "charge" or entry["source"] == "grid"
        ]
        result[f"{prefix}task_count"] = len(of_kind)
        result[f"{prefix}settable_count"] = len(settable)
        if len(settable) != 1:
            if len(settable) > 1:
                _LOGGER.debug(
                    "ES22 task list carries %d settable %s tasks, no setpoint reported",
                    len(settable),
                    kind,
                )
            continue
        entry, task = settable[0]
        if isinstance(entry["power_w"], int):
            result[f"{prefix}power_w"] = entry["power_w"]
        if kind == "charge" and isinstance(entry["soc_target"], int):
            result["scheduled_charge_soc_target"] = entry["soc_target"]
        if isinstance(entry["slot"], int):
            result[f"{prefix}task_slot"] = entry["slot"]
        if isinstance(entry["enabled"], bool):
            result[f"{prefix}enabled"] = entry["enabled"]
        # The repeat and its parameter have no entry key: they are only
        # carried back unchanged by an update.
        for suffix in ("time_mode", "time_param"):
            raw = task.get(f"_task_{suffix}_raw")
            if isinstance(raw, int):
                result[f"{prefix}{suffix}"] = raw
        window_raw = task.get("_task_window_raw")
        if isinstance(window_raw, int):
            # The raw minutes, not the entry's "HH:MM" text: a write sends
            # back exactly what the device reported.
            result[f"{prefix}start_min"] = window_raw & 0xFFFF
            result[f"{prefix}end_min"] = (window_raw >> 16) & 0xFFFF


def _finalize(parsed: dict[str, Any], device_sn: str | None) -> dict[str, Any]:
    """Normalize units and derive the convenience values entities read."""
    result = dict(parsed)

    for key, value in list(result.items()):
        if (
            isinstance(value, float)
            and isfinite(value)
            and abs(value) < _FLOAT_ZERO_EPS
        ):
            result[key] = 0.0

    work_mode_raw = result.pop("_work_mode_raw", None)
    if isinstance(work_mode_raw, int):
        result["work_mode"] = _WORK_MODE.get(work_mode_raw)

    backup_raw = result.pop("_backup_reserve_enabled_raw", None)
    if isinstance(backup_raw, int):
        result["backup_reserve_enabled"] = bool(backup_raw)

    socket_raw = result.pop("_backup_socket_enabled_raw", None)
    if isinstance(socket_raw, int):
        result["backup_socket_enabled"] = bool(socket_raw)

    batt_voltage_mv = result.pop("_batt_voltage_mv", None)
    if isinstance(batt_voltage_mv, (int, float)):
        result["batt_voltage_v"] = float(batt_voltage_mv) / 1000.0

    bms_current_ma = result.pop("_bms_current_ma", None)
    if isinstance(bms_current_ma, (int, float)):
        result["bms_current_a"] = float(bms_current_ma) / 1000.0

    # The meter block is the only signed grid reading this device sends, so
    # a unit with no meter linked reports no grid value at all.
    meter_net = result.pop("_meter_net_w", None)
    if isinstance(meter_net, (int, float)):
        result["grid_w"] = float(meter_net)

    # Import and export come from the flow edges, not the meter, so both are
    # structurally non-negative as the Energy Dashboard needs. Zero-fill puts
    # the grid edges in together, so one of them can stand in for "the
    # group was seen".
    batt_to_grid = result.pop("_batt_to_grid_w", None)
    grid_to_batt = result.pop("_grid_to_batt_w", None)
    grid_to_socket = result.pop("_grid_to_socket_w", None)
    batt_to_socket = result.pop("_batt_to_socket_w", None)
    mppt_to_batt = result.pop("_mppt_to_batt_w", None)
    mppt_to_grid = result.pop("_mppt_to_grid_w", None)
    solar_to_grid = result.pop("_solar_to_grid_w", None)
    solar_to_batt = result.pop("_solar_to_batt_w", None)
    solar_2_to_batt = result.pop("_solar_2_to_batt_w", None)
    solar_2_to_grid = result.pop("_solar_2_to_grid_w", None)

    # Issue #596: the second solar node and its edge to home are added to
    # the readings `f11.9` and `f12.1` already give. Those two are
    # zero-filled with their group, so the sum exists whenever the group was
    # seen, and an absent `.8` or `.14` simply adds nothing.
    solar_node_2 = result.pop("_solar_node_2_w", None)
    if isinstance(solar_node_2, (int, float)) and isinstance(
        result.get("solar_w"), (int, float)
    ):
        result["solar_w"] = float(result["solar_w"]) + float(solar_node_2)
    # The clamp node on its own is the measured figure, so it is the one the
    # Third-Party Solar Energy counter integrates; `solar_w` is never
    # integrated on this device.
    if isinstance(solar_node_2, (int, float)):
        result[SOLAR_CLAMP_POWER_KEY] = float(solar_node_2)
    solar_2_to_home = result.pop("_solar_2_to_home_w", None)
    if isinstance(solar_2_to_home, (int, float)) and isinstance(
        result.get("home_from_solar_w"), (int, float)
    ):
        result["home_from_solar_w"] = float(result["home_from_solar_w"]) + float(
            solar_2_to_home
        )

    home_from_grid = result.get("home_from_grid_w")
    home_from_batt = result.get("home_from_batt_w")

    # The AC socket is the third consumer of grid power next to home and
    # battery (#458). Zero-fill puts it in with the other edges whenever `f12`
    # is present, so a number here means the group was seen.
    if (
        isinstance(grid_to_batt, (int, float))
        and isinstance(grid_to_socket, (int, float))
        and isinstance(home_from_grid, (int, float))
    ):
        result["grid_import_power_w"] = (
            float(home_from_grid) + float(grid_to_batt) + float(grid_to_socket)
        )
    if isinstance(batt_to_grid, (int, float)):
        # A solar-to-grid edge only exists on a unit with PV attached; its
        # absence here means no such contribution, not an unknown one.
        extra = sum(
            float(edge)
            for edge in (solar_to_grid, solar_2_to_grid, mppt_to_grid)
            if isinstance(edge, (int, float))
        )
        result["grid_export_power_w"] = float(batt_to_grid) + extra

    # Signed battery power, positive is charge. All three zero-filled edges
    # being numbers means this frame carried `f12`; an absent group leaves
    # `batt_w` out so the coordinator keeps the last value.
    if (
        # Written as three isinstance checks rather than all(...) over a
        # generator - mypy cannot narrow the individual variables through
        # all(), which is what left float(home_from_batt) and
        # float(batt_to_grid) below unproven to the checker despite this
        # guard already covering them at runtime.
        isinstance(home_from_batt, (int, float))
        and isinstance(batt_to_grid, (int, float))
        and isinstance(grid_to_batt, (int, float))
    ):
        # `f12.9` is the solar-to-battery edge and belongs in this sum. It is
        # absent from the fixtures only because the unit they came from has no
        # PV wired to the EcoFlow; on issue #177 it is confirmed three times on
        # a unit that has: 1552 against `f11.4` = 3104 halved, 1482, and the
        # 12:19 frame reading 46 while the battery took 47 W out of 2.86 kW of
        # solar, where the opposite assignment would have required 2860.
        # Leaving it out costs a PV owner the whole solar charge: battery power
        # would read zero while the pack fills.
        into = float(grid_to_batt)
        result["batt_charge_from_grid_w"] = float(grid_to_batt)
        if isinstance(solar_to_batt, (int, float)):
            into += float(solar_to_batt)
        if isinstance(solar_2_to_batt, (int, float)):
            into += float(solar_2_to_batt)
        # `f12.2` is the same edge for the unit's own strings, and it is zero
        # on a unit that has none, so adding it costs the ES22 nothing.
        if isinstance(mppt_to_batt, (int, float)):
            into += float(mppt_to_batt)
        out = float(home_from_batt) + float(batt_to_grid)
        # The AC socket is a battery consumer too (#458): left out, a socket
        # that runs from the battery reads as an idle battery.
        if isinstance(batt_to_socket, (int, float)):
            out += float(batt_to_socket)
        result["batt_w"] = into - out

    _finalize_task(result, device_sn)

    batt_w = result.get("batt_w")
    if isinstance(batt_w, (int, float)):
        result["batt_charge_power_w"] = float(batt_w) if batt_w > 0 else 0.0
        result["batt_discharge_power_w"] = abs(float(batt_w)) if batt_w < 0 else 0.0
        # batt_charge_discharge_state is intentionally NOT set here: the
        # coordinator pops any parser-provided value and derives the state
        # from a hysteresis window over batt_w.

    _sign_unit_entries(result)
    return result


def _sign_unit_entries(result: dict[str, Any]) -> None:
    """Give each per-unit `f54` magnitude the direction this message proves.

    `f54.1.4` carries no sign, so the direction has to come from the same
    message, from one of two places:

    - the signed `f50.1.4` of the same serial. Only a polled reply carries
      it; the pushes in between carry `f54` alone. `f50.1.4` latches at
      rest, which is harmless because `f54` itself reaches 0 and a 0 needs
      no sign.
    - the system battery power, when this is the only unit moving power:
      the system is then this unit.

    Anything else is set to None, which the coordinator reads as "not proven
    by this message" and keeps the unit's last reading. Carrying a direction
    over from an earlier message was tried and is wrong after every change of
    direction: the pushes that carry no proof then show the old sign until
    the next proof, and both kWh counters run at once, which cannot be
    corrected afterwards. Deriving the sign from the system was wrong too
    whenever two units moved power: a charging Ultra read as discharging
    while the AC 5000 beside it discharged more.
    """
    magnitudes = result.pop(UNIT_POWER_BY_SN_KEY, None)
    directions = result.pop(_UNIT_DIRECTION_BY_SN_KEY, None) or {}
    if not magnitudes:
        return
    alone = sum(1 for watts in magnitudes.values() if watts) == 1
    signed: dict[str, float | None] = {}
    for serial, watts in magnitudes.items():
        direction = directions.get(serial)
        if not direction and alone:
            direction = result.get("batt_w")
        if watts == 0:
            signed[serial] = 0.0
        elif isinstance(direction, (int, float)) and direction:
            signed[serial] = abs(watts) if direction > 0 else -abs(watts)
        else:
            signed[serial] = None
    result[UNIT_POWER_BY_SN_KEY] = signed


def _iter_fields(payload: bytes) -> list[tuple[int, int, bytes]]:
    """Return one entry per top-level field: (number, wire type, raw bytes).

    Repeats are kept. `_walk` cannot be used for the per-unit block because
    it writes each declared path into one dict key, so a repeated block
    would leave only whichever entry came last.
    """
    fields: list[tuple[int, int, bytes]] = []
    mv = memoryview(payload)
    pos = 0
    while pos < len(mv):
        tag, pos = _read_varint(mv, pos)
        wire_type = tag & 0x07
        raw, pos = _read_field(mv, pos, wire_type)
        fields.append((tag >> 3, wire_type, raw))
    return fields


def _bms_pack_num(fields: list[tuple[int, int, bytes]]) -> int:
    """Read the pack number, defaulting to the own pack when it is absent."""
    for number, wire_type, raw in reversed(fields):
        if number == _BMS_PACK_NUM_FIELD and wire_type == 0:
            value = _decode_scalar(0, raw, _TYPE_INT)
            return value if isinstance(value, int) else 0
    return 0


def _read_expansion_heartbeat(
    fields: list[tuple[int, int, bytes]], num: int
) -> dict[str, int]:
    if not 1 <= num <= _MAX_EXPANSION_PACK:
        return {}
    for number, wire_type, raw in reversed(fields):
        if number == _EXPANSION_TEMP_FIELD and wire_type == 0:
            value = _decode_scalar(0, raw, _TYPE_INT)
            if isinstance(value, int):
                return {f"expansion_batt_{num}_temp_c": value}
    return {}


def _serial_text(value: bytes) -> str | None:
    """The unit serial a per-unit entry is stamped with, or None.

    A serial is upper-case alphanumeric ASCII and nothing else; a diagnostics
    export masks it to a run of X of the same length, which still passes,
    so a masked fixture keeps its entries apart by length alone.
    """
    text = value.decode("ascii", "ignore")
    if len(text) == len(value) and text.isalnum() and text.isupper():
        return text
    return None


def _read_unit_entries(payload: bytes) -> dict[str, float]:
    """Return battery power in watts per unit serial, from the `f54` block.

    Linked STREAM units report one entry per unit here, each stamped with
    that unit's serial. On a single-unit installation the block holds one
    entry whose value is the system reading, which is what all three ES22
    captures from single-unit accounts show.

    `f54.1.4` is in half-watts, the same scale as the system field `11.4`,
    and the two agree: across the six frames of the two-unit capture the
    entries sum to that field within 34 W, and the `f54.1.2` states of
    charge average to `11.5` exactly. `f50.1` mirrors both as floats and is
    not read here, for the reason the field map already gives - that block
    stops being sent when a unit idles and latches at its last active
    value, while `f54` was observed going to 0 and staying there.

    An entry is taken only when it carries both a serial-shaped string and
    a power value. A frame that omits the power leaves the previous reading
    standing, which is how every incremental field in this container works.
    """
    entries: dict[str, float] = {}
    for number, wire_type, raw in _iter_fields(payload):
        if number != _UNIT_BLOCK_FIELD or wire_type != 2:
            continue
        for entry_num, entry_wire, entry_raw in _iter_fields(raw):
            if entry_num != _UNIT_ENTRY_FIELD or entry_wire != 2:
                continue
            serial: str | None = None
            power: int | None = None
            for num, wire, value in _iter_fields(entry_raw):
                if num == _UNIT_SERIAL_FIELD and wire == 2:
                    serial = _serial_text(value)
                elif num == _UNIT_POWER_FIELD and wire == 0:
                    decoded = _decode_scalar(0, value, _TYPE_INT)
                    if isinstance(decoded, int):
                        power = decoded
            if serial and power is not None:
                entries[serial] = float(power) * _UNIT_POWER_SCALE
    return entries


def _read_unit_directions(payload: bytes) -> dict[str, float]:
    """Return the signed `f50.1.4` battery power per unit serial.

    Used only for its sign: see `_sign_unit_entries`. An entry without the
    field (zero, or a unit at rest) is left out.
    """
    directions: dict[str, float] = {}
    for number, wire_type, raw in _iter_fields(payload):
        if number != 50 or wire_type != 2:
            continue
        for entry_num, entry_wire, entry_raw in _iter_fields(raw):
            if entry_num != 1 or entry_wire != 2:
                continue
            serial: str | None = None
            power: float | int | None = None
            for num, wire, value in _iter_fields(entry_raw):
                if num == _PV_SERIAL_FIELD and wire == 2:
                    serial = _serial_text(value)
                elif num == _PV_BATT_FIELD and wire == 5:
                    power = _decode_scalar(5, value, _TYPE_FLOAT)
            if serial and isinstance(power, float) and isfinite(power):
                directions[serial] = power
    return directions


def _pdata_candidates(header: dict[str, Any]) -> list[bytes]:
    """Return the payload bytes to try for one header, most likely first.

    No ES22 frame in any capture set ``enc_type``, so the masked branch is
    carried over from `stream_proto.py` unexercised on real hardware. It
    costs nothing to keep and covers a firmware that starts setting it.
    """
    pdata_hex = header.get("pdata")
    if not isinstance(pdata_hex, str) or not pdata_hex:
        return []
    try:
        pdata = bytes.fromhex(pdata_hex)
    except ValueError:
        return []
    if not pdata:
        return []

    if header.get("enc_type") != 1:
        return [pdata]

    seq = header.get("seq")
    if not isinstance(seq, int) or not seq & 0xFF:
        return [pdata]

    xor_key = seq & 0xFF
    return [bytes(value ^ xor_key for value in pdata), pdata]


def parse_stream_ac5000_message(
    payload: bytes, *, device_sn: str | None = None, task_reply_seq: int | None = None
) -> dict[str, Any] | None:
    """Parse a STREAM AC 5000 protobuf frame into flat sensor keys."""
    try:
        headers, _ = decode_header_message(payload)
        if not headers:
            return None

        merged: dict[str, Any] = {}
        requested_tasks: list[bytes | None] | None = None
        for header in headers:
            cmd_key = (int(header.get("cmd_func", -1)), int(header.get("cmd_id", -1)))
            tree = _ES22_TREE.get(cmd_key)
            if tree is None:
                continue
            for pdata in _pdata_candidates(header):
                decoded: dict[str, Any] = {}
                seen_groups: set[str] = set()
                try:
                    _walk(
                        pdata,
                        tree,
                        decoded,
                        seen_groups,
                        repeated=_REPEATED_GROUPS.get(cmd_key),
                    )
                    if cmd_key == _BMS_HEARTBEAT:
                        fields = _iter_fields(pdata)
                        num = _bms_pack_num(fields)
                        if num != 0:
                            decoded = _read_expansion_heartbeat(fields, num)
                except (IndexError, ValueError):
                    # An invalid payload falls through to the next candidate.
                    continue
                for group, defaults in _ZERO_FILL_KEYS.get(cmd_key, {}).items():
                    if group not in seen_groups:
                        continue
                    for key, zero in defaults:
                        decoded.setdefault(key, zero)
                task_lists = decoded.get("_task_lists")
                if task_lists is not None:
                    if (
                        task_reply_seq is not None
                        and header.get("seq") == task_reply_seq
                        and requested_tasks is None
                    ):
                        requested_tasks = task_lists
                    if "_task_lists" in merged and all(
                        raw == b"" for raw in task_lists
                    ):
                        # Without correlation, an empty copy in a bundle
                        # does not replace a task report from another header.
                        del decoded["_task_lists"]
                pv_blocks = decoded.pop("_pv_blocks", None)
                if pv_blocks:
                    by_serial: dict[str, dict[str, Any]] = {}
                    for block in pv_blocks:
                        serial, entry = _decode_pv_entry(block)
                        if serial is not None and entry:
                            by_serial[serial] = entry
                    if by_serial:
                        decoded[UNIT_PV_BY_SN_KEY] = by_serial
                pack_blocks = decoded.pop("_pack_blocks", [])
                for i, block in enumerate(pack_blocks[1 : _MAX_EXPANSION_PACK + 1], 1):
                    pack: dict[str, Any] = {}
                    try:
                        _walk(block, _PACK_TREE, pack, set(), _PACK_PREFIX)
                    except (IndexError, ValueError):
                        continue
                    if "_pack_soc_pct" in pack or "_pack_capacity_wh" in pack:
                        soc = pack.get("_pack_soc_pct", 0)
                        decoded[f"expansion_batt_{i}_soc_pct"] = soc
                if cmd_key == _CMD_TELEMETRY:
                    try:
                        unit_entries = _read_unit_entries(pdata)
                        unit_directions = _read_unit_directions(pdata)
                    except (IndexError, ValueError):
                        # A malformed per-unit block costs its own reading,
                        # never the telemetry that already decoded cleanly.
                        unit_entries, unit_directions = {}, {}
                    if unit_entries:
                        decoded[UNIT_POWER_BY_SN_KEY] = unit_entries
                    if unit_directions:
                        decoded[_UNIT_DIRECTION_BY_SN_KEY] = unit_directions
                merged.update(decoded)
                break
            # A decode error is contained to the message that caused it: the
            # remaining headers of a bundle still contribute.
    except Exception:
        return None
    if not merged:
        return None

    if requested_tasks is not None:
        # A bundle can also carry a copy under another sequence. Use the
        # list from the answer to our request, without merging the copies.
        merged["_task_lists"] = requested_tasks
        merged[TASK_REPLY_SEQ_KEY] = task_reply_seq
    finalized = _finalize(merged, device_sn)
    return finalized or None
