"""HTTP quota polling for the EcoFlow device coordinator."""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING, Any

from ..const import (
    DEVICE_TYPE_DELTA,
    DEVICE_TYPE_DELTA3,
    DEVICE_TYPE_DELTA_PRO,
    DEVICE_TYPE_POWEROCEAN,
    DEVICE_TYPE_POWERSTREAM,
    DEVICE_TYPE_SMARTPLUG,
    DEVICE_TYPE_STREAM,
    STANDARD_MQTT_AVAILABILITY_WINDOW_S,
)
from ..ecoflow.firmware import extract_firmware_versions
from ..ecoflow.parsers.delta3_http import parse_delta3_http_quota
from ..ecoflow.parsers.delta_http import parse_delta_http_quota
from ..ecoflow.parsers.delta_pro_http import (
    delta_pro_raw_snapshot,
    parse_delta_pro_http_quota,
)
from ..ecoflow.parsers.powerocean_http import parse_powerocean_http_quota
from ..ecoflow.parsers.powerstream_http import parse_powerstream_quota
from ..ecoflow.parsers.smartplug import parse_smartplug_http_quota
from ..ecoflow.parsers.stream_http import parse_stream_quota

_LOGGER = logging.getLogger(__name__)

if TYPE_CHECKING:
    from ._typing import CoordinatorState as _Base
else:
    _Base = object


class HttpPollMixin(_Base):
    """Mixin providing the HTTP polling update path."""

    # ------------------------------------------------------------------
    # HTTP fallback (called when MQTT is stale)
    # ------------------------------------------------------------------

    async def _async_update_data(self) -> dict[str, Any]:
        """HTTP polling - primary source in Standard Mode, fallback in Enhanced.

        PowerOcean: POST /iot-open/sign/device/quota (with quotas array)
        Delta:      GET  /iot-open/sign/device/quota/all?sn=...
        """
        from .core import DeviceSnapshot

        if self._http_client is None:
            return self._device_data

        # All device types use GET /quota/all - returns the most complete data
        raw = await self._http_client.get_quota_all()
        # Read once, right after the request: a control write sharing this
        # client during a later wait would replace it.
        error_code = self._http_client.last_error_code
        # An unload during the request: nothing below may touch a coordinator
        # that is being torn down, and no late connection may start.
        if self._shutdown:
            return dict(self._device_data)
        # EcoFlow answered (data, an empty answer or 1006): a Standard Mode
        # MQTT connection that never started is made now, beside this poll so
        # that neither the data nor the next poll waits for the dial. No
        # answer, a rate limit or another API error says nothing about the
        # credential service.
        if raw is not None or error_code == "1006":
            self._start_standard_mqtt_recovery()
        if not raw:
            # The client's rate limit skipped this poll. No request went out,
            # so it says nothing about the device or the key (#437).
            if error_code == "rate_limited":
                return dict(self._device_data)

            self._consecutive_http_failures += 1
            # `{}` is the API's code 0 with no quota; None is no answer or an
            # error. Kept apart in the event log so a diagnostics download
            # tells the two cases apart (#674). Error 1006 (device not linked
            # to the API key) has its own event: it counts toward availability
            # like any poll without data, so readings the API will not serve
            # do not stay available for good.
            if error_code == "1006":
                self._log_event("http_1006", "device not linked to API key")
            else:
                self._log_event(
                    "http_empty" if raw is not None else "http_fail",
                    f"consecutive={self._consecutive_http_failures}",
                )
            # A failed poll takes the device offline only once its own MQTT
            # frames have stopped too (#674). An own frame already marks it
            # available whatever the poll said (`_apply_data`), so this is the
            # same proof read in the other direction: a Stream Micro whose
            # quota poll brings no data but which pushes in bursts stays
            # available between them. Silent beyond the window - a Micro
            # after sunset (#437), or a device without MQTT at all - it goes
            # unavailable as before.
            if (
                self._consecutive_http_failures >= 3
                and self._mqtt_data_age() > STANDARD_MQTT_AVAILABILITY_WINDOW_S
            ):
                if self._device_available:
                    self._device_available = False
                    _LOGGER.info(
                        "Device %s [%s] is unavailable (no HTTP response)",
                        self.device_name,
                        self.device_tag,
                    )
                    self._log_event(
                        "http_unavailable",
                        f"failures={self._consecutive_http_failures}",
                    )
                self._snapshot = DeviceSnapshot(
                    data={},
                    captured_at=self._snapshot.captured_at,
                    source=self._snapshot.source,
                    key_count=0,
                )

            # Error 1006 is a configuration problem (the device is not linked
            # to the API key), never a sign-in problem (#2). It returns here,
            # before the refusal block: after five real refusals the `== 5`
            # check below would otherwise be true again on every 1006 poll.
            if error_code == "1006":
                return dict(self._device_data)

            # Two things that are not an expired key, and both used to be
            # read as one (#289).
            #
            # A transport failure says nothing about credentials. The client
            # reports `network` when every attempt died on a timeout or a
            # refused connection, which is exactly what a device that has
            # gone offline looks like - a Stream microinverter at dusk, for
            # instance, whose owner was asked to re-enter his secret key
            # several times per evening while data kept arriving.
            #
            # And the "MQTT is carrying the data, so HTTP noise is expected"
            # exemption was gated on Enhanced Mode, while Delta, Smart Plug
            # and Stream subscribe to push in Standard Mode as well. For
            # those the flag was false by construction, so the exemption
            # could never apply to the devices that needed it most.
            #
            # Nor is an empty answer (#437). The API answers code 0 with no
            # quota for a device that is offline - a Stream Micro after
            # sunset, one that has been replaced - and the client returns
            # `{}` for it. That is the key being accepted, so it clears the
            # refusal count. It still counts toward availability above, and
            # it is deliberately not treated as a success: that would mark
            # an offline device available and wipe its firmware revisions.
            #
            # A transport failure neither counts nor resets: it carries no
            # answer at all. Neither does a None without any error code,
            # which the client does not produce today.
            #
            # What still triggers a prompt: the API answering with an error
            # of its own, five times running, with no MQTT data received
            # since startup. That is what an invalidated key looks like.
            if raw is not None:
                self._consecutive_http_refusals = 0
            elif error_code not in (None, "network"):
                self._consecutive_http_refusals += 1
            mqtt_active = self._last_mqtt_ts > 0.0
            if self._consecutive_http_refusals == 5 and not mqtt_active:
                _LOGGER.warning(
                    "HTTP quota refused %d consecutive times for %s - triggering "
                    "re-authentication",
                    self._consecutive_http_refusals,
                    self.device_tag,
                )
                self._entry.async_start_reauth(self.hass)
            return dict(self._device_data)

        self._consecutive_http_failures = 0
        self._consecutive_http_refusals = 0
        was_available = self._device_available
        self._device_available = True
        if not was_available:
            _LOGGER.info(
                "Device %s [%s] is available again",
                self.device_name,
                self.device_tag,
            )
            self._log_event("http_recovered", "http_poll")
        self._log_event("http_ok", f"keys={len(raw)}")

        # Firmware, before any device-specific parsing: the quota is the only
        # endpoint that carries a revision at all, and which subsystems report
        # one differs per device family rather than per parser.
        self._firmware = extract_firmware_versions(raw)

        if self.device_type == DEVICE_TYPE_POWEROCEAN:
            # Keep the raw quota snapshot for diagnostics. Accessories such as
            # the PowerGlow heating rod report through the PowerOcean quota
            # rather than as devices of their own, and their key names are not
            # documented anywhere. A dump from an owner is the only way to learn
            # which keys an accessory actually contributes.
            self._raw_quota = dict(raw)
            self._raw_quota_captured_at = time.monotonic()
            parsed = parse_powerocean_http_quota(raw)
        elif self.device_type == DEVICE_TYPE_DELTA:
            parsed = parse_delta_http_quota(raw)
        elif self.device_type == DEVICE_TYPE_DELTA3:
            # Keep the raw quota snapshot for diagnostics: the Delta 3 field
            # map is community-researched but not yet hardware-verified for
            # every key, so the raw key names let beta dumps confirm and
            # extend the mapping.
            self._raw_quota = dict(raw)
            self._raw_quota_captured_at = time.monotonic()
            parsed = parse_delta3_http_quota(raw)
        elif self.device_type == DEVICE_TYPE_SMARTPLUG:
            parsed = parse_smartplug_http_quota(raw)
        elif self.device_type == DEVICE_TYPE_STREAM:
            # Standard mode delivers flat camelCase JSON. Keep the raw
            # snapshot for diagnostics: the field map covers the keys seen on
            # Stream Ultra / Ultra X so far, and beta dumps are what extends
            # it (#139).
            self._raw_quota = dict(raw)
            self._raw_quota_captured_at = time.monotonic()
            parsed = parse_stream_quota(raw)
        elif self.device_type == DEVICE_TYPE_POWERSTREAM:
            # Keep the raw snapshot for diagnostics. The field map rests on a
            # single reporter capture with an idle battery and empty history
            # counters, so the keys it leaves unmapped are exactly the ones a
            # second dump from a busier unit would settle (#230).
            self._raw_quota = dict(raw)
            self._raw_quota_captured_at = time.monotonic()
            parsed = parse_powerstream_quota(raw)
        elif self.device_type == DEVICE_TYPE_DELTA_PRO:
            # Keep the raw snapshot for diagnostics, minus the battery pack
            # serial the string redaction cannot see. The field map rests on
            # two units without solar, USB or 12 V load, and a dump from a
            # unit using those ports is what settles the unmapped keys (#889).
            self._raw_quota = delta_pro_raw_snapshot(raw)
            self._raw_quota_captured_at = time.monotonic()
            parsed = parse_delta_pro_http_quota(raw)
        else:
            parsed = raw
        # Resolve the Stream unit/system SoC sources before merging, just as
        # the MQTT path does. This also removes the parser-private fallback.
        self._resolve_soc(parsed)
        self._resolve_battery_only_remaining_time(parsed)
        # Same as the MQTT path: a wallbox status arriving here would confirm
        # a pending start or stop. No polled device reports one today (the
        # C376 has no quota branch), so this is parity, not a live path.
        self._resolve_wallbox_charge_mode(parsed, time.monotonic())
        self._resolve_pending_write(parsed)
        self._enforce_monotonic(parsed)
        # Same pop as in _apply_data: prevent EMS raw battery state from
        # overwriting the power-derived value (#50).
        parsed.pop("batt_charge_discharge_state", None)
        if self.device_type == DEVICE_TYPE_SMARTPLUG:
            self._hold_plug_current_while_off(parsed)
        self._note_value_change(parsed)
        self._device_data.update(parsed)

        # Derive battery state from power (same logic as MQTT path, #50)
        self._derive_battery_state()

        # Riemann sum: integrate power → energy
        self._integrate_energy(parsed)
        # Flush state to disk periodically (non-blocking)
        await self.hass.async_add_executor_job(self._energy_integrator.flush)

        self._snapshot = DeviceSnapshot(
            data=dict(self._device_data),
            captured_at=time.monotonic(),
            source="http",
            key_count=len(self._device_data),
        )
        return dict(self._device_data)
