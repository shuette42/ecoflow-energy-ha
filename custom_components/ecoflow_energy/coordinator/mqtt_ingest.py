"""MQTT message parsing and ingest for the EcoFlow device coordinator."""

from __future__ import annotations

import json
import logging
import re
import time
from typing import TYPE_CHECKING, Any

from ..const import (
    DEVICE_TYPE_DELTA,
    DEVICE_TYPE_DELTA3,
    DEVICE_TYPE_DELTA_PRO,
    DEVICE_TYPE_DELTA_PRO_ULTRA,
    DEVICE_TYPE_OCEAN2,
    DEVICE_TYPE_OCEAN_PRO,
    DEVICE_TYPE_POWEROCEAN,
    DEVICE_TYPE_POWERPULSE2,
    DEVICE_TYPE_POWERSTREAM,
    DEVICE_TYPE_SMART_HOME_PANEL_2,
    DEVICE_TYPE_SMART_METER,
    DEVICE_TYPE_SMART_PANEL_40,
    DEVICE_TYPE_SMARTPLUG,
    DEVICE_TYPE_SOLAR_TRACKER,
    DEVICE_TYPE_STREAM,
    DEVICE_TYPE_STREAM_AC5000,
    DEVICE_TYPE_WAVE3,
    RAW_FRAME_BUNDLE_HARD_CAP,
    RAW_FRAME_BUNDLE_MAX_BYTES,
    RAW_FRAME_MAX_BYTES,
    supports_powerheat,
)
from ..ecoflow.const import ocean2_ac_sign_inverted, ocean2_include_inv_phases
from ..ecoflow.frame_capture import (
    build_frame_entry,
    decode_cmd_headers,
    frame_budget,
    frame_key,
    is_proto_frame,
    sanitize_frame,
    write_frame_readings,
)
from ..ecoflow.parsers.delta import parse_delta_report
from ..ecoflow.parsers.delta3_http import parse_delta3_http_quota
from ..ecoflow.parsers.delta3_proto import (
    DELTA3_BARE_TIMES_KEY,
    delta3_bare_times,
    parse_delta3_bms_heartbeat,
    parse_delta3_cms_heartbeat,
    parse_delta3_display_property,
    parse_delta3_get_reply,
)
from ..ecoflow.parsers.delta_http import parse_delta_http_quota
from ..ecoflow.parsers.delta_pro_http import parse_delta_pro_http_quota
from ..ecoflow.parsers.delta_pro_ultra_proto import parse_delta_pro_ultra_message
from ..ecoflow.parsers.ocean2_proto import parse_ocean2_proto_message
from ..ecoflow.parsers.ocean_pro_proto import parse_hr51_proto_message
from ..ecoflow.parsers.powerocean_http import parse_powerocean_http_quota
from ..ecoflow.parsers.powerocean_proto import (
    HEATING_ROD_BARE_SHARE_REPORT_KEY,
    HEATING_ROD_POWER_SOURCE_TO_SENSOR,
    HEATPUMP_REPORT_KEY,
    flatten_heartbeat,
    remap_bp_keys,
    remap_ems_param_change_keys,
    remap_ems_state_keys,
    remap_ev_charging_keys,
    remap_ev_timer_task_keys,
    remap_heating_rod_keys,
    remap_heating_rod_power_source_keys,
    remap_heatpump_keys,
    remap_heatpump_power,
    remap_parallel_unit_keys,
    remap_proto_keys,
    remap_timer_task_keys,
    remap_tou_task_keys,
)
from ..ecoflow.parsers.powerpulse_proto import (
    RELAYED_WALLBOX_POWER_KEY,
    RELAYED_WALLBOX_SETTINGS_KEY,
    parse_powerpulse_message,
    parse_relayed_wallbox_power,
    parse_relayed_wallbox_settings,
)
from ..ecoflow.parsers.powerstream_http import parse_powerstream_quota
from ..ecoflow.parsers.smart_home_panel_2_proto import (
    parse_smart_home_panel_2_message,
)
from ..ecoflow.parsers.smart_meter_proto import parse_smart_meter_message
from ..ecoflow.parsers.smart_panel_40_proto import (
    PANEL_ACCESS_DEV_SLOTS_KEY,
    PANEL_CONTROLLABILITY_INVALID_KEY,
    PANEL_FULL_STATE_KEY,
    parse_hr61_proto_message,
)
from ..ecoflow.parsers.smartplug import (
    parse_smartplug_http_quota,
    parse_smartplug_report,
)
from ..ecoflow.parsers.solar_tracker_proto import parse_solar_tracker_message
from ..ecoflow.parsers.stream_ac5000_proto import parse_stream_ac5000_message
from ..ecoflow.parsers.stream_http import (
    parse_stream_quota,
    peek_stream_quota_values,
    unmapped_stream_quota_keys,
)
from ..ecoflow.parsers.stream_proto import parse_stream_proto_message
from ..ecoflow.parsers.wave3_proto import parse_wave3_message
from ..ecoflow.proto.runtime import (
    decode_proto_runtime_frame,
    decode_proto_runtime_headers,
)
from ..ecoflow.smart_panel_40_commands import parse_hr61_write_ack

_LOGGER = logging.getLogger(__name__)

# Command tuples a single bundle carries more than once, where the copies are
# not interchangeable. The first copy in header order is the read and the rest
# are dropped.
#
# The PowerOcean get-all reply carries its schedule list twice under one
# sequence number. The two are byte-identical in nine of the ten bundles of
# the reporter capture on #328, and in the tenth they disagree: the first copy
# omits the armed flag and the second carries it, 96 s after the schedule was
# disarmed from the app. The first copy is the current one there, so first
# wins. Merging by header order would decide the same thing the other way
# round and by accident, which is why the choice is made here instead.
#
# The feed-to-grid schedule list rides the same get-all reply and is treated
# the same way by analogy: no paired-unit capture carries `96/14`, so the
# only effect of listing it is that a disagreeing pair is counted.
_FIRST_COPY_WINS: frozenset[tuple[int, int]] = frozenset({(96, 10), (96, 14)})

# Two PowerOcean single-phase units run as a pair are one cloud device whose
# get-all reply carries every EMS message twice, one copy per unit, under one
# sequence number (#347, the reporter's diagnostics of 2026-09-05). In all
# thirteen bundles of that download the first copy is the unit doing the
# work and the second one repeats the same 121.5 W in every bundle over 55
# minutes, a cached state rather than a reading. Merging in header order let
# the second copy overwrite the first, so the integration showed the idle
# unit's frequency, phase, PV block and state of charge and the live pushes,
# which carry one copy, pulled the values back a minute later. So on the EMS
# command set the first copy wins, which is a no-op for a single unit.
#
# The battery pack heartbeat is the exception: its copies are one pack each,
# keyed by pack serial, and every one of them is a different device.
_PER_DEVICE_COPIES: frozenset[tuple[int, int]] = frozenset({(96, 7)})
_EMS_CMD_FUNC = 96


def _first_copy_wins(command: tuple[int | None, int | None]) -> bool:
    """Return whether a repeated command in one bundle keeps its first copy."""
    if command in _FIRST_COPY_WINS:
        return True
    return command[0] == _EMS_CMD_FUNC and command not in _PER_DEVICE_COPIES


# total_increasing keys that restart at 0 by design. The monotonic guard lets
# their reset through, because HA reads a drop below this fraction of the
# previous value as a new cycle (a drop of less than 10 % it books as a dip,
# a negative step in the statistics), so only that small drop is still dropped.
# Stream keys a Standard Mode entry takes from the JSON push only (#702).
STREAM_STANDARD_JSON_ONLY_KEYS: frozenset[str] = frozenset(
    {"grid_connection_state", "bms_cycles"}
)

# Markers a parse leaves for `_apply_data`; never part of a captured frame.
_APPLY_NOTES: frozenset[str] = frozenset(
    {
        HEATING_ROD_BARE_SHARE_REPORT_KEY,
        HEATPUMP_REPORT_KEY,
        DELTA3_BARE_TIMES_KEY,
        PANEL_ACCESS_DEV_SLOTS_KEY,
        PANEL_CONTROLLABILITY_INVALID_KEY,
        PANEL_FULL_STATE_KEY,
    }
)

_RESETS_BY_DESIGN: frozenset[str] = frozenset(
    {
        "ev_session_energy_wh",
        "ev_session_solar_energy_wh",
        "ev_session_grid_energy_wh",
        "ev_session_battery_energy_wh",
    }
)
_RESET_THRESHOLD = 0.9


def _collect_total_increasing_keys() -> frozenset[str]:
    """Collect all total_increasing sensor keys from the entity definitions.

    Derived from const.py so the monotonic guard cannot drift from the
    sensor definitions: any new total_increasing sensor is guarded
    automatically, except the keys in `_RESETS_BY_DESIGN`. Built once at
    module import; lookups stay O(1).
    """
    from .. import const as _const

    keys: set[str] = set()
    for name in dir(_const):
        if not re.fullmatch(r"[A-Z0-9]+_SENSORS", name):
            continue
        for item in getattr(_const, name):
            if item.state_class == "total_increasing":
                keys.add(item.key)
    return frozenset(keys - _RESETS_BY_DESIGN)


if TYPE_CHECKING:
    from ._typing import CoordinatorState as _Base
else:
    _Base = object


class MqttIngestMixin(_Base):
    """Mixin providing MQTT message parsing and monotonic enforcement."""

    # ------------------------------------------------------------------
    # MQTT message handling (called from Paho thread)
    # ------------------------------------------------------------------

    # Protobuf decoder output → sensor key mapping (F-001 fix)
    # Full chain: proto_field → runtime.py rename → this map → sensor key
    #   mppt_pwr    → solar       → solar_w
    #   sys_load_pwr→ home_direct → home_w
    #   bp_pwr      → batt_pb     → batt_w
    #   sys_grid_pwr→ grid_raw_f2 → grid_w
    #   bp_soc      → soc         → soc_pct
    # Keys with state_class=total_increasing must never decrease.
    # EcoFlow API occasionally returns slightly lower values (e.g. 461→460
    # for battery cycles, or 4408.259→4408.258 kWh for energy). Dropping
    # these regressions prevents HA Recorder warnings. The set is derived
    # from the const.py sensor definitions (single source of truth).
    _MONOTONIC_KEYS: frozenset[str] = _collect_total_increasing_keys()

    def _parse_stream_proto(self, payload: bytes) -> dict[str, Any] | None:
        """Parse a Stream protobuf frame, keeping one source per mode.

        Standard Mode reads the grid state and the cycle count from the JSON
        push, behind its pack 0 and positive-count checks (#702). A binary
        report on the same connection must not supply them a second time.
        """
        parsed = parse_stream_proto_message(payload, self.device_sn)
        if parsed and not self._enhanced_mode:
            for key in STREAM_STANDARD_JSON_ONLY_KEYS:
                parsed.pop(key, None)
        return parsed or None

    def _parse_ocean2_proto(self, payload: bytes) -> dict[str, Any] | None:
        """Parse an Ocean 2 frame with this serial's per-prefix handling.

        One helper for the get_reply and the property push so the AC sign and
        the inverter phase omission cannot drift between the two paths.
        """
        return parse_ocean2_proto_message(
            payload,
            invert_ac_sign=ocean2_ac_sign_inverted(self.device_sn),
            include_inv_phases=ocean2_include_inv_phases(self.device_sn),
        )

    def _enforce_monotonic(self, parsed: dict[str, Any]) -> dict[str, Any]:
        """Drop values that would decrease a total_increasing sensor.

        Skips keys the energy integrator owns end to end (ADR-010): for
        those, set_total is the sole monotonic authority, and dropping a
        lower device reading here would delete it from `parsed` before
        set_total ever saw it - the exact mechanism that kept a poisoned
        total from ever recovering.
        """
        integrator_keys = self._energy_integrator_keys
        for key in self._MONOTONIC_KEYS:
            if key in integrator_keys:
                continue
            if key in parsed and key in self._device_data:
                old = self._device_data[key]
                new = parsed[key]
                if (
                    isinstance(old, (int, float))
                    and isinstance(new, (int, float))
                    and new < old
                ):
                    del parsed[key]
        for key in _RESETS_BY_DESIGN:
            if key in parsed and key in self._device_data:
                old = self._device_data[key]
                new = parsed[key]
                if (
                    isinstance(old, (int, float))
                    and isinstance(new, (int, float))
                    and _RESET_THRESHOLD * old <= new < old
                ):
                    del parsed[key]
        return parsed

    def _on_mqtt_message(self, topic: str, payload: bytes) -> None:
        """Handle an incoming MQTT message (Paho thread).

        In Standard Mode, MQTT is only used for SET commands - data updates
        come from HTTP polling. Exception: Delta and Smart Plug subscribe
        to MQTT push for real-time data alongside HTTP polling (dual-source).
        In Enhanced Mode, MQTT is the primary source.
        """
        # Deliberate backstop, not a duplicate of the clear in
        # `_capture_raw_frame`. If `_parse_message` raises after it recorded
        # fields, the capture never runs and never clears them, so without
        # this reset they would be judged as part of the next frame.
        self._frame_unknown_fields = {}

        # SET reply tracking (all modes): log acknowledgement, do not process
        # as data. The same predicate the capture buckets on
        # (`frame_capture._topic_class`), so a reply can never route as a
        # reply here and then be filed among the telemetry there.
        if topic.endswith("/set_reply"):
            # Recorded for the same reason the write itself is, and it is not
            # the same evidence: a write frame says what was asked for, its
            # reply says whether the device took it. The replies to the vendor
            # app's own writes arrive here too, on a channel we share with it,
            # so the answer to a setting nobody here can send is on the wire
            # already. Recorded and then dropped, like the write: an echo of a
            # request is not a reading. Parsing stays off this path. First, so
            # nothing in front of it can keep the reply out of the capture.
            self._capture_raw_frame(topic, payload, None)
            # The reply body echoes the full serial in Standard Mode, and
            # reporters attach debug logs to public issues. Masked first and
            # truncated second, so the cut can never leave a serial fragment
            # too short for the mask to recognize. Only built when the line is
            # emitted: the mask is a full pass over the frame.
            if _LOGGER.isEnabledFor(logging.DEBUG):
                _LOGGER.debug(
                    "SET reply for %s: %s",
                    self.device_tag,
                    sanitize_frame(payload, [self.device_sn])[:200],
                )
            # The topic itself is not loggable: it is
            # /open/<cert_account>/<sn>/set_reply, so it carries the full
            # serial and the account identifier, and the event log goes into
            # a diagnostics download users are asked to attach to public
            # issues.
            #
            # Which broker answered is kept, because that is the question this
            # log exists for: a write goes out on the app channel, so an
            # acknowledgement arriving only on the open channel is a finding
            # rather than a detail. The channel is in the topic prefix and
            # carries no identifier of its own.
            channel = "app" if topic.startswith("/app/") else "open"
            self._log_event("set_reply", f"topic={channel}/set_reply")
            if self.device_type in (DEVICE_TYPE_DELTA3, DEVICE_TYPE_WAVE3):
                self._check_config_write_ack(payload)
            elif self.device_type == DEVICE_TYPE_OCEAN2:
                self._check_ocean2_ack(payload)
            elif self.device_type == DEVICE_TYPE_SMART_PANEL_40:
                self._check_hr61_write_ack(payload)
            return

        # A write, published by the vendor app and delivered to us because we
        # subscribed while the capture window is open. It is recorded and then
        # dropped, deliberately and without exception: a value somebody asked
        # the device for is not a value the device reported, and letting one
        # into the parser would publish a request as if it were a reading.
        # The check sits after `/set_reply` above, which returns first.
        if topic.endswith("/thing/property/set"):
            self._capture_raw_frame(topic, payload, None)
            self._log_event("app_write", "topic=app/set")
            return

        if not self._enhanced_mode and self.device_type not in (
            DEVICE_TYPE_DELTA,
            DEVICE_TYPE_DELTA3,
            DEVICE_TYPE_DELTA_PRO,
            DEVICE_TYPE_POWERSTREAM,
            DEVICE_TYPE_SMARTPLUG,
            DEVICE_TYPE_STREAM,
        ):
            return  # Standard Mode (no /quota push parser): ignore MQTT data
        parsed = self._parse_message(topic, payload)
        self._capture_raw_frame(topic, payload, parsed)
        if parsed:
            self._dispatch_to_loop(parsed)

    def _dispatch_to_loop(self, parsed: dict[str, Any]) -> None:
        """Hand parsed data to the event loop, or drop it during shutdown.

        This runs on the paho thread, which outlives the event loop: Home
        Assistant fires its stop event, waits, then closes the loop, and a
        device pushing every two seconds will land in that window. The
        dispatch then raises ``RuntimeError: Event loop is closed``, which
        the client reports as a warning about something no user can act on.

        Both guards are needed. The flag and the closed-loop check cover the
        ordinary case, and the ``RuntimeError`` covers the race between
        asking whether the loop is closed and posting to it - the answer can
        change in between, and there is no way to hold the loop open across
        those two lines from this thread.
        """
        if self._shutdown or self.hass.loop.is_closed():
            return
        try:
            self.hass.loop.call_soon_threadsafe(self._apply_data, parsed)
        except RuntimeError:
            # Only ever "Event loop is closed" here - call_soon_threadsafe
            # raises nothing else once the arguments are in hand.
            _LOGGER.debug(
                "Dropped a message for %s: the event loop closed mid-dispatch",
                self.device_tag,
            )

    def _capture_raw_frame(
        self,
        topic: str,
        payload: bytes,
        parsed: dict[str, Any] | None,
    ) -> None:
        """Record a protobuf frame for diagnostics (Paho thread).

        Captures what the device actually sent alongside what the parser made
        of it, so a mis-decoded device variant can be diagnosed from a
        diagnostics download alone. Only the app-auth push path is captured:
        the HTTP quota path already exposes its keys verbatim.

        Both wire formats are recorded. A device that pushes JSON is the
        case this used to miss entirely: the guard here asked for a
        protobuf frame, so switching the capture on for a Delta 2 Max
        produced a download with no frames at all, while the option
        promises it records what the device sends. The probe path for
        unsupported devices has captured JSON all along for exactly the
        reason it matters here - the key names are what a parser is built
        from (#287).

        The frame is truncated and the device serial is masked before storage.
        Capture never affects ingest - any failure is swallowed.
        """
        # Taken before the early return and cleared with it, so a frame the
        # capture skips cannot hand its fields to the next one.
        unknown = self._frame_unknown_fields
        self._frame_unknown_fields = {}
        if not self._enhanced_mode:
            return
        if parsed and parsed.keys() & _APPLY_NOTES:
            # The bare share report offer (#700) and the heat pump report
            # marker (#707) are notes for `_apply_data`, not readings this
            # frame carried.
            parsed = {
                key: value for key, value in parsed.items() if key not in _APPLY_NOTES
            }
        try:
            secrets = self._frame_secrets()
            if not is_proto_frame(payload):
                # A JSON payload carries no message headers, so the budget
                # cannot be derived from a message count the way a protobuf
                # bundle's is. The topic answers the same question: a
                # `get_reply` is a device's whole state by definition, and
                # that is the one frame a field layout is read from.
                #
                # The distinction is not academic. A Delta 2 Max answers
                # with 9488 B and the single-message budget kept 1024 of
                # them, so the first capture taken after JSON recording
                # arrived carried 11 % of the frame it was opened for - the
                # expansion battery keys start past the cut. That is the
                # same mistake `frame_budget` exists to prevent on the
                # protobuf side, made again on this one.
                json_budget = (
                    RAW_FRAME_BUNDLE_HARD_CAP
                    if "get_reply" in topic
                    else RAW_FRAME_MAX_BYTES
                )
                entry = {
                    "format": "json",
                    **build_frame_entry(
                        topic,
                        payload,
                        secrets,
                        json_budget,
                        parsed_keys=len(parsed) if parsed else 0,
                    ),
                }
                cmds = None
            else:
                # Decoded before the entry is built, not after: how many
                # messages the frame carries is what decides its byte
                # budget. One decode either way, and the headers still end
                # up in the entry.
                cmds = decode_cmd_headers(payload)
                entry = build_frame_entry(
                    topic,
                    payload,
                    secrets,
                    frame_budget(
                        cmds,
                        RAW_FRAME_MAX_BYTES,
                        RAW_FRAME_BUNDLE_MAX_BYTES,
                        RAW_FRAME_BUNDLE_HARD_CAP,
                    ),
                    parsed_keys=len(parsed) if parsed else 0,
                )
                entry["format"] = "proto"
                entry["cmds"] = cmds
            # Derived before the lock: the key comes out of the payload, and
            # the Paho thread should not hold the lock across that.
            key = frame_key(entry, payload, secrets)
            # The parsed readings decide whether this frame said something
            # its message type has never said, which is what keeps a
            # configuration readback from being thinned away by the
            # telemetry it arrives among. Values travel with the names
            # because a setting somebody just moved is a changed value of a
            # key the type has carried for hours, not a new key.
            #
            # Fields the proto binding does not declare count as readings
            # too. They are absent from `parsed`, so a device whose state
            # changes sit in such fields (Delta 3 USB, #685) would otherwise
            # show the novelty test nothing and lose the very frames a repeat
            # recording is taken for. A frame the parser returned nothing for
            # still carries them.
            readings = {**(parsed or {}), **unknown}
            # A protobuf write or reply is never parsed, so it would be
            # thinned among the app's periodic writes of its type and the one
            # rare write of a session lost (#835). The field numbers it
            # carries, and the small values of those fields, are its
            # readings: a field the type has not carried before, or a value
            # of it the type has not carried before, makes the frame novel
            # and keeps it. Derived before the lock for the same reason as
            # the key: it walks the payload.
            if not readings and entry["format"] == "proto":
                readings = write_frame_readings(entry["topic"], payload)
            with self._raw_frames_lock:
                self._raw_frames.add(key, entry, readings=readings or None)
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Raw frame capture failed", exc_info=True)

    def _record_unknown_fields(self, mapped: dict[str, Any]) -> None:
        """Hand a decoded message's undeclared field numbers to the coordinator.

        Runs on the Paho thread next to the frame capture, and like it must
        never cost a message: a diagnostics aid that can break ingest is worse
        than no diagnostics aid.
        """
        try:
            fields = mapped.get("_unknown_fields")
            cmd_key = mapped.get("_cmd_key")
            if isinstance(fields, dict) and isinstance(cmd_key, str):
                self.record_unknown_proto_fields(cmd_key, fields)
                # Kept for the frame capture, which runs right after the
                # parse on this same thread. Keyed by command and field
                # number so a bundled frame adds to it instead of replacing
                # it. It is not under the summary's caps. What bounds it is
                # that the decoder reports at most 40 numbers per message, the
                # stash is emptied after every frame, and a device's commands
                # and field numbers are a finite set.
                for number, value in fields.items():
                    self._frame_unknown_fields[f"unknown:{cmd_key}:{number}"] = value
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Unknown proto field capture failed", exc_info=True)

    def _frame_secrets(self) -> list[str]:
        """Return the identifiers that must be masked out of a stored frame."""
        secrets = [self.device_sn]
        if self._mqtt_client is not None:
            user_id = getattr(self._mqtt_client, "user_id", None)
            if isinstance(user_id, str):
                secrets.append(user_id)
        return secrets

    def _check_config_write_ack(self, payload: bytes) -> None:
        """Report a rejected ConfigWrite setting (Paho thread).

        Shared by Delta 3 and WAVE 3, both of which write over the same
        app-channel ConfigWrite envelope and get the same ACK shape back
        (header 254/18, pdata field 1 = the written field, field 2 = whether
        it took). A rejection means the user pressed a control and the
        device did not apply it, which is worth a warning. A successful
        write stays silent.
        """
        from ..ecoflow.delta3_commands import parse_config_write_ack

        ack = parse_config_write_ack(payload)
        if ack is None:
            return
        if ack.applied:
            _LOGGER.debug(
                "Setting applied on %s (field %s)", self.device_tag, ack.action_id
            )
            return

        if self.device_type == DEVICE_TYPE_WAVE3:
            # The set_reply topic is shared with the vendor app (see the
            # comment above this call), so a rejection here can belong to a
            # write the app made, not the user. `_config_writes_sent` is
            # written on the event loop in `async_send_wave3_set` and
            # `async_send_wave3_do_not_disturb` (set_commands.py) right before
            # the publish and read here on the Paho thread - one dict
            # assignment and one `.get`, safe under CPython's GIL. Nothing
            # we sent within the last 30 s for this field means the write
            # was not ours to warn about. Delta 3
            # keeps the unconditional warning below - its sender does not
            # record, and its app traffic has not shown this shape yet.
            # A missing action_id (the field absent from the ACK) can never
            # be a key in `_config_writes_sent`, so it already fell into the
            # "not sent by us" branch below - this just makes that visible
            # to the type checker instead of relying on `None` never
            # matching an int key.
            sent_at = (
                self._config_writes_sent.get(ack.action_id)
                if ack.action_id is not None
                else None
            )
            if sent_at is None or time.monotonic() - sent_at > 30:
                _LOGGER.debug(
                    "Device %s rejected a setting this integration did not "
                    "send (field %s, status %s)",
                    self.device_tag,
                    ack.action_id,
                    ack.config_ok,
                )
                return

        _LOGGER.warning(
            "Device %s rejected a setting (field %s, status %s) - "
            "the change was not applied",
            self.device_tag,
            ack.action_id,
            ack.config_ok,
        )
        self._log_event("set_rejected", f"field={ack.action_id}")

    def _check_ocean2_ack(self, payload: bytes) -> None:
        """Report a refused Ocean 2 write (Paho thread).

        The reply to the Backup Reserve is a `PropertyCmdAck` (254/38), the
        reply to the Storm Guard an action acknowledgement (254/37) that
        echoes its action id; both carry `cmd_ok` as a plain bool, so a
        refusal is an absent or zero field. Nothing in either is parsed into
        the store: it echoes the request, it does not report the device. The
        set_reply topic is shared with the vendor app, so a reply only
        counts as ours when it is the acknowledgement kind of a write this
        integration has in flight (`_ocean2_writes` is assigned on the event
        loop right before the publish and read here: a copy of the values is
        one call, safe under CPython's GIL) and arrives within the last
        30 s. A refused write is handed to the event loop, which puts its
        pre-write value back.
        """
        from ..ecoflow.ocean2_commands import (
            ACTION_STORM,
            parse_ocean2_action_ack,
            parse_ocean2_property_ack,
        )

        write = None
        cmd_ok = None
        for pending in list(self._ocean2_writes.values()):
            cmd_ok = pending.parse_ack(payload)
            if cmd_ok is not None:
                write = pending
                break
        if cmd_ok is None:
            # No write of ours in flight is waiting for this reply. It is still
            # read, so a refusal of somebody else's write is logged as such.
            cmd_ok = parse_ocean2_property_ack(payload)
            if cmd_ok is None:
                cmd_ok = parse_ocean2_action_ack(payload, ACTION_STORM)
        if cmd_ok is None:
            return
        if cmd_ok:
            _LOGGER.debug("Setting applied on %s", self.device_tag)
            return

        if write is None or not write.is_recent(time.monotonic()):
            _LOGGER.debug(
                "Device %s rejected a setting this integration did not send",
                self.device_tag,
            )
            return

        _LOGGER.warning(
            "Device %s rejected a setting (%s) - the change was not applied",
            self.device_tag,
            write.label,
        )
        self._log_event("set_rejected", write.event_detail)
        self.hass.loop.call_soon_threadsafe(self._ocean2_reject_write, write)

    def _check_hr61_write_ack(self, payload: bytes) -> None:
        """Match an HR61 ConfigWriteAck (254/18) to an in-flight write (Paho thread)."""
        pending = self._hr61_pending_write
        if pending is None:
            if _LOGGER.isEnabledFor(logging.DEBUG):
                other_ack = parse_hr61_write_ack(payload, expected_seq=None)
                if other_ack is not None and not other_ack.config_ok:
                    _LOGGER.debug(
                        "Device %s rejected an external circuit write (field %s)",
                        self.device_tag,
                        other_ack.action_id,
                    )
            return

        ack = parse_hr61_write_ack(payload, expected_seq=pending.seq)
        if ack is None:
            return
        if self._shutdown or self.hass.loop.is_closed():
            return
        try:
            self.hass.loop.call_soon_threadsafe(
                self._apply_hr61_write_ack, pending, ack
            )
        except RuntimeError:
            _LOGGER.debug(
                "Dropped an HR61 write ack for %s: the event loop closed mid-dispatch",
                self.device_tag,
            )

    def _parse_message(self, topic: str, payload: bytes) -> dict[str, Any] | None:
        """Parse an MQTT message payload."""
        # get_reply topic: /app/{userId}/{sn}/thing/property/get_reply
        if "get_reply" in topic:
            try:
                data = json.loads(payload)
                quota_map = (data.get("data") or {}).get("quotaMap")
                if isinstance(quota_map, dict) and quota_map:
                    if self.device_type == DEVICE_TYPE_DELTA:
                        return parse_delta_http_quota(quota_map)
                    if self.device_type == DEVICE_TYPE_DELTA3:
                        # Route through the community-researched field map;
                        # unmapped keys are dropped so raw quota keys never
                        # leak into the device data store.
                        parsed = parse_delta3_http_quota(quota_map)
                        return parsed if parsed else None
                    if self.device_type == DEVICE_TYPE_SMARTPLUG:
                        return parse_smartplug_http_quota(quota_map)
                    if self.device_type == DEVICE_TYPE_POWEROCEAN:
                        return parse_powerocean_http_quota(quota_map)
                    if self.device_type == DEVICE_TYPE_STREAM:
                        # Enhanced Mode reads the pack and the feed-in
                        # limit from protobuf only.
                        parsed = parse_stream_quota(
                            quota_map, proto_readings=not self._enhanced_mode
                        )
                        return parsed if parsed else None
                    return quota_map
            except (json.JSONDecodeError, UnicodeDecodeError):
                pass
            # Proto get_reply: binary protobuf
            if b"\x0a" in payload[:4]:
                if self.device_type == DEVICE_TYPE_POWEROCEAN:
                    return self._parse_powerocean_get_reply(payload)
                if self.device_type == DEVICE_TYPE_STREAM:
                    return self._parse_stream_proto(payload)
                if self.device_type == DEVICE_TYPE_STREAM_AC5000:
                    return parse_stream_ac5000_message(
                        payload, device_sn=self.device_sn
                    )
                if self.device_type == DEVICE_TYPE_SMART_METER:
                    return parse_smart_meter_message(payload)
                if self.device_type == DEVICE_TYPE_SOLAR_TRACKER:
                    return parse_solar_tracker_message(payload)
                # The WAVE 3 shares (254, 21)/(254, 22) with the Smart Meter
                # and the Stream AC Pro and means different fields by them,
                # so it routes by device type before the registry lookup.
                if self.device_type == DEVICE_TYPE_WAVE3:
                    return parse_wave3_message(payload)
                # PowerPulse 2 (#7, #247, PLAN-132): its own envelope on
                # cmd_func 2, never registered in any device-type registry
                # table - the parser decodes every header itself, the same
                # way the WAVE 3 parser above does.
                # Ocean 2 (#145): its own (254, 39) telemetry frame with
                # nested submessages, registered in no device-type table -
                # the parser decodes every header itself, the same shape as
                # the WAVE 3 and PowerPulse 2 above.
                if self.device_type == DEVICE_TYPE_OCEAN2:
                    return self._parse_ocean2_proto(payload)
                # Smart Panel 40 (#434, #814): full-state get_reply carries
                # module mask and access_dev equipment slots.
                if self.device_type == DEVICE_TYPE_SMART_PANEL_40:
                    return parse_hr61_proto_message(payload, full_state=True)
                # OCEAN Pro (#427): the panel's 254/21 table plus its own
                # fields and the pack heartbeat, incremental the same way.
                if self.device_type == DEVICE_TYPE_OCEAN_PRO:
                    return parse_hr51_proto_message(payload)
                # DELTA Pro Ultra (#464): its own `cmd_func` 2 headers, and
                # incremental as well. A frame with nothing the parser reads
                # returns None, the caller's "nothing to merge" signal.
                if self.device_type == DEVICE_TYPE_DELTA_PRO_ULTRA:
                    return parse_delta_pro_ultra_message(payload)
                # Smart Home Panel 2 (#464): its own `cmd_func` 12 headers,
                # incremental too. A frame with nothing the parser reads
                # returns None, the caller's "nothing to merge" signal.
                if self.device_type == DEVICE_TYPE_SMART_HOME_PANEL_2:
                    return parse_smart_home_panel_2_message(payload)
                if self.device_type == DEVICE_TYPE_POWERPULSE2:
                    return parse_powerpulse_message(payload)
                # DELTA 3 generation (#791): a full-read answer bundles the
                # status frame, the battery heartbeat and one BMS report per
                # pack. Every header is read; the state of charge and the
                # remaining discharge time are not (a placeholder, and an
                # estimate nothing refreshes), so they stay with the pushes.
                if self.device_type == DEVICE_TYPE_DELTA3 and self._enhanced_mode:
                    return parse_delta3_get_reply(
                        payload, on_header=self._record_unknown_fields
                    )
                return self._parse_proto_device_data(payload)
            return None

        # JSON topic: /open/{account}/{sn}/quota
        if topic.endswith("/quota"):
            try:
                data = json.loads(payload)
                if not isinstance(data, dict):
                    return None
                # Delta devices send {"typeCode": "pdStatus", "params": {...}}
                if self.device_type == DEVICE_TYPE_DELTA and data.get("typeCode"):
                    parsed = parse_delta_report(data)
                    return parsed if parsed else None
                # DELTA Pro in Standard mode: the Developer Portal documents
                # flat `params` with the same dot keys as the HTTP quota,
                # values as strings, so it goes through the same parser.
                # HTTP polling stays the source confirmed on hardware (#889).
                if self.device_type == DEVICE_TYPE_DELTA_PRO:
                    params = data.get("params")
                    if isinstance(params, dict) and params:
                        parsed = parse_delta_pro_http_quota(params)
                        return parsed if parsed else None
                    return None
                # Smart Plug MQTT reports: may use params/param envelope
                if self.device_type == DEVICE_TYPE_SMARTPLUG:
                    parsed = parse_smartplug_report(data)
                    return parsed if parsed else None
                # Delta 3 generation push: top-level cmdId/cmdFunc plus a
                # `param` object (sometimes `params`) with the same flat
                # camelCase keys. Prefer `param`, fall back to `params`, then
                # the flat dict. Always route through the field map so
                # unmapped keys never leak into _device_data.
                if self.device_type == DEVICE_TYPE_DELTA3:
                    payload_obj = data.get("param")
                    if not isinstance(payload_obj, dict):
                        payload_obj = data.get("params")
                    if not isinstance(payload_obj, dict):
                        payload_obj = data
                    parsed = parse_delta3_http_quota(payload_obj)
                    return parsed if parsed else None
                # Stream in Standard mode: flat camelCase JSON, optionally
                # wrapped in `param`/`params`. Routed through the field map so
                # raw quota keys never reach _device_data (#139).
                if self.device_type == DEVICE_TYPE_STREAM:
                    payload_obj = data.get("param")
                    if not isinstance(payload_obj, dict):
                        payload_obj = data.get("params")
                    if not isinstance(payload_obj, dict):
                        payload_obj = data
                    # Names of the keys the parser drops, for diagnostics
                    # (#702). Standard Mode only: this is the Developer API
                    # push, and Enhanced Mode has no such quota.
                    if not self._enhanced_mode:
                        if not self.stream_push_unmapped_keys_full:
                            self._note_stream_push_unmapped_keys(
                                *unmapped_stream_quota_keys(payload_obj)
                            )
                        # Values of a fixed key list; the names cap above
                        # must not stop them.
                        self._note_stream_push_peek(
                            *peek_stream_quota_values(payload_obj)
                        )
                    parsed = parse_stream_quota(
                        payload_obj, proto_readings=not self._enhanced_mode
                    )
                    return parsed if parsed else None
                # PowerStream in Standard mode: the vendor documents the
                # report as cmdId 1 / cmdFunc 20 carrying the same `20_1.`
                # keys the HTTP quota has, so it goes through the same field
                # map. HTTP polling stays the source that is confirmed on
                # hardware; this only shortens the wait between polls when
                # the device does push (#230).
                if self.device_type == DEVICE_TYPE_POWERSTREAM:
                    payload_obj = data.get("param")
                    if not isinstance(payload_obj, dict):
                        payload_obj = data.get("params")
                    if not isinstance(payload_obj, dict):
                        payload_obj = data
                    parsed = parse_powerstream_quota(payload_obj)
                    return parsed if parsed else None
                # PowerOcean sends flat {"params": {...}} or flat dicts
                if data.get("params"):
                    return data["params"]
                return data
            except (json.JSONDecodeError, UnicodeDecodeError):
                pass
            return None

        # /app/device/property/{sn} - JSON (Delta) or Protobuf (PowerOcean/SmartPlug)
        if payload[:1] == b"{":
            try:
                data = json.loads(payload)
                if isinstance(data, dict):
                    if self.device_type == DEVICE_TYPE_DELTA:
                        if data.get("typeCode"):
                            parsed = parse_delta_report(data)
                            return parsed if parsed else None
                        # Dot-notation format: {"params": {"pd.soc": 85, ...}}
                        params = data.get("params")
                        if isinstance(params, dict) and params:
                            return parse_delta_http_quota(params)
                    if self.device_type == DEVICE_TYPE_SMARTPLUG:
                        parsed = parse_smartplug_report(data)
                        return parsed if parsed else None
            except (json.JSONDecodeError, UnicodeDecodeError):
                pass
            return None

        if b"\x0a" in payload[:4]:
            try:
                # These families keep their own parsers and never reach the
                # command registry: (cmd_func, cmd_id) pairs are not unique
                # across device classes, and the Stream AC Pro uses the very
                # same (254, 21) main status frame as the Delta 3 generation.
                # Since ADR-024 the registry is keyed per device type as well,
                # so the split below is the parser choice, not the guard that
                # keeps one family from reading another family's message.
                if self.device_type == DEVICE_TYPE_STREAM:
                    return self._parse_stream_proto(payload)
                # Same reason: an ES22 shares (32, 2) and (32, 50) with the
                # Delta 3 generation but means different things by them.
                if self.device_type == DEVICE_TYPE_STREAM_AC5000:
                    return parse_stream_ac5000_message(
                        payload, device_sn=self.device_sn
                    )
                # The meter shares (254, 21) with the Stream AC Pro and means
                # a different set of fields by it, so it routes by device type
                # before any registry lookup, for the same reason as above.
                if self.device_type == DEVICE_TYPE_SMART_METER:
                    return parse_smart_meter_message(payload)
                # Solar Tracker (#339): its own (32, 1) report, routed by
                # device type for the same reason as the meter above.
                if self.device_type == DEVICE_TYPE_SOLAR_TRACKER:
                    return parse_solar_tracker_message(payload)
                # WAVE 3 (#161): shares (254, 21)/(254, 22) with the Smart
                # Meter and the Stream AC Pro and means different fields by
                # them, so it routes by device type for the same reason as
                # the meter above.
                if self.device_type == DEVICE_TYPE_WAVE3:
                    return parse_wave3_message(payload)
                # PowerPulse 2 (#7, #247, PLAN-132): its own envelope on
                # cmd_func 2, decoded header by header inside the parser and
                # registered in no device-type table, the same shape as the
                # WAVE 3 above. This is the bundled get_reply, which is where
                # the settings read-back (2/34) arrives.
                # Ocean 2 (#145): its own (254, 39) telemetry frame with
                # nested submessages, registered in no device-type table -
                # the parser decodes every header itself, the same shape as
                # the WAVE 3 and PowerPulse 2 above.
                if self.device_type == DEVICE_TYPE_OCEAN2:
                    return self._parse_ocean2_proto(payload)
                # Smart Panel 40 (#434, #814): incremental (254, 21) push -
                # omitted fields are unchanged, never zero or empty.
                if self.device_type == DEVICE_TYPE_SMART_PANEL_40:
                    return parse_hr61_proto_message(payload, full_state=False)
                # OCEAN Pro (#427): the panel's 254/21 table plus its own
                # fields and the pack heartbeat, incremental the same way.
                if self.device_type == DEVICE_TYPE_OCEAN_PRO:
                    return parse_hr51_proto_message(payload)
                # DELTA Pro Ultra (#464): its own `cmd_func` 2 headers, and
                # incremental as well. A frame with nothing the parser reads
                # returns None, the caller's "nothing to merge" signal.
                if self.device_type == DEVICE_TYPE_DELTA_PRO_ULTRA:
                    return parse_delta_pro_ultra_message(payload)
                # Smart Home Panel 2 (#464): its own `cmd_func` 12 headers,
                # incremental too. A frame with nothing the parser reads
                # returns None, the caller's "nothing to merge" signal.
                if self.device_type == DEVICE_TYPE_SMART_HOME_PANEL_2:
                    return parse_smart_home_panel_2_message(payload)
                if self.device_type == DEVICE_TYPE_POWERPULSE2:
                    return parse_powerpulse_message(payload)
                if self.device_type == DEVICE_TYPE_POWEROCEAN:
                    return self._parse_powerocean_proto_frame(payload)

                result = decode_proto_runtime_frame(
                    payload, device_type=self.device_type
                )
                self._record_unknown_fields(result.mapped)
                raw = {k: v for k, v in result.mapped.items() if not k.startswith("_")}
                # Delta 3 generation: status frame and battery heartbeat.
                # Both feed the same parser as the HTTP path, so the sensor
                # keys are identical in Standard and Enhanced Mode.
                if self.device_type == DEVICE_TYPE_DELTA3:
                    if result.mapped.get("_is_delta3_display"):
                        parsed = parse_delta3_display_property(raw)
                        # A time with no state: the apply resolves it against
                        # the direction last reported on this connection
                        # (#791). Only the pushed frame, never the full read,
                        # and only in Enhanced Mode: a Standard Mode client
                        # subscribes to this topic too but has no disconnect
                        # that would end the direction.
                        bare = delta3_bare_times(raw) if self._enhanced_mode else {}
                        if bare:
                            parsed[DELTA3_BARE_TIMES_KEY] = bare
                        return parsed if parsed else None
                    if result.mapped.get("_is_delta3_cms_heartbeat"):
                        parsed = parse_delta3_cms_heartbeat(raw)
                        return parsed if parsed else None
                    # The BMS heartbeat has no HTTP counterpart, so it maps
                    # onto its own `bms_` sensor keys instead of the shared
                    # quota path.
                    if result.mapped.get("_is_delta3_bms_heartbeat"):
                        parsed = parse_delta3_bms_heartbeat(raw)
                        return parsed if parsed else None
                if result.mapped.get("_is_energy_stream"):
                    return remap_proto_keys(raw)
                # Enhanced Mode: heartbeat with nested extraction
                if result.mapped.get("_is_ems_heartbeat"):
                    return flatten_heartbeat(raw)
                # Enhanced Mode: param change report (cmd_id=13). See
                # remap_ems_param_change_keys for what passes through and
                # what gets the placeholder guard (ADR-011).
                if result.mapped.get("_is_ems_param_change"):
                    return remap_ems_param_change_keys(raw) if raw else None
                # Enhanced Mode: EMS state report (cmd_id=17). Narrower
                # mapping than the change report, deliberately so.
                if result.mapped.get("_is_ems_state"):
                    parsed = remap_ems_state_keys(raw)
                    return parsed if parsed else None
                # Enhanced Mode: PowerPulse wallbox session, forwarded by the
                # PowerOcean. A system with no wallbox never sends this frame,
                # so the sensors stay absent rather than empty.
                if result.mapped.get("_is_ev_charging_param"):
                    parsed = remap_ev_charging_keys(raw)
                    return parsed if parsed else None
                # Enhanced Mode: change reports and battery heartbeat
                if result.mapped.get("_is_ems_change") or result.mapped.get(
                    "_is_bp_heartbeat"
                ):
                    if not raw:
                        return None
                    return remap_bp_keys(raw, self._bp_sn_to_index, self.device_sn)
                # Non-PowerOcean protobuf: SmartPlug heartbeats. The headers
                # are already decoded above, so hand them over instead of
                # decoding the same frame a second time.
                return self._parse_proto_device_data(payload, result.headers)
            except Exception:
                _LOGGER.debug(
                    "Protobuf decode error for %s", self.device_tag, exc_info=True
                )
            return None

        return None

    def _parse_powerocean_proto_frame(self, payload: bytes) -> dict[str, Any] | None:
        """Decode and merge every PowerOcean header in one MQTT envelope.

        Get-All replies contain many independent headers, while normal pushes
        contain one or two. Each header is decoded with its own command tuple,
        pdata and sequence number; unsupported and empty companion headers are
        ignored. This same path therefore covers both bundled replies and the
        existing single-header HJ31/HJ32 traffic.
        """
        merged: dict[str, Any] = {}
        # The envelope decode stays guarded because the get_reply caller has no
        # guard of its own and runs on the Paho thread.
        try:
            results = decode_proto_runtime_headers(
                payload, device_type=self.device_type
            )
        except Exception:
            _LOGGER.debug(
                "PowerOcean protobuf decode error for %s",
                self.device_tag,
                exc_info=True,
            )
            results = []

        # One malformed header must not cost the keys already merged from the
        # others, so every result is merged under its own guard.
        # Keyed on whatever (cmd_func, cmd_id) a header actually carries:
        # decoder.py decodes them as two independent proto fields, so a
        # malformed header can have one without the other. `_first_copy_wins`
        # already accepts `tuple[int | None, int | None]` for exactly that
        # reason - this declaration only had to catch up to it.
        first_copy: dict[tuple[int | None, int | None], bytes] = {}
        # Counted once per bundle, however many later copies disagree: the
        # question this answers is how often the choice of copy mattered, and
        # a bundle with three copies still only made one choice.
        bundle_diverged = False
        # A 212/33 that carried neither the total nor a share (#700).
        bare_power_source = False
        for result in results:
            try:
                header = result.headers[0] if result.headers else {}
                command = (header.get("cmd_func"), header.get("cmd_id"))
                if _first_copy_wins(command):
                    if command in first_copy:
                        # Only the schedule list is counted as divergent: a
                        # pair's two heartbeats always differ, and that is
                        # the pair, not a disagreement.
                        if (
                            command in _FIRST_COPY_WINS
                            and result.source != first_copy[command]
                        ):
                            bundle_diverged = True
                        continue
                    first_copy[command] = result.source

                self._record_unknown_fields(result.mapped)
                raw = {
                    key: value
                    for key, value in result.mapped.items()
                    if not key.startswith("_")
                }

                if result.mapped.get("_is_energy_stream"):
                    merged.update(remap_proto_keys(raw))
                    # A parallel pair's list (96/50) also carries one row per
                    # inverter (#436); a single unit's 96/33 carries none.
                    unit_rows = result.mapped.get("_unit_rows")
                    if unit_rows:
                        merged.update(
                            remap_parallel_unit_keys(unit_rows, self._unit_sn_to_index)
                        )
                    continue
                if result.mapped.get("_is_pv_inv_energy_stream"):
                    merged.update(raw)
                    continue
                if result.mapped.get("_is_ems_heartbeat"):
                    merged.update(flatten_heartbeat(raw))
                    continue
                if result.mapped.get("_is_ems_param_change"):
                    merged.update(remap_ems_param_change_keys(raw))
                    continue
                if result.mapped.get("_is_ems_state"):
                    merged.update(remap_ems_state_keys(raw))
                    continue
                if result.mapped.get("_is_ev_charging_param"):
                    merged.update(remap_ev_charging_keys(raw))
                    continue
                if result.mapped.get("_is_ev_timer_task"):
                    merged.update(remap_ev_timer_task_keys(raw))
                    continue
                if result.mapped.get("_is_heating_rod_param"):
                    rod = remap_heating_rod_keys(raw)
                    merged.update(rod)
                    # A rod drawing 0 W draws nothing from any source, so a
                    # share already published drops to 0 with it, without
                    # waiting for the next 212/33. Never created from here:
                    # this is the power report, not the share report, and a
                    # rod that never sent 212/33 gets no share sensors. The
                    # bare-212/33 rule (`_resolve_bare_share_report`) does
                    # create them, because there the rod itself sent the
                    # share report.
                    if rod.get("heating_rod_power_w") == 0.0:
                        for share_key in HEATING_ROD_POWER_SOURCE_TO_SENSOR.values():
                            if (
                                share_key in self._device_data
                                and share_key not in merged
                            ):
                                merged[share_key] = 0.0
                    continue
                if result.mapped.get("_is_heating_rod_power_source"):
                    merged.update(remap_heating_rod_power_source_keys(raw))
                    # The bare serial: no total and no share. Offered after
                    # the loop, decided in `_apply_data`.
                    if "hr_total_power" not in raw and not (
                        raw.keys() & HEATING_ROD_POWER_SOURCE_TO_SENSOR.keys()
                    ):
                        bare_power_source = True
                    continue
                # A PowerHeat heat pump on a PowerOcean Plus (#707). The
                # marker restarts the heat pump clock in `_apply_data`, on
                # the loop, which also decides whether its power is kept.
                # Other PowerOcean models are skipped: the layout was matched
                # on a Plus only.
                if result.mapped.get("_is_heatpump_report"):
                    heatpump = (
                        remap_heatpump_keys(raw)
                        if supports_powerheat(self.device_sn)
                        else {}
                    )
                    # Only a report with a valid temperature in it restarts
                    # the clock; one with a serial alone carries nothing.
                    if any(value is not None for value in heatpump.values()):
                        merged.update(heatpump)
                        merged[HEATPUMP_REPORT_KEY] = True
                    continue
                if result.mapped.get("_is_heatpump_power"):
                    if supports_powerheat(self.device_sn):
                        merged.update(remap_heatpump_power(raw))
                    continue
                # The scheduled charge tasks, the whole list at once. An empty
                # payload is an empty list rather than a header with nothing
                # in it, which is why this command decodes an empty payload at
                # all: it is the only frame that says a schedule was deleted.
                if result.mapped.get("_is_timer_task_list"):
                    merged.update(remap_timer_task_keys(raw, self._schedule_indices))
                    continue
                # The feed-to-grid schedule, the device's second task list on
                # its own header. Same empty-payload-is-a-deletion reasoning
                # as the timer list above.
                if result.mapped.get("_is_tou_task_list"):
                    merged.update(remap_tou_task_keys(raw, self._feed_schedule_indices))
                    continue
                if (
                    result.mapped.get("_is_ems_change")
                    or result.mapped.get("_is_bp_heartbeat")
                ) and raw:
                    merged.update(
                        remap_bp_keys(
                            raw,
                            self._bp_sn_to_index,
                            self.device_sn,
                        )
                    )
            except Exception:
                _LOGGER.debug(
                    "PowerOcean protobuf decode error for %s (%s)",
                    self.device_tag,
                    result.parse_path,
                    exc_info=True,
                )

        if bundle_diverged:
            self._schedule_divergent_bundles += 1

        # A bare 212/33 reads as all sources at 0 W, but only while Heating Rod
        # Power is known at 0 W (#700). This runs on the Paho thread ahead of
        # the apply queue, so the store here can lag a 212/8 still waiting to
        # be applied: only offer the report, `_apply_data` decides on the loop
        # (`_resolve_bare_share_report`). Offered after the loop, so a 212/8 in
        # the same envelope is in `merged` whatever the header order.
        if bare_power_source:
            merged[HEATING_ROD_BARE_SHARE_REPORT_KEY] = True

        # A coupled PowerPulse 2's settings, relayed on `241/3` (#553). They
        # belong to the wallbox, not to this device: `_apply_data` pops the
        # block and hands it to the wallbox's coordinator.
        relayed = parse_relayed_wallbox_settings(payload)
        if relayed:
            merged[RELAYED_WALLBOX_SETTINGS_KEY] = relayed
        # A coupled PowerPulse 2's charging power, relayed on `241/33` about
        # every 5 s while it charges (#691); its own heartbeat sends it once
        # a minute. Handed to the wallbox the same way as the settings.
        relayed_power = parse_relayed_wallbox_power(payload)
        if relayed_power:
            merged[RELAYED_WALLBOX_POWER_KEY] = relayed_power

        return merged or None

    def _parse_powerocean_get_reply(self, payload: bytes) -> dict[str, Any] | None:
        """Backward-compatible wrapper for existing coordinator tests."""
        return self._parse_powerocean_proto_frame(payload)

    def _parse_proto_device_data(
        self, payload: bytes, headers: list[dict[str, Any]] | None = None
    ) -> dict[str, Any] | None:
        """Parse SmartPlug/Delta protobuf heartbeat via generic wire decoder.

        `headers` may be supplied by a caller that already decoded the frame
        so the header decode does not run twice per message.
        """
        if self.device_type == DEVICE_TYPE_STREAM:
            return self._parse_stream_proto(payload)

        if headers is None:
            from ..ecoflow.proto.decoder import decode_header_message

            headers, _ = decode_header_message(payload)
        for hdr in headers or []:
            pdata_hex = hdr.get("pdata")
            if not pdata_hex:
                continue
            try:
                pdata = bytes.fromhex(pdata_hex)
            except Exception:
                continue

            if self.device_type == DEVICE_TYPE_SMARTPLUG:
                from ..ecoflow.parsers.smartplug import (
                    parse_smartplug_proto_heartbeat,
                )

                result = parse_smartplug_proto_heartbeat(pdata)
                if result:
                    return result

        return None
