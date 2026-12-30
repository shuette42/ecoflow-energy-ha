"""State application, battery state derivation, and energy integration."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any, TypedDict

from homeassistant.helpers import device_registry as dr

from ..const import (
    APP_SURPLUS_SYNC_MIN_INTERVAL_S,
    APP_SURPLUS_SYNC_USER_GRACE_S,
    DEVICE_TYPE_OCEAN2,
    DEVICE_TYPE_POWEROCEAN,
    DEVICE_TYPE_POWERPULSE2,
    DEVICE_TYPE_SMART_PANEL_40,
    DEVICE_TYPE_SMARTPLUG,
    DEVICE_TYPE_STREAM_AC5000,
    DEVICE_TYPE_WAVE3,
    DOMAIN,
    HEATPUMP_STALE_THRESHOLD_S,
    POWEROCEAN_SCHEDULE_ARMED_LATCH_S,
    POWERPULSE2_CHARGE_ACTION_CONFIRMED,
    POWERPULSE2_SETTINGS_MAX_AGE_S,
    REPORTED_VALUE_TOLERANCE,
    STREAM_OWN_UNIT_ENTRY_HOLD_S,
    is_delta3_ultra,
    remaining_time_is_battery_only,
)
from ..ecoflow.const import (
    POWERPULSE2_DISPLAY_BLOCK_LEN_KEY,
    POWERPULSE2_SOLAR_MODE_PARAM_KEY,
)
from ..ecoflow.parsers.delta3_http import delta3_remain_times, delta3_state_code
from ..ecoflow.parsers.delta3_proto import (
    DELTA3_BARE_TIMES_KEY,
    DELTA3_STATE_REPORTED,
)
from ..ecoflow.parsers.powerocean_proto import (
    EMS_CHANGE_DEV_SOC_KEY,
    HEATING_ROD_BARE_SHARE_REPORT_KEY,
    HEATING_ROD_POWER_SOURCE_TO_SENSOR,
    HEATPUMP_KEYS,
    HEATPUMP_POWER_KEY,
    HEATPUMP_REPORT_KEY,
)
from ..ecoflow.parsers.powerpulse_proto import (
    RELAYED_WALLBOX_POWER_KEY,
    RELAYED_WALLBOX_SETTINGS_KEY,
)
from ..ecoflow.parsers.smart_panel_40_proto import (
    CIRCUIT_COUNT as SMARTPANEL40_CIRCUIT_COUNT,
)
from ..ecoflow.parsers.smart_panel_40_proto import (
    PANEL_ACCESS_DEV_SLOTS_KEY,
    PANEL_CONTROLLABILITY_INVALID_KEY,
    PANEL_CONTROLLABILITY_READY_KEY,
    PANEL_EXCLUDED_CIRCUITS_KEY,
    PANEL_FULL_STATE_KEY,
    PANEL_MODULE_MASK_KEY,
)
from ..ecoflow.parsers.stream_ac5000_proto import (
    SOLAR_CLAMP_POWER_KEY,
    TASK_ECHO_KEY,
    UNIT_POWER_BY_SN_KEY,
    UNIT_PV_BY_SN_KEY,
    UNIT_PV_ENTRY_SOC_KEY,
)
from ..ecoflow.parsers.stream_proto import SOC_FALLBACK_KEY
from ..ecoflow.parsers.wave3_proto import (
    WAVE3_ACTIVE_MODE_INPUTS,
    resolve_active_mode,
)

_LOGGER = logging.getLogger(__name__)


def _registry_device(
    registry: dr.DeviceRegistry, device_sn: str, entry_id: str
) -> dr.DeviceEntry | None:
    """Look a device up by its identifier on whichever registry API is present.

    Home Assistant 2026.9 deprecates `async_get_device` for identifier lookups,
    because identifiers are no longer unique across config entries, and logs a
    warning per call site; the replacement takes the owning config entry. The
    oldest release this integration supports has only the old call, so the
    lookup follows the registry rather than the other way round.
    """
    lookup = getattr(registry, "async_get_device_by_identifier", None)
    if lookup is not None:
        return lookup((DOMAIN, device_sn), entry_id)
    return registry.async_get_device(identifiers={(DOMAIN, device_sn)})


# ADR-013: at most two writes per divergent (app, ems) pair per process
# lifetime. The first write can only be judged against a report that left
# the device after it, and the 30s throttle usually lands the next
# evaluation on such a report but not always (the EmsChangeReport echo is
# event-driven, not on a fixed cadence), so a second write is the cheapest
# way to rule out a lost or raced first one. After two acknowledged writes
# and two reports that still hold the old value, the device has answered,
# and a third write would just be the loop this bound exists to stop.
_SURPLUS_SYNC_MAX_WRITES = 2

# Values a write observer takes from the frame that carries them; they never
# reach `_device_data`, so they cannot show up in `coordinator.data` or in the
# diagnostics download.
_FRAME_ONLY_KEYS: frozenset[str] = frozenset({"_power_saving_set"})


class SurplusSyncRecord(TypedDict):
    """The surplus auto-sync's bound for one app value (ADR-013, #436).

    `writes_by_ems` counts the writes issued per EMS value seen while the
    app value held, `stopped_for` the EMS values whose stop was reported.
    """

    app: int
    writes_by_ems: dict[int, int]
    stopped_for: set[int]


if TYPE_CHECKING:
    from ._typing import CoordinatorState as _Base
else:
    _Base = object


class StateApplyMixin(_Base):
    """Mixin applying parsed data to coordinator state."""

    # Set in the coordinator's __init__ (#707).
    _heatpump_report_ts: float | None
    # The charge/discharge state the unit last reported on this connection,
    # None before the first one and after a disconnect (#791).
    _delta3_direction: str | None

    def _resolve_delta3_bare_times(self, parsed: dict[str, Any]) -> bool:
        """Read a time that came without a state by the last reported direction (#791).

        A pushed status frame carries only what changed, so a missing state
        means "unchanged". The direction is the one the unit last reported on
        this connection (`_delta3_direction`, reset on disconnect); the store's
        own `chg_dsg_state` survives a disconnect and is not used. A reported
        state the parser does not know (it omits such a label) ends the
        direction: the note then carries `DELTA3_STATE_REPORTED`, and a time
        that follows is not read by the state before it. Without a known
        direction the times are dropped. Runs on the event loop: the parse
        runs on the MQTT thread and can overtake the state of the frame
        before it. Returns True when a note was present.
        """
        state = parsed.get("chg_dsg_state")
        known = isinstance(state, str) and delta3_state_code(state) is not None
        if known:
            self._delta3_direction = state
        note = parsed.pop(DELTA3_BARE_TIMES_KEY, None)
        if note is None:
            return False
        if note.get(DELTA3_STATE_REPORTED) and not known:
            self._delta3_direction = None
        times = {k: v for k, v in note.items() if k != DELTA3_STATE_REPORTED}
        parsed.update(
            delta3_remain_times(times, delta3_state_code(self._delta3_direction))
        )
        return True

    def _resolve_heatpump_clock(self, parsed: dict[str, Any], now: float) -> bool:
        """Keep a PowerHeat's readings tied to its own report (#707).

        A 211/1 report restarts the clock. Its power travels on 96/41, which
        is kept only while that clock runs: a PowerOcean without a heat pump
        may still send 96/41, and a power reading must not outlive the pump.
        Once no report arrived for `HEATPUMP_STALE_THRESHOLD_S`, every heat
        pump reading in the store is written as `None` so it reads unknown.
        Removing the key would not do that: a sensor with no key falls back
        to its restored value. Expiry is checked before a new report restarts
        the clock, so a reading from before the silence never survives it.
        A `None` for a key that never held a value is dropped: it would create
        an entity that has never shown anything. Returns True when it dropped
        a reading.
        """
        report = parsed.pop(HEATPUMP_REPORT_KEY, None) is not None
        expired = self._expired_heatpump_readings(now)
        if report:
            self._heatpump_report_ts = now
        dropped = False
        if self._heatpump_report_ts is None:
            dropped = parsed.pop(HEATPUMP_POWER_KEY, None) is not None
        for key, value in expired.items():
            parsed.setdefault(key, value)
        for key in HEATPUMP_KEYS:
            if key in parsed and parsed[key] is None and key not in self._device_data:
                del parsed[key]
                dropped = True
        return dropped

    def _expired_heatpump_readings(self, now: float) -> dict[str, None]:
        """Stop the heat pump clock once it ran out, and name what to clear.

        Returns a `None` for every heat pump reading the store holds when the
        last report is older than `HEATPUMP_STALE_THRESHOLD_S`, else nothing.
        """
        if (
            self._heatpump_report_ts is None
            or now - self._heatpump_report_ts <= HEATPUMP_STALE_THRESHOLD_S
        ):
            return {}
        self._heatpump_report_ts = None
        return {key: None for key in HEATPUMP_KEYS if key in self._device_data}

    def _expire_heatpump_on_timer(self, now: float) -> bool:
        """Clear the heat pump readings when no frame arrives to do it (#707).

        Called from the periodic availability check, so a heat pump that went
        silent together with everything else still turns unknown. Writes both
        stores, like `_drop_connection_bound_values`; the caller notifies.
        """
        cleared = self._expired_heatpump_readings(now)
        changed = False
        for key in cleared:
            if self._device_data.get(key) is None:
                continue
            self._device_data[key] = None
            if self.data is not None and key in self.data:
                self.data[key] = None
            changed = True
        return changed

    def _resolve_bare_share_report(self, parsed: dict[str, Any]) -> bool:
        """Turn a bare heating rod share report into 0 W shares, or into nothing.

        The rod sends 212/33 on a ~5 s timer, idle or not, and at idle every
        frame is the bare serial: all sources at 0 W (#700). The parser only
        offers that on `HEATING_ROD_BARE_SHARE_REPORT_KEY`; whether it becomes
        the shares is decided here, on the loop, from accumulated state. The
        parser runs on the Paho thread ahead of the queue, so a 212/8 with
        positive power parsed but not yet applied would be invisible there.

        Three cases on Heating Rod Power, read from this report first, then
        from the store: absent (unknown, e.g. right after a restart before the
        get-all reply) does nothing; above 0 W does nothing, so a bare frame
        during a run never drops the shares (the v1.26.0 promise); exactly
        0 W sets the three shares to 0 W. Unlike the 212/8 rule in the parser,
        this creates the share keys: the rod itself sent the share report,
        which turns `unavailable` into 0 W after a restart.

        Returns whether the marker was present; it never stays in `parsed`.
        """
        if parsed.pop(HEATING_ROD_BARE_SHARE_REPORT_KEY, None) is None:
            return False
        rod_power = parsed.get(
            "heating_rod_power_w", self._device_data.get("heating_rod_power_w")
        )
        if isinstance(rod_power, (int, float)) and rod_power == 0.0:
            for share_key in HEATING_ROD_POWER_SOURCE_TO_SENSOR.values():
                parsed.setdefault(share_key, 0.0)
        return True

    def _resolve_soc(self, parsed: dict[str, Any]) -> None:
        """Decide whether a unit's own state of charge stands in for `soc_pct`.

        A Stream reports two states of charge: the system figure (protobuf
        field 262, quota `cmsBattSoc`), which a pair of units on a parallel
        cable reports as one battery, and the unit's own BMS figure (field
        242, quota `soc`). The parsers put the system figure on `soc_pct` and
        offer the unit figure on a private key when a message has no system
        figure. Only this layer sees the messages accumulate, so only this
        layer can tell the two cases apart: a single unit that never reports
        a system figure keeps its battery sensor from the stand-in, while a
        pair latches onto the system figure the moment it arrives and a
        BMS-only frame can no longer pull the sensor back to one unit's
        reading (#323).

        Not every member of a linked system computes that figure. In a
        two-unit capture the Stream Ultra X reported it tracking its own BMS
        across a full charge, while the Stream AC Pro beside it sent the
        field present and zero on all twelve frames that carried it, its own
        BMS meanwhile moving between 24% and 92%. A system figure is the mean
        over the members, and a mean cannot read zero while one member is
        above zero, so a zero arriving next to a positive unit figure is not
        this system's charge - it is a unit that does not calculate one. Such
        a frame yields to the unit's own reading and does not latch, which
        also lets a later BMS-only frame still stand in (#336).

        A genuinely empty battery is untouched: then the unit figure reads
        zero as well and nothing contradicts the system figure.

        The contradicting reading is looked up in the accumulated state, not
        only in the message at hand. `254/21` is an incremental container, so
        a frame may carry the system figure while the unit figure it
        contradicts arrived in an earlier one. Two frames of the capture
        carried 242 without 262 and none the other way round, but the
        container permits it, and reading only the current message would drop
        the sensor to zero until the next frame carrying both.
        """
        fallback = parsed.pop(SOC_FALLBACK_KEY, None)
        if "soc_pct" in parsed:
            if parsed["soc_pct"]:
                self._soc_from_system = True
                return
            # A zero never latches. Where the unit's own reading contradicts
            # it, that reading wins; where it does not, the zero stands but
            # stays open to a later frame that carries a figure.
            unit = parsed.get("unit_soc_pct") or self._device_data.get("unit_soc_pct")
            if unit:
                parsed["soc_pct"] = unit
            return
        if fallback is not None and not self._soc_from_system:
            parsed["soc_pct"] = fallback

    def _claim_pv_entry(
        self,
        entry: dict[str, Any],
        parsed: dict[str, Any],
        stats: dict[str, Any],
        *,
        own_connection: bool,
    ) -> dict[str, Any]:
        """The five PV keys of an entry claimed as ours, with its identity noted.

        The entry's own state of charge (`f50.1.2`) is taken out before the
        keys are published. When the frame is this unit's own and carries its
        precise state of charge as well, the two are written to the stats as
        a pair. With serials masked in a diagnostics download, that pair is
        the one thing that says whether the entry stamped with this unit's
        serial is this unit's reading: on the pair frames on file the
        connection owner's `soc_precise_pct` rounds to the `.2` of exactly
        one entry, and on the reporter's third download that is the entry
        with his serial on one connection and, at the restart, the other
        entry on the other (#401, 2026-09-13). Only a frame that carries both
        is recorded, so the pair is never stitched from two moments.

        AC Grid Connection Power (`f50.1.7`) travels with the entry. Only a
        STREAM AC 5000 claims a PV entry, its own or one handed from a second
        AC 5000 that may reach it only over its sibling's connection; a linked
        Stream is never handed one (`_linked_unit_is_stream`).
        """
        strings = dict(entry)
        soc = strings.pop(UNIT_PV_ENTRY_SOC_KEY, None)
        own = parsed.get("soc_precise_pct")
        if own_connection and soc is not None and own is not None:
            stats["own_pv_entry_soc_pct"] = soc
            stats["own_soc_precise_pct"] = round(float(own), 2)
        return strings

    def _linked_unit_is_stream(self, serial: str) -> bool:
        """Whether the coordinator named by `serial` is a linked Stream.

        The per-unit blocks of a STREAM AC 5000 group message are handed only
        to another STREAM AC 5000. An unknown serial is not a Stream: its
        hand-over is counted as unrouted later, as before.
        """
        sibling = self._linked_unit_coordinator(serial)
        return sibling is not None and sibling.device_type != DEVICE_TYPE_STREAM_AC5000

    def _resolve_unit_power(
        self, parsed: dict[str, Any], *, own_connection: bool, now: float
    ) -> None:
        """Take this unit's own entry out of the STREAM per-unit blocks.

        Two or three STREAM units linked on one account are reported as one
        system: the state of charge is their mean and the battery power their
        sum. The device also sends the underlying per-unit readings, each
        stamped with the serial it belongs to, and this picks out the one that
        is ours. Two blocks carry such entries: `f54` with the battery power
        per unit, and `f50` with the PV strings per unit (#401 - decoded flat,
        the master's frame left the neighbour's strings on the master's page).

        A block travels on whichever unit's connection happened to carry it
        (PLAN-145). A foreign entry seen on an own-connection frame is handed
        to the coordinator whose serial it names, through the identical
        `_apply_data` path its own frames use, with `own_connection=False` so
        the hand-over never vouches for that coordinator's connection. This
        device's own entry wins over a handed one for
        `STREAM_OWN_UNIT_ENTRY_HOLD_S` after it last arrived on this device's
        own connection: the two copies of one block differ (rounded, and a
        push behind), and last-writer-wins would alternate a value at the
        push cadence for no information. `own_connection=False` also skips
        the hand-over loop entirely, which is what rules out ping-pong
        between two coordinators handing each other the same entry back.

        `*_listed` / `own_*_matched` describe only the last own-connection
        block, unchanged from before. The hand-over counters
        (`linked_unit_stats`) are running totals.

        A battery entry of None is one the message could not sign (see
        `_sign_unit_entries`): the unit's last reading stands and nothing is
        handed over. Both blocks go only to another STREAM AC 5000
        (`_linked_unit_is_stream`): a linked Stream reads its battery power,
        its PV strings and its AC grid connection from its own frames, so one
        reading never has two writers (#549). The hold below cannot protect a
        Stream, since its own frames never carry the per-unit blocks it
        would be anchored on.
        """
        power = parsed.pop(UNIT_POWER_BY_SN_KEY, None)
        strings = parsed.pop(UNIT_PV_BY_SN_KEY, None)
        stats = dict(self._unit_power_stats or {})
        handoffs: dict[str, dict[str, Any]] = {}

        if isinstance(power, dict) and power:
            own = power.get(self.device_sn)
            if own_connection:
                stats["units_listed"] = len(power)
                stats["own_unit_matched"] = self.device_sn in power
                # Listed but unsigned: the quotas poll asks for the full
                # state, which carries the sign (#568).
                self._unit_batt_unsigned = self.device_sn in power and own is None
                if own is not None:
                    parsed["unit_batt_w"] = own
                    self._own_unit_entry_ts[UNIT_POWER_BY_SN_KEY] = now
                for serial, value in power.items():
                    if serial == self.device_sn or value is None:
                        continue
                    if self._linked_unit_is_stream(serial):
                        stats["units_kept_from_stream"] = (
                            stats.get("units_kept_from_stream", 0) + 1
                        )
                        continue
                    stats["units_handed_over"] = stats.get("units_handed_over", 0) + 1
                    handoffs.setdefault(serial, {})[UNIT_POWER_BY_SN_KEY] = {
                        serial: value
                    }
            elif own is not None:
                since = self._own_unit_entry_ts.get(UNIT_POWER_BY_SN_KEY, float("-inf"))
                if now - since >= STREAM_OWN_UNIT_ENTRY_HOLD_S:
                    parsed["unit_batt_w"] = own
                    stats["units_received"] = stats.get("units_received", 0) + 1
                else:
                    stats["units_held"] = stats.get("units_held", 0) + 1

        # The parser signs the entry (positive is charge), so the split is the
        # same one the system battery power gets.
        unit_w = parsed.get("unit_batt_w")
        if isinstance(unit_w, (int, float)):
            parsed["unit_batt_charge_power_w"] = float(unit_w) if unit_w > 0 else 0.0
            parsed["unit_batt_discharge_power_w"] = (
                -float(unit_w) if unit_w < 0 else 0.0
            )

        if isinstance(strings, dict) and strings:
            own_strings = strings.get(self.device_sn)
            if own_connection:
                stats["pv_units_listed"] = len(strings)
                stats["own_pv_matched"] = own_strings is not None
                if isinstance(own_strings, dict):
                    parsed.update(
                        self._claim_pv_entry(
                            own_strings, parsed, stats, own_connection=True
                        )
                    )
                    self._own_unit_entry_ts[UNIT_PV_BY_SN_KEY] = now
                elif not self._unit_pv_unmatched_logged:
                    # The one failure this can have that looks like a unit
                    # without PV: the block lists units and none is this one.
                    # On a single unit that would leave five on-by-default
                    # entities stale with nothing in the log, so it is said
                    # once, with the serials as the device wrote them.
                    self._unit_pv_unmatched_logged = True
                    _LOGGER.warning(
                        "%s: the PV string block lists %d unit(s) (%s) and none "
                        "is this device's serial; its PV String sensors are not "
                        "updated from it",
                        self.device_tag,
                        len(strings),
                        ", ".join(f"{serial[:4]}..." for serial in strings),
                    )
                for serial, value in strings.items():
                    if serial == self.device_sn:
                        continue
                    if self._linked_unit_is_stream(serial):
                        stats["pv_units_kept_from_stream"] = (
                            stats.get("pv_units_kept_from_stream", 0) + 1
                        )
                        continue
                    stats["pv_units_handed_over"] = (
                        stats.get("pv_units_handed_over", 0) + 1
                    )
                    handoffs.setdefault(serial, {})[UNIT_PV_BY_SN_KEY] = {serial: value}
            elif isinstance(own_strings, dict):
                since = self._own_unit_entry_ts.get(UNIT_PV_BY_SN_KEY, float("-inf"))
                if now - since >= STREAM_OWN_UNIT_ENTRY_HOLD_S:
                    parsed.update(
                        self._claim_pv_entry(
                            own_strings, parsed, stats, own_connection=False
                        )
                    )
                    stats["pv_units_received"] = stats.get("pv_units_received", 0) + 1
                else:
                    stats["pv_units_held"] = stats.get("pv_units_held", 0) + 1

        if own_connection:
            for serial, handoff in handoffs.items():
                sibling = self._linked_unit_coordinator(serial)
                if sibling is None:
                    for block_key in handoff:
                        counter = (
                            "units_unrouted"
                            if block_key == UNIT_POWER_BY_SN_KEY
                            else "pv_units_unrouted"
                        )
                        stats[counter] = stats.get(counter, 0) + 1
                    continue
                # The sibling's apply path pops and rewrites the dict it is
                # given, so it gets a copy and the block keys are read first.
                block_keys = tuple(handoff)
                try:
                    sibling.apply_linked_unit_entry(dict(handoff))
                except Exception:  # noqa: BLE001 - the sibling's listeners are not ours
                    # The hand-over runs the sibling's whole apply path,
                    # listeners included, inside this frame. A listener of
                    # theirs that raises must not cost this device its own
                    # frame, so it is counted and logged, and the frame
                    # goes on.
                    for block_key in block_keys:
                        counter = (
                            "units_handoff_failed"
                            if block_key == UNIT_POWER_BY_SN_KEY
                            else "pv_units_handoff_failed"
                        )
                        stats[counter] = stats.get(counter, 0) + 1
                    _LOGGER.exception(
                        "%s: handing a per-unit entry to %s failed",
                        self.device_tag,
                        sibling.device_tag,
                    )

        if stats:
            self._unit_power_stats = stats

    def _resolve_schedule_armed(self, parsed: dict[str, Any]) -> None:
        """Hold a just-written arming flag against a frame that predates it.

        A scheduled-task write seeds `schedule_N_enabled` in the store before
        it sends, because the power write for the same slot reads the flag
        back out of the store and carries it along. A device frame that left
        before the write arrived would put the old flag back, and the next
        power change would then re-send it - re-arming a schedule the owner
        had just disarmed, which is the one side effect this write exists to
        avoid.

        So a flag under the hold wins over a frame that disagrees with it, and
        loses to one that agrees: an agreeing frame is the device confirming
        the write, which ends the hold there and then. Only the flag is held.
        Everything else the frame carries, this slot included, is applied.

        Two writers use it. The PowerOcean schedule switches hold
        `schedule_N_enabled` / `feed_schedule_N_enabled`, whose key is the
        slot. The STREAM AC 5000 task switch (#681) holds
        `scheduled_{kind}_enabled`, whose key is the kind: the task behind it
        is whichever one the device lists as settable, so that hold carries
        the task number it was written for. A report that names another
        settable task, or retracts the flag to None because the task is gone,
        is about a different task: the hold ends and the report is applied.
        """
        if not self._schedule_armed_latch:
            return
        now = time.monotonic()
        for key, (written, until) in list(self._schedule_armed_latch.items()):
            held = self._schedule_armed_identity.get(key)
            if held is not None and (
                (held[0] in parsed and parsed[held[0]] != held[1])
                or (key in parsed and parsed[key] is None)
            ):
                self.clear_schedule_armed_latch(key)
                continue
            expired = now >= until
            if key in parsed:
                if parsed[key] == written:
                    self.clear_schedule_armed_latch(key)
                    continue
                if not expired:
                    del parsed[key]
                    continue
            if expired:
                self.clear_schedule_armed_latch(key)

    def _resolve_wallbox_charge_mode(self, parsed: dict[str, Any], now: float) -> None:
        """Pick which PowerPulse 2 message fills `ev_charge_mode` for this frame.

        The wallbox reports its charging mode twice: in its heartbeat (about
        once a minute, `ev_charge_mode`) and in its settings report (about
        once a second on the wallbox's own channel, `ev_settings_work_mode`,
        which only an entry with a PowerOcean receives; a wallbox linked as a
        system component may get it only through the PowerOcean, #553). The
        parser keeps the two readings under their own keys, both as the same
        four names; this step chooses per frame
        which one the published key carries.

        A frame with a settings mode sets `ev_charge_mode` from it, also when
        the same frame bundles a heartbeat. A heartbeat frame without one
        loses its `ev_charge_mode` while the last recorded settings report
        carried a mode and is at most `POWERPULSE2_SETTINGS_MAX_AGE_S` old, so
        a heartbeat that disagrees with a report seconds apart can neither
        move the displayed mode nor confirm a pending write. Otherwise the
        heartbeat value stands: before the first report, more than ten
        seconds after the last one, and on an entry that never records a
        report. Only the key is dropped, everything else the frame carries is
        applied.

        Runs before `_record_settings_report`, so a frame is judged against
        the report that preceded it. A report that carries a mode without the
        switch bits is not recorded and does not claim the key for later
        heartbeats; no such report is on file. A report that carries the
        switch bits but no mapped mode is still recorded and releases the key
        at once: the heartbeat after it stands.
        """
        settings_mode = parsed.get("ev_settings_work_mode")
        if isinstance(settings_mode, str):
            parsed["ev_charge_mode"] = settings_mode
            return
        if "ev_charge_mode" not in parsed or self._settings_report is None:
            return
        received_at, values = self._settings_report
        if (
            isinstance(values.get("ev_settings_work_mode"), str)
            and now - received_at <= POWERPULSE2_SETTINGS_MAX_AGE_S
        ):
            del parsed["ev_charge_mode"]

    def _resolve_pending_write(self, parsed: dict[str, Any]) -> None:
        """Resolve a pending device write against the arriving frame.

        ADR-009 decision 4, extended by PLAN-146: the check runs on the frame
        being applied, never on the accumulated store, so a stale reading
        already in `self._device_data` cannot confirm a write that has not
        actually happened yet - a stale 16.0 sitting in the store must not
        confirm a write to 16. `future.done()` is checked because a
        resolved-but-not-yet-cleared record could otherwise be resolved a
        second time by a later confirming frame (e.g. "finishing" then
        "available" both confirm a stop).

        A record with `expected_value` set (a setting write) is confirmed by
        equality on `record.state_key`: numeric equality with a small
        tolerance since the device reports one decimal (max current), or
        string equality for a setting the device reports as a name rather
        than a number (charging mode, PLAN-147). A record without
        `expected_value` (a start/stop) keeps the original status-membership
        check.

        The confirming frame for the charging-mode write is normally the
        settings report, which `_resolve_wallbox_charge_mode` converts into
        `ev_charge_mode` before this runs; the heartbeat confirms it only
        while no recent settings report owns that key.

        A record with `require` set (PLAN-190, a PowerGlow write naming its
        rod's serial) only accepts a frame whose value at that key matches,
        so a report from another rod on the same PowerOcean cannot confirm it.
        """
        record = self._pending_write
        if record is None or record.future.done():
            return
        if record.require is not None:
            # A write tied to one source (PLAN-190, a PowerGlow rod's serial):
            # a frame from another source never confirms it.
            required_key, required_value = record.require
            if parsed.get(required_key) != required_value:
                return
        if record.expected_value is not None:
            if record.state_key not in parsed:
                return
            value = parsed[record.state_key]
            if record.bit_mask is not None:
                # A bit write (PLAN-172): only the masked bits count, the
                # other toggles in the same byte are not this write's business.
                if type(value) is int and (value & record.bit_mask) == (
                    int(record.expected_value) & record.bit_mask
                ):
                    record.future.set_result(value)
                return
            if isinstance(record.expected_value, str):
                if isinstance(value, str) and value == record.expected_value:
                    record.future.set_result(value)
                return
            if (
                isinstance(value, (int, float))
                and abs(value - record.expected_value) < REPORTED_VALUE_TOLERANCE
            ):
                record.future.set_result(value)
            return
        if "ev_charge_status" not in parsed:
            return
        status = parsed["ev_charge_status"]
        if status in POWERPULSE2_CHARGE_ACTION_CONFIRMED.get(
            record.action, frozenset()
        ):
            record.future.set_result(status)

    def _record_settings_report(self, parsed: dict[str, Any], now: float) -> None:
        """Keep the settings keys of the latest settings report (PLAN-172).

        The wallbox's own 241/44 carries its settings block about once a
        second; the switch bits are the marker that a frame holds one. The
        record is a snapshot of what that one frame carried, taken from
        `parsed` and not from `self._device_data`, so a write built on it
        (Continuous charging rewrites the switch byte) never mixes bits of one
        report with bits of another. Only the wallbox's own connection reaches
        this (the caller checks `own_connection`): a handed-over value is no
        report this device received. The one exception is a settings block
        the PowerOcean relayed for a wallbox whose own channel never carries
        it (`relayed_settings`, #553): for that wallbox it is the report.
        """
        if "ev_settings_switch_bits" not in parsed:
            return
        self._settings_report_seq += 1
        self._settings_report = (
            now,
            {
                key: parsed[key]
                for key in (
                    "ev_settings_switch_bits",
                    "ev_settings_work_mode",
                    "ev_solar_min_current_a",
                    "ev_phase_setting",
                    "ev_custom_current_a",
                    "ev_led_enabled",
                    "ev_screen_enabled",
                    "ev_led_brightness_pct",
                    "ev_screen_brightness_pct",
                    POWERPULSE2_DISPLAY_BLOCK_LEN_KEY,
                )
                if key in parsed
            },
        )
        self._notify_settings_waiters()

    def _notify_settings_waiters(self) -> None:
        """Wake the settings writes that wait for a report or a free slot (#495).

        The event is replaced before it is set, so a waiter that took the old
        one under the write lock is woken and one that arrives after waits on
        the new one: a change between the check and the wait is never lost.
        Runs on the event loop only.
        """
        wake, self._settings_wake = self._settings_wake, asyncio.Event()
        wake.set()

    def latch_schedule_armed(
        self,
        state_key: str,
        armed: bool,
        *,
        hold_s: float = POWEROCEAN_SCHEDULE_ARMED_LATCH_S,
        held_identity: tuple[str, Any] | None = None,
    ) -> None:
        """Start the hold for one arming flag this integration just sent.

        `held_identity` names the key and value that identify the task the
        flag belongs to, for a flag that is not bound to a fixed slot (the
        STREAM AC 5000 settable task). A report naming another task, or none,
        ends such a hold, see `_resolve_schedule_armed`.
        """
        self._schedule_armed_latch[state_key] = (armed, time.monotonic() + hold_s)
        if held_identity is None:
            self._schedule_armed_identity.pop(state_key, None)
        else:
            self._schedule_armed_identity[state_key] = held_identity

    def clear_schedule_armed_latch(self, state_key: str) -> None:
        """Drop the hold for one arming flag, used when the send failed."""
        self._schedule_armed_latch.pop(state_key, None)
        self._schedule_armed_identity.pop(state_key, None)

    def _resolve_relayed_wallbox_settings(
        self, parsed: dict[str, Any], *, own_connection: bool
    ) -> bool:
        """Hand a coupled wallbox's relayed settings to its own device (#553).

        A PowerOcean frame may carry `241/3`, the settings of each PowerPulse
        2 linked to it as a system component (`parse_relayed_wallbox_settings`).
        The block is popped here whatever happens to it, so none of it lands
        in the PowerOcean's own store. It is handed only from this device's
        own connection, and only to a PowerPulse 2 coordinator of this entry
        whose one PowerOcean sibling is this coordinator: the same pairing the
        wallbox's settings writes travel on (`charge_action_route()`), so the
        read-back and the write share one route. A serial nobody here carries,
        or a wallbox with no unique sibling, is counted as unrouted. Returns
        whether the frame carried such a block at all.
        """
        if RELAYED_WALLBOX_SETTINGS_KEY not in parsed:
            return False
        relayed = parsed.pop(RELAYED_WALLBOX_SETTINGS_KEY)
        if not own_connection or not isinstance(relayed, dict):
            return True
        stats = self._relayed_settings_stats
        for serial, settings in relayed.items():
            target = self._linked_unit_coordinator(serial)
            if (
                target is None
                or target is self
                or target.device_type != DEVICE_TYPE_POWERPULSE2
                or target.powerocean_sibling() is not self
            ):
                stats["unrouted"] = stats.get("unrouted", 0) + 1
                continue
            try:
                handed = target.apply_relayed_wallbox_settings(dict(settings))
            except Exception:
                stats["handoff_failed"] = stats.get("handoff_failed", 0) + 1
                _LOGGER.debug(
                    "%s: relayed wallbox settings hand-over failed",
                    self.device_tag,
                    exc_info=True,
                )
                continue
            if handed:
                stats["handed_over"] = stats.get("handed_over", 0) + 1
        return True

    def _resolve_relayed_wallbox_power(
        self, parsed: dict[str, Any], *, own_connection: bool
    ) -> bool:
        """Hand a coupled wallbox's relayed charging power to its device (#691).

        A PowerOcean frame may carry `241/33`, the charging power of each
        PowerPulse 2 linked to it (`parse_relayed_wallbox_power`), about every
        5 s where the wallbox's own heartbeat reports it once a minute. Popped
        here whatever happens to it, and routed exactly like the relayed
        settings (`_resolve_relayed_wallbox_settings`): only from this
        device's own connection, only to a PowerPulse 2 of this entry whose
        one PowerOcean is this coordinator. Anything else is counted as
        unrouted and dropped, nothing is buffered. Returns whether the frame
        carried such a block at all.
        """
        if RELAYED_WALLBOX_POWER_KEY not in parsed:
            return False
        relayed = parsed.pop(RELAYED_WALLBOX_POWER_KEY)
        if not own_connection or not isinstance(relayed, dict):
            return True
        stats = self._relayed_power_stats
        for serial, reading in relayed.items():
            target = self._linked_unit_coordinator(serial)
            if (
                target is None
                or target is self
                or target.device_type != DEVICE_TYPE_POWERPULSE2
                or target.powerocean_sibling() is not self
            ):
                stats["unrouted"] = stats.get("unrouted", 0) + 1
                continue
            try:
                handed = target.apply_relayed_wallbox_power(dict(reading))
            except Exception:
                stats["handoff_failed"] = stats.get("handoff_failed", 0) + 1
                _LOGGER.debug(
                    "%s: relayed wallbox power hand-over failed",
                    self.device_tag,
                    exc_info=True,
                )
                continue
            if handed:
                stats["handed_over"] = stats.get("handed_over", 0) + 1
        return True

    def _resolve_battery_only_remaining_time(self, parsed: dict[str, Any]) -> None:
        """Keep Remaining Time empty while anything comes in (RIVER 2 Max, #585).

        On battery the unit's `remain_time_min` matched the app (286 min
        against about 4 h 40 min). Full on AC the same field read 4092 min
        while the app and the unit's screen showed 99 h 59 min, so it is a
        runtime only while the battery carries the load. The input total
        decides, read from the accumulated state with the message at hand on
        top (the field arrives in the same frame as `watts_in_sum`, and
        `ac_in_w` follows the input faster than the totals do). Where no input
        total is known, a Remaining Time arriving in the message is held back
        rather than assumed to be a battery reading.

        The key is set to `None` and not removed: a present key with no value
        shows as unknown, while a missing one would keep the last figure. It is
        written while input comes in even when the store holds no figure yet,
        because after a restart the sensor shows the value it restored, and a
        restored 286 would otherwise outlive the first frame on AC.
        """
        if not remaining_time_is_battery_only(self.device_sn):
            return
        total = parsed.get("watts_in_sum", self._device_data.get("watts_in_sum"))
        ac_in = parsed.get("ac_in_w")
        coming_in = (isinstance(total, (int, float)) and total > 0) or (
            isinstance(ac_in, (int, float)) and ac_in > 0
        )
        total_unknown = not isinstance(total, (int, float))
        if coming_in or (total_unknown and "remain_time_min" in parsed):
            parsed["remain_time_min"] = None

    def _hold_plug_current_while_off(self, parsed: dict[str, Any]) -> None:
        """Smart Plug: publish 0 A while the relay is off (#682).

        The plug sends only the fields that changed, so a frame without
        `current_a` never means zero. With the relay off its last reading
        (0.30 A on the reporter's plug) would stand for good. The plug's last
        real reading is kept apart: switched on again, a load near that value
        is not sent again, and the entity would stay at 0 A until the next
        full status, up to 120 s later.
        """
        if "current_a" in parsed:
            self._plug_last_current_a = parsed["current_a"]
        switch = parsed.get("switch_state", self._device_data.get("switch_state"))
        if switch == 0:
            parsed["current_a"] = 0.0
        elif switch == 1 and self._plug_last_current_a is not None:
            # A frame's own reading was recorded above, so this is that
            # reading or the last one the plug sent. While the relay stays
            # on it equals the stored value, so it only changes the value
            # right after an off.
            parsed["current_a"] = self._plug_last_current_a

    def _apply_data(
        self,
        parsed: dict[str, Any],
        *,
        own_connection: bool = True,
        relayed_settings: bool = False,
    ) -> None:
        """Apply parsed data and notify listeners (HA event loop).

        `own_connection=False` is a hand-over from a linked STREAM sibling
        (`apply_linked_unit_entry`, PLAN-145, #401): the entry travelled on
        the sibling's connection, not this device's, so the liveness head
        below - which would otherwise mark this device available on a
        message it never received - is skipped. `now` is read unconditionally
        because `_resolve_unit_power` needs it either way. Everything from
        `_resolve_unit_power` onward runs the same for both, since a handed
        value goes through the identical apply path an own frame uses.

        `relayed_settings=True` (always with `own_connection=False`) is a
        PowerPulse 2 settings block its PowerOcean relayed on `241/3`
        (`apply_relayed_wallbox_settings`, #553): for a wallbox whose own
        channel never carries the block, that copy is the settings report a
        write is built on, so it is recorded as one.
        """
        from .core import DeviceSnapshot

        now = time.monotonic()
        if own_connection and TASK_ECHO_KEY in parsed:
            self._stream_charge_report_at = now
        # Read before the head below marks the device available (#791).
        was_available = self._device_available
        if own_connection:
            self._last_mqtt_ts = now
            self._device_available = True
            if not was_available and self._http_client is not None:
                _LOGGER.info(
                    "Device %s [%s] is available again (MQTT data received)",
                    self.device_name,
                    self.device_tag,
                )
                self._log_event("http_recovered", "mqtt_data")
            # MQTT data proves the device is reachable and the credentials
            # valid: clear both the availability count and the refusal count
            # (#2, #437). The prompt is also gated on `_last_mqtt_ts` itself.
            self._consecutive_http_failures = 0
            self._consecutive_http_refusals = 0
            # Rate-limited event log: at most once per 60s to avoid flooding the deque
            if now - self._last_mqtt_event_ts > 60:
                self._last_mqtt_event_ts = now
                self._log_event("mqtt_data", f"keys={len(parsed)}")
        self._enforce_monotonic(parsed)
        # Remove EMS raw battery state before update: bp_chg_dsg_sta reports the
        # controller MODE ("discharging" even at 0W/100% SoC), not the physical
        # state. The derivation below sets the correct value from actual power.
        # Without this, the parser overwrites the derived state on every EMS
        # report, causing ~250 false transitions/day (#50).
        parsed.pop("batt_charge_discharge_state", None)
        if self._resolve_heatpump_clock(parsed, now) and not parsed:
            # A heat pump power report with no heat pump report behind it
            # carries nothing to apply (#707).
            return
        if self._resolve_bare_share_report(parsed) and not parsed:
            # A bare heating rod share report while the rod's power is unknown
            # or above 0 W carries nothing to apply: no listener call, no
            # snapshot (#700).
            return
        if self._resolve_delta3_bare_times(parsed) and not parsed:
            # A time with no direction to read it by carries nothing (#791).
            # While the device was available nobody needs telling. A first
            # sign of life after an unavailable period is different: the head
            # above has set it available, so the health check will not
            # announce the recovery, and the entities must hear it here.
            if own_connection and not was_available:
                self.async_update_listeners()
            return
        # Track the arrival of a fresh EmsParamChangeReport so the auto-sync
        # below can distinguish a real app-side change from a stale frame
        # whose value the user has since superseded.
        if "ems_app_surplus_pct" in parsed:
            self._last_ems_param_change_ts = now
        self._resolve_surplus_source(parsed, own_connection=own_connection)
        self._resolve_unit_power(parsed, own_connection=own_connection, now=now)
        carried_settings = self._resolve_relayed_wallbox_settings(
            parsed, own_connection=own_connection
        )
        carried_power = self._resolve_relayed_wallbox_power(
            parsed, own_connection=own_connection
        )
        if (carried_settings or carried_power) and not parsed:
            # A frame that carried only a coupled wallbox's settings or
            # charging power has nothing left for this device: no listener
            # call, no snapshot.
            return
        if not own_connection and not parsed:
            # A fully held hand-over (every block it carried was dropped in
            # favour of a fresher own reading) has nothing left to apply -
            # no listener call, no snapshot (PLAN-145).
            return
        self._resolve_soc(parsed)
        self._resolve_battery_only_remaining_time(parsed)
        # DELTA 3 Ultra Plus (#791): a report may leave charging without a
        # minutes value, which the parser cannot clear.
        if is_delta3_ultra(self.device_sn) and parsed.get("chg_dsg_state") in (
            "idle",
            "discharging",
        ):
            parsed.setdefault("chg_remain_time_min", None)
        # The mirror case: a full read drops the discharge time, so a report
        # that says "charging" without one would leave the old time standing
        # next to it.
        if (
            is_delta3_ultra(self.device_sn)
            and parsed.get("chg_dsg_state") == "charging"
        ):
            parsed.setdefault("dsg_remain_time_min", None)
        self._resolve_schedule_armed(parsed)
        self._resolve_wallbox_charge_mode(parsed, now)
        self._resolve_pending_write(parsed)
        self._resolve_hr61_panel_state(parsed, own_connection=own_connection)
        self._resolve_hr61_pending_write(parsed, own_connection=own_connection)
        if own_connection and "ev_settings_switch_bits" in parsed:
            # The wallbox's own channel carries its settings: from now on
            # that is their one source, and a relayed copy is dropped (#553).
            self._own_settings_report_seen = True
        if own_connection or relayed_settings:
            self._record_settings_report(parsed, now)
        # The display block's form (6 or 32 bytes) is the parser's note for the
        # write built on the snapshot, not a reading: it never reaches the
        # store, an entity or diagnostics, whichever path recorded or not.
        parsed.pop(POWERPULSE2_DISPLAY_BLOCK_LEN_KEY, None)
        solar_param = parsed.pop(POWERPULSE2_SOLAR_MODE_PARAM_KEY, None)
        if own_connection and isinstance(solar_param, tuple) and len(solar_param) == 2:
            self._powerpulse_solar_mode_param = solar_param

        # WAVE 3 (#161): the RuntimePropertyUpload carries its own firmware
        # revision, the first device in this integration to report one over
        # MQTT rather than only through the HTTP quota. Surface it the same
        # way the quota path does (self._firmware, read by diagnostics) and
        # push it to the device registry so the HA device page shows it.
        # Popped (and scoped to this device type) before `_note_value_change`
        # runs below, so a repeated firmware value is not itself counted as
        # a device-carried change, and the key is not swallowed for whatever
        # future parser next emits it (PLAN-047 review F1, F4).
        if self.device_type == DEVICE_TYPE_WAVE3:
            firmware = parsed.pop("firmware_version", None)
            if isinstance(firmware, str) and firmware:
                self._sw_version = firmware
                self._firmware["pd_firm_ver"] = {"decoded": firmware}
                registry = dr.async_get(self.hass)
                device = _registry_device(
                    registry, self.device_sn, self._entry.entry_id
                )
                # The registry's own state is the comparison (PLAN-047
                # review F2), not `_sw_version`: the device registry entry
                # is created when the platforms add their entities, which
                # can land after the first firmware frame. Gating on
                # `_sw_version` alone would then never retry for the life
                # of the config entry once that first race was lost.
                if device is not None and device.sw_version != firmware:
                    registry.async_update_device(device.id, sw_version=firmware)

        if self.device_type == DEVICE_TYPE_SMARTPLUG:
            self._hold_plug_current_while_off(parsed)

        # STREAM AC 5000 only (#596): the clamp key exists in no other
        # device's parser or power map. The parser fills the Dual CT solar
        # clamp reading with 0 W whenever `f11` arrives: the night zero on a
        # unit with a clamp, and nothing at all on a unit without one. The
        # zero is kept only once the clamp's counter is known to the
        # integrator, which is from the first non-zero reading on and survives
        # a restart through the integrator state, so a unit with no clamp gets
        # neither the key nor the counter.
        clamp_energy_key = self._power_to_energy.get(SOLAR_CLAMP_POWER_KEY)
        if (
            self.device_type == DEVICE_TYPE_STREAM_AC5000
            and clamp_energy_key is not None
            and parsed.get(SOLAR_CLAMP_POWER_KEY) == 0
            and self._energy_integrator.get_total(clamp_energy_key) is None
        ):
            parsed.pop(SOLAR_CLAMP_POWER_KEY)

        self._note_value_change(parsed)

        frame_only = {k: parsed.pop(k) for k in _FRAME_ONLY_KEYS if k in parsed}
        self._device_data.update(parsed)

        # Ocean 2 writes (PLAN-151, PLAN-192): a Backup Reserve write waits for a
        # frame carrying field 92 and confirms itself on one carrying field 10;
        # a Storm Guard write confirms itself on one carrying field 21. All are
        # seen here, after the store holds them (the frame-only values excepted:
        # the observer takes those from this frame, the store never holds them).
        if self.device_type == DEVICE_TYPE_OCEAN2:
            self._note_ocean2_snapshot(
                {**parsed, **frame_only} if frame_only else parsed
            )

        # WAVE 3 (#161): re-derive the four generic active-mode keys from
        # accumulated state, not from this message alone. A 2s incremental
        # frame can carry a mode switch without that mode's per-mode list
        # (the device only resends `514` on a full upload), so deriving from
        # `parsed` would leave the previous mode's setpoint standing for up
        # to 120s, the WAVE 3's idle push cadence.
        if self.device_type == DEVICE_TYPE_WAVE3 and (
            parsed.keys() & WAVE3_ACTIVE_MODE_INPUTS
        ):
            self._device_data.update(resolve_active_mode(self._device_data))

        # Re-aggregate bp_remain_watth from accumulated device_data (#10).
        # Each proto heartbeat may only contain a subset of battery packs.
        # Computing the sum from _device_data (not the current message) ensures
        # all known packs contribute even if only one pack reported this tick.
        if any(k.endswith("_remain_watth") and k.startswith("pack") for k in parsed):
            self._device_data["bp_remain_watth"] = sum(
                v
                for k, v in self._device_data.items()
                if k.startswith("pack")
                and k.endswith("_remain_watth")
                and isinstance(v, (int, float))
            )

        # Derive battery charge/discharge state from actual power (#50). A
        # heat pump report alone carries no battery power, and arriving about
        # once a second it would fill the rolling average with the cached
        # value (#707).
        if not parsed.keys() <= HEATPUMP_KEYS:
            self._derive_battery_state()

        # Integrate power → energy via Riemann sum
        self._integrate_energy(parsed)
        # Throttle flush scheduling: at most once per 60s (matches integrator's
        # SAVE_INTERVAL_S)
        if now - self._last_flush_ts > 60:
            self._last_flush_ts = now
            self.hass.async_create_task(self._async_flush_energy_state())

        self._snapshot = DeviceSnapshot(
            data=dict(self._device_data),
            captured_at=time.monotonic(),
            source="mqtt",
            key_count=len(self._device_data),
        )
        # The keys this report really applies, for `write_on_report` sensors
        # (#700). Set and cleared around the notify only: an exception above
        # must not leave a set that a later availability or SET notify would
        # replay as a fresh report.
        self._last_applied_keys = frozenset(parsed)
        try:
            self.async_set_updated_data(dict(self._device_data))
        finally:
            # Availability and SET paths notify listeners without an apply;
            # they must not replay this report's keys as a new report.
            self._last_applied_keys = frozenset()

        # PowerOcean Enhanced Mode: detect cloud-only app changes to the
        # solar-surplus slider via the EmsParamChangeReport.dev_soc echo
        # (cmd_id=13 wire field 10) and push a corrective both-field SET (except R37x:
        # fields 1, 2 and 4; the sync is inert there, since
        # `ems_backup_ratio_pct` is not reported) so the EMS-side
        # sys_bat_backup_ratio catches up to what the app set.
        if self._enhanced_mode and self.device_type == DEVICE_TYPE_POWEROCEAN:
            self._maybe_schedule_surplus_sync()

    def _resolve_hr61_panel_state(
        self, parsed: dict[str, Any], *, own_connection: bool
    ) -> None:
        """Maintain per-slot HR61 equipment exclusions across full and delta frames."""
        full_state = bool(parsed.pop(PANEL_FULL_STATE_KEY, False))
        invalid = bool(parsed.pop(PANEL_CONTROLLABILITY_INVALID_KEY, False))
        slots = parsed.pop(PANEL_ACCESS_DEV_SLOTS_KEY, None)
        if self.device_type != DEVICE_TYPE_SMART_PANEL_40 or not own_connection:
            return
        if invalid:
            self._hr61_controllability_fresh = False
            self._hr61_full_state_event.clear()
            parsed[PANEL_CONTROLLABILITY_READY_KEY] = False
            return
        # A full-state snapshot may replace equipment exclusions only when it
        # also carries every circuit already cached in `_device_data` (prevents
        # a partial get_reply carrying only f1223 or a subset of circuits from
        # clearing exclusions for previously known breakers).
        if full_state:
            cached_circuits = {
                ch
                for ch in range(1, SMARTPANEL40_CIRCUIT_COUNT + 1)
                if f"circuit_{ch}_on" in self._device_data
            }
            parsed_circuits = {
                ch
                for ch in range(1, SMARTPANEL40_CIRCUIT_COUNT + 1)
                if f"circuit_{ch}_on" in parsed
            }
            if not cached_circuits.issubset(parsed_circuits):
                full_state = False
        if full_state:
            self._hr61_access_dev_by_slot = (
                dict(slots) if isinstance(slots, dict) else {}
            )
            self._hr61_full_state_seen = True
            self._hr61_full_state_module_mask = (
                int(parsed.get(PANEL_MODULE_MASK_KEY, 0)) & 0b11111
            )
            self._hr61_controllability_fresh = True
            self._hr61_full_state_event.set()
            # Only after full-state validation succeeds, clear omitted
            # splitphase links so unlinking a breaker in the app takes effect
            # while rejected partial replies never clear cached pair links.
            for ch in parsed_circuits:
                if f"circuit_{ch}_link" not in parsed:
                    parsed[f"circuit_{ch}_link"] = None
        else:
            if isinstance(slots, dict):
                # On incremental pushes or partial replies, accumulate
                # exclusions monotonically; never clear or shrink a slot until
                # a validated complete snapshot authorizes removal.
                for slot, channels in slots.items():
                    if channels:
                        existing = self._hr61_access_dev_by_slot.get(slot, frozenset())
                        self._hr61_access_dev_by_slot[slot] = existing | channels
            # If a non-full-state frame widens the module mask beyond what the
            # last validated complete snapshot covered, invalidate readiness
            # until a full snapshot reports those newly active modules and
            # their equipment reservations.
            raw_mask = parsed.get(PANEL_MODULE_MASK_KEY)
            if (
                isinstance(raw_mask, int)
                and (raw_mask & 0b11111) & ~self._hr61_full_state_module_mask
            ):
                self._hr61_controllability_fresh = False
                self._hr61_full_state_event.clear()
                parsed[PANEL_CONTROLLABILITY_READY_KEY] = False
                return
        if (
            self._hr61_full_state_seen
            and self._device_data.get(PANEL_CONTROLLABILITY_READY_KEY) is not False
            or full_state
        ):
            parsed[PANEL_CONTROLLABILITY_READY_KEY] = True
            parsed[PANEL_EXCLUDED_CIRCUITS_KEY] = sorted(
                frozenset[int]().union(*self._hr61_access_dev_by_slot.values())
            )

    def _resolve_hr61_pending_write(
        self, parsed: dict[str, Any], *, own_connection: bool
    ) -> None:
        """Confirm an in-flight HR61 circuit write from newly parsed keys only."""
        if not own_connection:
            return
        pending = self._hr61_pending_write
        if pending is None or pending.done_future.done():
            return
        for ch in pending.channels:
            key = f"circuit_{ch}_on"
            if key in parsed:
                if parsed[key] is pending.target_on:
                    pending.confirmed_channels.add(ch)
                else:
                    pending.confirmed_channels.discard(ch)
        if pending.ack_ok and pending.confirmed_channels == pending.channels_set:
            pending.done_future.set_result("confirmed")

    def _resolve_surplus_source(
        self, parsed: dict[str, Any], *, own_connection: bool
    ) -> None:
        """Decide whether 96/8 field 352 stands in for the 96/13 surplus value.

        The parser offers field 352 under its own key and never writes
        `ems_app_surplus_pct`; the choice is made here, from state the parser
        cannot see (#631, same shape as `_resolve_soc`). 96/13 `dev_soc` owns
        the key: field 352 is applied only while no 96/13 `dev_soc` has ever
        arrived, which is exactly `_last_ems_param_change_ts == 0.0` (only the
        96/13 block above sets it; `_last_user_surplus_set_ts` is a separate
        clock). The copy must therefore run after that block, never before:
        this resolver does not touch the timestamp, so a device that sends only
        352 keeps the ADR-013 auto-sync inert (it returns while the stamp is
        not newer than the last user SET).

        The intermediate key never reaches the store. An entry handed over
        with `own_connection=False` (a linked STREAM's per-unit block, a
        PowerPulse 2's relayed settings) did not travel on this device's
        connection and is ignored. That is the whole of this guard: a
        PowerOcean pair arrives on each unit's own connection, so the pair
        case (#436) is not covered here, the same exposure field 12 has today
        (outside PLAN-223).
        """
        if EMS_CHANGE_DEV_SOC_KEY not in parsed:
            return
        value = parsed.pop(EMS_CHANGE_DEV_SOC_KEY)
        if not own_connection:
            return
        self._dev_soc_352_seen = True
        if self._last_ems_param_change_ts != 0.0:
            self._dev_soc_352_unapplied += 1
            return
        if isinstance(value, (int, float)) and 0.0 <= value <= 100.0:
            parsed["ems_app_surplus_pct"] = int(value)
        else:
            # Same rule as the 96/13 remap (ADR-011): a value the EMS never
            # populated is an explicit None, not a reading and not a gap.
            parsed["ems_app_surplus_pct"] = None

    def _maybe_schedule_surplus_sync(self) -> None:
        """Schedule an auto-sync SET if the app's dev_soc echo diverges from
        the EMS internal sys_bat_backup_ratio.

        The EcoFlow app sets the surplus slider via cmd_id=112 with only
        wire field 4 (`dev_soc`). The device acknowledges (result=0) but
        does not propagate it into the EMS-side `sys_bat_backup_ratio`
        (field 3). The device does, however, echo the app-set value back
        via the cmd_id=13 EmsParamChangeReport message (`dev_soc`, mapped
        here to `ems_app_surplus_pct`). When that value diverges from
        `ems_backup_ratio_pct`, this method schedules a corrective
        both-field SET that brings the EMS in line (except R37x: fields 1, 2
        and 4; there `ems_backup_ratio_pct` is not reported, so the method
        returns at the missing-value guard below and writes nothing).

        ADR-013: a divergent (app, ems) pair gets at most
        `_SURPLUS_SYNC_MAX_WRITES` writes per process lifetime. A boundary
        value is not special-cased any more - it is simply the first
        measured instance of a pair the device will never reconcile: at
        app_int == 100 the EMS internally clamps `sys_bat_backup_ratio` to
        ~90 by design even though dev_soc / socDev hold the user value, and
        reissuing a SET would never close that gap. The general bound
        covers it the same way it covers every other unreconciled pair -
        two writes per EMS value, then silence at that value, until the app
        value or a user setting changes. An EMS value not reported before
        still gets its own two writes.

        The count is kept per EMS value, not for the latest one only (#436).
        On a PowerOcean pair both units most likely push their own EMS
        report into the same key, so on a pair parked at app=100 the value
        alternates between the two units' readings (90 and 0 in the log on
        file; no log line names the unit, so the attribution is inferred).
        Treating every change as "the device moved" re-armed the bound on
        each flip and wrote around the clock. A value seen before is not
        new information, so returning to it does not reopen the sync.
        """
        if self._shutdown:
            return
        app_val = self._device_data.get("ems_app_surplus_pct")
        ems_val = self._device_data.get("ems_backup_ratio_pct")
        if app_val is None or ems_val is None:
            return
        try:
            app_int = int(app_val)
            ems_int = int(ems_val)
        except (TypeError, ValueError):
            return

        record = self._surplus_sync_record
        # A changed app value abandons every pair the record was tracking,
        # even when the new report has already converged: a move in the
        # EcoFlow app to the value the EMS already holds is new intent, not
        # a continuation of a suppressed pair.
        if record is not None and record["app"] != app_int:
            record = None
            self._surplus_sync_record = None

        if app_int == ems_int:
            # Converged. An intact record is left alone here: an EMS that
            # echoes the written value once and then reverts must not
            # re-arm the loop at double the rate.
            return

        # Each EMS value keeps its own count. A value not reported before is
        # new information and starts at zero; a value already on record
        # continues where it stopped, however often the report flips away
        # from it and back (#436, the two units of a pair).
        writes = record["writes_by_ems"].get(ems_int, 0) if record is not None else 0
        if record is not None and writes >= _SURPLUS_SYNC_MAX_WRITES:
            if ems_int not in record["stopped_for"]:
                record["stopped_for"].add(ems_int)
                _LOGGER.info(
                    "PowerOcean surplus auto-sync (%s): EMS still reports "
                    "%d after %d writes of %d; no further writes at this value "
                    "until the app value or a user setting changes",
                    self.device_tag,
                    ems_int,
                    writes,
                    app_int,
                )
                self._log_event(
                    "surplus_auto_sync_stopped",
                    f"app={app_int} ems={ems_int} writes={writes}",
                )
            return

        # Suppress sync if the latest EmsParamChangeReport carrying the
        # `dev_soc` value is older than the user's most recent SET. The
        # ParamChange echo is event-driven and lags the EmsChangeReport
        # echo - if the user just pushed a new value in HA, the
        # ParamChange we still see may be the obsolete app-side mirror
        # of a value the user has now superseded. Without this guard the
        # auto-sync would reissue the *old* app value as a both-field
        # SET (except R37x: fields 1, 2 and 4), dragging HA back to the value
        # the user just left.
        if self._last_ems_param_change_ts <= self._last_user_surplus_set_ts:
            return
        now = time.monotonic()
        if now - self._last_app_surplus_sync_ts < APP_SURPLUS_SYNC_MIN_INTERVAL_S:
            return
        if now - self._last_user_surplus_set_ts < APP_SURPLUS_SYNC_USER_GRACE_S:
            return

        # A missing, None or non-numeric backup limit means the device's
        # own discharge floor is unknown. Guessing 0 here would move it to
        # the value that lets the battery discharge fully - a setting
        # nobody chose (ADR-011 decision 4, applied to this, its third
        # consumer of the pair) - so the write is refused the same way the
        # guards above refuse an unreadable app or ems value.
        backup_val = self._device_data.get("ems_discharge_lower_limit_pct")
        if backup_val is None:
            return
        try:
            backup_int = int(backup_val)
        except (TypeError, ValueError):
            return
        target_backup = min(backup_int, app_int)

        task = self._schedule_powerocean_soc_write(
            target_backup,
            app_int,
            name=f"PowerOcean surplus auto-sync {self.device_tag}",
        )
        if task is None:
            return
        self._last_app_surplus_sync_ts = now
        if record is None:
            record = SurplusSyncRecord(app=app_int, writes_by_ems={}, stopped_for=set())
            self._surplus_sync_record = record
        record["writes_by_ems"][ems_int] = writes + 1
        _LOGGER.info(
            "PowerOcean surplus auto-sync (%s): app=%d ems=%d -> SET both=%d",
            self.device_tag,
            app_int,
            ems_int,
            app_int,
        )
        self._log_event(
            "surplus_auto_sync",
            f"app={app_int} ems={ems_int}",
        )

    def mark_user_surplus_set(self) -> None:
        """Record a user-initiated surplus/backup change.

        The surplus auto-sync uses this timestamp to suppress stale
        app-side echoes, and this call also clears any auto-sync record
        (ADR-013 decision 2a): a user who corrects the sliders from Home
        Assistant starts fresh.
        """
        self._last_user_surplus_set_ts = time.monotonic()
        self._surplus_sync_record = None

    async def _async_flush_energy_state(self) -> None:
        """Flush energy integrator state to disk (non-blocking)."""
        await self.hass.async_add_executor_job(self._energy_integrator.flush)

    def seed_energy_total(self, key: str, total_kwh: float) -> None:
        """Seed the energy integrator with a restored HA sensor state.

        Recovers energy totals when the integrator state file was lost or
        corrupted: HA restores the sensor value across restarts, so the
        integrator continues from the restored total instead of zero. Calls
        restore_total, not set_total: a restored sensor state is not a
        device reading (ADR-010 addendum A1), so a restored value above the
        stored total is taken at once instead of becoming an unconfirmed
        candidate that only a device reading could later promote. A restored
        value at or below the stored total is ignored, so a stale restored
        value can never lower a live total. Keys that are not integrator
        metrics (e.g. cycle counters) are ignored.
        """
        if key not in self._energy_integrator_keys:
            return
        self._energy_integrator.restore_total(key, total_kwh)
        # A frame applied before this sensor was added (an accessory counter
        # waits for its first reading) may already have published the stale
        # file total. Republish the raised total, so the first state Home
        # Assistant writes is never below the restored one (#596).
        published = self._device_data.get(key)
        total = self._energy_integrator.get_total(key)
        if (
            isinstance(published, (int, float))
            and total is not None
            and round(total, 2) > published
        ):
            self._device_data[key] = round(total, 2)
            if self.data is not None and key in self.data:
                self.data[key] = round(total, 2)

    @property
    def _energy_integrator_keys(self) -> set[str]:
        """Keys the energy integrator owns end to end (ADR-010).

        `_integrate_energy` writes `_device_data[k]` for each of these keys
        from the return value of the `integrate`/`set_total` call that just
        ran for it: the resolved total when one exists, popped (not left at
        a stale value) when the call reports none. `_enforce_monotonic` must
        never touch these keys: the integrator is the sole monotonic
        authority for them, and letting the plain monotonic filter drop a
        lower device reading first would keep it from ever reaching
        `set_total`.
        """
        return set(self._power_to_energy.values()) | {
            energy_key for _, energy_key in self._energy_from_api
        }

    # Battery state derivation parameters (#63, #50).
    # These are class-level so tests can override without touching instance state.
    BATT_WINDOW_S = 120  # 2-minute rolling window (confirmation does the rest)
    BATT_MIN_SAMPLES = 10  # minimum samples before derivation is trusted
    BATT_OUTER_W = 150  # |avg| > 150W -> charging/discharging
    BATT_INNER_W = 50  # |avg| < 50W  -> standby
    BATT_MIN_HOLD_S = 120  # min seconds a state must be held before it can change
    BATT_CONFIRM_S = 600  # a diverging candidate must persist this long to commit

    def _derive_battery_state(self) -> None:
        """Derive battery charge/discharge state from a rolling-average power
        (#63, #50).

        The raw EMS field bp_chg_dsg_sta reports the controller MODE, not the
        physical state, so we override it from signed batt_w. Using the
        instantaneous value causes rapid flipping when solar and house load
        balance (morning/evening): batt_w swings between +1000W and -300W
        within seconds, and any threshold check flips with each sample.

        Strategy:
          1. Append current batt_w to a rolling buffer (timestamp, value).
          2. Drop samples older than BATT_WINDOW_S seconds.
          3. Compute the mean over the buffer.
          4. Apply thresholds to the mean, not the raw sample.
          5. A deadband between BATT_INNER_W and BATT_OUTER_W keeps prev state
             (and deliberately leaves any pending candidate untouched, so a
             brief dip into the deadband does not restart the confirmation).
          6. A transition requires the previous state to have been held for
             at least BATT_MIN_HOLD_S seconds.
          7. Confirmation gate: a candidate state that differs from the
             previous state must persist for BATT_CONFIRM_S seconds before
             the change is committed. Only the average returning to the
             previous state's band drops the pending candidate. The very
             first derived state (no previous state) commits immediately.

        Prefers signed `batt_w` when available, falls back to the derived
        charge/discharge power split for HTTP-only paths that never expose
        signed power directly.
        """
        batt_w = self._device_data.get("batt_w")
        if batt_w is None:
            charge_w = self._device_data.get("batt_charge_power_w")
            discharge_w = self._device_data.get("batt_discharge_power_w")
            if charge_w is None or discharge_w is None:
                return
            batt_w = charge_w - discharge_w

        now_mono = time.monotonic()
        self._batt_w_samples.append((now_mono, float(batt_w)))
        cutoff = now_mono - self.BATT_WINDOW_S
        self._batt_w_samples = [(t, v) for t, v in self._batt_w_samples if t >= cutoff]

        if len(self._batt_w_samples) < self.BATT_MIN_SAMPLES:
            return

        avg = sum(v for _, v in self._batt_w_samples) / len(self._batt_w_samples)
        prev = self._device_data.get("batt_charge_discharge_state")

        if avg > self.BATT_OUTER_W:
            derived = "charging"
        elif avg < -self.BATT_OUTER_W:
            derived = "discharging"
        elif abs(avg) < self.BATT_INNER_W:
            derived = "standby"
        else:
            return  # deadband: keep previous state

        if derived == prev:
            # Settled back into the previous state's band: drop any pending
            # candidate so a later divergence starts a fresh confirmation.
            self._batt_pending_state = None
            return

        hold_elapsed = now_mono - self._batt_state_changed_at
        if prev is not None and hold_elapsed < self.BATT_MIN_HOLD_S:
            return

        if prev is not None:
            # Confirmation gate (#50): the diverging candidate must persist
            # BATT_CONFIRM_S before the transition commits. Deadband samples
            # neither reset nor clear the pending timer (noreset semantics).
            if self._batt_pending_state != derived:
                self._batt_pending_state = derived
                self._batt_pending_since = now_mono
                _LOGGER.debug(
                    "Battery state for %s: avg(%ds)=%.1fW pending %s "
                    "(was %s, commit in %ds, n=%d)",
                    self.device_tag,
                    self.BATT_WINDOW_S,
                    avg,
                    derived,
                    prev,
                    self.BATT_CONFIRM_S,
                    len(self._batt_w_samples),
                )
                return
            confirm_elapsed = now_mono - self._batt_pending_since
            if confirm_elapsed < self.BATT_CONFIRM_S:
                return
            self._batt_pending_state = None

        self._device_data["batt_charge_discharge_state"] = derived
        self._batt_state_changed_at = now_mono
        _LOGGER.debug(
            "Battery state for %s: avg(%ds)=%.1fW -> %s "
            "(was %s, held %.0fs, confirmed %.0fs, n=%d)",
            self.device_tag,
            self.BATT_WINDOW_S,
            avg,
            derived,
            prev,
            hold_elapsed,
            now_mono - self._batt_pending_since if prev is not None else 0.0,
            len(self._batt_w_samples),
        )

    # ------------------------------------------------------------------
    # Energy integration (Riemann sum)
    # ------------------------------------------------------------------

    def _integrate_energy(self, parsed: dict[str, Any]) -> None:
        """Integrate power readings into energy totals via Riemann sum.

        Uses device-specific power → energy mappings from const.py.
        For API-provided energy totals, prefer those over Riemann sum.

        Each call site writes `_device_data` from its own return value
        (ADR-010), not from a lookup afterwards: `integrate` returns None on
        the seed-only first reading for a metric even though the integrator
        now holds an internal 0.0 for it (state_snapshot needs that 0.0 for
        diagnostics), so a value must be popped rather than resurrected at
        that placeholder. `set_total` mirrors the same contract - the
        resolved total, or None only when nothing has ever been established
        for that metric - so a reading it rejects or holds as an
        unconfirmed candidate restores the previous good value instead of
        letting the raw parsed value stand.
        """

        for power_key, energy_key in self._power_to_energy.items():
            power_w = parsed.get(power_key)
            if power_w is not None:
                total = self._energy_integrator.integrate(energy_key, abs(power_w))
                # Never 0.0 as the first published total of the solar clamp
                # counter, the one counter whose sensor is created on its
                # first reading: Home Assistant reads a later 0.0 on a
                # total_increasing sensor as a meter reset (#596). The counter
                # appears once it reaches 0.01 kWh. Every other counter keeps
                # publishing its total, 0.0 included.
                if (
                    power_key == SOLAR_CLAMP_POWER_KEY
                    and total is not None
                    and round(total, 2) <= 0
                    and energy_key not in self._device_data
                ):
                    continue
            elif energy_key in parsed:
                # F5 (plan-051-052-energy-guards review): the energy key can
                # arrive without its power key (e.g.
                # energy_stream.solarTotalEnergy without mpptPwr, since each
                # power key is itself conditional on its own HTTP source).
                # The integrator is still the sole monotonic authority for
                # this key (ADR-010 decision 3, _enforce_monotonic skips
                # it), so the frame's raw value must never stand unfiltered
                # - rewrite from get_total instead.
                total = self._energy_integrator.get_total(energy_key)
            else:
                continue
            if total is not None:
                self._device_data[energy_key] = round(total, 2)
            else:
                self._device_data.pop(energy_key, None)

        # API totals: prefer over Riemann sum (more accurate when available)
        for power_key, energy_key in self._energy_from_api:
            if energy_key in parsed:
                # API provided a total - use it (already set by parser)
                total = self._energy_integrator.set_total(
                    energy_key, parsed[energy_key]
                )
                if total is not None:
                    self._device_data[energy_key] = round(total, 2)
                else:
                    self._device_data.pop(energy_key, None)
            else:
                # No API total - integrate from power
                power_w = parsed.get(power_key)
                if power_w is not None:
                    total = self._energy_integrator.integrate(energy_key, abs(power_w))
                    if total is not None:
                        self._device_data[energy_key] = round(total, 2)
                    else:
                        self._device_data.pop(energy_key, None)
