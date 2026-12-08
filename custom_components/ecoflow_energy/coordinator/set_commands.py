"""SET command dispatch for the EcoFlow device coordinator."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import secrets
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from functools import partial
from typing import TYPE_CHECKING, Any, Literal, cast

from homeassistant.exceptions import HomeAssistantError

from ..const import (
    AUTH_METHOD_APP,
    DEVICE_TYPE_OCEAN2,
    DOMAIN,
    POWERGLOW_WRITE_WINDOW_S,
    POWEROCEAN_SCHEDULE_PREFIXES,
    POWEROCEAN_SOC_DEBOUNCE_S,
    POWEROCEAN_SOC_STATE_KEYS,
    POWERPULSE1_SN_PREFIX,
    POWERPULSE1_SWITCH_KEYS,
    POWERPULSE2_CHARGE_ACTION_PRECONDITION,
    POWERPULSE2_CHARGE_ACTION_WINDOW_S,
    POWERPULSE2_CHARGE_CURRENT_WINDOW_S,
    POWERPULSE2_CHARGE_MODE_OPTIONS,
    POWERPULSE2_CHARGE_MODE_WIRE,
    POWERPULSE2_MAX_CURRENT_WINDOW_S,
    POWERPULSE2_PHASE_SETTING_OPTIONS,
    POWERPULSE2_PHASE_SETTING_WIRE,
    POWERPULSE2_RELAYED_SETTINGS_MAX_AGE_S,
    POWERPULSE2_RELAYED_SETTINGS_WINDOW_S,
    POWERPULSE2_SETTINGS_FRESH_WAIT_S,
    POWERPULSE2_SETTINGS_MAX_AGE_S,
    POWERPULSE2_SETTINGS_WINDOW_S,
    ocean2_controls,
    powerpulse_control_allowed,
)
from ..ecoflow.const import (
    POWEROCEAN_FEED_SCHEDULE_POWER_MIN_W,
    POWEROCEAN_SCHEDULE_POWER_STEP_W,
    POWERPULSE2_DISPLAY_BLOCK_LEN_KEY,
    POWERPULSE2_DISPLAY_BLOCK_LENGTHS,
    POWERPULSE2_DISPLAY_BRIGHTNESS_STEPS,
    POWERPULSE2_DISPLAY_KEYS,
    POWERPULSE2_DISPLAY_SWITCH_KEYS,
    powerocean_soc_surplus_field,
    powerpulse2_display_value_valid,
    schedule_power_max_w,
    schedule_power_min_w,
    supports_powerocean_led_write,
)
from ..ecoflow.energy_stream import POWERPULSE_MIN_CURRENT_A, powerpulse_controls
from ..ecoflow.frame_capture import sanitize_frame
from ..ecoflow.stream_ac5000_commands import ChargeTaskMember
from ..entity import as_known_int

_LOGGER = logging.getLogger(__name__)

if TYPE_CHECKING:
    from ..ecoflow.cloud_mqtt import PublishPending
    from .core import EcoFlowDeviceCoordinator

# Marks a value that was absent from the store rather than present and None.
# The accessory platforms read a present key as a reading the device has sent,
# so a rollback has to be able to put absence back.
_UNSET = object()

# How long a STREAM AC 5000 task on/off write holds its value against a report
# that disagrees (#681), the same 5 s as the PowerOcean arming hold. It covers
# only the stale report that follows a write: +0.13 s in the #681 recording
# (twice) and +2.2 s on #234. A report that agrees ends the hold at once, and
# the first report after the window ends it either way and wins, so a toggle
# made in the app or a write the unit rejected shows from that report on.
STREAM_AC5000_TASK_ENABLED_HOLD_S = 5.0


@dataclass(frozen=True)
class _StreamChargeWrite:
    """A guarded charge write, optionally superseded by a reported replacement."""

    slot: int
    enabled: bool
    members: tuple[ChargeTaskMember, ...]
    echo: dict[str, Any]
    sent_at: float = field(default_factory=time.monotonic)
    # An empty set disallows a cached match until a complete task is reported.
    replacement_members: frozenset[str] | None = None
    deleted: bool = False
    awaiting_add: bool = False
    unsettled_publish: _StreamChargePublish | None = None
    require_readback: bool = False
    removal_origin: str | None = None


@dataclass
class _StreamChargePublish:
    """Keep the original SET fenced while its executor or MQTT can send it."""

    job: asyncio.Task[bool] | None = None
    queued: PublishPending | None = None
    settled_at: float | None = None

    def note_queued(self, pending: PublishPending) -> None:
        """Receive the queue check from the executor before its job completes."""
        self.queued = pending

    @staticmethod
    def consume_abandoned_result(job: asyncio.Task[bool]) -> None:
        """Retrieve an error if the service call has already been cancelled."""
        if not job.cancelled():
            job.exception()

    def readback_after(self) -> float | None:
        """Return when the publish first stopped being able to reach the wire."""
        # HA shutdown can cancel the executor Future before the worker
        # reports whether it queued a packet.
        if self.job is not None and (
            not self.job.done() or (self.job.cancelled() and self.queued is None)
        ):
            return None
        if self.queued is not None and self.queued():
            return None
        self.job = None
        self.queued = None
        if self.settled_at is None:
            self.settled_at = time.monotonic()
        return self.settled_at


# Ocean 2 read-back (Backup Reserve, PLAN-151; Storm Guard, PLAN-192). The read
# before a reserve write waits at most 5 s for a get-all answer; the follow-up
# requests go out 8 s and 30 s after either write and the pre-write value comes
# back at 35 s if no snapshot carried the written key since the 8 s request.
# The apply latency measured on the device is up to about 5 s, which the 8 s
# request clears.
_OCEAN2_SNAPSHOT_TIMEOUT_S = 5.0
_OCEAN2_READBACK_REQUEST_S = 8.0
_OCEAN2_READBACK_RETRY_S = 30.0
_OCEAN2_READBACK_EXPIRE_S = 35.0
# An acknowledgement within this long after our own write is attributed to it.
# The set_reply topic is shared with the vendor app, same rule as the WAVE 3.
_OCEAN2_OWN_WRITE_WINDOW_S = 30.0


@dataclass
class _Ocean2Write:
    """One Ocean 2 write (Backup Reserve, Storm Guard) while its read-back is pending.

    Created on the event loop right before the publish and read on the Paho
    thread by the acknowledgement check (`pre`, `sent_at`, `parse_ack`): a
    plain reference read, safe under CPython's GIL. `state_key` is the store
    key the write moves and the read-back must report, `pre` the device's own
    value of it from before the write (`_UNSET` when the store had none), the
    value a missing read-back or a refusal puts back. `parse_ack` reads this
    write's own acknowledgement out of a `set_reply` payload (`None` for a
    reply that answers something else), `label` and `event_detail` name the
    write in the log and the event log. `snapshot_seen` means a snapshot
    carrying `state_key` arrived since the 8 s request. `reported` means a
    snapshot carrying `state_key` arrived after this write's value was seeded,
    so the store holds a value the unit reported and no longer this write's
    seed; it is cleared once at seeding and never reset afterwards.
    `rejected` means the device refused this write, which can be known before
    the write's own coroutine has resumed from the publish (event loop only).
    """

    state_key: str
    pre: Any
    written: Any
    sent_at: float
    parse_ack: Callable[[bytes], bool | None]
    label: str
    event_detail: str
    handles: list[asyncio.TimerHandle] = field(default_factory=list)
    snapshot_seen: bool = False
    reported: bool = False
    rejected: bool = False

    def is_recent(self, now: float) -> bool:
        """Whether an acknowledgement arriving at `now` can be ours."""
        return now - self.sent_at <= _OCEAN2_OWN_WRITE_WINDOW_S

    def cancel_handles(self) -> None:
        for handle in self.handles:
            handle.cancel()
        self.handles.clear()


@dataclass(frozen=True)
class _SettingsWrite:
    """What one PowerPulse 2 settings write sends and waits for (PLAN-172).

    `fields` is the `EDevPileParamSet` write field number -> value map the
    payload builder takes, `expected_value` what the wallbox must report back
    on the write's state key, and `bit_mask` (switch-bits writes only) which
    bits of that reading count as the confirmation. `display` (PLAN-188) is
    the four known bytes of the display block, `(LED on, Screen on, LED
    brightness %, Screen brightness %)`: a display write sends that block
    alone through its own builder and leaves `fields` empty. `display_block_len`
    is the form of the snapshot the block was built on (6, or the 32-byte form
    a PowerOcean relays, #553) and is the form the write sends.
    """

    fields: dict[int, int]
    expected_value: float
    bit_mask: int | None = None
    display: tuple[int, int, int, int] | None = None
    display_block_len: int = 6

    def __post_init__(self) -> None:
        if self.display is not None and self.fields:
            raise ValueError("a display write sends the display block alone")
        if self.display is None and not self.fields:
            raise ValueError("a settings write needs fields or a display block")


class _SettingsReportNotFresh(HomeAssistantError):
    """A settings write found no usable settings report yet (#495).

    Raised by a write's `plan` when the latest settings report is missing or
    older than the age limit of `_settings_limits`, the two cases where the next
    report fixes it. `_async_write_powerpulse_settings` waits a bounded time
    for that report and raises this same error, with its own translation
    key, only when none arrives.
    """


def _report_confirmed(future: asyncio.Future[Any]) -> bool:
    """A device report already settled the write: it outranks whatever the
    publish returned (not connected, a failed send, a late acknowledgement
    timeout). A future cancelled at shutdown is not a confirmation."""
    return future.done() and not future.cancelled()


def _describe_amps(value: Any) -> str:
    """A reported current for an exception text, or that none arrived yet."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{value:g} A"
    return "no value yet"


def _describe_switch_bit(bits: Any, mask: int) -> str:
    """One reported settings switch bit as on/off, or no value yet."""
    if type(bits) is not int:
        return "no value yet"
    return "on" if bits & mask else "off"


# PLAN-188: the name the refusal text gives each display value, in the byte
# order of the display block (`POWERPULSE2_DISPLAY_KEYS`: `ev_led_enabled` is
# byte 0 ... `ev_screen_brightness_pct` byte 3).
_POWERPULSE2_DISPLAY_BYTES: tuple[tuple[str, str], ...] = tuple(
    zip(
        POWERPULSE2_DISPLAY_KEYS,
        ("LED indicator", "screen", "LED brightness", "screen brightness"),
        strict=True,
    )
)


def _describe_display(key: str, reported: Any) -> str:
    """One reported display value as the not-confirmed text shows it."""
    if not powerpulse2_display_value_valid(key, reported):
        return "no value yet"
    if key in POWERPULSE2_DISPLAY_SWITCH_KEYS:
        return "on" if reported else "off"
    return f"{reported} %"


class DeviceValueNotReported(Exception):
    """A write needs a value the device has not reported yet.

    Raised where the value is read rather than where the user-facing error is
    built, because the read has to happen inside the write lock. Platforms
    translate it into `raise_set_not_ready`.
    """


class ScheduleTaskConflict(Exception):
    """A STREAM AC 5000 power write has no single task it may change.

    Several settable tasks of the kind, only "Solar only" charge tasks, or an
    opposite task a whole-day task would overlap (#653). Nothing was sent.
    Platforms translate it into `raise_set_schedule_conflict`.
    """


@dataclass(frozen=True)
class _PowerOceanScheduleFamily:
    """The write-side plumbing that differs between the two schedule families.

    Everything else that touches a schedule write - the lock, the seed and
    rollback, the armed latch, and the `DeviceValueNotReported` checks - is
    one code path shared by both families in the two methods below. `Callable
    [..., bytes]` rather than a precise signature because the two builders
    disagree on one parameter's shape (`time_table` is a scalar int for the
    charge schedule, a short list for the feed-to-grid schedule).
    """

    build_payload: Callable[..., bytes]
    log_label: str
    power_label: str
    range_source: str
    power_bounds: Callable[[dict[str, Any], str], tuple[int, int]]
    read_echoed: Callable[[dict[str, Any], str, str], dict[str, Any]]


def _read_timer_task_echoed(
    data: dict[str, Any], prefix: str, slot: str
) -> dict[str, Any]:
    """Charge schedule: four scalar fields, every one of them required.

    `time_table` is the one decoded varint the read path publishes, and a
    `time_param` is on every captured task of this family.
    """
    echoed: dict[str, Any] = {}
    for name, suffix in (
        ("task_type", "type"),
        ("time_mode", "time_mode"),
        ("time_param", "time_param"),
        ("time_table", "time_table"),
    ):
        value = as_known_int(data.get(f"{prefix}{suffix}"))
        if value is None:
            raise DeviceValueNotReported(f"{slot} {suffix}")
        echoed[name] = value
    return echoed


def _read_tou_task_echoed(
    data: dict[str, Any], prefix: str, slot: str
) -> dict[str, Any]:
    """Feed-to-grid schedule: three required fields and one optional.

    `time_table` is a list of one or two windows, as the packed field on the
    wire carries it. `time_param` may be absent: the daily task (time_mode
    65) never carries it in any of the nine captured writes, so None means
    "omit field 2", not "the device has not reported it yet".
    """
    task_type = as_known_int(data.get(f"{prefix}type"))
    if task_type is None:
        raise DeviceValueNotReported(f"{slot} type")
    time_mode = as_known_int(data.get(f"{prefix}time_mode"))
    if time_mode is None:
        raise DeviceValueNotReported(f"{slot} time_mode")
    time_table = data.get(f"{prefix}time_table")
    if not (
        isinstance(time_table, list)
        and 1 <= len(time_table) <= 2
        and all(
            isinstance(value, int) and not isinstance(value, bool)
            for value in time_table
        )
    ):
        raise DeviceValueNotReported(f"{slot} time_table")
    return {
        "task_type": task_type,
        "time_mode": time_mode,
        "time_param": as_known_int(data.get(f"{prefix}time_param")),
        "time_table": time_table,
    }


def _schedule_power_bounds(data: dict[str, Any], device_sn: str) -> tuple[int, int]:
    """Charge schedule (`schedule`): pack-derived floor, prefix ceiling."""
    floor = schedule_power_min_w(as_known_int(data.get("bp_online_sum")))
    ceiling = schedule_power_max_w(device_sn)
    return floor, ceiling


def _feed_schedule_power_bounds(
    data: dict[str, Any], device_sn: str
) -> tuple[int, int]:
    """Feed-to-grid schedule (`feed_schedule`): fixed floor, device ceiling.

    Raises `DeviceValueNotReported` when the device has not reported its own
    feed limit yet - unlike the charge schedule, there is no model-derived
    fallback to check the write against.
    """
    del device_sn  # unused; kept so both bounds callables share one signature
    ceiling = as_known_int(data.get("ems_feed_power_limit_w"))
    if ceiling is None or ceiling <= POWEROCEAN_FEED_SCHEDULE_POWER_MIN_W:
        raise DeviceValueNotReported("feed power limit")
    return POWEROCEAN_FEED_SCHEDULE_POWER_MIN_W, ceiling


def _powerocean_schedule_families() -> dict[str, _PowerOceanScheduleFamily]:
    """Return the per-family table, one entry per `POWEROCEAN_SCHEDULE_PREFIXES`.

    The proto builders are imported lazily here, matching every other
    proto-builder import in this module (see `async_set_stream_soc_limits`
    below) - deferred to keep this module free of an import-time dependency
    on `..ecoflow.energy_stream`.
    """
    from ..ecoflow.energy_stream import (
        build_timer_task_set_payload,
        build_tou_task_set_payload,
    )

    return {
        "schedule": _PowerOceanScheduleFamily(
            build_payload=build_timer_task_set_payload,
            log_label="powerocean_schedule",
            power_label="charge power",
            range_source="this model accepts",
            power_bounds=_schedule_power_bounds,
            read_echoed=_read_timer_task_echoed,
        ),
        "feed_schedule": _PowerOceanScheduleFamily(
            build_payload=build_tou_task_set_payload,
            log_label="powerocean_feed_schedule",
            power_label="export power",
            range_source="the feed power limit allows",
            power_bounds=_feed_schedule_power_bounds,
            read_echoed=_read_tou_task_echoed,
        ),
    }


if TYPE_CHECKING:
    from ._typing import CoordinatorState as _Base
    from .core import EcoFlowDeviceCoordinator, PendingDeviceWrite
else:
    _Base = object


class SetCommandsMixin(_Base):
    """Mixin providing SET command dispatch and SoC debounce."""

    # ------------------------------------------------------------------
    # SET commands (switches, numbers)
    # ------------------------------------------------------------------

    async def async_set_soc_limits(
        self,
        max_charge_soc: int,
        min_discharge_soc: int,
    ) -> bool:
        """Send SoC limits to PowerOcean via WSS Protobuf (Enhanced Mode only).

        Sends a SysBatChgDsgSet message (cmd_func=96, cmd_id=112) with
        2 fields: charge upper limit and discharge lower limit.
        """
        if not self._enhanced_mode:
            _LOGGER.warning(
                "SoC limit SET requires Enhanced Mode (%s)", self.device_tag
            )
            return False
        if self._mqtt_client is None or not self._mqtt_client.is_connected():
            _LOGGER.warning(
                "Cannot send SoC limits - MQTT not connected (%s)", self.device_tag
            )
            return False

        from ..ecoflow.energy_stream import build_soc_limit_set_payload

        payload = build_soc_limit_set_payload(max_charge_soc, min_discharge_soc)
        ok = await self.hass.async_add_executor_job(
            partial(self._mqtt_client.send_proto_set, payload, wait=True),
        )
        if ok:
            _LOGGER.debug(
                "SoC limits sent: max=%d, min=%d (%s)",
                max_charge_soc,
                min_discharge_soc,
                self.device_tag,
            )
            self._log_event(
                "set_soc_limits", f"max={max_charge_soc}, min={min_discharge_soc}"
            )
        else:
            _LOGGER.warning("SoC limits SET failed (%s)", self.device_tag)
            self._log_event(
                "set_soc_limits_fail", f"max={max_charge_soc}, min={min_discharge_soc}"
            )
        return ok

    async def async_set_powerocean_soc_debounced(
        self,
        backup_reserve_pct: int,
        solar_surplus_pct: int,
    ) -> bool:
        """Coalesce rapid-fire SoC SET requests (HA slider drag) into one frame.

        HA's Number-Entity emits one async_set_native_value call per 5%-step
        when the user drags the slider, producing 5-10 SETs in <1 s. The
        device cannot keep wire field 3 (sys_bat_backup_ratio, EMS; not sent
        to the R37x family, which is written with fields 1, 2 and 4) and
        field 4 (dev_soc, App-Layer) in sync at that cadence, so the two
        fields drift apart and the user sees stale values in HA or the
        EcoFlow app. This method stores the latest (backup, solar) and
        defers the actual MQTT SET by `POWEROCEAN_SOC_DEBOUNCE_S`. Each
        new call within the window resets the timer, so only the final
        value reaches the device.

        Returns True synchronously - the caller should treat this as an
        accepted user request and apply the optimistic UI value. The
        actual SET runs asynchronously and may still fail; failures are
        logged via the underlying async_set_powerocean_soc.
        """
        if self._shutdown:
            return False
        if not self._enhanced_mode:
            _LOGGER.warning(
                "PowerOcean SoC SET requires Enhanced Mode (%s)",
                self.device_tag,
            )
            return False
        if backup_reserve_pct > solar_surplus_pct:
            _LOGGER.warning(
                "PowerOcean SoC SET rejected locally: backup_reserve (%d) > "
                "solar_surplus (%d). Device requires backup <= solar.",
                backup_reserve_pct,
                solar_surplus_pct,
            )
            return False

        self._powerocean_soc_request_revision += 1
        revision = self._powerocean_soc_request_revision
        self._powerocean_soc_latest_outcome = None
        if not self._powerocean_soc_cycle_open:
            # A cycle is opening. This is the last moment the device values
            # are still in _device_data: the caller applies its optimistic
            # value the instant this returns True, so a snapshot taken later
            # - in the flush, as the first version of this did - captures the
            # requested value and "rolling back" to it changes nothing.
            #
            # The gate is the open cycle, not the pending value. The flush
            # clears the pending value when it starts, so a drag arriving
            # while its write is still in flight would look like a fresh
            # window and snapshot the failing write's optimistic values.
            self._powerocean_soc_generation += 1
            self._powerocean_soc_cycle_open = True
            self._powerocean_soc_before = {
                key: self._device_data.get(key)
                for key in POWEROCEAN_SOC_STATE_KEYS
                if key in self._device_data
            }

        self._powerocean_soc_pending = (backup_reserve_pct, solar_surplus_pct)
        self._powerocean_soc_pending_revision = revision
        if self._powerocean_soc_debounce_unsub is not None:
            self._powerocean_soc_debounce_unsub.cancel()
        handle: asyncio.TimerHandle | None = None

        def _timer_fired() -> None:
            # call_later never runs inline, so assignment has completed before
            # this callback can execute.
            assert handle is not None
            self._powerocean_soc_debounce_fired(handle)

        handle = self.hass.loop.call_later(POWEROCEAN_SOC_DEBOUNCE_S, _timer_fired)
        self._powerocean_soc_debounce_unsub = handle
        return True

    def _claim_powerocean_soc_pending(
        self,
    ) -> tuple[tuple[int, int], int, int] | None:
        """Claim the current pending values before another window can replace them."""
        pending = self._powerocean_soc_pending
        if pending is None:
            return None
        self._powerocean_soc_pending = None
        revision = self._powerocean_soc_pending_revision
        self._powerocean_soc_pending_revision = 0
        self._powerocean_soc_active_revisions.add(revision)
        return (
            pending,
            self._powerocean_soc_generation,
            revision,
        )

    def _powerocean_soc_debounce_fired(
        self,
        handle: asyncio.TimerHandle,
    ) -> None:
        """Start the flush owned by *handle*, ignoring stale callbacks."""
        if self._shutdown or self._powerocean_soc_debounce_unsub is not handle:
            return
        self._powerocean_soc_debounce_unsub = None
        claim = self._claim_powerocean_soc_pending()
        if claim is None:
            return

        # ConfigEntry tasks are eager on supported HA versions. Gate the
        # coroutine until its identity is in our set, otherwise a no-op or
        # shutdown-time flush could finish before it can be tracked.
        tracked = asyncio.Event()

        async def _run_tracked_flush() -> None:
            await tracked.wait()
            await self._flush_powerocean_soc(claim)

        task = self._entry.async_create_task(
            self.hass,
            _run_tracked_flush(),
            name=f"PowerOcean SoC flush {self.device_tag}",
        )
        self._powerocean_soc_flush_tasks.add(task)
        task.add_done_callback(self._powerocean_soc_flush_done)
        tracked.set()

    def _powerocean_soc_flush_done(self, task: asyncio.Task[None]) -> None:
        """Forget exactly the flush task that completed."""
        self._powerocean_soc_flush_tasks.discard(task)

    def _powerocean_soc_write_done(self, task: asyncio.Future[bool]) -> None:
        """Forget exactly the coordinator-owned direct write that completed."""
        self._powerocean_soc_write_tasks.discard(task)
        # ConfigEntry reports task failures too, but retrieving the result here
        # avoids an unobserved-exception warning if it finishes before unload.
        if task.cancelled():
            return
        task.exception()

    def _schedule_powerocean_soc_write(
        self,
        backup_reserve_pct: int,
        solar_surplus_pct: int,
        *,
        name: str,
    ) -> asyncio.Task[object] | None:
        """Create and identity-track a direct SoC write without a start race."""
        if self._shutdown:
            return None
        tracked = asyncio.Event()

        async def _run_tracked_write() -> bool:
            await tracked.wait()
            return await self.async_set_powerocean_soc(
                backup_reserve_pct, solar_surplus_pct
            )

        task = self._entry.async_create_task(
            self.hass,
            _run_tracked_write(),
            name=name,
        )
        self._powerocean_soc_write_tasks.add(task)
        task.add_done_callback(self._powerocean_soc_write_done)
        tracked.set()
        return task

    def _resolve_powerocean_soc_cycle(self, generation: int) -> None:
        """Resolve a cycle only after its pending and claimed work settles."""
        if (
            self._shutdown
            or generation != self._powerocean_soc_generation
            or not self._powerocean_soc_cycle_open
            or self._powerocean_soc_debounce_unsub is not None
            or self._powerocean_soc_pending is not None
            or self._powerocean_soc_active_revisions
            or self._powerocean_soc_latest_outcome is None
        ):
            return

        latest_succeeded = self._powerocean_soc_latest_outcome
        self._powerocean_soc_cycle_open = False
        self._powerocean_soc_latest_outcome = None
        if latest_succeeded:
            return

        # The latest request failed. Reconcile the optimistic sliders to the
        # newest request that actually reached the device, or to the snapshot
        # captured before this cycle if no request succeeded.
        before = dict(self._powerocean_soc_before)
        for key in POWEROCEAN_SOC_STATE_KEYS:
            if key in before:
                self.set_device_value(key, before[key])
                if self.data is not None:
                    self.data[key] = before[key]
            else:
                self._device_data.pop(key, None)
                if self.data is not None:
                    self.data.pop(key, None)
        # The entities hold a 5 s optimistic lock and would ignore the update
        # below without advancing the rollback generation.
        self._write_rollback_generation += 1
        self.async_update_listeners()

    async def _flush_powerocean_soc(
        self,
        claim: tuple[tuple[int, int], int, int] | None = None,
    ) -> None:
        """Send the most recent debounced SoC SET to the device.

        The service call returned before this runs, so a failure here can
        no longer be raised at the caller. What it must not do is leave the
        sliders showing a value the device never took: both entities applied
        an optimistic value on the way in, and on failure that value is the
        only thing left saying the write worked (issue #185).
        """
        if self._shutdown:
            return
        if claim is None and self._powerocean_soc_debounce_unsub is not None:
            # Manual flushes (used by tests and immediate internal callers)
            # own the currently visible handle. Timer callbacks claim their
            # handle and pending pair synchronously before creating a task.
            self._powerocean_soc_debounce_unsub.cancel()
            self._powerocean_soc_debounce_unsub = None
        if claim is None:
            claim = self._claim_powerocean_soc_pending()
        if claim is None:
            return
        pending, generation, revision = claim
        backup, solar = pending

        cancelled: asyncio.CancelledError | None = None
        try:
            delivered = await self.async_set_powerocean_soc(backup, solar)
        except asyncio.CancelledError as err:
            # A cancelled flush is a settled failed revision. Reconcile it if
            # the coordinator is still live, then preserve cancellation for
            # the owner/shutdown collector.
            cancelled = err
            delivered = False
        except Exception:
            # Anything unexpected here would otherwise skip the rollback and
            # leave the optimistic value standing, which is the failure this
            # whole path exists to prevent.
            _LOGGER.debug("PowerOcean SoC flush raised", exc_info=True)
            delivered = False

        if self._shutdown:
            # Shutdown owns and clears the cycle before it waits for an
            # executor-backed publish. Its eventual result belongs to the old
            # coordinator and must not touch state or listeners after unload.
            if cancelled is not None:
                raise cancelled
            return

        if generation != self._powerocean_soc_generation:
            self._powerocean_soc_active_revisions.discard(revision)
            if cancelled is not None:
                raise cancelled
            return
        if delivered and revision > self._powerocean_soc_confirmed_revision:
            self._powerocean_soc_confirmed_revision = revision
            self._powerocean_soc_before = {
                POWEROCEAN_SOC_STATE_KEYS[0]: backup,
                POWEROCEAN_SOC_STATE_KEYS[1]: solar,
            }
        if revision == self._powerocean_soc_request_revision:
            self._powerocean_soc_latest_outcome = delivered
        self._powerocean_soc_active_revisions.discard(revision)
        self._resolve_powerocean_soc_cycle(generation)
        if cancelled is not None:
            raise cancelled

    async def async_set_powerocean_soc(
        self,
        backup_reserve_pct: int,
        solar_surplus_pct: int,
    ) -> bool:
        """Send the backup reserve / solar surplus pair to a PowerOcean.

        Wire: cmd_id=112 SysBatChgDsgSet with field 1=100 (sys_bat_chg_up_limit),
        field 2=backup (sys_bat_dsg_down_limit), field 4=solar_surplus
        (dev_soc), plus extended envelope (check_type, from=ios, device_sn).
        Field 3 (sys_bat_backup_ratio) carries the same surplus value on every
        unit except the PowerOcean Plus family (`R37x`), which does not report
        the counterpart of field 3 and whose recorded app writes (one R372)
        carry fields 1, 2 and 4 only; it is written that way
        (`powerocean_soc_surplus_field`). The legacy `async_set_soc_limits`
        only sends fields 1+2 and is silently ignored by the device for
        backup-reserve changes.
        """
        if self._shutdown:
            return False
        if not self._enhanced_mode:
            _LOGGER.warning(
                "PowerOcean SoC SET requires Enhanced Mode (%s)", self.device_tag
            )
            return False
        if self._mqtt_client is None or not self._mqtt_client.is_connected():
            _LOGGER.warning(
                "Cannot send PowerOcean SoC - MQTT not connected (%s)", self.device_tag
            )
            return False
        if backup_reserve_pct > solar_surplus_pct:
            _LOGGER.warning(
                "PowerOcean SoC SET rejected locally: backup_reserve (%d) > "
                "solar_surplus (%d). Device requires backup <= solar.",
                backup_reserve_pct,
                solar_surplus_pct,
            )
            return False

        from ..ecoflow.energy_stream import build_powerocean_soc_set_payload

        payload = build_powerocean_soc_set_payload(
            backup_reserve_pct,
            solar_surplus_pct,
            device_sn=self.device_sn,
            surplus_field=powerocean_soc_surplus_field(self.device_sn),
        )
        executor_job = self.hass.async_add_executor_job(
            partial(self._mqtt_client.send_proto_set, payload, wait=True),
        )
        self._powerocean_soc_write_tasks.add(executor_job)
        executor_job.add_done_callback(self._powerocean_soc_write_done)
        # Cancelling the coroutine cannot stop a worker thread already inside
        # send_proto_set. Shielding leaves the actual broker job tracked so
        # unload still waits for it before disconnecting MQTT.
        ok = await asyncio.shield(executor_job)
        if self._shutdown:
            # The executor job cannot be stopped once it has entered the MQTT
            # client. Its result belongs to the coordinator being unloaded,
            # so do not append a success/failure action after shutdown.
            return ok
        label = f"backup={backup_reserve_pct} solar={solar_surplus_pct}"
        if ok:
            _LOGGER.debug("PowerOcean SoC sent: %s (%s)", label, self.device_tag)
            self._log_event("set_powerocean_soc", label)
        else:
            _LOGGER.warning(
                "PowerOcean SoC SET failed: %s (%s)", label, self.device_tag
            )
            self._log_event("set_powerocean_soc_fail", label)
        return ok

    async def async_set_powerocean_work_mode(self, work_mode: int) -> bool:
        """Send SysWorkModeSet (cmd_id=98) for PowerOcean.

        Phase 1 supports only modes that work without sub-params:
        SELFUSE (0) and AI_SCHEDULE (12). TOU (1) and BACKUP (2) require
        TouParam/BackupParam and return result=1 if sent without them.
        """
        if not self._enhanced_mode:
            _LOGGER.warning(
                "Work-mode SET requires Enhanced Mode (%s)",
                self.device_tag,
            )
            return False
        if self._mqtt_client is None or not self._mqtt_client.is_connected():
            _LOGGER.warning(
                "Cannot send work-mode - MQTT not connected (%s)",
                self.device_tag,
            )
            return False

        from ..ecoflow.energy_stream import build_work_mode_set_payload

        payload = build_work_mode_set_payload(work_mode)
        ok = await self.hass.async_add_executor_job(
            partial(self._mqtt_client.send_proto_set, payload, wait=True),
        )
        if ok:
            _LOGGER.debug("Work-mode sent: %d (%s)", work_mode, self.device_tag)
            self._log_event("set_work_mode", str(work_mode))
        else:
            _LOGGER.warning("Work-mode SET failed: %d (%s)", work_mode, self.device_tag)
            self._log_event("set_work_mode_fail", str(work_mode))
        return ok

    # ------------------------------------------------------------------
    # PowerOcean scheduled tasks: charge schedule (96/125) and
    # feed-to-grid schedule (96/143, ADR-027 addendum, #381)
    # ------------------------------------------------------------------
    #
    # Both families are a slot the owner already created in the app, share
    # the arm/disarm/power operations, and go through the identical lock,
    # seed/rollback and DeviceValueNotReported checks below. What differs -
    # the wire builder, the log label, the power range and its wording, and
    # the shape of the echoed fields (one scalar window on the charge
    # schedule, a list of up to two on the feed-to-grid schedule, whose
    # `time_param` may be absent) - lives in the per-family table
    # (`_powerocean_schedule_families`); the two methods that use it never
    # branch on `family` themselves.

    async def async_set_powerocean_schedule_armed(
        self,
        family: str,
        task_index: int,
        armed: bool,
    ) -> bool:
        """Arm or disarm one scheduled task, on either schedule family.

        A short frame that carries nothing but the slot, so it needs no value
        from the last read. The slot itself still has to be there. A task the
        owner deletes in the app simply drops out of the device's task list,
        and the parser then retracts every key of that slot to None - which
        leaves the switch standing and toggleable, since a key that is present
        and None still counts as reported. Sending against a slot the device
        no longer holds would name a task that does not exist and then show it
        as armed, so an arming flag that is not a bool refuses the write.

        The flag is seeded before the send rather than after it, because a
        power change on the same slot has to carry the arming along and the
        two writes share this lock: a seed that lands after the next read
        would let that write send the flag it just replaced. The same seed is
        held against a device frame that was already in flight, for the window
        named by `POWEROCEAN_SCHEDULE_ARMED_LATCH_S`. A failed send puts the
        previous value back and drops the hold with it.

        A write that starts during unload is refused outright. Every state it
        touches - the seed, the hold, the rollback - belongs to a coordinator
        that is being torn down, and the same guard sits on the other
        PowerOcean writes for the same reason.

        Raises:
            ValueError: `family` is not a known PowerOcean schedule prefix.
        """
        if family not in POWEROCEAN_SCHEDULE_PREFIXES:
            raise ValueError(f"unknown PowerOcean schedule family {family!r}")
        config = _powerocean_schedule_families()[family]

        if self._shutdown:
            return False
        state_key = f"{family}_{task_index}_enabled"
        async with self._device_config_lock:
            previous = self.device_data.get(state_key)
            if not isinstance(previous, bool):
                raise DeviceValueNotReported(f"{family} {task_index} enabled")
            payload = config.build_payload(
                "arm" if armed else "disarm",
                task_index,
                device_sn=self.device_sn,
            )
            self._seed_device_values(**{state_key: armed})
            self.latch_schedule_armed(state_key, armed)
            if not await self.async_send_proto_set_command(
                payload, label=f"{config.log_label}_{task_index}_armed"
            ):
                self._seed_device_values(**{state_key: previous})
                self.clear_schedule_armed_latch(state_key)
                return False
            return True

    async def async_set_powerocean_schedule_power(
        self,
        family: str,
        task_index: int,
        power_w: int,
    ) -> bool:
        """Change the power of one scheduled task, on either schedule family.

        The full body carries the whole task, so the fields the device owns
        travel with it: the task type and the recurrence fields. They go out
        exactly as the last read reported them - composing a default for a
        missing one would rewrite the days and times the owner set in the
        app, which is the one thing this write refuses to risk, so an
        unreported field raises `DeviceValueNotReported` instead. The charge
        schedule requires all four echoed fields (type, time_mode, time_param,
        time_table); the feed-to-grid schedule requires three of them and
        treats a missing `time_param` as "omit it from the wire" rather than
        "not reported yet", because the daily task never carries that field on
        any captured frame (#381).

        The arming flag travels too. A full body clears it as a side effect,
        and the device's own task list confirms that a frame carrying field 4
        leaves the schedule armed, so the current flag is read and sent back.

        The power itself is checked against the range this family and model
        offer - see `_powerocean_schedule_families` - on the 100 W grid, and a
        value outside it raises `ValueError` rather than being rounded onto
        the grid.

        Refused during unload for the same reason as the arming write above.

        Raises:
            ValueError: `family` is not a known PowerOcean schedule prefix, or
                the requested power is outside the model's range or off the
                100 W grid.
        """
        if family not in POWEROCEAN_SCHEDULE_PREFIXES:
            raise ValueError(f"unknown PowerOcean schedule family {family!r}")
        config = _powerocean_schedule_families()[family]

        if self._shutdown:
            return False
        prefix = f"{family}_{task_index}_"
        async with self._device_config_lock:
            data = self.device_data

            echoed = config.read_echoed(data, prefix, f"{family} {task_index}")

            armed = data.get(f"{prefix}enabled")
            if not isinstance(armed, bool):
                raise DeviceValueNotReported(f"{family} {task_index} enabled")

            # The app's own range, checked here as well as on the entity: a
            # service call carries any number the caller likes, and the
            # entity's step and bounds only constrain the slider. Refused
            # rather than rounded - a value off the 100 W grid is one no app
            # has ever sent, so silently moving it would put a setpoint on the
            # wire that nobody asked for.
            floor, ceiling = config.power_bounds(data, self.device_sn)
            if power_w < floor or power_w > ceiling:
                raise ValueError(
                    f"{config.power_label} {power_w} W is outside the range "
                    f"{config.range_source} ({floor}-{ceiling} W)"
                )
            if power_w % POWEROCEAN_SCHEDULE_POWER_STEP_W:
                raise ValueError(
                    f"{config.power_label} {power_w} W is not a multiple of "
                    f"{POWEROCEAN_SCHEDULE_POWER_STEP_W} W"
                )

            state_key = f"{prefix}power_w"
            previous = data.get(state_key, _UNSET)
            payload = config.build_payload(
                "power",
                task_index,
                device_sn=self.device_sn,
                power_w=power_w,
                armed=armed,
                **echoed,
            )
            self._seed_device_values(**{state_key: power_w})
            if not await self.async_send_proto_set_command(
                payload, label=f"{config.log_label}_{task_index}_power"
            ):
                self._restore_device_values(**{state_key: previous})
                return False
            return True

    # ------------------------------------------------------------------
    # Stream BK-series SoC config writes (254/17)
    # ------------------------------------------------------------------

    async def async_set_stream_soc_limits(
        self,
        *,
        charge: int | None = None,
        discharge: int | None = None,
    ) -> bool:
        """Write the grouped Stream charge/discharge limit configuration.

        The app sends charge limit, discharge limit and backup reserve in one
        frame, so all three travel on every write. The two the caller did not
        touch are read from live telemetry and sent back unchanged; a default
        substituted for a missing one would rewrite a setting nobody asked to
        change, which is why an unreported value refuses the write instead.
        """
        from ..ecoflow.energy_stream import build_stream_soc_limits_payload

        async with self._device_config_lock:
            data = self.data or {}
            current_charge = as_known_int(data.get("max_charge_soc_pct"))
            current_discharge = as_known_int(data.get("min_discharge_soc_pct"))
            backup = as_known_int(data.get("backup_reserve_pct"))
            if current_charge is None or current_discharge is None or backup is None:
                raise DeviceValueNotReported("Stream SoC limits")

            requested_charge = current_charge if charge is None else charge
            requested_discharge = current_discharge if discharge is None else discharge

            payload = build_stream_soc_limits_payload(
                requested_charge,
                requested_discharge,
                backup,
                self.device_sn,
            )
            if not await self.async_send_proto_set_command(
                payload, label="stream_soc_limits"
            ):
                return False
            self._seed_device_values(
                max_charge_soc_pct=requested_charge,
                min_discharge_soc_pct=requested_discharge,
                backup_reserve_pct=backup,
            )
            return True

    async def async_set_stream_backup_reserve(self, reserve_pct: int) -> bool:
        """Write Stream backup reserve without racing a grouped limit write."""
        from ..ecoflow.energy_stream import build_stream_backup_reserve_payload

        async with self._device_config_lock:
            payload = build_stream_backup_reserve_payload(reserve_pct, self.device_sn)
            if not await self.async_send_proto_set_command(
                payload, label="stream_backup_reserve"
            ):
                return False
            self._seed_device_values(backup_reserve_pct=reserve_pct)
            return True

    async def async_set_powerocean_led_brightness(self, brightness_pct: int) -> bool:
        """Write the PowerOcean LED brightness (cmd 96/119, Discussion #638).

        The device answers with a 96/8 report carrying field 152, which lands
        on `ems_led_brightness` through the normal read path. The refusals
        below log at debug: the number does not exist in any of these states.
        """
        if self._shutdown:
            return False
        if not self._enhanced_mode or not supports_powerocean_led_write(self.device_sn):
            _LOGGER.debug("PowerOcean LED write not available (%s)", self.device_tag)
            return False
        if self._mqtt_client is None or not self._mqtt_client.is_connected():
            _LOGGER.debug(
                "Cannot send PowerOcean LED brightness - MQTT not connected (%s)",
                self.device_tag,
            )
            return False

        from ..ecoflow.energy_stream import build_powerocean_led_brightness_payload

        payload = build_powerocean_led_brightness_payload(
            brightness_pct, device_sn=self.device_sn
        )
        return await self.async_send_proto_set_command(
            payload, label="powerocean_led_brightness"
        )

    async def async_set_stream_led_brightness(self, brightness_pct: int) -> bool:
        """Write Stream LED brightness without racing another config write.

        This one reads nothing and seeds nothing: no other write consumes
        `led_brightness`, and the device reports the live value back on its
        own. It still takes the lock, so that every Stream config write goes
        out through one place. An exception here would be the only writer
        that a future grouped write could not see queued behind it.
        """
        from ..ecoflow.energy_stream import build_stream_led_brightness_payload

        async with self._device_config_lock:
            payload = build_stream_led_brightness_payload(
                brightness_pct, self.device_sn
            )
            return await self.async_send_proto_set_command(
                payload, label="stream_led_brightness"
            )

    async def async_set_stream_ac_outlet(self, outlet: int, turn_on: bool) -> bool:
        """Write a Stream AC outlet without racing another config write.

        Same reasoning as the LED brightness write above: this one reads
        nothing, so no update can be lost today. It goes through the lock so
        that every Stream config write leaves from one place, and a future
        grouped write sees it queued rather than in flight beside it.
        """
        from ..ecoflow.energy_stream import build_stream_ac_outlet_payload

        async with self._device_config_lock:
            payload = build_stream_ac_outlet_payload(
                outlet, turn_on, device_sn=self.device_sn
            )
            return await self.async_send_proto_set_command(
                payload, f"stream_ac_outlet_{outlet}"
            )

    async def async_set_stream_feed_in_control(self, turn_on: bool) -> bool:
        """Switch the Stream feed-in control on or off over the developer API.

        Standard Mode only: the write is the IoT Developer API quota PUT, so an
        app login (Enhanced Mode) is refused here as a second line behind the
        switch's own mode filter. The read-back is the polled `feedGridMode`.
        """
        from ..ecoflow.stream_commands import build_feed_in_control_command

        if self._auth_method == AUTH_METHOD_APP:
            _LOGGER.debug(
                "Feed-in control write refused for %s: no developer keys on an "
                "app login",
                self.device_tag,
            )
            return False

        async with self._device_config_lock:
            return await self._async_send_http_quota_set(
                build_feed_in_control_command(turn_on)
            )

    async def async_set_stream_ac5000_work_mode(self, option: str) -> bool:
        """Write the STREAM AC 5000 work mode under the config lock.

        The mode decides whether the two power setpoints act at all, so a
        setpoint write landing between this frame and the device's echo would
        act against the mode it is replacing.
        """
        from ..ecoflow.stream_ac5000_commands import (
            build_work_mode_payload as build_stream_ac5000_work_mode_payload,
        )

        async with self._device_config_lock:
            payload = build_stream_ac5000_work_mode_payload(option, self.device_sn)
            return await self.async_send_proto_set_command(
                payload, label="stream_ac5000_work_mode"
            )

    async def async_set_stream_ac5000_backup_socket(self, turn_on: bool) -> bool:
        """Write the STREAM AC 5000 backup socket under the config lock."""
        from ..ecoflow.stream_ac5000_commands import (
            build_backup_socket_payload as build_stream_ac5000_backup_socket_payload,
        )

        async with self._device_config_lock:
            payload = build_stream_ac5000_backup_socket_payload(turn_on, self.device_sn)
            return await self.async_send_proto_set_command(
                payload, label="stream_ac5000_backup_socket"
            )

    # ------------------------------------------------------------------
    # STREAM AC 5000 config writes (254/38)
    #
    # Each one reads what the device currently reports before it can send,
    # so the read and the send are one operation under
    # `_device_config_lock`. A caller that read first and sent after
    # would interleave with the other entity writing the same config field.
    # The values sent are seeded into the store before the lock is released,
    # for the same reason: a waiter deciding what to send must not see the
    # state from before the write it is queued behind. The Stream writes
    # above share both the lock and `_seed_device_values` for exactly these
    # two reasons.
    # ------------------------------------------------------------------

    async def async_set_stream_ac5000_soc_limits(
        self,
        *,
        charge: int | None = None,
        discharge: int | None = None,
    ) -> bool:
        """Write config field 29, which holds both SoC limits.

        The limit not being changed travels at its current value. Pass the one
        being set; the other is read here.
        """
        from ..ecoflow.stream_ac5000_commands import build_soc_limits_payload

        async with self._device_config_lock:
            data = self.data or {}
            if charge is None:
                charge = as_known_int(data.get("max_charge_soc_pct"))
            if discharge is None:
                discharge = as_known_int(data.get("min_discharge_soc_pct"))
            if charge is None or discharge is None:
                raise DeviceValueNotReported("SoC limits")
            # Raises ValueError on a pair the device would refuse.
            payload = build_soc_limits_payload(charge, discharge, self.device_sn)
            if not await self.async_send_proto_set_command(
                payload, label="stream_ac5000_soc_limits"
            ):
                return False
            self._seed_device_values(
                max_charge_soc_pct=charge, min_discharge_soc_pct=discharge
            )
            return True

    async def async_set_stream_ac5000_grid_output_power(self, power_w: int) -> bool:
        """Write config field 10, the grid-tied output setpoint.

        The two companion values the app sends with the setpoint are read
        here rather than passed in: they belong to the device, not to the
        caller, and a write that invented them would send one unit's numbers
        to another.
        """
        from ..ecoflow.stream_ac5000_commands import (
            build_grid_output_power_payload,
        )

        async with self._device_config_lock:
            data = self.data or {}
            field_4 = as_known_int(data.get("_grid_output_field_4"))
            field_5 = as_known_int(data.get("_grid_output_field_5"))
            if field_4 is None or field_5 is None:
                raise DeviceValueNotReported("grid-tied output power")
            payload = build_grid_output_power_payload(
                power_w, field_4, field_5, self.device_sn
            )
            if not await self.async_send_proto_set_command(
                payload, label="stream_ac5000_grid_output_power"
            ):
                return False
            self._seed_device_values(max_grid_output_power_w=power_w)
            return True

    async def async_set_stream_ac5000_grid_input_power(self, power_w: int) -> bool:
        """Write config field 10 subfield 2, the grid input setpoint.

        Nothing is read from the device first: the app writes this value on
        its own, without the companions the output setpoint travels with. The
        config lock is still held, because the frame names config field 10 and
        the output write names the same field.
        """
        from ..ecoflow.stream_ac5000_commands import (
            build_grid_input_power_payload,
        )

        async with self._device_config_lock:
            payload = build_grid_input_power_payload(power_w, self.device_sn)
            if not await self.async_send_proto_set_command(
                payload, label="stream_ac5000_grid_input_power"
            ):
                return False
            self._seed_device_values(max_grid_input_power_w=power_w)
            return True

    async def async_set_stream_ac5000_backup_reserve(
        self,
        *,
        enabled: bool | None = None,
        reserve_pct: int | None = None,
    ) -> bool:
        """Write config field 30, which holds the on/off flag and the level.

        The switch owns the flag and a number owns the level, so this is the
        one config write whose two halves live on different platforms.
        """
        from ..ecoflow.stream_ac5000_commands import build_backup_reserve_payload

        async with self._device_config_lock:
            data = self.data or {}
            if enabled is None:
                enabled = data.get("backup_reserve_enabled")
            if reserve_pct is None:
                reserve_pct = as_known_int(data.get("backup_reserve_pct"))
            if not isinstance(enabled, bool) or reserve_pct is None:
                raise DeviceValueNotReported("backup reserve")
            payload = build_backup_reserve_payload(enabled, reserve_pct, self.device_sn)
            if not await self.async_send_proto_set_command(
                payload, label="stream_ac5000_backup_reserve"
            ):
                return False
            self._seed_device_values(
                backup_reserve_enabled=enabled, backup_reserve_pct=reserve_pct
            )
            return True

    async def async_set_ocean2_backup_reserve(self, reserve_pct: int) -> bool:
        """Write the Ocean 2 Backup Reserve (fields 10 and 92) with a read-back.

        Raises `DeviceValueNotReported` (no fresh snapshot within 5 s, or
        field 92 missing from it) and `ValueError` (outside the model's
        floor..100, above the fresh field 92, or refused by the device before
        this call returned).
        False means the publish failed. Nothing is published for the first
        two raises other than the get-all that asks for the snapshot.

        The lower bound is the model's own `reserve_floor` (RE11 1, RE41 0,
        RE43 1, see `OCEAN2_CONTROLS`); the upper bound is field 92, except on
        a model with `reserve_ceiling_follows` (RE41), where the write sends
        `max(field 92, reserve)` as field 92 and the reserve may be 0..100
        whatever field 92 reads.

        The app always sends both fields, and field 92 is re-asserted at the
        value the device reports now (on the RE41 at least the new reserve),
        so the snapshot is requested inside the lock and the write waits for
        it. After the publish the written value is seeded and a request
        sequence confirms it (see `_arm_ocean2_readback`).
        """
        from ..ecoflow.ocean2_commands import (
            build_ocean2_backup_reserve_payload,
            parse_ocean2_property_ack,
        )

        row = ocean2_controls(self.device_sn)
        if row is None or row.reserve_floor is None:
            raise ValueError("Ocean 2 backup reserve is not available on this unit")
        if not row.reserve_floor <= reserve_pct <= 100:
            raise ValueError(
                f"Ocean 2 backup reserve must be {row.reserve_floor}..100, "
                f"got {reserve_pct}"
            )

        async with self._device_config_lock:
            client = self._mqtt_client
            if client is None or not client.is_connected():
                _LOGGER.debug(
                    "Cannot write Ocean 2 backup reserve - MQTT not connected (%s)",
                    self.device_tag,
                )
                return False

            # Cleared before the request goes out: `_apply_data` (event loop)
            # sets it when a frame carrying field 92 is in the store.
            self._ocean2_snapshot_event.clear()
            _LOGGER.debug("Ocean 2 get-all before write sent for %s", self.device_tag)
            if not await self.hass.async_add_executor_job(client.send_get_all):
                return False
            try:
                await asyncio.wait_for(
                    self._ocean2_snapshot_event.wait(), _OCEAN2_SNAPSHOT_TIMEOUT_S
                )
            except TimeoutError:
                _LOGGER.debug(
                    "No Ocean 2 snapshot within %.0f s for %s",
                    _OCEAN2_SNAPSHOT_TIMEOUT_S,
                    self.device_tag,
                )
                raise DeviceValueNotReported("Ocean 2 backup reserve") from None

            data = self.data or {}
            ratio = as_known_int(data.get("edev_soc_ratio_pct"))
            if ratio is None:
                raise DeviceValueNotReported("Ocean 2 backup reserve")
            if row.reserve_ceiling_follows:
                # The RE41 app raises field 92 with the reserve and never
                # lowers it, so the reserve is not capped by the reading.
                ratio_to_send = max(ratio, reserve_pct)
            elif reserve_pct > ratio:
                raise ValueError(
                    f"Ocean 2 backup reserve {reserve_pct} is above the "
                    f"device's own reading of {ratio}"
                )
            else:
                ratio_to_send = ratio

            payload = build_ocean2_backup_reserve_payload(
                reserve_pct, ratio_to_send, self.device_sn
            )
            return await self._ocean2_publish(
                payload,
                _Ocean2Write(
                    state_key="backup_reserve_pct",
                    pre=self._ocean2_last_reported("backup_reserve_pct"),
                    written=reserve_pct,
                    sent_at=time.monotonic(),
                    parse_ack=parse_ocean2_property_ack,
                    label="backup reserve",
                    event_detail="field=10",
                ),
                send_label="ocean2_backup_reserve",
                refusal=(
                    f"Ocean 2 backup reserve {reserve_pct} was refused by the device"
                ),
            )

    async def async_set_ocean2_storm_guard(self, enable: bool) -> bool:
        """Switch the Ocean 2 Storm Guard on or off with a read-back (PLAN-192).

        Raises `ValueError` (not an Enhanced Mode Ocean 2 of a model whose
        write is confirmed, or refused by the device before this call
        returned) and `DeviceValueNotReported` (the unit has not reported the
        switch yet, so there is no value to put back if the write is not
        confirmed). False means MQTT is down or the publish failed.

        Unlike the reserve there is no companion field and so no snapshot to
        read first. The device answers an action write (`254/37`) with an
        acknowledgement, but the acknowledgement is not the state: the switch
        is confirmed only by the next full snapshot, which is the one frame
        type that carries `storm_guard_enabled` (see `_arm_ocean2_readback`).
        """
        from ..ecoflow.ocean2_commands import (
            ACTION_STORM,
            build_ocean2_storm_guard_payload,
            parse_ocean2_action_ack,
        )

        row = ocean2_controls(self.device_sn)
        if (
            not self._enhanced_mode
            or self.device_type != DEVICE_TYPE_OCEAN2
            or row is None
            or row.storm_param_full is None
        ):
            raise ValueError("Ocean 2 storm guard is not available on this unit")

        async with self._device_config_lock:
            client = self._mqtt_client
            if client is None or not client.is_connected():
                _LOGGER.debug(
                    "Cannot write Ocean 2 storm guard - MQTT not connected (%s)",
                    self.device_tag,
                )
                return False

            pre = self._ocean2_last_reported("storm_guard_enabled")
            if not isinstance(pre, bool):
                raise DeviceValueNotReported("Ocean 2 storm guard")

            payload = build_ocean2_storm_guard_payload(
                enable, self.device_sn, full_param=row.storm_param_full
            )
            return await self._ocean2_publish(
                payload,
                _Ocean2Write(
                    state_key="storm_guard_enabled",
                    pre=pre,
                    written=enable,
                    sent_at=time.monotonic(),
                    parse_ack=partial(parse_ocean2_action_ack, action_id=ACTION_STORM),
                    label="storm guard",
                    event_detail=f"action={ACTION_STORM}",
                ),
                send_label="ocean2_storm_guard",
                refusal=(
                    f"Ocean 2 storm guard {'on' if enable else 'off'} "
                    "was refused by the device"
                ),
            )

    async def _ocean2_publish(
        self,
        payload: bytes,
        write: _Ocean2Write,
        *,
        send_label: str,
        refusal: str,
    ) -> bool:
        """Publish an Ocean 2 write, seed its value and arm its read-back.

        Runs inside `_device_config_lock`, which is what serialises the
        Backup Reserve and the Storm Guard against each other. The read-back
        that follows does not hold the lock, so each write owns one record
        per state key and the two confirmations run side by side.
        """
        previous = self._ocean2_writes.get(write.state_key)
        # Visible to the acknowledgement check before the publish returns.
        self._ocean2_writes[write.state_key] = write
        if not await self.async_send_proto_set_command(payload, label=send_label):
            if previous is None:
                self._ocean2_writes.pop(write.state_key, None)
            else:
                self._ocean2_writes[write.state_key] = previous
            return False
        if previous is not None:
            previous.cancel_handles()
        if write.rejected:
            # The refusal beat this continuation and has already put `pre`
            # back. Seeding now would overwrite that with the refused value.
            # The record goes too, so later frames are not matched to it.
            self._ocean2_writes.pop(write.state_key, None)
            raise ValueError(refusal)
        self._seed_device_values(**{write.state_key: write.written})
        # The seed replaces whatever a frame during the publish put in the
        # store, so the store holds this write's value again, not the unit's.
        write.reported = False
        self._arm_ocean2_readback(write)
        return True

    def _ocean2_last_reported(self, state_key: str) -> Any:
        """The value the unit last reported for `state_key` (`_UNSET` if none).

        What a missing read-back or a refusal puts back must be a value the
        device reported, never a seed. While an earlier write of this key is
        still unconfirmed the store holds that write's seed, so a second write
        takes the first one's `pre` instead; once a snapshot carrying the key
        has arrived the store holds the unit's own value again.
        """
        previous = self._ocean2_writes.get(state_key)
        if previous is not None and not previous.reported:
            return previous.pre
        return (self.data or {}).get(state_key, _UNSET)

    def _ocean2_is_current(self, write: _Ocean2Write) -> bool:
        """Whether `write` is still the record for its state key (event loop)."""
        return self._ocean2_writes.get(write.state_key) is write

    def _arm_ocean2_readback(self, write: _Ocean2Write) -> None:
        """Schedule the requests that confirm a written value (event loop).

        Property pushes never carry the reserve (field 10) and action pushes
        never carry the storm guard, so without a later snapshot a refused or
        clamped write would show the requested value for good.
        +8 s asks and resets the marker, +30 s asks again only when nothing
        carrying the key came back, +35 s puts the pre-write value back if
        that is still so. Each timer carries its own write: a newer write
        swaps the record before its publish returns, and a timer of the older
        one must not act on the newer one.
        """
        if self._shutdown:
            # Shutdown landed during the publish, after the cancel had already
            # run: nothing may be left armed on a stopped coordinator.
            return
        loop = self.hass.loop
        write.handles = [
            loop.call_later(
                _OCEAN2_READBACK_REQUEST_S, self._ocean2_readback_request, write
            ),
            loop.call_later(
                _OCEAN2_READBACK_RETRY_S, self._ocean2_readback_retry, write
            ),
            loop.call_later(
                _OCEAN2_READBACK_EXPIRE_S, self._ocean2_readback_expire, write
            ),
        ]

    def _cancel_ocean2_readback(self) -> None:
        """Drop the pending read-back sequences (shutdown, event loop)."""
        for write in list(self._ocean2_writes.values()):
            write.cancel_handles()
        self._ocean2_writes.clear()

    def _ocean2_send_get_all(self, reason: str) -> None:
        client = self._mqtt_client
        if client is None or not client.is_connected():
            _LOGGER.debug(
                "Ocean 2 get-all (%s) skipped for %s (not connected)",
                reason,
                self.device_tag,
            )
            return
        self.hass.async_add_executor_job(client.send_get_all)
        _LOGGER.debug("Ocean 2 get-all (%s) sent for %s", reason, self.device_tag)

    def _ocean2_readback_request(self, write: _Ocean2Write) -> None:
        if not self._ocean2_is_current(write):
            return
        # Frames that arrived before this request (the app's own polls during
        # the apply window) do not count as the answer to it.
        write.snapshot_seen = False
        self._ocean2_send_get_all("read-back")

    def _ocean2_readback_retry(self, write: _Ocean2Write) -> None:
        if not self._ocean2_is_current(write) or write.snapshot_seen:
            return
        self._ocean2_send_get_all("read-back retry")

    def _ocean2_readback_expire(self, write: _Ocean2Write) -> None:
        if not self._ocean2_is_current(write):
            return
        del self._ocean2_writes[write.state_key]
        if write.snapshot_seen:
            return
        _LOGGER.debug(
            "No Ocean 2 snapshot confirmed the %s for %s, "
            "restoring the value read before the write",
            write.label,
            self.device_tag,
        )
        self._ocean2_restore_write(write)
        self._log_event("readback_missing", write.event_detail)

    def _ocean2_restore_write(self, write: _Ocean2Write) -> None:
        """Put the pre-write value back and tell the entities (event loop)."""
        self._restore_device_values(**{write.state_key: write.pre})
        # The entities hold a 5 s optimistic lock after a write and would ignore
        # the update below; a new generation lifts it.
        self._write_rollback_generation += 1
        self.async_update_listeners()

    def _ocean2_reject_write(self, write: _Ocean2Write) -> None:
        """Take back `write` after the device refused it (event loop).

        Ignored when `write` is no longer the current record: a newer write
        replaced it, or its read-back ran out, and the store then holds
        another value than the one this refusal is about.
        """
        if not self._ocean2_is_current(write):
            return
        write.rejected = True
        self._ocean2_restore_write(write)

    def _note_ocean2_snapshot(self, parsed: dict[str, Any]) -> None:
        """Observe a parsed Ocean 2 frame for the writes in flight (event loop).

        Called from `_apply_data` after the frame is in the store, so a waiter
        woken by the event finds the fresh values already there.
        """
        if "edev_soc_ratio_pct" in parsed:
            self._ocean2_snapshot_event.set()
        for write in list(self._ocean2_writes.values()):
            if write.state_key not in parsed:
                continue
            write.snapshot_seen = True
            write.reported = True
            if parsed[write.state_key] != write.written:
                # May be the user's own change in the app on the shared topic.
                _LOGGER.debug(
                    "Ocean 2 %s reports %s %s, this integration wrote %s",
                    self.device_tag,
                    write.label,
                    parsed[write.state_key],
                    write.written,
                )

    async def async_set_stream_ac5000_task_power(
        self,
        kind: str,
        power_w: int,
    ) -> bool:
        """Set the power of the scheduled task of `kind`.

        This device has no direct power setpoint: a scheduled task is the
        setpoint. Which task that is, the parser decides, and the write acts on
        exactly that task (#653):

        - One settable task of this kind: it is updated in place under its own
          number, with its window, on/off state, source and charge limit as
          the device reported them. Only the watts change, so nothing else in
          the owner's schedule moves. That is what the app does, task by task,
          on every edit.
        - No task of this kind at all: a whole-day task is added.
        - Either way, a single whole-day task of the other kind, the shape only
          this integration writes, is removed first. Two whole-day tasks
          overlap and the device then acts on neither: on 2026-08-08 it sat at
          its 200 W base output under exactly that pair. A task of the other
          kind with the owner's own window is never removed: an update keeps
          its window and so cannot create an overlap, and an add next to it is
          refused.
        - Anything else (several settable tasks, only "Solar only" charge
          tasks, an opposite task with a window of its own): refused, nothing
          sent. Picking one would change a task the owner did not mean.
        """
        from ..ecoflow.stream_ac5000_commands import (
            MINUTES_PER_DAY,
            TASK_ADD,
            build_task_payload,
        )

        other = "discharge" if kind == "charge" else "charge"
        async with self._stream_task_lock, self._device_config_lock:
            if self._shutdown:
                return False
            data = self.data or {}
            if as_known_int(data.get(f"scheduled_{kind}_task_count")) == 0:
                # The device can assign any free slot to an ADD.
                removals = self._stream_charge_removals()
            elif kind == "discharge":
                discharge_slot = as_known_int(data.get("scheduled_discharge_task_slot"))
                removals = (
                    self._stream_charge_removals(discharge_slot)
                    if discharge_slot is not None
                    else []
                )
            else:
                removals = []
            fresh_removal_read = False
            for owner, removal in removals:
                if owner._stream_charge_writes.get(removal.slot) is not removal:
                    continue
                data = await self._async_settle_stream_charge_removal(owner, removal)
                fresh_removal_read = True
                if self._shutdown:
                    return False
            settled_charge_slot = None
            pending_add_slot = self._stream_pending_charge_add_slot()
            charge_slot = as_known_int(data.get("scheduled_charge_task_slot"))
            discharge_count = as_known_int(data.get("scheduled_discharge_task_count"))
            check_discharge_add = kind == "discharge" and discharge_count == 0
            slot = None
            if kind == "charge":
                slot = pending_add_slot if pending_add_slot is not None else charge_slot
                if slot is None and self._stream_charge_writes:
                    slot = next(iter(self._stream_charge_writes))
            elif (
                discharge_count == 0
                or as_known_int(data.get("scheduled_discharge_settable_count")) == 1
            ):
                # Both discharge paths can remove a whole-day charge task.
                slot = pending_add_slot
                if (
                    slot is None
                    and charge_slot is not None
                    and (
                        charge_slot in self._stream_charge_writes
                        or self._stream_charge_removals(charge_slot)
                    )
                    and self._stream_ac5000_whole_day_slot(
                        "charge", data, settled_charge_slot=charge_slot
                    )
                    == charge_slot
                ):
                    # The device may have replaced a group with a local task.
                    slot = charge_slot
                if (
                    slot is None
                    and discharge_count == 0
                    and as_known_int(data.get("scheduled_charge_task_count")) == 0
                    and self._stream_charge_writes
                ):
                    # The cache can look empty while a charge write is still
                    # pending. Validate the list against the newest write.
                    slot = max(
                        self._stream_charge_writes.values(),
                        key=lambda write: write.sent_at,
                    ).slot
                if slot is None:
                    slot = next(
                        (
                            write.slot
                            for write in self._stream_charge_writes.values()
                            if charge_slot in (None, write.slot)
                            and len(write.members) == 1
                            and write.echo.get("charge_source") == 1
                            and write.echo.get("start_min") == 0
                            and write.echo.get("end_min") == MINUTES_PER_DAY - 1
                        ),
                        None,
                    )

            if check_discharge_add and slot is None:
                if not fresh_removal_read:
                    data = await self._async_read_stream_task_list()
                    if self._shutdown:
                        return False
                reported_slot = as_known_int(data.get("scheduled_charge_task_slot"))
                if (
                    reported_slot is not None
                    and (
                        reported_slot in self._stream_charge_writes
                        or self._stream_charge_removals(reported_slot)
                    )
                    and self._stream_ac5000_whole_day_slot(
                        "charge", data, settled_charge_slot=reported_slot
                    )
                    == reported_slot
                ):
                    slot = reported_slot

            checked_slots: set[int] = set()
            while slot is not None:
                if slot in checked_slots:
                    raise DeviceValueNotReported("scheduled charge task slot")
                checked_slots.add(slot)
                report = await self._async_wait_for_stream_charge_write(
                    slot, force_read=kind == "discharge"
                )
                if self._shutdown:
                    return False
                if report is None:
                    break
                data = report
                settled_charge_slot = slot
                reported_slot = as_known_int(data.get("scheduled_charge_task_slot"))
                if reported_slot in (None, slot):
                    break
                if (
                    check_discharge_add
                    and self._stream_ac5000_whole_day_slot(
                        "charge", data, settled_charge_slot=reported_slot
                    )
                    is None
                ):
                    # The complete list already rules out making room for
                    # an ADD by removing the task it reports.
                    break
                slot = reported_slot
            if kind == "charge":
                target_slot = as_known_int(data.get("scheduled_charge_task_slot"))
                if target_slot is not None:
                    for owner, removal in self._stream_charge_removals(
                        target_slot, data=data
                    ):
                        data = await self._async_settle_stream_charge_removal(
                            owner, removal
                        )
                        if self._shutdown:
                            return False
            if (
                kind == "discharge"
                and (check_discharge_add or settled_charge_slot is not None)
                and self._stream_task_list_changed(data)
            ):
                raise DeviceValueNotReported("scheduled tasks changed during readback")
            task_count = as_known_int(data.get(f"scheduled_{kind}_task_count"))
            settable = as_known_int(data.get(f"scheduled_{kind}_settable_count"))
            if task_count is None or settable is None:
                # No task list read yet. Every get-all carries one, an empty
                # one included, so this clears with the next status frame.
                raise DeviceValueNotReported(f"scheduled_{kind}_task_count")

            other_count = as_known_int(data.get(f"scheduled_{other}_task_count"))
            if other_count is None:
                raise DeviceValueNotReported(f"scheduled_{other}_task_count")
            other_slot = (
                self._stream_ac5000_whole_day_slot(
                    other, data, settled_charge_slot=settled_charge_slot
                )
                if other_count == 1
                else None
            )

            update = None
            slot_max = as_known_int(data.get("scheduled_task_slot_max"))
            if settable == 1:
                update = self._build_stream_ac5000_task_update(kind, power_w, data)
            elif task_count or (other_count and other_slot is None):
                raise ScheduleTaskConflict(kind)
            elif slot_max is None:
                raise DeviceValueNotReported("scheduled_task_slot_max")

            # ADD can reuse any slot the device considers free. An empty list
            # cannot settle a different slot while its SET can still arrive.
            # Check before removing anything that would make room for an ADD.
            unsettled_charge_publish = any(
                write.unsettled_publish is not None
                for write in self._stream_charge_writes.values()
            ) or (update is None and bool(self._stream_charge_removals()))
            if other_slot is not None and (
                update is None or update[1] is None or len(update[1].members) == 1
            ):
                if unsettled_charge_publish:
                    raise DeviceValueNotReported("scheduled charge task publish")
                report_at = self._stream_charge_report_at
                if not await self._remove_stream_ac5000_task(other, other_slot, data):
                    return False
                if self._shutdown:
                    return False
                if kind == "discharge" and (
                    update is None or self._stream_charge_report_at != report_at
                ):
                    # The broker can acknowledge REMOVE before the device has
                    # removed it, or another task can appear during the wait.
                    data = await self._async_read_stream_task_list()
                    if self._shutdown:
                        return False
                    if self._stream_task_list_changed(data):
                        raise DeviceValueNotReported(
                            "scheduled tasks changed during readback"
                        )
                    remaining_charge = as_known_int(
                        data.get("scheduled_charge_task_count")
                    )
                    remaining_discharge = as_known_int(
                        data.get("scheduled_discharge_task_count")
                    )
                    if remaining_charge is None or remaining_discharge is None:
                        raise DeviceValueNotReported("scheduled tasks")
                    if remaining_charge or remaining_discharge > 1:
                        raise ScheduleTaskConflict(kind)
                    update = (
                        self._build_stream_ac5000_task_update(kind, power_w, data)
                        if remaining_discharge == 1
                        else None
                    )
                    reported_max = as_known_int(data.get("scheduled_task_slot_max"))
                    slot_max = (
                        None
                        if reported_max is None
                        else max(reported_max, slot_max or 0)
                    )

            if update is not None:
                payload, write = update
                if not await self._async_send_stream_task(
                    payload, f"stream_ac5000_{kind}_power", write
                ):
                    return False
                self._seed_device_values(**{f"scheduled_{kind}_power_w": power_w})
                return True

            if slot_max is None:
                raise DeviceValueNotReported("scheduled_task_slot_max")
            if unsettled_charge_publish:
                raise DeviceValueNotReported("scheduled charge task publish")
            if kind == "discharge" and self._stream_task_list_changed(data):
                raise DeviceValueNotReported("scheduled tasks changed during readback")

            self._warn_unless_custom_mode(kind, data)
            soc_target = as_known_int(data.get("scheduled_charge_soc_target"))
            charge_limit = 100 if soc_target is None else soc_target
            # The next free number, the way the app numbered its own add.
            new_slot = slot_max + 1
            write = None
            if kind == "charge" and self._stream_charge_writes:
                write = _StreamChargeWrite(
                    new_slot,
                    True,
                    (ChargeTaskMember(self.device_sn, charge_limit, power_w),),
                    {
                        "charge_source": 1,
                        "start_min": 0,
                        "end_min": MINUTES_PER_DAY - 1,
                        "time_mode": 1,
                        "time_param": 0,
                    },
                    awaiting_add=True,
                )
            if not await self._async_send_stream_task(
                build_task_payload(
                    kind,
                    0,
                    MINUTES_PER_DAY - 1,
                    power_w,
                    self.device_sn,
                    enabled=True,
                    operation=TASK_ADD,
                    charge_soc_target=charge_limit,
                    task_slot=new_slot,
                ),
                f"stream_ac5000_{kind}_power",
                write,
            ):
                return False
            # Seeded so a second write before the readback updates this task
            # rather than adding another one. The number is not: the device
            # decides where a task lands, and until the readback names it an
            # update refuses as "not ready" instead of naming a guess.
            self._seed_device_values(
                **{
                    f"scheduled_{kind}_power_w": power_w,
                    f"scheduled_{kind}_enabled": True,
                    f"scheduled_{kind}_start_min": 0,
                    f"scheduled_{kind}_end_min": MINUTES_PER_DAY - 1,
                    f"scheduled_{kind}_task_count": 1,
                    f"scheduled_{kind}_settable_count": 1,
                    "scheduled_task_slot_max": new_slot,
                }
            )
            return True

    async def async_set_stream_ac5000_task_enabled(
        self, slot: int, kind: str, enabled: bool
    ) -> bool:
        """Switch one scheduled task on or off by its number and kind (#681).

        One update entry, built from the task as the device last listed it:
        number, window, repeat and charging source come from the list and its
        echo (`scheduled_task_echo`), only `.3` changes. That is the app's own
        entry for this toggle. For the kind's settable task the power and the
        charge limit come from the `scheduled_{kind}_*` values instead, which
        also carry a power write the list has not shown yet. A grouped charge
        task keeps each member's settings in the same update entry.

        For the settable task `scheduled_{kind}_enabled` is seeded before the
        send and held against a disagreeing report for
        `STREAM_AC5000_TASK_ENABLED_HOLD_S` (the arming-flag hold, bound to
        this task number): the first report after the write is stale and can
        arrive before the send returns, and a power write that read it would
        send the old state back. Another task has no such value to hold. A
        failed send puts the previous value back and puts back the hold an
        earlier toggle left (or drops this one when there was none), but only
        while the settable task is still this one and its value is still the
        one sent, whether or not the hold has expired: a report during the
        send that named another task, changed or retracted the value is newer
        and stays. A newer report with the very value sent cannot be told
        from the seed, so the rollback then shows the old value until the
        next report.

        A write refused at unload is refused again once the lock is taken,
        since a toggle may have queued behind another write while unload
        began; a send that returns after unload began is rolled back and
        reported as not done.

        Raises:
            DeviceValueNotReported: no decoded task list, or no task with this
                number and kind in it.
            ValueError: the number is listed twice, the repeat is not daily
                or once, or a charge task has an unknown charging source.
        """
        from ..ecoflow.stream_ac5000_commands import TASK_UPDATE, build_task_payload

        if self._shutdown:
            return False
        async with self._stream_task_lock, self._device_config_lock:
            if self._shutdown:
                return False
            report = None
            if kind == "charge":
                pending_add_slot = self._stream_pending_charge_add_slot()
                if pending_add_slot is not None and pending_add_slot != slot:
                    report = await self._async_wait_for_stream_charge_write(
                        pending_add_slot
                    )
                target_report = await self._async_wait_for_stream_charge_write(slot)
                if target_report is not None:
                    report = target_report
            else:
                for owner, removal in self._stream_charge_removals(slot):
                    report = await self._async_settle_stream_charge_removal(
                        owner, removal
                    )
            if self._shutdown:
                return False
            data = report if report is not None else (self.data or {})
            if kind == "charge":
                for owner, removal in self._stream_charge_removals(slot, data=data):
                    data = await self._async_settle_stream_charge_removal(
                        owner, removal
                    )
                    if self._shutdown:
                        return False
            tasks = data.get("scheduled_tasks")
            echoes = data.get("scheduled_task_echo")
            if not isinstance(tasks, list) or not isinstance(echoes, dict):
                raise DeviceValueNotReported("scheduled_tasks")
            listed = [
                task
                for task in tasks
                if isinstance(task, dict) and task.get("slot") == slot
            ]
            entry = next((task for task in listed if task.get("kind") == kind), None)
            if entry is None:
                raise DeviceValueNotReported(f"scheduled task {slot} {kind}")
            if len(listed) > 1:
                raise ValueError(f"scheduled task {slot} is listed more than once")
            echo = echoes.get(slot)
            if not isinstance(echo, dict):
                raise DeviceValueNotReported(f"scheduled task {slot} {kind}")
            time_mode = echo.get("time_mode")
            if type(time_mode) is not int or time_mode not in (1, 4):
                # Only daily and once are decoded; the app reads a missing
                # repeat as weekly, so a guess would change the task.
                raise ValueError("repeat not supported")
            # A discharge task has no charging source; the builder ignores it.
            charge_source = echo.get("charge_source") if kind == "charge" else 1
            if (
                not isinstance(charge_source, int)
                or isinstance(charge_source, bool)
                or charge_source not in (0, 1)
            ):
                raise ValueError(f"charging source {charge_source} not supported")
            start = as_known_int(echo.get("start_min"))
            end = as_known_int(echo.get("end_min"))
            if start is None or end is None:
                raise DeviceValueNotReported(f"scheduled task {slot} {kind}")
            time_param = as_known_int(echo.get("time_param"))

            settable = slot == as_known_int(data.get(f"scheduled_{kind}_task_slot"))
            power_w = soc_target = None
            if settable:
                power_w = as_known_int(data.get(f"scheduled_{kind}_power_w"))
                soc_target = as_known_int(data.get("scheduled_charge_soc_target"))
            if power_w is None:
                power_w = as_known_int(entry.get("power_w"))
            if soc_target is None:
                soc_target = as_known_int(entry.get("soc_target"))

            members = (
                self._stream_ac5000_charge_members(
                    echo, None, track_singleton=slot in self._stream_charge_writes
                )
                if kind == "charge"
                else ()
            )
            payload = build_task_payload(
                kind,
                start,
                end,
                0 if power_w is None else power_w,
                self.device_sn,
                operation=TASK_UPDATE,
                enabled=enabled,
                charge_soc_target=100 if soc_target is None else soc_target,
                task_slot=slot,
                time_mode=time_mode,
                time_param=0 if time_param is None else time_param,
                charge_source=charge_source,
                charge_members=members,
            )
            state_key = f"scheduled_{kind}_enabled"
            previous = self._device_data.get(state_key, _UNSET)
            # An earlier toggle's hold, put back if this write is rolled back.
            previous_hold = self._schedule_armed_latch.get(state_key)
            previous_identity = self._schedule_armed_identity.get(state_key)
            if settable:
                self._seed_device_values(**{state_key: enabled})
                self.latch_schedule_armed(
                    state_key,
                    enabled,
                    hold_s=STREAM_AC5000_TASK_ENABLED_HOLD_S,
                    held_identity=(f"scheduled_{kind}_task_slot", slot),
                )
            sent = await self._async_send_stream_task(
                payload,
                f"stream_ac5000_{kind}_task_enabled",
                _StreamChargeWrite(slot, enabled, members, echo) if members else None,
            )
            if sent and not self._shutdown:
                return True
            # Roll back only while this write still owns the seed: the kind's
            # settable task is still this one and its value is still the one
            # sent. A report during the send that named another task, changed
            # or retracted the value is newer and stays. The hold may have
            # expired meanwhile, so it is no part of the test. Accepted corner:
            # a newer report with the very value seeded looks like our seed,
            # and the rollback then shows the old value until the next report.
            slot_key = f"scheduled_{kind}_task_slot"
            if (
                settable
                and as_known_int(self._device_data.get(slot_key)) == slot
                and self._device_data.get(state_key, _UNSET) is enabled
            ):
                self._restore_device_values(**{state_key: previous})
                latch = self._schedule_armed_latch.get(state_key)
                if (
                    latch is not None
                    and latch[0] is enabled
                    and self._schedule_armed_identity.get(state_key) == (slot_key, slot)
                ):
                    self.clear_schedule_armed_latch(state_key)
                    if previous_hold is not None:
                        self._schedule_armed_latch[state_key] = previous_hold
                        if previous_identity is not None:
                            self._schedule_armed_identity[state_key] = previous_identity
            return False

    def _seed_device_values(self, **values: Any) -> None:
        """Record values just sent, in both the store and the snapshot.

        A STREAM AC 5000 task's own number is deliberately never seeded. The
        device decides where a new task lands, so a guess here would put a
        fabricated number into the next removal. The real one arrives in the
        readback in seconds.
        """
        for key, value in values.items():
            self.set_device_value(key, value)
            if self.data is not None:
                self.data[key] = value

    def _restore_device_values(self, **values: Any) -> None:
        """Put values back after a failed write, forgetting absent ones.

        A key that was not in the store before the write has to go back to not
        being there, rather than back as a present None. The accessory
        platforms create a control the moment its reading exists, and a
        present None counts as one - so seeding it would build the entity for
        a slot the device has never described, and nothing would take it away
        again. Pass `_UNSET` for a value that was absent.
        """
        for key, value in values.items():
            if value is _UNSET:
                self._device_data.pop(key, None)
                if self.data is not None:
                    self.data.pop(key, None)
                continue
            self.set_device_value(key, value)
            if self.data is not None:
                self.data[key] = value

    def _clear_stream_ac5000_task(self, kind: str, slot: int) -> None:
        """Forget a task this integration has just removed.

        The next task list would retract these values too, but it arrives
        seconds later, and a write in between would still see the removed task
        and act on it.

        `scheduled_charge_soc_target` deliberately survives here: it is the
        app's charge limit, and a charge task added right after this removal
        reads it back instead of charging to 100%. The next list without a
        charge task clears it, as it clears every key of a kind it lacks.
        """
        # A switch write's hold belongs to the task just removed.
        self.clear_schedule_armed_latch(f"scheduled_{kind}_enabled")
        data = self.data or {}
        tasks = data.get("scheduled_tasks")
        echo = data.get("scheduled_task_echo")
        if isinstance(tasks, list):
            remaining = [
                task for task in tasks if (task["kind"], task["slot"]) != (kind, slot)
            ]
            if any(task["kind"] == kind for task in remaining):
                # Only a sole task of this kind can be cleared optimistically.
                return
            remaining_slots = {
                task_slot
                for task in remaining
                if (task_slot := as_known_int(task["slot"])) is not None
            }
            self._seed_device_values(
                scheduled_tasks=remaining,
                scheduled_task_slot_max=max(remaining_slots, default=0),
            )
            if isinstance(echo, dict) and slot not in remaining_slots:
                self._seed_device_values(
                    scheduled_task_echo={
                        key: value for key, value in echo.items() if key != slot
                    }
                )
        for suffix in (
            "power_w",
            "enabled",
            "start_min",
            "end_min",
            "task_slot",
            "time_mode",
            "time_param",
        ):
            state_key = f"scheduled_{kind}_{suffix}"
            self.set_device_value(state_key, None)
            if self.data is not None:
                self.data[state_key] = None
        # The kind's only task is gone, which is a known zero, not an unknown.
        self._seed_device_values(
            **{f"scheduled_{kind}_task_count": 0, f"scheduled_{kind}_settable_count": 0}
        )

    async def _remove_stream_ac5000_task(
        self, kind: str, slot: int, data: dict[str, Any] | None = None
    ) -> bool:
        """Remove the kind's task by the number the device reported.

        On failure the task may well still be there, so the caller must not
        write the other kind next to it: that is exactly the overlapping pair.
        """
        from ..ecoflow.stream_ac5000_commands import (
            MINUTES_PER_DAY,
            TASK_REMOVE,
            build_task_payload,
        )

        report_at = self._stream_charge_report_at
        previous = self._stream_charge_writes.get(slot) if kind == "charge" else None
        removal = None
        if kind == "charge":
            task = self._stream_ac5000_charge_task(
                data if data is not None else self.data or {}, slot
            )
            if task is None:
                raise DeviceValueNotReported("scheduled charge task slot")
            entry, echo = task
            removal = _StreamChargeWrite(
                slot,
                entry.get("enabled") is True,
                self._stream_reported_charge_members(echo),
                echo,
                removal_origin=self.device_sn,
            )
        if not await self._async_send_stream_task(
            build_task_payload(
                kind,
                0,
                MINUTES_PER_DAY - 1,
                0,
                self.device_sn,
                operation=TASK_REMOVE,
                task_slot=slot,
            ),
            f"stream_ac5000_{kind}_task_remove",
            removal,
            previous=previous,
        ):
            return False
        if self._stream_charge_report_at == report_at:
            self._clear_stream_ac5000_task(kind, slot)
        return True

    def _warn_unless_custom_mode(self, kind: str, data: dict[str, Any]) -> None:
        """Say so when the device will accept a task and not act on it."""
        mode = data.get("work_mode")
        if mode is not None and mode != "custom":
            _LOGGER.warning(
                "Setting the %s power on %s while it is in %s mode: a "
                "scheduled task is only acted on in custom mode, so the "
                "device will accept this and may do nothing with it",
                kind,
                self.device_tag,
                mode,
            )

    def _stream_ac5000_whole_day_slot(
        self, kind: str, data: dict[str, Any], *, settled_charge_slot: int | None
    ) -> int | None:
        """The number of the kind's task when it is a whole-day task, else None.

        00:00 to 23:59 is the window this integration writes and one the app
        cannot set (#653), so a task with it is one Home Assistant may remove
        to make room for the other kind. Any other window is the owner's.
        """
        from ..ecoflow.stream_ac5000_commands import MINUTES_PER_DAY

        if (
            as_known_int(data.get(f"scheduled_{kind}_settable_count")) != 1
            or as_known_int(data.get(f"scheduled_{kind}_start_min")) != 0
            or as_known_int(data.get(f"scheduled_{kind}_end_min"))
            != MINUTES_PER_DAY - 1
        ):
            return None
        slot = as_known_int(data.get(f"scheduled_{kind}_task_slot"))
        if slot is None:
            # Added by this integration moments ago: the readback naming its
            # number is seconds away, and a removal must not name a guess.
            raise DeviceValueNotReported(f"scheduled_{kind}_task_slot")
        if kind == "charge":
            task = self._stream_ac5000_charge_task(data, slot)
            if task is None or "charge_members" in task[1]:
                return None
            if slot in self._stream_charge_writes:
                # The readback can settle this action without dropping the
                # guard that protects later actions from delayed group reports.
                members = self._stream_reported_charge_members(task[1])
                if (
                    slot != settled_charge_slot
                    or len(members) != 1
                    or members[0].serial != self.device_sn
                ):
                    return None
        return slot

    async def _async_send_stream_task(
        self,
        payload: bytes,
        label: str,
        write: _StreamChargeWrite | None,
        *,
        previous: _StreamChargeWrite | None = None,
    ) -> bool:
        if write is None:
            return await self.async_send_proto_set_command(payload, label=label)

        publication = _StreamChargePublish()
        confirmed = False

        def on_report() -> None:
            nonlocal confirmed
            if not confirmed and "scheduled_task_echo" in self.last_applied_keys:
                confirmed = self._stream_charge_write_matches(write, self.data or {})

        remove_listener = self.async_add_listener(on_report)
        sent = False
        cancelled = False
        try:
            publish_job = asyncio.create_task(
                self.async_send_proto_set_command(
                    payload, label=label, on_queued=publication.note_queued
                )
            )
            publication.job = publish_job
            sent = await asyncio.shield(publish_job)
        except asyncio.CancelledError:
            cancelled = True
            publish_job.add_done_callback(publication.consume_abandoned_result)
            raise
        finally:
            remove_listener()
            if sent:
                published = (
                    replace(write, sent_at=time.monotonic())
                    if write.removal_origin is not None
                    else write
                )
                self._remember_stream_charge_write(published, previous=previous)
            elif cancelled or publication.queued is not None:
                # The shielded worker can still enqueue the packet after
                # cancellation. A report can confirm state, but it does not
                # remove a packet still eligible for delivery or replay.
                self._remember_stream_charge_write(
                    replace(write, unsettled_publish=publication), previous=previous
                )
        return sent or (confirmed and publication.queued is not None)

    def _remember_stream_charge_write(
        self, write: _StreamChargeWrite, *, previous: _StreamChargeWrite | None = None
    ) -> None:
        self._stream_charge_writes[write.slot] = write
        prior_members = {member.serial for member in write.members}
        if previous is not None:
            if write.removal_origin is not None:
                prior_members.update(member.serial for member in previous.members)
            if previous.removal_origin is not None:
                prior_members.update(
                    coordinator.device_sn
                    for coordinator in self._stream_task_coordinators()
                    if (
                        coordinator._stream_charge_writes.get(write.slot) is previous
                        or coordinator._stream_charge_remove_applies(
                            previous.removal_origin, write.slot
                        )
                    )
                )
            prior_members.update(previous.replacement_members or ())
        replacement_members = write.replacement_members or frozenset()
        for serial in prior_members | replacement_members:
            sibling = self._linked_unit_coordinator(serial)
            if sibling is None or sibling is self:
                continue
            existing = sibling._stream_charge_writes.get(write.slot)
            if (
                previous is None
                or existing is previous
                or (
                    serial in replacement_members
                    and serial not in prior_members
                    and (
                        existing is None
                        or (
                            existing.sent_at <= previous.sent_at
                            and existing.unsettled_publish is None
                        )
                    )
                )
            ):
                sibling._stream_charge_writes[write.slot] = write
            elif (
                serial in replacement_members
                and write.replacement_members != previous.replacement_members
                and existing is not None
                and not existing.require_readback
            ):
                # The replacement makes this unit's cache suspect. Preserve
                # any newer write and its transport state while it revalidates.
                sibling._remember_stream_charge_write(
                    replace(existing, require_readback=True), previous=existing
                )
            if previous is not None and previous.removal_origin is not None:
                # Peers need their own list after the removal settles. Keep any
                # independent queued write intact, including a newer generation.
                sibling._require_stream_charge_slot_readback(write)
        if write.removal_origin == self.device_sn:
            for peer in self._stream_task_coordinators():
                if peer is self or not peer._stream_charge_remove_applies(
                    self.device_sn, write.slot
                ):
                    continue
                existing = peer._stream_charge_writes.get(write.slot)
                if existing is None:
                    peer._stream_charge_writes[write.slot] = write
                elif existing is not write:
                    peer._require_stream_charge_slot_readback(existing)

    def _require_stream_charge_slot_readback(self, write: _StreamChargeWrite) -> None:
        existing = self._stream_charge_writes.get(write.slot)
        if existing is None or not existing.require_readback:
            self._stream_charge_writes[write.slot] = replace(
                existing or write, require_readback=True
            )

    def _mark_stream_charge_slot_deleted(
        self, write: _StreamChargeWrite, *, readback_after: float
    ) -> None:
        self._remember_stream_charge_write(
            replace(
                write,
                sent_at=readback_after,
                replacement_members=frozenset(),
                deleted=True,
                awaiting_add=False,
                unsettled_publish=None,
                require_readback=False,
                removal_origin=None,
            ),
            previous=write,
        )

    def _stream_pending_charge_add_slot(self) -> int | None:
        # A guarded add may not appear in the cache yet, or may land elsewhere.
        return next(
            (
                write.slot
                for write in self._stream_charge_writes.values()
                if write.awaiting_add
            ),
            None,
        )

    def _stream_charge_write_matches(
        self, write: _StreamChargeWrite, data: dict[str, Any]
    ) -> bool:
        if write.replacement_members is not None or write.removal_origin is not None:
            return False
        reported_slot = (
            as_known_int(data.get("scheduled_charge_task_slot"))
            if write.awaiting_add
            else write.slot
        )
        if reported_slot is None:
            return False
        task = self._stream_ac5000_charge_task(data, reported_slot)
        if task is None:
            return False
        entry, echo = task
        return (
            entry["enabled"] is write.enabled
            and set(self._stream_reported_charge_members(echo)) == set(write.members)
            and all(
                echo.get(key) == value
                for key, value in write.echo.items()
                if key not in ("charge_member", "charge_members")
            )
        )

    def _stream_task_list_changed(self, report: dict[str, Any]) -> bool:
        current = self.data or {}
        return any(
            current.get(key) != report.get(key)
            for key in ("scheduled_tasks", "scheduled_task_echo")
        )

    def _stream_task_coordinators(self) -> Iterable[SetCommandsMixin]:
        coordinators: dict[str, EcoFlowDeviceCoordinator] = self.hass.data.get(
            DOMAIN, {}
        ).get(self._entry.entry_id, {})
        return (
            coordinators.values()
            if coordinators.get(self.device_sn) is self
            else (self,)
        )

    def _stream_charge_remove_applies(
        self, serial: str, slot: int, data: dict[str, Any] | None = None
    ) -> bool:
        if serial == self.device_sn:
            return True
        known = self._stream_charge_writes.get(slot)
        if known is not None and (
            serial == known.removal_origin
            or serial in (known.replacement_members or ())
            or any(member.serial == serial for member in known.members)
        ):
            return True
        task = self._stream_ac5000_charge_task(
            data if data is not None else (self.data or {}), slot
        )
        return task is not None and any(
            member.serial == serial
            for member in self._stream_reported_charge_members(task[1])
        )

    def _stream_charge_removals(
        self, slot: int | None = None, *, data: dict[str, Any] | None = None
    ) -> list[tuple[SetCommandsMixin, _StreamChargeWrite]]:
        """Find outstanding removals of this unit or a known task member."""
        return [
            (owner, write)
            for owner in self._stream_task_coordinators()
            for write in owner._stream_charge_writes.values()
            if write.removal_origin == owner.device_sn
            and (slot is None or slot == write.slot)
            and self._stream_charge_remove_applies(owner.device_sn, write.slot, data)
        ]

    async def _async_settle_stream_charge_removal(
        self, owner: SetCommandsMixin, removal: _StreamChargeWrite
    ) -> dict[str, Any]:
        """Confirm the slot through this unit after the REMOVE can no longer replay."""
        readback_after = removal.sent_at
        if removal.unsettled_publish is not None:
            settled_at = removal.unsettled_publish.readback_after()
            if settled_at is None:
                raise DeviceValueNotReported("scheduled charge task publish")
            readback_after = settled_at

        try:
            async with asyncio.timeout(2 * STREAM_AC5000_TASK_ENABLED_HOLD_S):
                while True:
                    requested_at = time.monotonic()
                    report = await self._async_read_stream_task_list(
                        settling_slot=removal.slot
                    )
                    if self._stream_task_list_changed(report):
                        raise DeviceValueNotReported(
                            "scheduled tasks changed during readback"
                        )
                    charge_slots = {
                        task["slot"]
                        for task in report["scheduled_tasks"]
                        if task["kind"] == "charge"
                    }
                    if removal.slot not in charge_slots and None not in charge_slots:
                        owner._mark_stream_charge_slot_deleted(
                            removal, readback_after=readback_after
                        )
                        return report
                    if (
                        requested_at - readback_after
                        >= STREAM_AC5000_TASK_ENABLED_HOLD_S
                    ):
                        break
                    await asyncio.sleep(
                        max(
                            0,
                            readback_after
                            + STREAM_AC5000_TASK_ENABLED_HOLD_S
                            - time.monotonic(),
                        )
                    )
        except TimeoutError:
            raise DeviceValueNotReported("scheduled charge task readback") from None

        task = self._stream_ac5000_charge_task(report, removal.slot)
        if task is None:
            raise DeviceValueNotReported("scheduled charge task slot")
        entry, echo = task
        members = self._stream_reported_charge_members(echo)
        if not members:
            if owner is self and not removal.members and "charge_members" not in echo:
                # This ungrouped device has never reported an identified
                # member. The local read can still confirm its retained task.
                owner._stream_charge_writes.pop(removal.slot)
                return report
            raise DeviceValueNotReported("scheduled charge task members")
        owner._remember_stream_charge_write(
            replace(
                removal,
                enabled=entry["enabled"],
                members=members,
                echo=echo,
                sent_at=readback_after,
                unsettled_publish=None,
                require_readback=owner is not self,
                removal_origin=None,
            ),
            previous=removal,
        )
        return report

    async def _async_read_stream_task_list(
        self, *, settling_slot: int | None = None
    ) -> dict[str, Any]:
        """Request a complete list and keep the snapshot of its own reply."""
        client = self._mqtt_client
        if client is None or not client.is_connected():
            raise DeviceValueNotReported("scheduled task readback")
        fresh_report: asyncio.Future[dict[str, Any]] = self.hass.loop.create_future()
        seq = secrets.randbelow(0x7FFFFFFE) + 1

        def on_report() -> None:
            data = self.data or {}
            if (
                not fresh_report.done()
                and self._stream_charge_reply_seq == seq
                and "scheduled_task_echo" in self.last_applied_keys
                and isinstance(data.get("scheduled_tasks"), list)
            ):
                fresh_report.set_result(dict(data))

        remove_listener = self.async_add_listener(on_report)
        self._stream_charge_request_seq = seq
        requested_at = time.monotonic()
        try:
            async with asyncio.timeout(2 * STREAM_AC5000_TASK_ENABLED_HOLD_S):
                if not await self.hass.async_add_executor_job(client.send_get_all, seq):
                    raise DeviceValueNotReported("scheduled task readback")
                report = await fresh_report
        except TimeoutError:
            raise DeviceValueNotReported("scheduled task readback") from None
        finally:
            self._stream_charge_request_seq = None
            remove_listener()

        charge_slots = {
            task["slot"]
            for task in report["scheduled_tasks"]
            if task["kind"] == "charge"
        }
        if None not in charge_slots:
            for write in tuple(self._stream_charge_writes.values()):
                if (
                    write.slot == settling_slot
                    or write.slot in charge_slots
                    or write.awaiting_add
                    or write.deleted
                    or (
                        write.removal_origin is not None
                        and write.unsettled_publish is not None
                    )
                ):
                    continue
                readback_after = (
                    write.sent_at
                    if write.unsettled_publish is None
                    else write.unsettled_publish.readback_after()
                )
                if readback_after is not None and (
                    (
                        write.removal_origin is not None
                        and requested_at >= readback_after
                    )
                    or requested_at - readback_after
                    >= STREAM_AC5000_TASK_ENABLED_HOLD_S
                ):
                    self._mark_stream_charge_slot_deleted(
                        write, readback_after=readback_after
                    )
        return report

    async def _async_wait_for_stream_charge_write(
        self, slot: int, *, force_read: bool = False
    ) -> dict[str, Any] | None:
        """Settle a pending update and return the report safe to build on."""
        write = self._stream_charge_writes.get(slot)
        removal_report = None
        for owner, removal in self._stream_charge_removals(slot):
            removal_report = await self._async_settle_stream_charge_removal(
                owner, removal
            )
        if removal_report is not None:
            if (
                write is None
                or write.removal_origin is not None
                or (write.unsettled_publish is None and not write.awaiting_add)
            ):
                return removal_report
            force_read = True
        if write is None:
            return None

        readback_after = write.sent_at
        if write.unsettled_publish is not None:
            settled_at = write.unsettled_publish.readback_after()
            if settled_at is None:
                raise DeviceValueNotReported("scheduled charge task publish")
            readback_after = settled_at
            force_read = True

        report = self.data or {}
        if (
            force_read
            or write.require_readback
            or self._stream_charge_report_at < write.sent_at
            or not self._stream_charge_write_matches(write, report)
        ):
            try:
                # A matching push can be old (#681). Once we request a list,
                # wait for its own reply. If it differs too early, ask again
                # once the stale-report window has passed.
                async with asyncio.timeout(2 * STREAM_AC5000_TASK_ENABLED_HOLD_S):
                    while True:
                        requested_at = time.monotonic()
                        report = await self._async_read_stream_task_list(
                            settling_slot=slot
                        )
                        if self._stream_charge_write_matches(write, report):
                            break
                        charge_slots = {
                            task["slot"]
                            for task in report["scheduled_tasks"]
                            if task["kind"] == "charge"
                        }
                        if (
                            write.deleted
                            and slot not in charge_slots
                            and None not in charge_slots
                        ):
                            break
                        if requested_at - readback_after >= (
                            STREAM_AC5000_TASK_ENABLED_HOLD_S
                        ):
                            reported_slot = as_known_int(
                                report.get("scheduled_charge_task_slot")
                            )
                            if (
                                write.awaiting_add
                                and reported_slot is not None
                                and reported_slot != slot
                            ):
                                added = self._stream_ac5000_charge_task(
                                    report, reported_slot
                                )
                                if added is None:
                                    raise DeviceValueNotReported(
                                        "scheduled charge task slot"
                                    )
                                added_members = self._stream_reported_charge_members(
                                    added[1]
                                )
                                if (
                                    len(added_members) != 1
                                    or added_members[0].serial != self.device_sn
                                ):
                                    raise DeviceValueNotReported(
                                        "scheduled charge task members"
                                    )
                                break
                            if write.awaiting_add and None in charge_slots:
                                raise DeviceValueNotReported(
                                    "scheduled charge task slot"
                                )
                            if slot not in charge_slots and None not in charge_slots:
                                # A complete answer confirms the old charge
                                # slot is gone. Peers must fetch a new list
                                # before using this slot from their own cache.
                                self._mark_stream_charge_slot_deleted(
                                    write, readback_after=readback_after
                                )
                                break
                            task = self._stream_ac5000_charge_task(report, slot)
                            echo = task[1] if task else {}
                            if (
                                task is not None
                                and write.deleted
                                and not write.members
                                and "charge_members" not in echo
                                and "charge_member" not in echo
                            ):
                                # A first local removal can leave a tombstone
                                # for an older device that omits its member.
                                # This fresh list identifies its reused slot.
                                self._stream_charge_writes.pop(slot)
                                break
                            members = frozenset(
                                member.serial
                                for member in self._stream_reported_charge_members(echo)
                            )
                            expected_members = write.replacement_members
                            if expected_members is None:
                                expected_members = frozenset(
                                    member.serial for member in write.members
                                )
                            if members and members == expected_members:
                                if (
                                    task is not None
                                    and write.replacement_members is None
                                ):
                                    # A fresh list can settle a rejected write or
                                    # an app edit. Protect the values it confirmed.
                                    self._remember_stream_charge_write(
                                        replace(
                                            write,
                                            enabled=task[0]["enabled"],
                                            members=self._stream_reported_charge_members(
                                                echo
                                            ),
                                            echo=echo,
                                            sent_at=readback_after,
                                            awaiting_add=False,
                                            unsettled_publish=None,
                                            require_readback=False,
                                        ),
                                        previous=write,
                                    )
                                break
                            settled_ambiguity = bool(
                                members and not expected_members and not write.deleted
                            )
                            if members or (
                                write.replacement_members is None
                                and not write.awaiting_add
                            ):
                                # An incomplete or unnumbered task cannot
                                # identify a replacement, but still rules out
                                # accepting a cached match on either unit.
                                self._remember_stream_charge_write(
                                    replace(
                                        write,
                                        sent_at=readback_after,
                                        replacement_members=members,
                                        deleted=write.deleted and not members,
                                        awaiting_add=False,
                                        unsettled_publish=None,
                                        require_readback=(
                                            write.require_readback
                                            and not settled_ambiguity
                                        ),
                                    ),
                                    previous=write,
                                )
                            if settled_ambiguity:
                                # A complete read settles ambiguity. Reusing
                                # a deleted slot needs a separately confirmed retry.
                                break
                            raise DeviceValueNotReported(
                                "scheduled charge task members"
                            )
                        await asyncio.sleep(
                            max(
                                0,
                                readback_after
                                + STREAM_AC5000_TASK_ENABLED_HOLD_S
                                - time.monotonic(),
                            )
                        )
            except TimeoutError:
                raise DeviceValueNotReported("scheduled charge task readback") from None
        if self._stream_charge_writes.get(slot) is write and write.awaiting_add:
            confirmed_slot = as_known_int(report.get("scheduled_charge_task_slot"))
            if confirmed_slot is None:
                raise DeviceValueNotReported("scheduled charge task slot")
            task = self._stream_ac5000_charge_task(report, confirmed_slot)
            if task is None:
                raise DeviceValueNotReported("scheduled charge task slot")
            if confirmed_slot != slot:
                self._mark_stream_charge_slot_deleted(
                    write, readback_after=readback_after
                )
            if (
                confirmed_slot == slot
                or confirmed_slot not in self._stream_charge_writes
            ):
                self._remember_stream_charge_write(
                    replace(
                        write,
                        slot=confirmed_slot,
                        enabled=task[0]["enabled"],
                        members=self._stream_reported_charge_members(task[1]),
                        echo=task[1],
                        sent_at=readback_after,
                        awaiting_add=False,
                        unsettled_publish=None,
                        require_readback=False,
                    )
                )
        elif self._stream_charge_writes.get(slot) is write and (
            write.unsettled_publish is not None or write.require_readback
        ):
            self._remember_stream_charge_write(
                replace(
                    write,
                    sent_at=readback_after,
                    unsettled_publish=None,
                    require_readback=False,
                ),
                previous=write,
            )
        # A settled guard still protects commands that fail before they can
        # replace it and later commands that receive a delayed report.
        return report

    @staticmethod
    def _stream_ac5000_charge_task(
        data: dict[str, Any], slot: int
    ) -> tuple[dict[str, Any], dict[str, Any]] | None:
        echoes = data.get("scheduled_task_echo")
        tasks = data.get("scheduled_tasks")
        if not isinstance(echoes, dict) or not isinstance(tasks, list):
            return None
        listed = [task for task in tasks if task.get("slot") == slot]
        echo = echoes.get(slot)
        if (
            len(listed) == 1
            and listed[0].get("kind") == "charge"
            and isinstance(echo, dict)
        ):
            return listed[0], echo
        return None

    @staticmethod
    def _stream_reported_charge_members(
        echo: dict[str, Any],
    ) -> tuple[ChargeTaskMember, ...]:
        if member := echo.get("charge_member"):
            return (member,)
        return cast(tuple[ChargeTaskMember, ...], echo.get("charge_members", ()))

    def _stream_ac5000_charge_members(
        self, echo: dict[str, Any], power_w: int | None, *, track_singleton: bool
    ) -> tuple[ChargeTaskMember, ...]:
        """Return the members to send, with an optional edit of this unit."""
        if "charge_members" not in echo and not track_singleton:
            return ()
        members = self._stream_reported_charge_members(echo)
        if not members or not any(
            member.serial == self.device_sn for member in members
        ):
            raise DeviceValueNotReported("scheduled charge task members")
        if power_w is None:
            return members
        return tuple(
            ChargeTaskMember(member.serial, member.soc_target, power_w)
            if member.serial == self.device_sn
            else member
            for member in members
        )

    def _build_stream_ac5000_task_update(
        self, kind: str, power_w: int, data: dict[str, Any]
    ) -> tuple[bytes, _StreamChargeWrite | None]:
        """Build the update that changes only the watts of the kind's task.

        Every other field goes out as the device reported it: number, window,
        on/off, repeat and the charge limit. The repeat (`time_mode`, and
        `time_param` for a task that is not daily) is required, as on the
        PowerOcean timer: sending a guessed daily would turn a weekly, monthly
        or once task into a daily one (#653). The charging source is not carried
        because a settable charge task is by definition one that charges from
        solar and grid, which is what the builder writes. A task switched off
        in the app stays off; the new power applies when the owner switches it
        back on.

        Zero is a real setpoint, not an absence: a 0 W discharge task parks the
        battery, while removing every task leaves it on its own 200 W base
        output.

        For a grouped charge task, the watts change in this unit's block and
        the other units' blocks are sent back in the same update.
        """
        from ..ecoflow.stream_ac5000_commands import TASK_UPDATE, build_task_payload

        prefix = f"scheduled_{kind}_"
        slot = as_known_int(data.get(f"{prefix}task_slot"))
        start = as_known_int(data.get(f"{prefix}start_min"))
        end = as_known_int(data.get(f"{prefix}end_min"))
        enabled = data.get(f"{prefix}enabled")
        if (
            slot is None
            or start is None
            or end is None
            or not isinstance(enabled, bool)
        ):
            # Right after an add, until the readback names the new task.
            raise DeviceValueNotReported(f"{prefix}task_slot")
        time_mode = as_known_int(data.get(f"{prefix}time_mode"))
        if time_mode is None:
            raise DeviceValueNotReported(f"{prefix}time_mode")
        time_param = as_known_int(data.get(f"{prefix}time_param"))
        self._warn_unless_custom_mode(kind, data)
        soc_target = as_known_int(data.get("scheduled_charge_soc_target"))
        write = None
        if kind == "charge":
            task = self._stream_ac5000_charge_task(data, slot)
            if task is None:
                raise DeviceValueNotReported("scheduled charge task members")
            entry, echo = task
            members = self._stream_ac5000_charge_members(
                echo, power_w, track_singleton=slot in self._stream_charge_writes
            )
            if members:
                # The flat enabled value can still hold an optimistic toggle.
                enabled = entry["enabled"]
                if not isinstance(enabled, bool):
                    raise DeviceValueNotReported(f"{prefix}enabled")
                write = _StreamChargeWrite(slot, enabled, members, echo)
        payload = build_task_payload(
            kind,
            start,
            end,
            power_w,
            self.device_sn,
            enabled=enabled,
            operation=TASK_UPDATE,
            charge_soc_target=100 if soc_target is None else soc_target,
            task_slot=slot,
            time_mode=time_mode,
            time_param=0 if time_param is None else time_param,
            charge_members=write.members if write is not None else (),
        )
        return payload, write

    async def async_send_proto_set_command(
        self,
        payload: bytes,
        label: str,
        *,
        on_queued: Callable[[PublishPending], None] | None = None,
    ) -> bool:
        """Send a protobuf SET command via WSS MQTT."""
        if on_queued is not None:
            return await self._async_publish_proto_set_command(
                payload, label, on_queued=on_queued
            )
        return await self._async_publish_proto_set_command(payload, label)

    async def _async_publish_proto_set_command(
        self,
        payload: bytes,
        label: str,
        *,
        on_queued: Callable[[PublishPending], None] | None = None,
    ) -> bool:
        if self._mqtt_client is None or not self._mqtt_client.is_connected():
            _LOGGER.debug(
                "Cannot send proto SET (%s) - MQTT not connected (%s)",
                label,
                self.device_tag,
            )
            return False

        send = partial(self._mqtt_client.send_proto_set, payload, wait=True)
        if on_queued is not None:
            send = partial(send, on_queued=on_queued)
        ok = await self.hass.async_add_executor_job(send)
        if ok:
            _LOGGER.debug("Proto SET sent: %s (%s)", label, self.device_tag)
            self._log_event(f"proto_set_{label}", "ok")
        else:
            _LOGGER.debug("Proto SET not delivered: %s (%s)", label, self.device_tag)
            self._log_event(f"proto_set_{label}_fail", "")
        return ok

    async def async_set_powerpulse_charge_action(self, action: str) -> None:
        """Start or stop this PowerPulse 2's charging session (ADR-009).

        Unlike every other SET method in this file, this one raises rather
        than returning a bool: there is no button entity to translate a
        failure into a `HomeAssistantError` on this coordinator's behalf
        (Phase 3b), and every failure here already has an exact reason.

        `charge_action_route()` decides which of two commands is sent. With
        exactly one PowerOcean in the entry, the command leaves on that
        sibling's set topic (decision 2) - the route used above. With none,
        it leaves on this coordinator's own set topic instead, addressed to
        the wallbox itself (PLAN-140, ADR-009 addendum of 2026-09-12, from
        one recording of the app doing exactly that on an account with no
        PowerOcean). Either way the command is confirmed on this
        coordinator's own wallbox heartbeat (decision 4). The precondition
        and in-progress checks, the publish, and the pending record all
        happen under `self._pending_write_lock` so a second press cannot
        slip past the in-progress check before the first press's record
        exists. The confirmation wait happens outside the lock, since it may
        run for up to `POWERPULSE2_CHARGE_ACTION_WINDOW_S[action]` seconds
        and must not block a second, later press from being refused
        promptly.
        """
        from ..ecoflow.energy_stream import (
            build_powerpulse_charge_action_payload,
            build_powerpulse_standalone_charge_ctrl_payload,
        )
        from .core import PendingDeviceWrite

        async with self._pending_write_lock:
            if self._shutdown:
                # A press during teardown must not report success for a
                # command that was never sent (issue #185 is the rule).
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="powerpulse_action_not_delivered",
                )
            if action not in POWERPULSE2_CHARGE_ACTION_WINDOW_S:
                raise ValueError(f"action must be 'start' or 'stop', got {action!r}")
            typed_action = cast("Literal['start', 'stop']", action)
            if self._pending_write is not None:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="powerpulse_action_in_progress",
                )
            route = self.charge_action_route()
            if route is None:
                # Two or more PowerOceans, or the entry's coordinator table
                # is already gone (teardown, ADR-009 decision 2): the first
                # has a message of its own, the second is a press that
                # cannot be delivered any more.
                if self._powerocean_coordinators() is None:
                    raise HomeAssistantError(
                        translation_domain=DOMAIN,
                        translation_key="powerpulse_action_not_delivered",
                    )
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="powerpulse_sibling_missing",
                )
            sender: EcoFlowDeviceCoordinator
            if route == "sibling":
                sibling = self.powerocean_sibling()
                if sibling is None:
                    # Unreachable within one event-loop tick: the route was
                    # resolved from the same table a moment ago. Kept as a
                    # guard against the two calls ever straddling an await.
                    raise HomeAssistantError(
                        translation_domain=DOMAIN,
                        translation_key="powerpulse_action_not_delivered",
                    )
                sibling_mqtt = sibling._mqtt_client
                if sibling_mqtt is None or not sibling_mqtt.is_connected():
                    raise HomeAssistantError(
                        translation_domain=DOMAIN,
                        translation_key="powerpulse_sibling_offline",
                    )
                dev_addr = self._device_data.get("ev_charger_dev_addr")
                dev_sn = self._device_data.get("ev_charger_sn")
                if (
                    not isinstance(dev_addr, int)
                    or not isinstance(dev_sn, str)
                    or len(dev_sn) != 16
                ):
                    raise HomeAssistantError(
                        translation_domain=DOMAIN,
                        translation_key="powerpulse_descriptor_missing",
                    )
                self._require_wallbox_action_state(typed_action)
                sender = sibling
                payload = build_powerpulse_charge_action_payload(
                    typed_action, dev_addr, dev_sn
                )
            else:
                if self._mqtt_client is None or not self._mqtt_client.is_connected():
                    raise HomeAssistantError(
                        translation_domain=DOMAIN,
                        translation_key="powerpulse_own_channel_offline",
                    )
                self._require_wallbox_action_state(typed_action)
                sender = cast("EcoFlowDeviceCoordinator", self)
                payload = build_powerpulse_standalone_charge_ctrl_payload(
                    typed_action, self.device_sn
                )
            future: asyncio.Future[str | float] = self.hass.loop.create_future()
            record = PendingDeviceWrite(
                action=typed_action, issued_at=time.monotonic(), future=future
            )
            # The record lives exactly as long as this call: every exit,
            # the failed publish, the timeout, the confirmation and a
            # cancelled press alike, clears it in the `finally` below. A
            # record that outlived a cancelled press would refuse every
            # later press as in progress until the entry reloaded (review
            # finding of 2026-09-11).
            self._pending_write = record
            try:
                delivered = await sender.async_send_proto_set_command(
                    payload, f"powerpulse_{typed_action}"
                )
                # A report during the publish wait settles the write.
                if not delivered and not _report_confirmed(future):
                    self._log_event(f"powerpulse_{typed_action}_not_delivered", "")
                    raise HomeAssistantError(
                        translation_domain=DOMAIN,
                        translation_key="powerpulse_action_not_delivered",
                    )
            except BaseException:
                self._clear_pending_write(record)
                raise

        try:
            confirmed_status = await asyncio.wait_for(
                future, POWERPULSE2_CHARGE_ACTION_WINDOW_S[typed_action]
            )
        except TimeoutError:
            last_status = self._device_data.get("ev_charge_status")
            self._log_event(f"powerpulse_{typed_action}_unconfirmed", str(last_status))
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="powerpulse_action_not_confirmed",
            ) from None
        else:
            self._log_event(f"powerpulse_{typed_action}", str(confirmed_status))
        finally:
            self._clear_pending_write(record)

    def _powerpulse_current_range_a(self) -> tuple[int, int]:
        """Return the current range a write to this wallbox may carry (#725).

        From 6 A to the ceiling of the wallbox's row in `POWERPULSE_CONTROLS`
        (16 A on `C376`/`C374`, 32 A on `C371`). A prefix without a row has no
        control entity; should a write reach here anyway, the range collapses
        to the floor alone, and the builder refuses the prefix outright.
        """
        row = powerpulse_controls(self.device_sn)
        if row is None:
            return POWERPULSE_MIN_CURRENT_A, POWERPULSE_MIN_CURRENT_A
        return POWERPULSE_MIN_CURRENT_A, row.max_current_a

    def _powerpulse_solar_min_range_a(self) -> tuple[int, int]:
        """Return the Solar Minimum Current range for this wallbox (#725).

        From 6 A to the row's `solar_min_current_a` (16 A on every variant,
        also on a `C371` whose Maximum Current reaches 32 A). A prefix without
        a row collapses to the floor, as in `_powerpulse_current_range_a`.
        """
        row = powerpulse_controls(self.device_sn)
        if row is None:
            return POWERPULSE_MIN_CURRENT_A, POWERPULSE_MIN_CURRENT_A
        return POWERPULSE_MIN_CURRENT_A, row.solar_min_current_a

    async def async_set_powerpulse_max_current(self, max_current_a: int) -> None:
        """Set this PowerPulse 2's maximum charge current (PLAN-146).

        Unlike start/stop, this write has only the sibling route: the app's
        own write path stays on a PowerOcean's set topic on every recording
        on file, and the wallbox's own-channel write (the route
        `charge_action_route()` names `"own"`, used by start/stop on an
        account with no PowerOcean) has no such recording to build from -
        so an entry without a PowerOcean is refused rather than guessed at
        (PLAN-146 decision 2).

        No charging-state precondition applies: the app changes the maximum
        current both while idle and while charging. Confirmation runs on
        `ev_max_current_a` reaching the requested value on the frame being
        applied (`PendingDeviceWrite.expected_value`,
        `_resolve_pending_write`), never on the accumulated store, for the
        same reason ADR-009 decision 4 gives for start/stop: a stale reading
        already in `self._device_data` must not confirm a write that has not
        actually happened yet. The lock, the pending-record lifecycle and the
        confirmation wait happening outside the lock all follow
        `async_set_powerpulse_charge_action` above.
        """
        from ..ecoflow.energy_stream import build_powerpulse_param_set_current_payload
        from .core import PendingDeviceWrite

        low, high = self._powerpulse_current_range_a()

        async with self._pending_write_lock:
            if self._shutdown:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="powerpulse_action_not_delivered",
                )
            if type(max_current_a) is not int or not (low <= max_current_a <= high):
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="powerpulse_max_current_range",
                    translation_placeholders={"min": str(low), "max": str(high)},
                )
            if self._pending_write is not None:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="powerpulse_action_in_progress",
                )
            route = self.charge_action_route()
            if route is None:
                if self._powerocean_coordinators() is None:
                    raise HomeAssistantError(
                        translation_domain=DOMAIN,
                        translation_key="powerpulse_action_not_delivered",
                    )
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="powerpulse_sibling_missing",
                )
            if route == "own":
                # The write path on the wallbox's own channel is unevidenced
                # (PLAN-146 decision 2) - unlike start/stop, no recording
                # shows the app doing this without a PowerOcean in the loop.
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="powerpulse_max_current_needs_powerocean",
                )
            sibling = self.powerocean_sibling()
            if sibling is None:
                # Unreachable within one event-loop tick: same guard as
                # `async_set_powerpulse_charge_action` above.
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="powerpulse_action_not_delivered",
                )
            sibling_mqtt = sibling._mqtt_client
            if sibling_mqtt is None or not sibling_mqtt.is_connected():
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="powerpulse_sibling_offline",
                )
            dev_addr = self._device_data.get("ev_charger_dev_addr")
            dev_sn = self._device_data.get("ev_charger_sn")
            if (
                not isinstance(dev_addr, int)
                or not isinstance(dev_sn, str)
                or len(dev_sn) != 16
            ):
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="powerpulse_descriptor_missing",
                )
            try:
                payload = build_powerpulse_param_set_current_payload(
                    max_current_a, dev_addr, dev_sn, sibling.device_sn
                )
            except ValueError:
                # The range is already checked above; a ValueError here can
                # only be a malformed serial (dev_sn/sibling.device_sn) - the
                # same failure mode as the descriptor check just above.
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="powerpulse_descriptor_missing",
                ) from None
            future: asyncio.Future[str | float] = self.hass.loop.create_future()
            record = PendingDeviceWrite(
                action="max_current",
                issued_at=time.monotonic(),
                future=future,
                state_key="ev_max_current_a",
                expected_value=float(max_current_a),
            )
            # Same lifecycle as `async_set_powerpulse_charge_action`: the
            # record lives exactly as long as this call and is cleared on
            # every exit in the `finally` below.
            self._pending_write = record
            try:
                delivered = await sibling.async_send_proto_set_command(
                    payload, "powerpulse_max_current"
                )
                # A report during the publish wait settles the write.
                if not delivered and not _report_confirmed(future):
                    self._log_event("powerpulse_max_current_not_delivered", "")
                    raise HomeAssistantError(
                        translation_domain=DOMAIN,
                        translation_key="powerpulse_action_not_delivered",
                    )
            except BaseException:
                self._clear_pending_write(record)
                raise

        try:
            confirmed_value = await asyncio.wait_for(
                future, POWERPULSE2_MAX_CURRENT_WINDOW_S
            )
        except TimeoutError:
            last_reported = self._device_data.get("ev_max_current_a")
            self._log_event("powerpulse_max_current_unconfirmed", str(last_reported))
            reported = (
                f"{last_reported:g} A"
                if isinstance(last_reported, (int, float))
                else "no value yet"
            )
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="powerpulse_max_current_not_confirmed",
                translation_placeholders={"reported": reported},
            ) from None
        else:
            self._log_event("powerpulse_max_current", str(confirmed_value))
        finally:
            self._clear_pending_write(record)

    async def async_set_powerpulse_charge_current(self, current_a: int) -> None:
        """Set this standalone PowerPulse 2's charge current (issue #7, 2026-09-14).

        The mirror image of `async_set_powerpulse_max_current` above: this
        write has only the own-channel route. The app's write for this field
        has only ever been seen on a wallbox's own set topic, on an account
        without a PowerOcean - never relayed through one, unlike the maximum
        current (issue #7, 2026-09-14 recording). So `route == "sibling"` is
        refused here, the opposite of the guard in
        `async_set_powerpulse_max_current`.

        No charging-state precondition: unlike start/stop there is no
        recorded evaluation that assumes a particular session state before
        this write, so none is enforced here either. Confirmation runs on
        `ev_charge_current_a` reaching the requested value on the frame being
        applied (`PendingDeviceWrite.expected_value`,
        `_resolve_pending_write`), the same rule every other setting write in
        this file follows.
        """
        from ..ecoflow.energy_stream import (
            build_powerpulse_standalone_current_ctrl_payload,
        )
        from .core import PendingDeviceWrite

        low, high = self._powerpulse_current_range_a()

        async with self._pending_write_lock:
            if self._shutdown:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="powerpulse_action_not_delivered",
                )
            if type(current_a) is not int or not (low <= current_a <= high):
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="powerpulse_charge_current_range",
                    translation_placeholders={"min": str(low), "max": str(high)},
                )
            if self._pending_write is not None:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="powerpulse_action_in_progress",
                )
            route = self.charge_action_route()
            if route is None:
                if self._powerocean_coordinators() is None:
                    raise HomeAssistantError(
                        translation_domain=DOMAIN,
                        translation_key="powerpulse_action_not_delivered",
                    )
                # Two or more PowerOceans (`charge_action_route()`): the
                # own-topic write has only been observed on an account with
                # none, so it is refused here too - not "sibling_missing",
                # which frames this as picking a relay parent, the sibling
                # route's failure mode, not this own-only one's.
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="powerpulse_charge_current_route_ambiguous",
                )
            if route == "sibling":
                # The write path on a PowerOcean-coupled wallbox is
                # unevidenced - the opposite of the guard in
                # `async_set_powerpulse_max_current` above.
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="powerpulse_charge_current_needs_own_channel",
                )
            if self._mqtt_client is None or not self._mqtt_client.is_connected():
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="powerpulse_own_channel_offline",
                )
            payload = build_powerpulse_standalone_current_ctrl_payload(
                current_a, self.device_sn
            )
            future: asyncio.Future[str | float] = self.hass.loop.create_future()
            record = PendingDeviceWrite(
                action="charge_current",
                issued_at=time.monotonic(),
                future=future,
                state_key="ev_charge_current_a",
                expected_value=float(current_a),
            )
            self._pending_write = record
            try:
                delivered = await self.async_send_proto_set_command(
                    payload, "powerpulse_charge_current"
                )
                # A report during the publish wait settles the write.
                if not delivered and not _report_confirmed(future):
                    self._log_event("powerpulse_charge_current_not_delivered", "")
                    raise HomeAssistantError(
                        translation_domain=DOMAIN,
                        translation_key="powerpulse_action_not_delivered",
                    )
            except BaseException:
                self._clear_pending_write(record)
                raise

        try:
            confirmed_value = await asyncio.wait_for(
                future, POWERPULSE2_CHARGE_CURRENT_WINDOW_S
            )
        except TimeoutError:
            last_reported = self._device_data.get("ev_charge_current_a")
            self._log_event("powerpulse_charge_current_unconfirmed", str(last_reported))
            reported = (
                f"{last_reported:g} A"
                if isinstance(last_reported, (int, float))
                else "no value yet"
            )
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="powerpulse_charge_current_not_confirmed",
                translation_placeholders={"reported": reported},
            ) from None
        else:
            self._log_event("powerpulse_charge_current", str(confirmed_value))
        finally:
            self._clear_pending_write(record)

    async def async_set_powerpulse_charge_mode(self, option: str) -> None:
        """Set this PowerPulse 2's charging mode (PLAN-147).

        Same sibling-only routing as `async_set_powerpulse_max_current`: the
        app's write path stays on a PowerOcean's set topic on every recording
        on file, so an entry without a PowerOcean is refused rather than
        guessed at (PLAN-147 decision 2).

        `option` must be one of `POWERPULSE2_CHARGE_MODE_OPTIONS`. Both the
        option check and the "smart" refusal run before the lock takes any
        other action - before the in-progress check, before anything is
        published - because neither one is a device failure that should
        consume the pending-write slot. "smart" is refused because the app
        never sends that mode without a `smart_mode` block (departure time,
        charging target) this integration does not build, and a bare write
        to it is unobserved (PLAN-147 decision 3); the option stays in the
        select's list so the entity can still display the wallbox's own
        smart-mode state.

        Confirmation runs on `ev_charge_mode` reaching the requested option
        on the frame being applied (`PendingDeviceWrite.expected_value`,
        `_resolve_pending_write`), the same "never on the accumulated
        store" reasoning `async_set_powerpulse_max_current` gives, within
        the read-back window of `_settings_limits`: 20 s on a wallbox that
        sends its own settings report, 60 s on one whose settings come from
        the PowerOcean's relayed copy (#566). The confirming frame is the
        wallbox's settings report, about a second after the write, which
        `_resolve_wallbox_charge_mode` turns into `ev_charge_mode`; the
        heartbeat can confirm it only while no settings report from the last
        ten seconds (`POWERPULSE2_SETTINGS_MAX_AGE_S`) owns the key.
        """
        from ..ecoflow.energy_stream import build_powerpulse_param_set_mode_payload
        from .core import PendingDeviceWrite

        async with self._pending_write_lock:
            if self._shutdown:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="powerpulse_action_not_delivered",
                )
            if option not in POWERPULSE2_CHARGE_MODE_OPTIONS:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="powerpulse_charge_mode_unknown",
                    translation_placeholders={"option": str(option)},
                )
            if option == "smart":
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="powerpulse_charge_mode_smart_in_app",
                )
            if self._pending_write is not None:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="powerpulse_action_in_progress",
                )
            route = self.charge_action_route()
            if route is None:
                if self._powerocean_coordinators() is None:
                    raise HomeAssistantError(
                        translation_domain=DOMAIN,
                        translation_key="powerpulse_action_not_delivered",
                    )
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="powerpulse_sibling_missing",
                )
            if route == "own":
                # The write path on the wallbox's own channel is unevidenced
                # (PLAN-147 decision 2, the same reasoning
                # async_set_powerpulse_max_current gives) - no recording
                # shows the app doing this without a PowerOcean in the loop.
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="powerpulse_charge_mode_needs_powerocean",
                )
            sibling = self.powerocean_sibling()
            if sibling is None:
                # Unreachable within one event-loop tick: same guard as
                # `async_set_powerpulse_max_current` above.
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="powerpulse_action_not_delivered",
                )
            sibling_mqtt = sibling._mqtt_client
            if sibling_mqtt is None or not sibling_mqtt.is_connected():
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="powerpulse_sibling_offline",
                )
            dev_addr = self._device_data.get("ev_charger_dev_addr")
            dev_sn = self._device_data.get("ev_charger_sn")
            if (
                not isinstance(dev_addr, int)
                or not isinstance(dev_sn, str)
                or len(dev_sn) != 16
            ):
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="powerpulse_descriptor_missing",
                )
            work_mode = POWERPULSE2_CHARGE_MODE_WIRE[option]
            try:
                payload = build_powerpulse_param_set_mode_payload(
                    work_mode, dev_addr, dev_sn, sibling.device_sn
                )
            except ValueError:
                # The option and its wire value are already validated above;
                # a ValueError here can only be a malformed serial
                # (dev_sn/sibling.device_sn) - the same failure mode as the
                # descriptor check just above.
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="powerpulse_descriptor_missing",
                ) from None
            future: asyncio.Future[str | float] = self.hass.loop.create_future()
            record = PendingDeviceWrite(
                action="charge_mode",
                issued_at=time.monotonic(),
                future=future,
                state_key="ev_charge_mode",
                expected_value=option,
            )
            # Same lifecycle as `async_set_powerpulse_max_current`: the
            # record lives exactly as long as this call and is cleared on
            # every exit in the `finally` below.
            self._pending_write = record
            try:
                delivered = await sibling.async_send_proto_set_command(
                    payload, "powerpulse_charge_mode"
                )
                # A report during the publish wait settles the write.
                if not delivered and not _report_confirmed(future):
                    self._log_event("powerpulse_charge_mode_not_delivered", "")
                    raise HomeAssistantError(
                        translation_domain=DOMAIN,
                        translation_key="powerpulse_action_not_delivered",
                    )
            except BaseException:
                self._clear_pending_write(record)
                raise

        try:
            confirmed_value = await asyncio.wait_for(future, self._settings_limits()[1])
        except TimeoutError:
            last_reported = self._device_data.get("ev_charge_mode")
            self._log_event("powerpulse_charge_mode_unconfirmed", str(last_reported))
            reported = (
                last_reported if isinstance(last_reported, str) else "no value yet"
            )
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="powerpulse_charge_mode_not_confirmed",
                translation_placeholders={"reported": reported},
            ) from None
        else:
            self._log_event("powerpulse_charge_mode", str(confirmed_value))
        finally:
            self._clear_pending_write(record)

    def _settings_limits(self) -> tuple[float, float]:
        """`(oldest report age, read-back window)` of a settings write (#553).

        A wallbox that has never sent its own settings report is read from the
        PowerOcean's sparser copy, which gets the longer limits: a relayed
        report may be up to 300 s old, since the PowerOcean relays a change
        promptly but can stay quiet for minutes when nothing changes (#566).
        Charge Mode uses the same read-back window.
        """
        if self._own_settings_report_seen:
            return POWERPULSE2_SETTINGS_MAX_AGE_S, POWERPULSE2_SETTINGS_WINDOW_S
        return (
            POWERPULSE2_RELAYED_SETTINGS_MAX_AGE_S,
            POWERPULSE2_RELAYED_SETTINGS_WINDOW_S,
        )

    def _fresh_settings_report(self) -> dict[str, Any]:
        """The latest settings report, if a write may be built on it (#495).

        Raises `_SettingsReportNotFresh` (`report_missing`, or `report_stale`)
        when there is none, when it is older than `_settings_limits`, or when
        no report was recorded since the last settings write started sending
        (the mark is set before the send, so a send that was cancelled midway
        or not delivered counts too): such a write may have changed the
        wallbox in a way the older report does not show, and rebuilding the
        byte from that report would send the old bits back. Waiting for the
        next report fixes all three, except for a report the wallbox sent
        before applying the write (ADR-009 addendum, point 4).
        """
        report = self._settings_report
        if report is None:
            raise _SettingsReportNotFresh(
                translation_domain=DOMAIN,
                translation_key="powerpulse_continuous_report_missing",
            )
        received_at, values = report
        if (
            time.monotonic() - received_at > self._settings_limits()[0]
            or self._settings_report_seq <= self._settings_published_seq
        ):
            raise _SettingsReportNotFresh(
                translation_domain=DOMAIN,
                translation_key="powerpulse_continuous_report_stale",
            )
        return values

    async def _async_write_powerpulse_settings(
        self,
        *,
        action: str,
        state_key: str,
        needs_powerocean_key: str,
        not_confirmed_key: str,
        plan: Callable[[], _SettingsWrite],
        describe_reported: Callable[[Any], str],
    ) -> None:
        """Publish one PowerPulse 2 settings write and wait for its read-back.

        The shared body of the PowerPulse 2 settings writes (PLAN-172, PLAN-188):
        the sibling-only routing, the pending-record lifecycle and the
        confirmation wait outside the lock all follow
        `async_set_powerpulse_max_current`. The caller has
        already range-checked its own value. `plan` runs inside the lock, after
        every route check and immediately before the payload is built, so a
        write that depends on the latest settings report (Continuous charging)
        reads it at dispatch time and not before a lock wait. It may raise
        `HomeAssistantError` itself.

        Settings writes queue instead of refusing each other (#495). While
        another settings write waits for its read-back, this call waits for it
        to finish (confirmed, failed or timed out) and then publishes, up to
        the confirmation window plus `POWERPULSE2_SETTINGS_FRESH_WAIT_S`; past
        that it raises `powerpulse_action_in_progress`. A write of another
        kind (start, stop, maximum current, charging mode) still refuses at
        once, as it refuses a settings write. The newest call per `action` (one
        target: a display value, one switch bit, a current) wins: a call still
        waiting for its turn when a newer call for the same target arrives
        ends without sending and without an error, because the newer call
        carries the final choice. The older call is dropped when the newer one
        is made, before the newer one passes any check: if the newer call is
        then refused, the older caller has still returned without an error and
        nothing was sent. No PowerPulse 2 setter shows an optimistic state, so
        the entity stays on the value the wallbox reported. Calls for different
        targets run one after
        the other, each built on the report that confirmed the one before
        (waiters wake first come, first served, and the order of two different
        targets does not change what the wallbox ends up with). The `action`,
        not the `state_key`, names the target, because the three switch-bit
        switches share one state key and one must not cancel another.

        When `plan` finds the settings report missing or older than the age
        limit of `_settings_limits`, or no report was recorded since the
        last settings write left (`_fresh_settings_report`), the call waits up
        to `POWERPULSE2_SETTINGS_FRESH_WAIT_S`, never past its queue bound, for
        the next report, then runs `plan` again. Nothing is sent while it
        waits, and a report that still does not come is refused with the
        report's own text. Only the display and switch-bit writes read the
        report.
        """
        from ..ecoflow.energy_stream import (
            build_powerpulse_param_set_display_payload,
            build_powerpulse_param_set_settings_payload,
        )
        from .core import PendingDeviceWrite

        loop = asyncio.get_running_loop()
        self._settings_write_seq += 1
        ticket = self._settings_write_seq
        replaced = [t for t, a in self._settings_calls.items() if a == action]
        for older in replaced:
            del self._settings_calls[older]
        self._settings_calls[ticket] = action
        if replaced:
            # An older call for this target that still waits ends now.
            self._notify_settings_waiters()
        queue_deadline = (
            loop.time() + self._settings_limits()[1] + POWERPULSE2_SETTINGS_FRESH_WAIT_S
        )
        fresh_deadline: float | None = None
        try:
            record: PendingDeviceWrite | None = None
            while record is None:
                not_fresh: _SettingsReportNotFresh | None = None
                async with self._pending_write_lock:
                    # Taken with the checks below and before any await, so a
                    # change after them wakes this very event.
                    wake = self._settings_wake
                    if self._shutdown:
                        raise HomeAssistantError(
                            translation_domain=DOMAIN,
                            translation_key="powerpulse_action_not_delivered",
                        )
                    if ticket not in self._settings_calls:
                        return
                    pending = self._pending_write
                    if pending is not None and not pending.settings_write:
                        raise HomeAssistantError(
                            translation_domain=DOMAIN,
                            translation_key="powerpulse_action_in_progress",
                        )
                    if pending is None:
                        route = self.charge_action_route()
                        if route is None:
                            if self._powerocean_coordinators() is None:
                                raise HomeAssistantError(
                                    translation_domain=DOMAIN,
                                    translation_key="powerpulse_action_not_delivered",
                                )
                            raise HomeAssistantError(
                                translation_domain=DOMAIN,
                                translation_key="powerpulse_sibling_missing",
                            )
                        if route == "own":
                            # No recording shows the app writing these settings
                            # on the wallbox's own channel without a PowerOcean
                            # in the loop, the same reasoning
                            # `async_set_powerpulse_max_current` gives.
                            raise HomeAssistantError(
                                translation_domain=DOMAIN,
                                translation_key=needs_powerocean_key,
                            )
                        sibling = self.powerocean_sibling()
                        if sibling is None:
                            # Unreachable within one event-loop tick: same
                            # guard as `async_set_powerpulse_max_current`.
                            raise HomeAssistantError(
                                translation_domain=DOMAIN,
                                translation_key="powerpulse_action_not_delivered",
                            )
                        sibling_mqtt = sibling._mqtt_client
                        if sibling_mqtt is None or not sibling_mqtt.is_connected():
                            raise HomeAssistantError(
                                translation_domain=DOMAIN,
                                translation_key="powerpulse_sibling_offline",
                            )
                        dev_addr = self._device_data.get("ev_charger_dev_addr")
                        dev_sn = self._device_data.get("ev_charger_sn")
                        if (
                            not isinstance(dev_addr, int)
                            or not isinstance(dev_sn, str)
                            or len(dev_sn) != 16
                        ):
                            raise HomeAssistantError(
                                translation_domain=DOMAIN,
                                translation_key="powerpulse_descriptor_missing",
                            )
                        try:
                            write = plan()
                        except _SettingsReportNotFresh as err:
                            not_fresh = err
                        else:
                            try:
                                if write.display is not None:
                                    payload = (
                                        build_powerpulse_param_set_display_payload(
                                            *write.display,
                                            dev_addr,
                                            dev_sn,
                                            sibling.device_sn,
                                            block_len=write.display_block_len,
                                        )
                                    )
                                else:
                                    payload = (
                                        build_powerpulse_param_set_settings_payload(
                                            write.fields,
                                            dev_addr,
                                            dev_sn,
                                            sibling.device_sn,
                                        )
                                    )
                            except ValueError:
                                # The caller's value is already validated; a
                                # ValueError here can only be a malformed
                                # serial, the same failure mode as the
                                # descriptor check just above.
                                raise HomeAssistantError(
                                    translation_domain=DOMAIN,
                                    translation_key="powerpulse_descriptor_missing",
                                ) from None
                            future: asyncio.Future[str | float] = loop.create_future()
                            record = PendingDeviceWrite(
                                action=action,
                                issued_at=time.monotonic(),
                                future=future,
                                state_key=state_key,
                                expected_value=write.expected_value,
                                bit_mask=write.bit_mask,
                                settings_write=True,
                            )
                            # Same lifecycle as `async_set_powerpulse_max_current`:
                            # the record lives exactly as long as this call and
                            # is cleared on every exit.
                            self._pending_write = record
                            # Marked before the send, not after it: a call
                            # cancelled during the send hop may still have
                            # published, so the next write waits for a report
                            # newer than this one either way (#495 review).
                            self._settings_published_seq = self._settings_report_seq
                            try:
                                delivered = await sibling.async_send_proto_set_command(
                                    payload, f"powerpulse_{action}"
                                )
                                # A report during the publish wait settles the write.
                                if not delivered and not _report_confirmed(future):
                                    self._log_event(
                                        f"powerpulse_{action}_not_delivered", ""
                                    )
                                    raise HomeAssistantError(
                                        translation_domain=DOMAIN,
                                        translation_key="powerpulse_action_not_delivered",
                                    )
                            except BaseException:
                                self._clear_pending_write(record)
                                raise
                if record is not None:
                    break
                # Nothing was sent. Wait outside the lock, so a start or stop
                # is not held up, for the next change this call cares about.
                if not_fresh is None:
                    # Behind another settings write.
                    remaining = queue_deadline - loop.time()
                    if remaining <= 0:
                        raise HomeAssistantError(
                            translation_domain=DOMAIN,
                            translation_key="powerpulse_action_in_progress",
                        )
                else:
                    if fresh_deadline is None:
                        fresh_deadline = min(
                            loop.time() + POWERPULSE2_SETTINGS_FRESH_WAIT_S,
                            queue_deadline,
                        )
                    remaining = fresh_deadline - loop.time()
                    if remaining <= 0:
                        raise not_fresh
                # A timeout only ends this wait; the bound is checked above on
                # the next pass, after one more look at the state.
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(wake.wait(), remaining)

            try:
                confirmed_value = await asyncio.wait_for(
                    record.future, self._settings_limits()[1]
                )
            except TimeoutError:
                last_reported = self._device_data.get(state_key)
                self._log_event(f"powerpulse_{action}_unconfirmed", str(last_reported))
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key=not_confirmed_key,
                    translation_placeholders={
                        "reported": describe_reported(last_reported)
                    },
                ) from None
            else:
                self._log_event(f"powerpulse_{action}", str(confirmed_value))
            finally:
                self._clear_pending_write(record)
        finally:
            self._settings_calls.pop(ticket, None)
            # The next call in line may be waiting for this one to end.
            self._notify_settings_waiters()

    async def async_set_powerpulse_solar_min_current(self, current_a: int) -> None:
        """Set the Solar mode's minimum charge current (PLAN-172, issue #480).

        Writes field 4 of `EDevPileParamSet` alone, no mode and no switch
        bits: the 2026-10-04 field-4-only runs show the wallbox taking exactly
        that. From 6 A to the row's Solar Minimum ceiling (16 A, as the app
        limits it, #725). Confirmed on
        `ev_solar_min_current_a` reaching the requested value on the frame
        being applied. Routing, lock and wait: `_async_write_powerpulse_settings`.
        """
        low, high = self._powerpulse_solar_min_range_a()
        if type(current_a) is not int or not (low <= current_a <= high):
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="powerpulse_solar_min_current_range",
                translation_placeholders={"min": str(low), "max": str(high)},
            )
        await self._async_write_powerpulse_settings(
            action="solar_min_current",
            state_key="ev_solar_min_current_a",
            needs_powerocean_key="powerpulse_solar_min_current_needs_powerocean",
            not_confirmed_key="powerpulse_solar_min_current_not_confirmed",
            plan=lambda: _SettingsWrite({4: current_a * 10}, float(current_a)),
            describe_reported=_describe_amps,
        )

    async def async_set_powerpulse_custom_current(self, current_a: int) -> None:
        """Set the Custom mode's charge current (PLAN-172, issue #480).

        Writes field 6 of `EDevPileParamSet` alone and confirms on
        `ev_custom_current_a`, the same shape as
        `async_set_powerpulse_solar_min_current`, with one difference: a value
        above the reported Maximum Current is refused before anything is
        published. The Solar minimum current has no such check, the wallbox
        keeps it above the maximum (issue #480, 2026-10-05).
        """
        low, high = self._powerpulse_current_range_a()
        if type(current_a) is not int or not (low <= current_a <= high):
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="powerpulse_custom_current_range",
                translation_placeholders={"min": str(low), "max": str(high)},
            )

        def plan() -> _SettingsWrite:
            # The wallbox does not store a Custom current above its configured
            # Maximum Current (a write of 15 A over 14 A was never reported
            # back on a C376, issue #481, 2026-10-05), so it is refused here
            # with the maximum named instead of failing after the window. The
            # maximum is read when the write is built. An unreported maximum
            # lets the write through: the value is never guessed.
            maximum = self._device_data.get("ev_max_current_a")
            if (
                isinstance(maximum, (int, float))
                and not isinstance(maximum, bool)
                and current_a > maximum
            ):
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="powerpulse_custom_current_above_maximum",
                    translation_placeholders={
                        "requested": str(current_a),
                        "maximum": f"{maximum:g}",
                    },
                )
            return _SettingsWrite({6: current_a * 10}, float(current_a))

        await self._async_write_powerpulse_settings(
            action="custom_current",
            state_key="ev_custom_current_a",
            needs_powerocean_key="powerpulse_custom_current_needs_powerocean",
            not_confirmed_key="powerpulse_custom_current_not_confirmed",
            plan=plan,
            describe_reported=_describe_amps,
        )

    def _refuse_withheld_powerpulse_control(self, key: str) -> None:
        """Refuse a settings or display write this variant's row withholds.

        A `C371` gets no settings, phase or display entity (#725,
        `powerpulse_control_allowed`); this keeps the write itself closed too,
        before anything is built or published.
        """
        if not powerpulse_control_allowed(self.device_sn, key):
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="powerpulse_setting_not_supported",
            )

    async def async_set_powerpulse_phase_setting(self, option: str) -> None:
        """Set the phase the wallbox charges on (PLAN-172, issue #482).

        `option` is one of `POWERPULSE2_PHASE_SETTING_OPTIONS`. Writes field 5
        of `EDevPileParamSet` alone; Auto is wire value 0 and is written to the
        wire like any other (the builder tracks presence). Confirmed on
        `ev_phase_setting` reaching the wire value.
        """
        self._refuse_withheld_powerpulse_control("ev_phase_setting")
        if option not in POWERPULSE2_PHASE_SETTING_OPTIONS:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="powerpulse_phase_setting_unknown",
                translation_placeholders={"option": str(option)},
            )
        wire = POWERPULSE2_PHASE_SETTING_WIRE[option]
        wire_to_option = {v: k for k, v in POWERPULSE2_PHASE_SETTING_WIRE.items()}
        await self._async_write_powerpulse_settings(
            action="phase_setting",
            state_key="ev_phase_setting",
            needs_powerocean_key="powerpulse_phase_setting_needs_powerocean",
            not_confirmed_key="powerpulse_phase_setting_not_confirmed",
            plan=lambda: _SettingsWrite({5: wire}, float(wire)),
            describe_reported=lambda value: (
                wire_to_option.get(value, str(value))
                if type(value) is int
                else "no value yet"
            ),
        )

    async def async_set_powerpulse_switch_bit(
        self, bit: int, enabled: bool, key: str
    ) -> None:
        """Set or clear one bit of the wallbox's settings switch byte.

        The one write behind the three settings switches (Continuous charging,
        Block Battery Discharge, Plug and Play; PLAN-172, PLAN-187). `bit` is
        the switch definition's `bit_mask`, `enabled` the requested state (for
        the discharge block, True blocks the discharge, the app's polarity) and
        `key` the switch's entity key; the write's action name, which labels
        the send and the event log, is the key without its `ev_` prefix. The
        wallbox takes the whole byte, so the write is `{1: new_bits}` with the
        byte rebuilt from the latest settings report. Field 1 alone, no mode
        and no Solar minimum:
        proven on the reporter's C376 in both directions for Continuous
        (2026-10-04), where the settings report that followed each write showed
        the new bits with the mode and the Solar minimum unchanged.

        The report is read at dispatch time inside the lock (`plan`), as the
        frame snapshot `_record_settings_report` took, and refused when there
        is none, when it is older than the age limit of `_settings_limits` or
        when it lacks the bits (`report_missing` or `report_stale`, where
        waiting helps), or when the bits are not a byte the builder can send
        (`report_unusable`, where waiting does not help). Confirmed on the
        requested bit of `ev_settings_switch_bits` alone (`bit_mask`); the
        other bits in the byte are not this write's business. The refusal and
        confirmation texts are keyed `powerpulse_continuous_*` for all three.
        """
        self._refuse_withheld_powerpulse_control(key)
        action = key.removeprefix("ev_")

        def plan() -> _SettingsWrite:
            values = self._fresh_settings_report()
            bits = values.get("ev_settings_switch_bits")
            if type(bits) is not int:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="powerpulse_continuous_report_missing",
                )
            # A report that exists but carries a byte the builder cannot send:
            # waiting for the next report cannot help, so this is its own
            # message and names the field and the value.
            if not 0 <= bits <= 255:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="powerpulse_continuous_report_unusable",
                    translation_placeholders={
                        "field": "switch bits",
                        "value": str(bits),
                    },
                )
            new_bits = bits | bit if enabled else bits & ~bit
            return _SettingsWrite({1: new_bits}, float(new_bits), bit)

        await self._async_write_powerpulse_settings(
            action=action,
            state_key="ev_settings_switch_bits",
            needs_powerocean_key="powerpulse_continuous_needs_powerocean",
            not_confirmed_key="powerpulse_continuous_not_confirmed",
            plan=plan,
            describe_reported=lambda bits: _describe_switch_bit(bits, bit),
        )

    async def async_set_powerpulse_display(self, key: str, value: float) -> None:
        """Set one value of the wallbox's display block (PLAN-188, issue #495).

        `key` is one of `ev_led_enabled`, `ev_screen_enabled` (`value` 0 or 1,
        a bool is accepted), `ev_led_brightness_pct` and
        `ev_screen_brightness_pct` (`value` one of
        `POWERPULSE2_DISPLAY_BRIGHTNESS_STEPS`, an `int`; a non-integer
        value is refused with `powerpulse_display_brightness_invalid`, like any
        value that is not one of the steps). The wallbox takes the display as
        one value (field 21 of `EDevPileParamSet`) in the form its latest
        settings report used: six bytes, or the 32-byte form a PowerOcean
        reports (#553). The write rebuilds `[LED on, Screen on, LED brightness,
        Screen brightness, ...]` from that report, changes the one byte that is
        asked for and sends that block alone, in the same form. The trailing
        bytes are the wallbox's own and are always sent as the builder fixes
        them (zeros, and 0x02 at index 4 in the 32-byte form), never copied from
        the report. A brightness is writable while the screen or the LED is
        off: the write does not look at the on/off state.

        The report is read at dispatch time inside the lock (`plan`), like the
        switch-bit write: refused when there is none (`report_missing`, waiting
        helps), when it is older than `_settings_limits` (`report_stale`), or
        when a value in it is not one the builder can send
        or is absent from a settings report that was received
        (`report_unusable`: the parser leaves out a byte that is not a value
        the wallbox takes, and waiting does not help). Confirmed when
        a frame arriving after the write reports `key` at the requested value,
        within `_settings_limits`;
        nothing is published optimistically. The refusal and confirmation texts
        reuse the `powerpulse_continuous_*` keys, as the three settings
        switches do.
        """
        self._refuse_withheld_powerpulse_control(key)
        if key not in POWERPULSE2_DISPLAY_KEYS:
            raise ValueError(f"{key!r} is not a PowerPulse 2 display value")
        index = POWERPULSE2_DISPLAY_KEYS.index(key)
        if key in POWERPULSE2_DISPLAY_SWITCH_KEYS:
            if not powerpulse2_display_value_valid(key, value):
                raise ValueError(f"{key} takes 0 or 1, got {value!r}")
        elif not powerpulse2_display_value_valid(key, value):
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="powerpulse_display_brightness_invalid",
                translation_placeholders={
                    "allowed": ", ".join(
                        str(step) for step in POWERPULSE2_DISPLAY_BRIGHTNESS_STEPS
                    ),
                    "value": str(value),
                },
            )
        target = int(value)

        def plan() -> _SettingsWrite:
            values = self._fresh_settings_report()
            block: list[int] = []
            for name, label in _POWERPULSE2_DISPLAY_BYTES:
                reported = values.get(name)
                if reported is None:
                    if "ev_settings_switch_bits" in values:
                        # A settings report was received and the parser left
                        # this byte out as not a value the wallbox takes:
                        # waiting for the next report does not help.
                        raise HomeAssistantError(
                            translation_domain=DOMAIN,
                            translation_key="powerpulse_continuous_report_unusable",
                            translation_placeholders={
                                "field": label,
                                "value": "no valid value",
                            },
                        )
                    raise HomeAssistantError(
                        translation_domain=DOMAIN,
                        translation_key="powerpulse_continuous_report_missing",
                    )
                if not powerpulse2_display_value_valid(name, reported):
                    raise HomeAssistantError(
                        translation_domain=DOMAIN,
                        translation_key="powerpulse_continuous_report_unusable",
                        translation_placeholders={
                            "field": label,
                            "value": str(reported),
                        },
                    )
                block.append(int(reported))
            block[index] = target
            led_on, screen_on, led_pct, screen_pct = block
            block_len = values.get(POWERPULSE2_DISPLAY_BLOCK_LEN_KEY, 6)
            return _SettingsWrite(
                {},
                float(target),
                display=(led_on, screen_on, led_pct, screen_pct),
                display_block_len=block_len
                if block_len in POWERPULSE2_DISPLAY_BLOCK_LENGTHS
                else 6,
            )

        await self._async_write_powerpulse_settings(
            action=key.removeprefix("ev_"),
            state_key=key,
            needs_powerocean_key="powerpulse_continuous_needs_powerocean",
            not_confirmed_key="powerpulse_continuous_not_confirmed",
            plan=plan,
            describe_reported=lambda reported: _describe_display(key, reported),
        )

    @staticmethod
    def _require_powerpulse1_serial(serial: str) -> None:
        """Raise unless the reported wallbox is a PowerPulse 1 (#731).

        A control stays once created, and `ev_charger_sn` also has the
        PowerPulse 2 as a writer: the stored serial decides every write.
        """
        if not serial.startswith(POWERPULSE1_SN_PREFIX):
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="wallbox_not_reported",
            )

    def _require_wallbox_action_state(self, action: Literal["start", "stop"]) -> None:
        """Raise unless the wallbox's last reported state allows `action`.

        Start from `finishing` or `preparing`, stop from `charging` or
        `suspended_charger` (ADR-009 decision 5, amended for #515 and #632),
        on both routes, checked after the route's own preconditions so the
        message names the first thing that is wrong.
        """
        status = self._device_data.get("ev_charge_status")
        if status not in POWERPULSE2_CHARGE_ACTION_PRECONDITION[action]:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="powerpulse_action_state",
            )

    def _clear_pending_write(self, record: PendingDeviceWrite) -> None:
        """Drop the pending record if it is still the one this call set."""
        if self._pending_write is record:
            self._pending_write = None

    async def _async_powerglow_write(
        self,
        action: str,
        state_key: str,
        expected_value: float | str | None,
        setting: dict[str, Any],
        validate: Callable[[str], None] | None = None,
        *,
        kind: Literal["powerglow", "wallbox"] = "powerglow",
    ) -> None:
        """Send one accessory setting and wait for its report (PLAN-190, #731).

        `kind` names the accessory the PowerOcean carries: `powerglow` (the
        heating rod, `212/99` confirmed on `212/8`) or `wallbox` (a PowerPulse
        1, `209/99` confirmed on `209/8`). It picks the builder, the serial
        key and the prefix of every error and event; the body is shared.

        The shared body of every PowerGlow write: one `HeatingRodParamSet`
        carrying exactly one setting (`setting` is the keyword for
        `build_powerglow_param_set_payload`), published on this PowerOcean's
        own set topic and confirmed by `state_key` reaching `expected_value` on
        the next `212/8` report applied (`PendingDeviceWrite`,
        `_resolve_pending_write`) - never on the accumulated store, so a stale
        reading cannot confirm a write that has not happened. The record is
        tied to the rod it was addressed to (`require`): a report carrying
        another rod's serial does not confirm it.

        A report that confirms the write while the publish still waits for the
        broker's acknowledgement settles it, whatever the publish returns.
        The confirmation window counts from the end of the publish wait, so a
        write fails at most the publish acknowledgement timeout
        (`PUBLISH_ACK_TIMEOUT_S`, 5 s) plus `POWERGLOW_WRITE_WINDOW_S` after it
        was sent, the same as the PowerPulse 2 writes. A call cancelled while
        its command is being sent clears its record at once, so a later write
        is checked against the state reported before the cancelled one took
        effect (the same choice as the PowerPulse 2 bodies: a record that
        outlived a cancelled call would refuse every later write). The
        messages of one frame are merged key by key before the resolver sees
        them, so the serial and the value are only known to belong together
        while a frame carries one accessory of a kind; one per kind is all
        that is on record.

        Preconditions run in this order, each with its own translated error:
        shutdown, Enhanced Mode with a live MQTT connection, the rod's serial
        as reported, `validate(serial)` (the caller's range check, which needs
        the serial for the power ceiling), no other write in flight. The check,
        the publish and the pending record happen under
        `self._pending_write_lock`; the confirmation wait happens outside it so
        a second write is refused promptly instead of queueing behind it.

        `expected_value=None` is a status action (a wallbox Start or Stop
        press): the resolver confirms it on `state_key` reaching one of the
        statuses of `POWERPULSE2_CHARGE_ACTION_CONFIRMED`, the wallbox builder
        is the charge-action one and a missing report is
        `powerpulse_action_not_confirmed`. Only the wallbox has such an action.
        """
        from ..ecoflow.energy_stream import (
            build_powerglow_param_set_payload,
            build_wallbox_charge_action_payload,
            build_wallbox_param_set_payload,
        )
        from .core import PendingDeviceWrite

        is_status_action = expected_value is None
        if is_status_action and kind != "wallbox":
            raise ValueError("only a wallbox write can be a status action")
        builder: Callable[..., bytes]
        if kind == "wallbox":
            builder = (
                build_wallbox_charge_action_payload
                if is_status_action
                else build_wallbox_param_set_payload
            )
            serial_key = "ev_charger_sn"
        else:
            builder, serial_key = build_powerglow_param_set_payload, "heating_rod_sn"

        async with self._pending_write_lock:
            if self._shutdown:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key=f"{kind}_not_delivered",
                )
            mqtt_client = self._mqtt_client
            if (
                not self._enhanced_mode
                or mqtt_client is None
                or not mqtt_client.is_connected()
            ):
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key=f"{kind}_offline",
                )
            sn = self._device_data.get(serial_key)
            if not isinstance(sn, str) or len(sn) != 16:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key=f"{kind}_not_reported",
                )
            if validate is not None:
                validate(sn)
            if self._pending_write is not None:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    # Shared by the heating rod and the wallbox: the earlier
                    # write may belong to either, so the text names neither.
                    translation_key="accessory_write_in_progress",
                )
            try:
                payload = builder(sn, self.device_sn, **setting)
            except ValueError:
                # The values are already checked; a ValueError here can only
                # be a malformed serial, the same failure mode as a rod serial
                # that has not been reported.
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key=f"{kind}_not_reported",
                ) from None
            future: asyncio.Future[str | float] = self.hass.loop.create_future()
            record = PendingDeviceWrite(
                action=action,
                issued_at=time.monotonic(),
                future=future,
                state_key=state_key,
                expected_value=expected_value,
                require=(serial_key, sn),
            )
            # The record lives exactly as long as this call and is cleared on
            # every exit, in the `except` and `finally` below.
            self._pending_write = record
            try:
                delivered = await self.async_send_proto_set_command(
                    payload, f"{kind}_{action}"
                )
                # A report during the publish wait settles the write.
                if not delivered and not _report_confirmed(future):
                    self._log_event(f"{kind}_{action}_not_delivered", "")
                    raise HomeAssistantError(
                        translation_domain=DOMAIN,
                        translation_key=f"{kind}_not_delivered",
                    )
            except BaseException:
                self._clear_pending_write(record)
                raise

        try:
            confirmed_value = await asyncio.wait_for(future, POWERGLOW_WRITE_WINDOW_S)
        except TimeoutError:
            last_reported = self._device_data.get(state_key)
            self._log_event(f"{kind}_{action}_unconfirmed", str(last_reported))
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="powerpulse_action_not_confirmed"
                if is_status_action
                else f"{kind}_not_confirmed",
            ) from None
        else:
            self._log_event(f"{kind}_{action}", str(confirmed_value))
        finally:
            self._clear_pending_write(record)

    async def async_set_powerglow_value(
        self, setting: Literal["target_power", "target_temp"], value: int
    ) -> None:
        """Set the PowerGlow heating rod's target power (W) or target temperature (C).

        Enhanced Mode only: the write leaves on this PowerOcean's set topic and
        is confirmed on the rod's own `212/8` report
        (`heating_rod_target_power_w` / `heating_rod_target_temp_c`). Range:
        10 to 80 degrees; 0 up to the ceiling of the rod's serial prefix
        (`powerglow_max_power_w`). A value out of range is refused before
        anything is sent. Lock, record and wait: `_async_powerglow_write`.
        """
        from ..ecoflow.energy_stream import (
            POWERGLOW_TARGET_TEMP_C_MAX,
            POWERGLOW_TARGET_TEMP_C_MIN,
            powerglow_max_power_w,
        )

        def validate(rod_sn: str) -> None:
            if setting == "target_temp":
                low, high = POWERGLOW_TARGET_TEMP_C_MIN, POWERGLOW_TARGET_TEMP_C_MAX
                key = "powerglow_target_temp_range"
            else:
                low, high = 0, powerglow_max_power_w(rod_sn)
                key = "powerglow_target_power_range"
            if type(value) is not int or not low <= value <= high:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key=key,
                    translation_placeholders={"min": str(low), "max": str(high)},
                )

        if setting == "target_temp":
            state_key = "heating_rod_target_temp_c"
            builder_arg = "target_temp_c"
        else:
            state_key = "heating_rod_target_power_w"
            builder_arg = "target_power_w"
        await self._async_powerglow_write(
            setting,
            state_key,
            float(value),
            {builder_arg: value},
            validate,
        )

    async def async_set_powerglow_operating_mode(
        self, option: Literal["off", "solar", "manual"]
    ) -> None:
        """Set the PowerGlow heating rod to off, Solar or Manual (PLAN-190).

        The device has two settings where the app shows one control: a run
        switch (`heating_rod_run_state`, 0 off / non-zero on) and a mode
        (`heating_rod_mode`, 0 Solar / 1 Manual). Off is always sent, as one
        write of the run switch, even when the rod already reports off.
        Solar and Manual configure the mode first and switch the rod on
        afterwards - the order of the hardware-tested community client - and
        each step is its own confirmed write. A step that is already true
        (mode already the target, rod already running) is not written again,
        and when both are already true nothing is sent at all.

        Both final steps are confirmed on the select's own derived key
        (`heating_rod_operating_mode`, the string the entity shows), so the
        write only succeeds once the rod reports the option that was asked
        for; the mode step, which leaves the rod off, is confirmed on
        `heating_rod_mode`. A mode change the rod refuses (the app blocks it
        in one device state) never reaches its `212/8` report, so that step
        ends as `powerglow_not_confirmed` and the run switch is not touched.
        An option outside off/solar/manual raises `ValueError` before
        anything is sent.
        """
        if option not in ("off", "solar", "manual"):
            raise ValueError(f"{option!r} is not a PowerGlow operating mode")
        if option == "off":
            await self._async_powerglow_write(
                "run_state", "heating_rod_operating_mode", "off", {"run_on": False}
            )
            return
        target_mode = 0 if option == "solar" else 1
        if self._device_data.get("heating_rod_mode") != target_mode:
            await self._async_powerglow_write(
                "mode", "heating_rod_mode", float(target_mode), {"mode": target_mode}
            )
        # Same reading of "on" as the parser's derived key: any non-zero run
        # state, not only 1.
        if self._device_data.get("heating_rod_run_state") in (None, 0):
            await self._async_powerglow_write(
                "run_state", "heating_rod_operating_mode", option, {"run_on": True}
            )

    async def async_set_wallbox_setting(self, key: str, value: bool | str) -> None:
        """Write one PowerPulse 1 setting through this PowerOcean (#731).

        `key` is the entity key: `ev_charge_mode` with the option `fast` or
        `solar`, or one of the three switches with on/off. Confirmed on the
        next `209/8` report from the same wallbox; the device's own
        acknowledgement is not waited for (the first recorded write got none,
        its report still arrived), the broker's is (the command is published
        with `wait=True`). Lock, record and wait: `_async_powerglow_write`.
        """
        from ..ecoflow.energy_stream import WALLBOX_WORK_MODES

        _require_powerpulse1 = self._require_powerpulse1_serial
        if key == "ev_charge_mode":
            if value not in WALLBOX_WORK_MODES:
                raise ValueError(f"{value!r} is not a PowerPulse 1 charging mode")
            mode = WALLBOX_WORK_MODES[str(value)]
            await self._async_powerglow_write(
                "work_mode",
                "ev_charge_mode_raw",
                float(mode),
                {"work_mode": mode},
                _require_powerpulse1,
                kind="wallbox",
            )
            return
        if key not in POWERPULSE1_SWITCH_KEYS or type(value) is not bool:
            raise ValueError(f"{key!r}={value!r} is not a PowerPulse 1 setting")
        setting = key.removeprefix("ev_")
        await self._async_powerglow_write(
            setting,
            key,
            float(value),
            {setting: value},
            _require_powerpulse1,
            kind="wallbox",
        )

    async def async_set_wallbox_charge_action(self, action: str) -> None:
        """Start or stop a PowerPulse 1 session through this PowerOcean (#731).

        Written as `209/100` on this PowerOcean's own set topic and confirmed
        on the wallbox's next `209/8` report whose charging status is in
        `POWERPULSE2_CHARGE_ACTION_CONFIRMED[action]`. A press in the wrong
        state is refused before anything is sent. Lock, record and wait:
        `_async_powerglow_write`.
        """
        if action not in ("start", "stop"):
            raise ValueError(f"{action!r} is not a wallbox charge action")
        typed_action = cast("Literal['start', 'stop']", action)

        def _validate(serial: str) -> None:
            # The serial first, as every setting write does: the buttons stay
            # once created and `ev_charger_sn` can later name a PowerPulse 2.
            self._require_powerpulse1_serial(serial)
            self._require_wallbox_action_state(typed_action)

        await self._async_powerglow_write(
            # The resolver keys the confirming statuses by this action name.
            action,
            "ev_charge_status",
            None,
            {"action": action},
            _validate,
            kind="wallbox",
        )

    async def async_send_delta3_set(self, command: dict[str, Any]) -> bool:
        """Apply a Delta 3 setting on whichever channel this entry is using.

        Developer keys write over the official HTTP endpoint
        `PUT /iot-open/sign/device/quota`. App logins have no HTTP endpoint and
        write the same setting as a binary ConfigWrite frame on the app channel
        instead - verified against hardware (ack plus readback).
        """
        if self._auth_method == AUTH_METHOD_APP:
            return await self._async_send_delta3_set_proto(command)

        return await self._async_send_http_quota_set(command)

    async def _async_send_http_quota_set(self, command: dict[str, Any]) -> bool:
        """Write one setting over the developer HTTP quota endpoint.

        Shared by every control that writes through
        `PUT /iot-open/sign/device/quota`. Only an entry with developer keys
        has the HTTP client this needs; callers on an app login must not
        reach it.
        """
        if self._http_client is None:
            _LOGGER.warning(
                "Cannot apply setting for %s - no write channel available "
                "(no HTTP client for this entry)",
                self.device_tag,
            )
            return False

        result = await self._http_client.set_quota(command)
        params = command.get("params", {})
        if result is None:
            # `set_quota` returns None for a transport failure and for an API
            # rejection alike; the client keeps the rejection code.
            cause = self._http_client.last_error_code or "no response"
            _LOGGER.warning("SET failed for %s: %s", self.device_tag, cause)
            self._log_event("set_cmd_fail", f"params={list(params)[:3]}")
            return False

        _LOGGER.debug("SET applied for %s: %s", self.device_tag, params)
        self._log_event("set_cmd", f"params={list(params)[:3]}")
        # The device needs a moment before the change shows up in the quota.
        # The entity holds an optimistic value until then, so a plain refresh
        # on the next scheduled poll is enough.
        await self.async_request_refresh()
        return True

    async def _async_send_delta3_set_proto(self, command: dict[str, Any]) -> bool:
        """Write a Delta 3 setting as a ConfigWrite frame on the app channel."""
        from ..ecoflow.delta3_commands import build_proto_payload

        params = command.get("params", {})
        if self._mqtt_client is None or not self._mqtt_client.is_connected():
            _LOGGER.warning(
                "Cannot apply setting for %s - device connection is down",
                self.device_tag,
            )
            self._log_event("set_cmd_fail", f"params={list(params)[:3]}")
            return False

        payload = build_proto_payload(command, self.device_sn)
        if payload is None:
            _LOGGER.warning(
                "Cannot apply setting for %s - unsupported control %s",
                self.device_tag,
                list(params)[:3],
            )
            self._log_event("set_cmd_fail", f"params={list(params)[:3]}")
            return False

        ok = await self.hass.async_add_executor_job(
            partial(self._mqtt_client.send_proto_set, payload, wait=True),
        )
        if not ok:
            _LOGGER.warning("SET failed for %s: not sent", self.device_tag)
            self._log_event("set_cmd_fail", f"params={list(params)[:3]}")
            return False

        _LOGGER.debug("SET sent for %s: %s", self.device_tag, params)
        self._log_event("set_cmd", f"params={list(params)[:3]}")
        # The device echoes the new value on its own report stream, so the
        # entity only has to hold its optimistic value until then.
        return True

    async def async_send_wave3_set(
        self, key: str, value: Any, mode: str | None = None
    ) -> bool:
        """Write one WAVE 3 (AC71) setting as a ConfigWrite frame.

        Two gates run before anything is built. `write_refusal` checks
        `value` against the device's own accumulated state (the operating
        mode a control is gated to, or a label the app's client never
        writes) - it needs accumulated state because `operating_mode`
        regularly arrives on a different frame than the write under
        consideration. `build_write_payload` then checks `value` against the
        control's own table (range, step, allowed set) while encoding it.
        Either can raise `Wave3WriteRefused`, which the platform layer turns
        into a user-facing error via `raise_set_rejected`.

        `mode` is forwarded to `write_refusal` unchanged: it overrides the
        accumulated `operating_mode` for a gesture that switches mode and
        writes a mode-gated value in the same call, where the mode frame's
        own ack has not landed in accumulated state yet (E2, PLAN-047 Phase
        C review).

        The power switch is not in `WAVE3_CONTROLS` - both gates would
        report it as an unknown control - so it skips `write_refusal`
        entirely and is encoded by `build_power_write_payload` instead. No optimistic
        write into `_device_data`: the entity holds its own requested value,
        and the device pushes the confirmed change on its own report stream
        within about 2 s (verified on the maintainer's unit, PLAN-047).
        """
        from ..ecoflow.wave3_commands import (
            WAVE3_CONTROLS,
            WAVE3_POWER_ON_FIELD,
            WAVE3_STANDBY_FIELD,
            Wave3WriteRefused,
            build_power_write_payload,
            build_write_payload,
            write_refusal,
        )

        if key != "power":
            reason = write_refusal(key, value, self._device_data, mode=mode)
            if reason is not None:
                _LOGGER.debug(
                    "WAVE 3 write refused for %s: %s", self.device_tag, reason
                )
                self._log_event("set_refused", f"key={key}")
                raise Wave3WriteRefused(reason)

        if self._mqtt_client is None or not self._mqtt_client.is_connected():
            _LOGGER.warning(
                "Cannot apply setting for %s - device connection is down",
                self.device_tag,
            )
            self._log_event("set_cmd_fail", f"key={key}")
            return False

        if key == "power":
            payload = build_power_write_payload(bool(value), self.device_sn)
            field = WAVE3_POWER_ON_FIELD if value else WAVE3_STANDBY_FIELD
        else:
            try:
                payload = build_write_payload(key, value, self.device_sn)
            except Wave3WriteRefused:
                self._log_event("set_refused", f"key={key}")
                raise
            field = WAVE3_CONTROLS[key].field

        # Recorded so `_check_config_write_ack` (mqtt_ingest.py, Paho thread)
        # can tell a rejection of our own write from a rejection of the
        # vendor app's write on the same shared set_reply topic. Written on
        # the event loop here, read on the Paho thread there: one dict
        # assignment and one `.get`, safe under CPython's GIL.
        self._config_writes_sent[field] = time.monotonic()

        ok = await self.hass.async_add_executor_job(
            partial(self._mqtt_client.send_proto_set, payload, wait=True),
        )
        if not ok:
            _LOGGER.warning("SET failed for %s: not sent", self.device_tag)
            self._log_event("set_cmd_fail", f"key={key}")
            return False

        _LOGGER.debug("SET sent for %s: key=%s", self.device_tag, key)
        self._log_event("set_cmd", f"key={key}")
        return True

    async def async_send_wave3_band(self, lower: float, upper: float) -> bool:
        """Write the WAVE 3 constant-temperature band as one ConfigWrite frame.

        Mirrors `async_send_wave3_set`: `band_write_refusal` checks the mode
        gate against accumulated state, `build_band_write_payload` checks the values
        against their own table while encoding them. Either can raise
        `Wave3WriteRefused`, which the platform layer turns into a
        user-facing error via `raise_set_rejected`. The ack only echoes the
        upper limit (observed in the app's own traffic, PLAN-047); the field
        recorded in `_config_writes_sent` is the upper one for that reason.
        """
        from ..ecoflow.wave3_commands import (
            WAVE3_BAND_UPPER_FIELD,
            Wave3WriteRefused,
            band_write_refusal,
            build_band_write_payload,
        )

        reason = band_write_refusal(self._device_data)
        if reason is not None:
            _LOGGER.debug(
                "WAVE 3 band write refused for %s: %s", self.device_tag, reason
            )
            self._log_event("set_refused", "key=constant_temp_band")
            raise Wave3WriteRefused(reason)

        if self._mqtt_client is None or not self._mqtt_client.is_connected():
            _LOGGER.warning(
                "Cannot apply setting for %s - device connection is down",
                self.device_tag,
            )
            self._log_event("set_cmd_fail", "key=constant_temp_band")
            return False

        try:
            payload = build_band_write_payload(lower, upper, self.device_sn)
        except Wave3WriteRefused:
            self._log_event("set_refused", "key=constant_temp_band")
            raise

        self._config_writes_sent[WAVE3_BAND_UPPER_FIELD] = time.monotonic()

        ok = await self.hass.async_add_executor_job(
            partial(self._mqtt_client.send_proto_set, payload, wait=True),
        )
        if not ok:
            _LOGGER.warning("SET failed for %s: not sent", self.device_tag)
            self._log_event("set_cmd_fail", "key=constant_temp_band")
            return False

        _LOGGER.debug("SET sent for %s: key=constant_temp_band", self.device_tag)
        self._log_event("set_cmd", "key=constant_temp_band")
        return True

    async def async_send_set_command(self, command: dict[str, Any]) -> bool:
        """Send a SET command to the device via MQTT.

        The IoT API SET format:
        Topic: /open/{certAccount}/{SN}/set
        Payload: {"id": <ts>, "version": "1.0", ...command}
        """
        if self._mqtt_client is None or not self._mqtt_client.is_connected():
            _LOGGER.debug(
                "Cannot send SET command - MQTT not connected (%s)", self.device_tag
            )
            return False

        msg_id = int(time.time() * 1000) % 1_000_000
        payload = json.dumps(
            {
                "from": "Android",
                "id": str(msg_id),
                "version": "1.0",
                **command,
            }
        )
        if self._mqtt_client.wss_mode:
            topic = (
                f"/app/{self._mqtt_client.user_id}/{self.device_sn}/thing/property/set"
            )
        else:
            topic = f"/open/{self._mqtt_client.cert_account}/{self.device_sn}/set"

        # wait=True: the caller reports the outcome to the user, so a
        # locally queued message is not good enough (issue #185).
        ok = await self.hass.async_add_executor_job(
            partial(self._mqtt_client.publish, topic, payload, 1, wait=True),
        )
        if ok:
            # The command body is what makes a failed write debuggable, but it
            # carries the full serial (the Smart Plug JSON has an "sn" field),
            # and reporters attach debug logs to public issues. Masked first
            # and truncated second, so the cut can never leave a serial
            # fragment too short for the mask to recognize.
            _LOGGER.debug(
                "SET command sent: %s -> %s",
                self._mqtt_client.mask_topic(topic),
                sanitize_frame(payload.encode(), [self.device_sn]).decode()[:120],
            )
            self._log_event("set_cmd", f"keys={list(command.keys())[:3]}")
        else:
            # The entity raises for the user; a warning here would only
            # duplicate the error Home Assistant already logs.
            _LOGGER.debug(
                "SET command not delivered: %s",
                self._mqtt_client.mask_topic(topic),
            )
            self._log_event("set_cmd_fail", f"keys={list(command.keys())[:3]}")
        return ok
