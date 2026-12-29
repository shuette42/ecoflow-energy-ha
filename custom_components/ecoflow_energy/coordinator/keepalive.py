"""Keep-alive timers for the EcoFlow device coordinator (Enhanced Mode)."""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING

from ..const import (
    DELTA3_FULL_READ_REFRESH_PREFIXES,
    DELTA3_FULL_READ_REFRESH_S,
    DEVICE_TYPE_DELTA3,
    DEVICE_TYPE_SMART_HOME_PANEL_2,
    DEVICE_TYPE_SMART_PANEL_40,
    DEVICE_TYPE_SMARTPLUG,
    DEVICE_TYPE_STREAM_AC5000,
    ENERGY_STREAM_KEEPALIVE_S,
    HR61_FULL_STATE_RETRY_S,
    PING_KEEPALIVE_S,
    QUOTAS_KEEPALIVE_S,
    SHP2_BATTERY_REFRESH_S,
    SMARTPLUG_GET_ALL_KEEPALIVE_S,
    STREAM_AC5000_UNSIGNED_GET_ALL_S,
    supports_smart_panel_40_controls,
)

_LOGGER = logging.getLogger(__name__)

if TYPE_CHECKING:
    from ._typing import CoordinatorState as _Base
else:
    _Base = object


class KeepaliveMixin(_Base):
    """Mixin providing EnergyStreamSwitch, latestQuotas, and ping keep-alives."""

    # ------------------------------------------------------------------
    # EnergyStreamSwitch keep-alive (Enhanced Mode only)
    # ------------------------------------------------------------------

    def _schedule_keepalive(self) -> None:
        """Schedule the next EnergyStreamSwitch keep-alive."""
        self._keepalive_unsub = self.hass.loop.call_later(
            ENERGY_STREAM_KEEPALIVE_S,
            self._send_keepalive,
        )

    def _send_keepalive(self) -> None:
        """Send EnergyStreamSwitch and re-schedule (HA event loop)."""
        if self._shutdown:
            return
        if self._mqtt_client is not None and self._mqtt_client.is_connected():
            self.hass.async_add_executor_job(
                self._mqtt_client.send_energy_stream_switch,
            )
            _LOGGER.debug("EnergyStreamSwitch keepalive sent for %s", self.device_tag)
        else:
            _LOGGER.debug(
                "EnergyStreamSwitch skipped for %s (not connected)", self.device_tag
            )
        if not self._shutdown:
            self._keepalive_unsub = self.hass.loop.call_later(
                ENERGY_STREAM_KEEPALIVE_S,
                self._send_keepalive,
            )

    # ------------------------------------------------------------------
    # latestQuotas poll (Enhanced Mode - app-level keepalive, every 30s)
    # ------------------------------------------------------------------

    def _schedule_quotas_poll(self) -> None:
        """Schedule the next latestQuotas poll."""
        self._quotas_unsub = self.hass.loop.call_later(
            QUOTAS_KEEPALIVE_S,
            self._send_quotas_poll,
        )

    def _send_quotas_poll(self) -> None:
        """Send latestQuotas request and re-schedule."""
        if self._shutdown:
            return
        if self._mqtt_client is not None and self._mqtt_client.is_connected():
            self.hass.async_add_executor_job(
                self._mqtt_client.send_latest_quotas,
            )
            # Smart Plug app-auth: periodically pull a full snapshot in addition
            # to latestQuotas. This keeps control-state fields fresh and adds
            # resilience against sparse telemetry bursts.
            if self.device_type == DEVICE_TYPE_SMARTPLUG:
                now = time.monotonic()
                if (
                    self._last_smartplug_get_all_ts <= 0.0
                    or (now - self._last_smartplug_get_all_ts)
                    >= SMARTPLUG_GET_ALL_KEEPALIVE_S
                ):
                    self._last_smartplug_get_all_ts = now
                    self.hass.async_add_executor_job(
                        self._mqtt_client.send_get_all,
                    )
            # STREAM AC 5000 (#568): a unit whose battery power the pushes
            # cannot sign holds its last reading until a get_reply arrives.
            # Ask for one, at most once per STREAM_AC5000_UNSIGNED_GET_ALL_S.
            elif (
                self.device_type == DEVICE_TYPE_STREAM_AC5000
                and self._unit_batt_unsigned
            ):
                now = time.monotonic()
                if (
                    self._last_unit_batt_get_all_ts <= 0.0
                    or (now - self._last_unit_batt_get_all_ts)
                    >= STREAM_AC5000_UNSIGNED_GET_ALL_S
                ):
                    self._last_unit_batt_get_all_ts = now
                    self.hass.async_add_executor_job(
                        self._mqtt_client.send_get_all,
                    )
            # Smart Home Panel 2 (#754): the battery block (SOC, remaining
            # energy, storage-channel SOC) and the circuit state only come in a
            # full get_reply and power pushes keep the stale re-send from
            # firing. The connect
            # request already fetched it, so the first poll only starts the
            # clock; after that ask at most once per SHP2_BATTERY_REFRESH_S.
            elif self.device_type == DEVICE_TYPE_SMART_HOME_PANEL_2:
                now = time.monotonic()
                if self._last_shp2_battery_refresh_ts <= 0.0:
                    self._last_shp2_battery_refresh_ts = now
                elif (
                    now - self._last_shp2_battery_refresh_ts
                ) >= SHP2_BATTERY_REFRESH_S:
                    self._last_shp2_battery_refresh_ts = now
                    _LOGGER.debug(
                        "Requesting a full state for the panel battery values"
                    )
                    self.hass.async_add_executor_job(
                        self._mqtt_client.send_get_all,
                    )
            # DELTA 3 Ultra Plus (#791): the settings and the charge time come
            # in a full get_reply. Same clock as the panel above: the connect
            # request covers the first poll, then at most one request per
            # DELTA3_FULL_READ_REFRESH_S, counted from the client's last full
            # read, so a reconnect or stale recovery moves the next one.
            elif (
                self.device_type == DEVICE_TYPE_DELTA3
                and self.device_sn[:4].upper() in DELTA3_FULL_READ_REFRESH_PREFIXES
            ):
                now = time.monotonic()
                if self._last_delta3_full_read_ts <= 0.0:
                    self._last_delta3_full_read_ts = now
                elif (
                    now
                    - max(
                        self._last_delta3_full_read_ts,
                        self._mqtt_client.last_get_all_at,
                    )
                ) >= DELTA3_FULL_READ_REFRESH_S:
                    self._last_delta3_full_read_ts = now
                    _LOGGER.debug("Requesting a full state for %s", self.device_tag)
                    self.hass.async_add_executor_job(
                        self._mqtt_client.send_get_all,
                    )
            # HR61 Smart Panel 40 (#814): retry send_get_all if the initial or
            # post-reconnect get_reply was lost while QoS-0 pushes keep running.
            elif (
                self.device_type == DEVICE_TYPE_SMART_PANEL_40
                and supports_smart_panel_40_controls(self.device_sn)
                and not self._hr61_controllability_fresh
            ):
                now = time.monotonic()
                if (now - self._mqtt_client.last_get_all_at) >= HR61_FULL_STATE_RETRY_S:
                    _LOGGER.debug(
                        "Requesting full state for HR61 controllability on %s",
                        self.device_tag,
                    )
                    self.hass.async_add_executor_job(
                        self._mqtt_client.send_get_all,
                    )
        if not self._shutdown:
            self._quotas_unsub = self.hass.loop.call_later(
                QUOTAS_KEEPALIVE_S,
                self._send_quotas_poll,
            )

    # ------------------------------------------------------------------
    # Ping heartbeat (Enhanced Mode - MQTT-level keepalive, every 60s)
    # ------------------------------------------------------------------

    def _schedule_ping(self) -> None:
        """Schedule the next ping heartbeat."""
        self._ping_unsub = self.hass.loop.call_later(
            PING_KEEPALIVE_S,
            self._send_ping,
        )

    def _send_ping(self) -> None:
        """Send ping and re-schedule."""
        if self._shutdown:
            return
        if self._mqtt_client is not None and self._mqtt_client.is_connected():
            self.hass.async_add_executor_job(
                self._mqtt_client.send_ping,
            )
        if not self._shutdown:
            self._ping_unsub = self.hass.loop.call_later(
                PING_KEEPALIVE_S,
                self._send_ping,
            )
