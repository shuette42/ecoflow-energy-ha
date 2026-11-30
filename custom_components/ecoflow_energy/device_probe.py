"""Diagnostics capture for devices that have no parser yet.

A device the integration cannot classify is skipped: it gets no
coordinator, no MQTT connection, and therefore no entities. That is
correct behaviour, but it also means the one thing needed to add support
for the model - the bytes it actually sends - can never be collected from
a normal installation.

The Standard-mode answer to that is the raw quota capture in
``diagnostics.py``, which asks the Developer API for the device's quota.
For several models that route is closed: the API answers error 1006 and
returns nothing (observed on Ocean 2 / RE11 and the SM3A smart meter).
Those devices are only reachable through the app channel.

This module fills that gap. In app-auth mode it opens a listen-only MQTT
connection per skipped device, captures the raw frames into a bounded
buffer, and hands them to diagnostics. It creates no entities, sends no
commands, and writes nothing to the device.

The buffer is bucketed by message type rather than being one shared ring.
A capture runs for up to 24 hours and the frames worth having are the
rare ones, so a shared ring is the wrong shape: the most frequent message
type fills it with its own tail and evicts everything a parser would be
built from. ``TypedFrameBuffer`` gives every message type its own budget
and keeps one frame per time slot within it, widening the slot as the
recording grows rather than dropping its start. See that class for the
full reasoning.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.event import async_call_later, async_track_time_interval

from .const import (
    CONF_RAW_CAPTURE_UNTIL,
    PROBE_START_MAX_REFUSALS,
    PROBE_START_RETRY_DELAYS_S,
    PROBE_START_RETRY_MAX_S,
    PROBE_WATCHDOG_INTERVAL_S,
    RAW_FRAME_BUNDLE_HARD_CAP,
    RAW_FRAME_BUNDLE_MAX_BYTES,
    RAW_FRAME_KEYS_MAX,
    RAW_FRAME_MAX_BYTES,
    RAW_FRAME_PER_KEY_MAX,
    device_log_tag,
)
from .ecoflow.broker import BrokerAddress, broker_from_credentials
from .ecoflow.cloud_mqtt import EcoFlowMQTTClient
from .ecoflow.enhanced_auth import SignInBudget
from .ecoflow.frame_capture import (
    TypedFrameBuffer,
    build_frame_entry,
    decode_cmd_headers,
    frame_budget,
    frame_key,
    is_proto_frame,
)

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

_LOGGER = logging.getLogger(__name__)

# Why a probe start did not get as far as a session, as reported in
# diagnostics. No identifiers, so the values are export-safe.
START_SIGN_IN_REFUSED = "sign_in_refused"
START_SIGN_IN_NO_ANSWER = "sign_in_no_answer"
START_FETCH_FAILED = "credential_fetch_failed"
START_NO_ACCOUNT = "no_account"


@dataclass
class ProbeStartState:
    """Start history of the probes of one entry, read by diagnostics.

    A capture whose first start failed would otherwise wait for a reload
    that the owner has no reason to make. Every public field is export-safe:
    it carries counts, reasons and times, never an identifier.
    """

    attempts: int = 0
    last_failure: str = ""
    last_attempt_at: float | None = None
    next_attempt_at: float | None = None
    gave_up: bool = False
    stopped: bool = False
    # Refused answers per password request, across every attempt. One sign-in
    # posts to each regional endpoint, so counting attempts would let a
    # refused account see twice the requests. Only a sign-in resets it.
    sign_in: SignInBudget = field(
        default_factory=lambda: SignInBudget(PROBE_START_MAX_REFUSALS)
    )
    # The retry's timer and running attempt, so a stop can drain it.
    cancel_timer: CALLBACK_TYPE | None = field(default=None, repr=False)
    task: asyncio.Task[None] | None = field(default=None, repr=False)

    @property
    def refusals_in_row(self) -> int:
        """Refused sign-in answers since the last successful sign-in."""
        return self.sign_in.refusals

    async def async_stop(self) -> None:
        """Stop the retries and wait for an attempt in flight to close.

        The flag goes up first: the attempt checks it before each session it
        would open and closes what it already opened.
        """
        self.stopped = True
        self.next_attempt_at = None
        if self.cancel_timer is not None:
            self.cancel_timer()
            self.cancel_timer = None
        task, self.task = self.task, None
        if task is not None and not task.done():
            await task


class UnroutedDeviceProbe:
    """Listen-only frame capture for one unsupported device.

    Deliberately minimal: no re-subscribe logic, no SET path. A diagnostics
    helper must never become a second, half-maintained coordinator.

    The connection is opened with ``listen_only=True``, which is what
    actually holds the no-write promise: the shared client fires get-all
    and latestQuotas at the device on every connect otherwise.

    It does need one thing a purely passive helper would not: its own
    reconnect. Paho retries after a drop on its own, but it retries with
    the client id it was created with, and this broker rejects a client id
    that has already been used. Only ``force_reconnect`` builds a fresh
    one, and the coordinator is what normally drives it - a skipped device
    has no coordinator. Without the watchdog the first disconnect in a
    24 hour window is final, which is how a capture that ran all day
    arrives holding nothing.

    Every outcome is recorded rather than only logged at debug: the whole
    point of the capture is to be read by someone who does not have the
    hardware, and "it did not connect" is not an answer they can act on.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        device_sn: str,
        product_name: str,
        cert_account: str,
        cert_password: str,
        user_id: str,
        broker: BrokerAddress | None = None,
        cloud_online: bool | None = None,
    ) -> None:
        self.hass = hass
        broker = broker or broker_from_credentials(None, wss_mode=True)
        # What the EcoFlow cloud said about the unit when the capture
        # started, None when the list did not name it. Never refreshed: a
        # frame arriving later proves the unit came online whatever this says.
        self._cloud_online = cloud_online
        self._cloud_online_checked_at = time.time()
        self.device_sn = device_sn
        self.product_name = product_name
        self._user_id = user_id
        self._cert_account = cert_account
        self._frames = TypedFrameBuffer(RAW_FRAME_KEYS_MAX, RAW_FRAME_PER_KEY_MAX)
        self._topics: set[str] = set()
        # Written on the Paho thread, read on the event loop when diagnostics
        # are downloaded. On CPython the reads happen to be safe already:
        # sorted(set) and list(deque) run entirely in C, so no other Python
        # thread can observe a half-built container. That is an implementation
        # detail of the GIL, not a property of the code - it does not hold on
        # a free-threaded build. Cheap enough to not depend on.
        self._capture_lock = threading.Lock()
        # Set once the probe is told to stop, checked on every reconnect
        # path. Without it the watchdog can resurrect a probe mid-unload:
        # the timer's cancel runs in the entry's on_unload callbacks, which
        # Home Assistant processes only after async_unload_entry returns,
        # and async_unload_entry awaits in between - a tick landing in one
        # of those awaits would find the session down (it was just
        # disconnected) and rebuild it, leaving a live connection and a
        # paho thread that nothing ever tears down.
        self._stopped = False
        # Connection history. Written from the paho thread via the status
        # callback, read on the event loop when diagnostics are downloaded,
        # so it shares the capture lock rather than relying on the GIL.
        self._started_at = time.time()
        self._connect_calls = 0
        self._connects = 0
        self._disconnects = 0
        self._last_rc: int | None = None
        self._last_reason = ""
        # A refused login and a dropped link are different events with
        # different reason-code namespaces, and the refusal is the one that
        # explains an empty capture. Kept apart because the link drops that
        # follow a refusal would otherwise overwrite it - which is how a
        # capture ends up reporting "Disconnected (rc=128)" for a session
        # that was never established (issue #184).
        self._refusals = 0
        self._last_refusal_rc: int | None = None
        self._last_refusal_reason = ""
        self._last_connect_at: float | None = None
        self._last_disconnect_at: float | None = None
        self._client = EcoFlowMQTTClient(
            certificate_account=cert_account,
            certificate_password=cert_password,
            device_sn=device_sn,
            message_handler=self._on_message,
            user_id=user_id,
            mqtt_host=broker.host,
            mqtt_port=broker.port,
            wss_path=broker.path,
            wss_mode=True,
            enhanced_mode=False,
            # This is the flag that makes "listen-only" true. enhanced_mode
            # alone does not: it only suppresses the energy stream switch,
            # while _on_connect still fires get-all and latestQuotas at the
            # device on every connect.
            listen_only=True,
            status_handler=self._on_status,
        )

    @property
    def frames(self) -> list[dict[str, Any]]:
        """Return the captured frames for diagnostics export, oldest first."""
        with self._capture_lock:
            return self._frames.frames()

    @property
    def sampling(self) -> dict[str, Any]:
        """Return what the probe heard versus what it kept.

        A short frame list has two very different causes - a device that
        says almost nothing, and a device so chatty that the sampling
        thinned it out - and a reader cannot tell them apart from the
        frames alone.
        """
        with self._capture_lock:
            return self._frames.stats()

    @property
    def topics(self) -> list[str]:
        """Return which topics delivered data.

        Tells a reader whether the device is silent or simply undecodable,
        which are two very different problems.
        """
        with self._capture_lock:
            return sorted(self._topics)

    @property
    def connection(self) -> dict[str, Any]:
        """Return what happened to the connection, in plain terms.

        A capture that comes back empty has several causes that look
        identical from the frame list: the broker refused the login, the
        link went down hours ago and never came back, or the device simply
        had nothing to say. The reader of a diagnostics download has no
        access to the machine it was made on, so anything not recorded
        here is lost.
        """
        now = time.time()
        with self._capture_lock:
            established = self._connects
            last_rc = self._last_rc
            last_reason = self._last_reason
            refusals = self._refusals
            refusal_rc = self._last_refusal_rc
            refusal_reason = self._last_refusal_reason
            last_connect_at = self._last_connect_at
            last_disconnect_at = self._last_disconnect_at
            frames_seen = self._frames.stats().get("frames_seen", 0)
            out: dict[str, Any] = {
                "broker": self._client.broker,
                "connected": self._client.is_connected(),
                "ever_connected": established > 0,
                "connect_attempts": self._connect_calls,
                "sessions": established,
                "disconnects": self._disconnects,
                "capture_age_s": round(now - self._started_at),
                "cloud_online_at_start": self._cloud_online,
                "cloud_online_checked_age_s": round(
                    now - self._cloud_online_checked_at
                ),
            }

        if refusals:
            out["refusals"] = refusals
            out["last_refusal_rc"] = refusal_rc
            out["last_refusal_reason"] = refusal_reason
        if last_rc is not None:
            out["last_rc"] = last_rc
            out["last_rc_reason"] = last_reason
        if last_connect_at is not None:
            out["last_connect_age_s"] = round(now - last_connect_at)
        if last_disconnect_at is not None:
            out["last_disconnect_age_s"] = round(now - last_disconnect_at)
        out["verdict"] = self._verdict(out, frames_seen)
        return out

    @staticmethod
    def _verdict(state: dict[str, Any], frames_seen: int = 0) -> str:
        """Summarise the connection state in one sentence.

        Written for the person reading an attached diagnostics file, who
        should not have to infer the story from six counters.
        """
        if state["connected"]:
            # A session that is up and has heard nothing reads like a broken
            # capture. When the cloud listed the unit as offline at the start,
            # that is the likelier story, and the reader should get it.
            if not frames_seen and state.get("cloud_online_at_start") is False:
                return (
                    "listening, but nothing received yet - the EcoFlow cloud "
                    "listed this device as offline when the capture started; "
                    "it sends nothing until it is online again in the EcoFlow app"
                )
            return "listening"
        broker = state["broker"]
        if not state["ever_connected"]:
            if state.get("refusals"):
                return (
                    f"never connected - {broker} refused the login "
                    f"(rc={state.get('last_refusal_rc')}, "
                    f"{state.get('last_refusal_reason', 'unknown')})"
                )
            rc = state.get("last_rc")
            if rc:
                # No CONNACK ever arrived: the link went away while the login
                # was in flight. A broker that will not serve these
                # credentials at all looks exactly like this.
                return (
                    f"never connected - {broker} closed the link before "
                    f"answering the login (rc={rc})"
                )
            return f"never connected - no reply from {broker}"
        return (
            "connected earlier and is down now - the frames below are what "
            "arrived while it was up"
        )

    def _on_status(self, status: str, rc: int, message: str) -> None:
        """Record a connection event (paho thread).

        The client's message is stored as-is: it words each event in the
        vocabulary that fits it (CONNACK reasons for a refused connect,
        "Disconnected (rc=N)" for a drop). Re-deriving the words here from
        the CONNACK table would caption disconnects with connect-refusal
        language - disconnect reason codes are a different namespace, and
        under paho 2.x a routine drop arrives as 128 or 141, which that
        table cannot name. The messages contain no device or account
        identifiers, which is what makes storing them export-safe.
        """
        with self._capture_lock:
            if status == "connected":
                self._connects += 1
                self._last_connect_at = time.time()
                self._last_rc = 0
                self._last_reason = "connected"
            else:
                if status == "disconnected":
                    self._disconnects += 1
                    self._last_disconnect_at = time.time()
                elif status == "connect_failed":
                    self._refusals += 1
                    self._last_refusal_rc = rc
                    self._last_refusal_reason = message
                self._last_rc = rc
                self._last_reason = message

    def async_check_connection(self) -> None:
        """Reconnect if the session has dropped (event loop).

        The client's own retry keeps the client id it was created with and
        this broker rejects a used one, so a drop is permanent without
        this. ``try_reconnect`` builds a fresh client id, backs off on its
        own and never gives up for good, which is exactly the behaviour a
        24 hour capture needs.
        """
        if self._stopped or self._client.is_connected():
            return

        async def _run() -> None:
            await self.hass.async_add_executor_job(self._reconnect)

        # A tracked task rather than a loose executor job. An executor job
        # started from a callback belongs to nobody: shutdown does not wait
        # for it and neither can a test, which is a race rather than a
        # tolerable one - it passed on the development machine and failed on
        # CI. A background task would have the same problem, since Home
        # Assistant deliberately does not wait for those either. One
        # reconnect attempt is short enough to be worth waiting for.
        self.hass.async_create_task(
            _run(),
            f"ecoflow probe reconnect {device_log_tag(self.device_sn)}",
            eager_start=True,
        )

    def _reconnect(self) -> None:
        """Run one reconnect attempt (executor thread)."""
        if self._stopped:
            return
        try:
            # Counted per attempt handed to the client, which may still hold
            # one back briefly under its own backoff - so this reads as "how
            # often a connect was driven", slightly above the number of
            # connects actually tried. The alternative (counting only what
            # the client let through) would make a link retried all day look
            # like one never tried, which is the worse lie.
            with self._capture_lock:
                self._connect_calls += 1
            self._client.try_reconnect()
        except Exception:  # noqa: BLE001
            _LOGGER.debug(
                "Probe reconnect failed for %s",
                device_log_tag(self.device_sn),
                exc_info=True,
            )
        if self._stopped:
            # A stop landed while the attempt ran. The flag is set before the
            # stop's disconnect starts, so reaching this line means whatever
            # the attempt just built may have been missed by that disconnect
            # - tear it down again. Disconnecting twice is harmless; leaving
            # a session up with no owner is not.
            try:
                self._client.disconnect()
            except Exception:  # noqa: BLE001
                _LOGGER.debug(
                    "Probe post-stop disconnect failed for %s",
                    device_log_tag(self.device_sn),
                    exc_info=True,
                )

    async def async_start(self) -> bool:
        """Connect and subscribe. Returns False if the connection failed.

        A failure here is not an error for the user: the device has no
        support either way. It is recorded in diagnostics and logged at
        debug level.
        """
        try:
            return await self.hass.async_add_executor_job(self._connect)
        except Exception:  # noqa: BLE001
            _LOGGER.debug(
                "Probe connect failed for %s",
                device_log_tag(self.device_sn),
                exc_info=True,
            )
            return False

    def _connect(self) -> bool:
        """Create and start the MQTT client (executor thread).

        All three steps are required. ``connect()`` only opens the socket;
        without ``start_loop()`` nobody reads it, so CONNACK is never
        processed, the subscribe never happens, and not a single frame
        arrives - while the probe still reports success.
        """
        with self._capture_lock:
            self._connect_calls += 1
        if not self._client.create_client():
            return False
        if not self._client.connect():
            return False
        self._client.start_loop()
        return True

    async def async_stop(self) -> None:
        """Disconnect the listen-only session.

        The flag goes up before the disconnect starts: any reconnect that
        checks it afterwards backs off, and one already past the check
        re-checks after its attempt and tears its own work down again.
        """
        self._stopped = True
        try:
            await self.hass.async_add_executor_job(self._client.disconnect)
        except Exception:  # noqa: BLE001
            _LOGGER.debug(
                "Probe disconnect failed for %s",
                device_log_tag(self.device_sn),
                exc_info=True,
            )

    def _on_message(self, topic: str, payload: bytes) -> None:
        """Capture one frame (Paho thread).

        Everything is swallowed: this path exists only to help add support
        for a device, and it must never destabilise an installation that
        works fine otherwise.
        """
        try:
            if not is_proto_frame(payload):
                # JSON pushes are captured too: an unsupported device may
                # well speak JSON, and its key names are exactly what a
                # parser would be built from.
                #
                # A JSON payload carries no message headers to count, so it
                # gets the single-message budget rather than a bundle budget
                # it cannot demonstrate it needs. The largest JSON frame in
                # the capture corpus is 122 B, well inside it, and a device
                # that outgrows it says so through `truncated`.
                entry = {
                    "format": "json",
                    **build_frame_entry(
                        topic, payload, self._secrets(), RAW_FRAME_MAX_BYTES
                    ),
                }
            else:
                # Decoded first: the message count decides the byte budget,
                # and the headers are wanted in the entry either way.
                cmds = decode_cmd_headers(payload)
                entry = build_frame_entry(
                    topic,
                    payload,
                    self._secrets(),
                    frame_budget(
                        cmds,
                        RAW_FRAME_MAX_BYTES,
                        RAW_FRAME_BUNDLE_MAX_BYTES,
                        RAW_FRAME_BUNDLE_HARD_CAP,
                    ),
                )
                entry["format"] = "proto"
                entry["cmds"] = cmds
            # Derived before the lock: the key comes from the payload, which
            # for a JSON push means a mask plus a parse, and the Paho thread
            # should not hold the lock across that.
            key = frame_key(entry, payload, self._secrets())
            with self._capture_lock:
                self._topics.add(self._mask_topic(topic))
                self._frames.add(key, entry)
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Probe frame capture failed", exc_info=True)

    def _mask_topic(self, topic: str) -> str:
        """Return the topic with every account identifier removed.

        Topics are exported to diagnostics, which users attach to public
        issue reports. The app topics carry the EcoFlow user id
        (``/app/{user_id}/{sn}/...``) and the open topics carry the
        certificate account, so masking the serial alone is not enough.
        """
        masked = topic
        for secret, placeholder in (
            (self.device_sn, "{sn}"),
            (self._user_id, "{uid}"),
            (self._cert_account, "{acct}"),
        ):
            if secret:
                masked = masked.replace(secret, placeholder)
        return masked

    def _secrets(self) -> list[str]:
        """Return the identifiers to mask out of a stored frame."""
        return [self.device_sn, self._user_id, self._cert_account]


async def async_start_probes(
    hass: HomeAssistant,
    skipped_devices: list[dict[str, str]],
    email: str,
    password: str,
    state: ProbeStartState | None = None,
    capture_until: float | None = None,
) -> list[UnroutedDeviceProbe]:
    """Start a listen-only probe for every skipped device.

    One app login serves all probes. If the login or the credential fetch
    fails, no probe is started and the caller carries on: this is a
    diagnostics aid, never a setup dependency. The reason lands in
    ``state``, and the caller retries via ``async_retry_probe_start``.
    No session opens once ``state`` is stopped or ``capture_until`` (epoch
    seconds) has passed; sessions already opened are closed again.
    """
    if not skipped_devices:
        return []
    if state is not None:
        state.attempts += 1
        state.last_attempt_at = time.time()
    if not email or not password:
        # An entry without the account cannot sign in at all: no request,
        # and nothing a retry could change.
        if state is not None:
            state.last_failure = START_NO_ACCOUNT
        return []
    if state is not None and state.sign_in.exhausted:
        state.last_failure = START_SIGN_IN_REFUSED
        return []
    budget = state.sign_in if state is not None else None

    from homeassistant.helpers.aiohttp_client import async_get_clientsession

    from .ecoflow.app_api import AppApiClient

    try:
        app_api = AppApiClient(async_get_clientsession(hass), email, password)
        if not await app_api.login(budget=budget, log_failures=False):
            _LOGGER.debug("Probe login failed - no raw capture for skipped devices")
            if state is not None:
                state.last_failure = (
                    START_SIGN_IN_NO_ANSWER
                    if app_api.unreachable is True
                    else START_SIGN_IN_REFUSED
                )
            return []
        creds = await app_api.get_mqtt_credentials(log_failures=False)
    except Exception:  # noqa: BLE001
        _LOGGER.debug("Probe credential fetch failed", exc_info=True)
        if state is not None:
            state.last_failure = START_FETCH_FAILED
        return []

    cert_account = ""
    cert_password = ""
    if creds:
        cert_account = creds.get("certificateAccount") or creds.get("userName", "")
        cert_password = creds.get("certificatePassword") or creds.get("password", "")
    if not cert_account or not cert_password:
        if state is not None:
            state.last_failure = START_FETCH_FAILED
        return []
    user_id = app_api.user_id or ""
    if state is not None:
        state.last_failure = ""

    # Same response, same account: the broker it names is the one these
    # credentials are valid at, which is not the built-in default for every
    # region (issue #184).
    broker = broker_from_credentials(creds, wss_mode=True)
    online_by_sn = await _async_cloud_online(app_api)

    probes: list[UnroutedDeviceProbe] = []
    for item in skipped_devices:
        sn = item.get("sn")
        if not sn:
            continue
        if _start_halted(state, capture_until):
            for opened in probes:
                await opened.async_stop()
            return []
        probe = UnroutedDeviceProbe(
            hass,
            sn,
            item.get("product_name", ""),
            cert_account,
            cert_password,
            user_id,
            broker=broker,
            cloud_online=online_by_sn.get(sn),
        )
        started = await probe.async_start()
        # Kept either way. A probe dropped here leaves the diagnostics
        # download saying "no probe running", which reads as a login
        # problem and hides the actual reason, and nothing would ever
        # retry - the watchdog only sees the probes on this list.
        probes.append(probe)
        _LOGGER.debug(
            "Capturing raw data for unsupported device %s for diagnostics "
            "(initial connect: %s)",
            device_log_tag(sn),
            "ok" if started else "failed, will retry",
        )
    return probes


def _start_halted(state: ProbeStartState | None, capture_until: float | None) -> bool:
    """True when no further probe session may open."""
    if state is not None and state.stopped:
        return True
    return capture_until is not None and time.time() >= capture_until


def _online_flag(value: Any) -> bool | None:
    """Decode the device list's online flag; None when absent or unrecognised.

    The list sends a number or a numeric string, and ``bool("0")`` is True.
    """
    if isinstance(value, bool):
        return value
    if value in (1, "1"):
        return True
    if value in (0, "0"):
        return False
    return None


async def _async_cloud_online(app_api: Any) -> dict[str, bool]:
    """Return what the app device list says about each unit being online.

    Read once per successful start with the token the sign-in just produced.
    A failed list is not something the owner acts on, so it stays at debug
    level and simply leaves every unit without a flag. A unit whose flag is
    absent or unrecognised is left out: unknown, never offline.
    """
    try:
        devices = await app_api.get_device_list(log_failures=False)
    except Exception:  # noqa: BLE001
        _LOGGER.debug("Probe device list failed", exc_info=True)
        return {}
    if not isinstance(devices, list):
        return {}
    flags: dict[str, bool] = {}
    for device in devices:
        if not isinstance(device, dict) or not device.get("sn"):
            continue
        online = _online_flag(device.get("online"))
        if online is not None:
            flags[str(device["sn"])] = online
    return flags


def _retry_delay(retries_scheduled: int) -> int:
    """Return the delay before the next retry, in seconds.

    Counted from the retries this schedule has made, not from
    ``state.attempts``, so the first retry always waits
    ``PROBE_START_RETRY_DELAYS_S[0]`` whatever the setup attempt recorded.
    """
    if retries_scheduled < len(PROBE_START_RETRY_DELAYS_S):
        return PROBE_START_RETRY_DELAYS_S[retries_scheduled]
    return PROBE_START_RETRY_MAX_S


def async_retry_probe_start(
    hass: HomeAssistant,
    entry: ConfigEntry,
    probes: list[UnroutedDeviceProbe],
    skipped_devices: list[dict[str, str]],
    email: str,
    password: str,
    state: ProbeStartState,
) -> Callable[[], Awaitable[None]]:
    """Retry a failed probe start for as long as the capture window is open.

    Without this a start that failed at setup (sign-in refused, no answer,
    no credentials) waits for a reload nobody has a reason to make, and the
    capture window passes with nothing recorded. New probes are appended to
    ``probes`` in place: that list is the one the watchdog and diagnostics
    already read. Never touches the reauth path of the supported devices.

    Returns the coroutine function that stops the retries and drains an
    attempt in flight (``state.async_stop``).
    """
    retries_scheduled = 0
    capture_until = entry.data.get(CONF_RAW_CAPTURE_UNTIL, 0)

    def _schedule() -> None:
        nonlocal retries_scheduled
        state.next_attempt_at = None
        if state.stopped:
            return
        if state.last_failure == START_NO_ACCOUNT or state.sign_in.exhausted:
            state.gave_up = True
            _LOGGER.debug("Probe start cannot succeed - not retrying")
            return
        delay = _retry_delay(retries_scheduled)
        if time.time() + delay >= capture_until:
            # The window closes first: neither schedule nor advertise it.
            return
        retries_scheduled += 1
        state.next_attempt_at = time.time() + delay
        state.cancel_timer = async_call_later(hass, delay, _tick)

    async def _attempt() -> None:
        if _start_halted(state, capture_until):
            state.next_attempt_at = None
            return
        new = await async_start_probes(
            hass,
            skipped_devices,
            email,
            password,
            state=state,
            capture_until=capture_until,
        )
        if _start_halted(state, capture_until):
            # Unloaded or past the window while the attempt was in flight:
            # nothing else would stop these, so they are not published.
            for probe in new:
                await probe.async_stop()
            state.next_attempt_at = None
            return
        if new:
            probes.extend(new)
            state.next_attempt_at = None
            return
        if not state.last_failure:
            # Signed in fine, but no device to listen to: nothing to retry.
            state.next_attempt_at = None
            return
        _schedule()

    @callback
    def _tick(_now: Any) -> None:
        state.cancel_timer = None
        if state.stopped:
            return
        # Kept on the state, so unload and shutdown can wait for it.
        state.task = hass.async_create_task(
            _attempt(), "ecoflow probe start retry", eager_start=True
        )

    _schedule()
    return state.async_stop


def async_start_probe_watchdog(
    hass: HomeAssistant, probes: list[UnroutedDeviceProbe]
) -> CALLBACK_TYPE:
    """Keep the listen-only sessions alive for the length of the capture.

    Returns the unsubscribe callback. A capture runs for up to 24 hours
    and every WSS session gets dropped in that time; since paho cannot
    re-establish one on its own here (used client ids are refused), a
    capture without this holds only whatever arrived before the first
    drop, and usually nothing at all.
    """

    @callback
    def _check(_now: Any) -> None:
        # Must be a callback: a plain function is run in the executor, where
        # scheduling the reconnect job has no event loop to attach to.
        for probe in probes:
            probe.async_check_connection()

    return async_track_time_interval(
        hass, _check, timedelta(seconds=PROBE_WATCHDOG_INTERVAL_S)
    )
