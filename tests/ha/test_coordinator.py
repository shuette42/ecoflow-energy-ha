"""Tests for EcoFlowDeviceCoordinator - setup, data flow, stale detection, shutdown."""

from __future__ import annotations

import itertools
import logging
import struct
import time
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ecoflow_energy.const import (
    AUTH_METHOD_APP,
    CONF_AUTH_METHOD,
    CONF_DEVICES,
    CONF_EMAIL,
    CONF_MODE,
    CONF_PASSWORD,
    CONF_USER_ID,
    CREDENTIAL_MAX_AGE_S,
    DEVICE_TYPE_DELTA,
    DEVICE_TYPE_DELTA3,
    DEVICE_TYPE_POWEROCEAN,
    DEVICE_TYPE_SMART_HOME_PANEL_2,
    DEVICE_TYPE_UNKNOWN,
    DOMAIN,
    HARD_UNAVAILABLE_S,
    HTTP_FALLBACK_INTERVAL_S,
    MODE_ENHANCED,
    MODE_STANDARD,
    MQTT_HEALTH_CHECK_INTERVAL_S,
    RAW_FRAME_LOG_KEYS_MAX,
    RAW_FRAME_LOG_PER_KEY_MAX,
    RAW_FRAME_MAX_BYTES,
    RAW_FRAME_PER_KEY_MAX,
    SHP2_BATTERY_REFRESH_S,
    SMARTPLUG_GET_ALL_KEEPALIVE_S,
    SMARTPLUG_SOFT_UNAVAILABLE_S,
    SMARTPLUG_STALE_THRESHOLD_S,
    SOFT_UNAVAILABLE_S,
    STALE_THRESHOLD_S,
    STREAM_AC5000_UNSIGNED_GET_ALL_S,
    STREAM_POWER_TO_ENERGY,
)
from custom_components.ecoflow_energy.coordinator import (
    EcoFlowDeviceCoordinator,
)
from custom_components.ecoflow_energy.ecoflow.parsers.powerocean_proto import (
    flatten_heartbeat,
    remap_bp_keys,
    remap_proto_keys,
)
from custom_components.ecoflow_energy.ecoflow.proto_encoding import (
    encode_field_bytes,
    encode_field_varint,
    encode_varint,
)

from .conftest import (
    MOCK_DELTA3_DEVICE,
    MOCK_DELTA_DEVICE,
    MOCK_POWEROCEAN_DEVICE,
    MOCK_SMARTPLUG_DEVICE,
    MOCK_STREAM_DEVICE,
    posts_from_this_thread,
)
from .device_info_fields import ABSENT, device_info_field

# ---------------------------------------------------------------------------
# Helpers for battery state derivation tests (#63)
# ---------------------------------------------------------------------------


def _feed_samples(
    coordinator,
    values: list[float],
    start_ts: float = 1000.0,
    dt: float = 3.0,
) -> None:
    """Feed a sequence of batt_w values through _apply_data with mocked time.

    Each sample advances the monotonic clock by `dt` seconds so the rolling
    window behaves realistically without relying on real-time delays.
    """
    with patch(
        "custom_components.ecoflow_energy.coordinator.time.monotonic"
    ) as mock_mono:
        for i, v in enumerate(values):
            mock_mono.return_value = start_ts + i * dt
            coordinator._apply_data({"batt_w": float(v)})


def _feed_timeline(
    coordinator,
    points: list[tuple[float, float]],
    start_ts: float = 1000.0,
) -> list[str]:
    """Feed (offset_seconds, batt_w) points through _apply_data with mocked time.

    Returns the sequence of distinct battery states observed after each
    sample (deduplicated), so tests can assert on the transition history.
    """
    states: list[str] = []
    with patch(
        "custom_components.ecoflow_energy.coordinator.time.monotonic"
    ) as mock_mono:
        for offset, v in points:
            mock_mono.return_value = start_ts + offset
            coordinator._apply_data({"batt_w": float(v)})
            s = coordinator.device_data.get("batt_charge_discharge_state")
            if s and (not states or states[-1] != s):
                states.append(s)
    return states


# Real PowerOcean batt_w timeline sampled from the Prod Raspberry Pi on
# 2026-04-20 between 06:45 and 07:00 UTC (15 min). The old instantaneous
# logic produced 8 state flips across this window; the rolling-average
# logic should collapse these into at most a handful of transitions.
# Format: (seconds_from_start, batt_w).
_PROD_TIMELINE_2026_04_20: list[tuple[float, float]] = [
    (0, 640),
    (4, 680),
    (5, 700),
    (9, 740),
    (14, 790),
    (19, 840),
    (24, 900),
    (25, 910),
    (29, 990),
    (34, 1080),
    (39, 1110),
    (44, 1070),
    (45, 1040),
    (49, 960),
    (55, 930),
    (60, 940),
    (65, 930),
    (70, 910),
    (75, 880),
    (80, 850),
    (85, 790),
    (90, 680),
    (95, 590),
    (100, 510),
    (104, 480),
    (105, 470),
    (110, 420),
    (115, 310),
    (120, 190),
    (125, 170),
    (125, 160),
    (130, 130),
    (135, 100),
    (141, 70),
    (145, 50),
    (146, 40),
    (151, 30),
    (156, 20),
    (165, 10),
    (171, 30),
    (176, 60),
    (181, 80),
    (185, 60),
    (186, 30),
    (191, -30),
    (196, -20),
    (201, 10),
    (205, 30),
    (211, 40),
    (216, 50),
    (221, 60),
    (225, 70),
    (232, 80),
    (237, 110),
    (242, 150),
    (245, 190),
    (247, 220),
    (252, 270),
    (257, 280),
    (262, 260),
    (265, 270),
    (267, 290),
    (272, 340),
    (277, 370),
    (282, 420),
    (285, 440),
    (287, 450),
    (292, 480),
    (297, 520),
    (305, 570),
    (307, 580),
    (312, 620),
    (317, 690),
    (322, 740),
    (325, 750),
    (327, 720),
    (332, 650),
    (337, 630),
    (342, 640),
    (352, 620),
    (357, 610),
    (362, 620),
    (367, 630),
    (372, 820),
    (377, 1170),
    (382, 1180),
    (385, 1130),
    (388, 890),
    (393, 450),
    (398, 230),
    (403, 140),
    (405, 130),
    (408, 100),
    (413, 90),
    (418, 70),
    (423, 40),
    (425, 30),
    (428, 10),
    (433, 0),
    (438, -30),
    (443, -60),
    (445, -70),
    (453, -50),
    (458, -60),
    (464, -70),
    (465, -80),
    (469, -160),
    (474, -230),
    (484, -240),
    (489, -250),
    (494, -270),
    (499, -280),
    (504, -290),
    (509, -300),
    (519, -280),
    (524, -240),
    (529, -220),
    (534, -260),
    (539, -340),
    (545, -330),
    (550, -310),
    (555, -300),
    (560, -280),
    (565, -270),
    (570, -260),
    (575, -250),
    (580, -230),
    (585, -210),
    (590, -160),
    (595, -100),
    (600, -80),
    (605, -130),
    (605, -140),
    (610, -170),
    (615, -130),
    (620, -110),
    (625, -90),
    (625, -80),
    (631, -60),
    (636, -40),
    (641, -20),
    (645, 0),
    (651, 40),
    (656, 90),
    (661, 140),
    (665, 190),
    (666, 200),
    (676, 170),
    (681, 190),
    (685, 210),
    (686, 220),
    (691, 260),
    (696, 290),
    (701, 310),
    (705, 330),
    (711, 360),
    (721, 400),
    (725, 450),
    (726, 460),
    (731, 500),
    (736, 520),
    (741, 450),
    (745, 420),
    (751, 430),
    (756, 440),
    (776, 430),
    (781, 410),
    (791, 430),
    (797, 460),
    (805, 410),
    (812, 320),
    (817, 340),
    (822, 350),
    (832, 360),
    (837, 370),
    (842, 380),
    (845, 390),
    (847, 400),
    (852, 430),
    (857, 490),
    (862, 560),
    (865, 580),
    (867, 600),
    (873, 580),
    (878, 560),
    (883, 600),
    (885, 610),
    (888, 630),
    (893, 660),
    (898, 690),
]


def _encode_fixed32_field(field_number: int, value: float) -> bytes:
    """Encode one protobuf fixed32 field for Stream tests."""
    tag = (field_number << 3) | 5
    return encode_varint(tag) + struct.pack("<f", value)


def _build_proto_frame(cmd_func: int, cmd_id: int, inner: bytes) -> bytes:
    """Build a minimal EcoFlow header frame for coordinator parser tests."""
    header = bytearray()
    header.extend(encode_field_bytes(1, inner))
    header.extend(encode_field_varint(8, cmd_func))
    header.extend(encode_field_varint(9, cmd_id))
    return encode_field_bytes(1, bytes(header))


def _build_bundled_frame(total: int, *commands: tuple[int, int]) -> bytes:
    """Build a frame of exactly `total` bytes carrying several messages.

    Padding goes inside the last message rather than after the last header:
    trailing filler is not a valid tag, and a frame that stops decoding would
    take the message count with it.
    """
    prefix = b"".join(
        _build_proto_frame(func, ident, bytes(160)) for func, ident in commands[:-1]
    )
    func, ident = commands[-1]
    for pad in range(total):
        frame = prefix + _build_proto_frame(func, ident, bytes(pad))
        if len(frame) == total:
            return frame
    raise AssertionError(f"no frame of exactly {total} B for {commands}")


# ===========================================================================
# Coordinator Initialization
# ===========================================================================


class TestCoordinatorInit:
    async def test_standard_mode_has_poll_interval(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Standard Mode coordinator has a polling interval."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        assert coordinator.update_interval is not None
        assert coordinator.update_interval.total_seconds() == HTTP_FALLBACK_INTERVAL_S

    async def test_enhanced_mode_no_poll_interval(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Enhanced Mode has no polling interval (MQTT push is primary)."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        assert coordinator.update_interval is None
        assert coordinator.enhanced_mode is True

    async def test_app_auth_enhanced_for_all_device_types(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """App-auth enables Enhanced Mode for all device types (including Delta)."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_DELTA_DEVICE
        )
        # App-auth is enhanced for all device types
        assert coordinator.enhanced_mode is True
        assert coordinator.update_interval is None

    async def test_device_attributes(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Coordinator stores device attributes correctly."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        assert coordinator.device_sn == "DAEBK5ZZ12340001"
        assert coordinator.device_name == "Delta 2 Max"
        assert coordinator.device_type == DEVICE_TYPE_DELTA
        assert coordinator.enhanced_mode is False

    async def test_ha_coordinator_name_carries_the_tag_not_the_serial(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """PLAN-124: HA's own DataUpdateCoordinator logs `self.name` on every
        MQTT push (`Manually updated %s data`, DEBUG). Before the fix that
        name carried eight characters of the serial; it must carry the
        four-character prefix and a one-way tag instead, never more.
        """
        standard_config_entry.add_to_hass(hass)
        device = {
            "sn": "TEST1234567890AB",
            "name": "PowerOcean",
            "product_name": "PowerOcean",
            "device_type": DEVICE_TYPE_POWEROCEAN,
            "online": 1,
        }
        coordinator = EcoFlowDeviceCoordinator(hass, standard_config_entry, device)

        with caplog.at_level(
            "DEBUG", logger="custom_components.ecoflow_energy.coordinator.core"
        ):
            coordinator.async_set_updated_data({})

        assert "TEST-5076" in caplog.text
        assert "TEST1234" not in caplog.text

    async def test_reclassify_unknown_type_from_product_name(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """A stored 'unknown' device type is re-classified from product_name."""
        standard_config_entry.add_to_hass(hass)
        device = {
            "sn": "XXZZ0000FICT0001",
            "name": "Mystery",
            "product_name": "PowerOcean",
            "device_type": DEVICE_TYPE_UNKNOWN,
            "online": 1,
        }
        coordinator = EcoFlowDeviceCoordinator(hass, standard_config_entry, device)
        assert coordinator.device_type == DEVICE_TYPE_POWEROCEAN

    async def test_reclassify_unknown_type_from_sn_prefix(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """With an empty product_name, re-classification uses the SN prefix."""
        standard_config_entry.add_to_hass(hass)
        device = {
            "sn": "D3M1FICT00000001",
            "name": "Mystery",
            "product_name": "",
            "device_type": DEVICE_TYPE_UNKNOWN,
            "online": 1,
        }
        coordinator = EcoFlowDeviceCoordinator(hass, standard_config_entry, device)
        assert coordinator.device_type == DEVICE_TYPE_DELTA3

    async def test_unknown_type_stays_unknown_with_empty_mappings(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """An unclassifiable device keeps empty power-to-energy mappings."""
        standard_config_entry.add_to_hass(hass)
        device = {
            "sn": "XXZZ0000FICT0002",
            "name": "Mystery",
            "product_name": "Mystery Gadget",
            "device_type": DEVICE_TYPE_UNKNOWN,
            "online": 1,
        }
        coordinator = EcoFlowDeviceCoordinator(hass, standard_config_entry, device)
        assert coordinator.device_type == DEVICE_TYPE_UNKNOWN
        assert coordinator._power_to_energy == {}
        assert coordinator._energy_from_api == []


# ===========================================================================
# Properties
# ===========================================================================


class TestProperties:
    async def test_device_data_initially_empty(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        assert coordinator.device_data == {}

    async def test_mqtt_client_initially_none(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        assert coordinator.mqtt_client is None

    async def test_last_mqtt_ts_initially_zero(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        assert coordinator.last_mqtt_ts == 0.0

    async def test_mqtt_status_not_configured(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """mqtt_status returns 'not_configured' when no MQTT client."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        assert coordinator.mqtt_status == "not_configured"

    async def test_mqtt_status_disconnected(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """mqtt_status returns 'disconnected' when MQTT is not connected."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        coordinator._mqtt_client = MagicMock()
        coordinator._mqtt_client.is_connected.return_value = False
        assert coordinator.mqtt_status == "disconnected"

    async def test_mqtt_status_receiving(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """mqtt_status returns 'receiving' when connected and data is fresh."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        coordinator._mqtt_client = MagicMock()
        coordinator._mqtt_client.is_connected.return_value = True
        coordinator._last_mqtt_ts = time.monotonic()
        assert coordinator.mqtt_status == "receiving"

    async def test_mqtt_status_connected_stale(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """mqtt_status returns 'connected_stale' when connected but data is old."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        coordinator._mqtt_client = MagicMock()
        coordinator._mqtt_client.is_connected.return_value = True
        now = 10_000.0
        with patch(
            "custom_components.ecoflow_energy.coordinator.time.monotonic",
            return_value=now,
        ):
            coordinator._last_mqtt_ts = now - STALE_THRESHOLD_S - 10
            assert coordinator.mqtt_status == "connected_stale"

    async def test_data_receiving_false_without_client(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """data_receiving is False when no MQTT client."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        assert coordinator.data_receiving is False

    async def test_data_receiving_false_when_stale(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """data_receiving is False when data is older than stale threshold."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        coordinator._mqtt_client = MagicMock()
        coordinator._mqtt_client.is_connected.return_value = True
        now = 10_000.0
        with patch(
            "custom_components.ecoflow_energy.coordinator.time.monotonic",
            return_value=now,
        ):
            coordinator._last_mqtt_ts = now - STALE_THRESHOLD_S - 10
            assert coordinator.data_receiving is False

    async def test_data_receiving_true_when_fresh(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """data_receiving is True when connected and data is fresh."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        coordinator._mqtt_client = MagicMock()
        coordinator._mqtt_client.is_connected.return_value = True
        coordinator._last_mqtt_ts = time.monotonic()
        assert coordinator.data_receiving is True

    async def test_availability_stage_developer_auth_healthy(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Developer-auth with fresh MQTT data reports 'healthy'."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        coordinator._http_client = MagicMock()
        coordinator._device_available = True
        coordinator._last_mqtt_ts = 1000.0
        with patch(
            "custom_components.ecoflow_energy.coordinator.time.monotonic",
            return_value=1005.0,
        ):
            assert coordinator.availability_stage == "healthy"

    async def test_availability_stage_developer_auth_stale(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Developer-auth with old MQTT data but HTTP alive reports 'stale'."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        coordinator._http_client = MagicMock()
        coordinator._device_available = True
        coordinator._last_mqtt_ts = 1000.0
        with patch(
            "custom_components.ecoflow_energy.coordinator.time.monotonic",
            return_value=1000.0 + STALE_THRESHOLD_S + 10,
        ):
            assert coordinator.availability_stage == "stale"

    async def test_availability_stage_developer_auth_unavailable(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Developer-auth with _device_available=False reports 'unavailable'."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        coordinator._http_client = MagicMock()
        coordinator._device_available = False
        assert coordinator.availability_stage == "unavailable"

    async def test_smartplug_enhanced_soft_unavailable_threshold(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Smart Plug in Enhanced Mode uses the relaxed soft threshold."""
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="EcoFlow Energy",
            data={
                CONF_AUTH_METHOD: AUTH_METHOD_APP,
                CONF_MODE: MODE_ENHANCED,
                CONF_EMAIL: "test@example.com",
                CONF_PASSWORD: "test_password",
                CONF_USER_ID: "user123",
                CONF_DEVICES: [MOCK_SMARTPLUG_DEVICE],
            },
            unique_id="test@example.com",
        )
        entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(hass, entry, MOCK_SMARTPLUG_DEVICE)
        assert coordinator._soft_unavailable_s() == SMARTPLUG_SOFT_UNAVAILABLE_S
        # Non-SmartPlug (or Standard Mode) uses the default threshold
        enhanced_config_entry.add_to_hass(hass)
        po = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        assert po._soft_unavailable_s() == SOFT_UNAVAILABLE_S

    async def test_device_info_includes_sw_version_when_present(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """device_info carries sw_version only if the device reported one."""
        standard_config_entry.add_to_hass(hass)
        device = dict(MOCK_DELTA_DEVICE, sw_version="1.0.66")
        coordinator = EcoFlowDeviceCoordinator(hass, standard_config_entry, device)
        assert device_info_field(coordinator.device_info, "sw_version") == "1.0.66"

        bare = EcoFlowDeviceCoordinator(hass, standard_config_entry, MOCK_DELTA_DEVICE)
        assert device_info_field(bare.device_info, "sw_version") is ABSENT


# ===========================================================================
# Setup
# ===========================================================================


class TestSetup:
    async def test_standard_setup_delta_subscribes_data(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
        mock_iot_api,
        mock_mqtt_client,
        mock_http_client,
    ) -> None:
        """Delta in Standard Mode sets up MQTT with subscribe_data=True."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        await coordinator.async_setup()
        assert coordinator.mqtt_client is not None

    async def test_standard_setup_smartplug_subscribes_data(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
        mock_iot_api,
        mock_mqtt_client,
        mock_http_client,
    ) -> None:
        """Smart Plug in Standard Mode sets up MQTT with subscribe_data=True."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_SMARTPLUG_DEVICE
        )
        await coordinator.async_setup()
        assert coordinator.mqtt_client is not None

    async def test_app_auth_setup_missing_credentials_triggers_reauth(
        self,
        hass: HomeAssistant,
    ) -> None:
        """App-auth setup with empty email/password triggers reauth, no MQTT."""
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="EcoFlow Energy",
            data={
                CONF_AUTH_METHOD: AUTH_METHOD_APP,
                CONF_MODE: MODE_ENHANCED,
                CONF_EMAIL: "",
                CONF_PASSWORD: "",
                CONF_USER_ID: "user123",
                CONF_DEVICES: [MOCK_POWEROCEAN_DEVICE],
            },
            unique_id="empty-creds",
        )
        entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(hass, entry, MOCK_POWEROCEAN_DEVICE)
        with patch.object(entry, "async_start_reauth") as mock_reauth:
            await coordinator.async_setup()
        mock_reauth.assert_called_once()
        assert coordinator.mqtt_client is None

    async def test_developer_auth_setup_missing_keys_triggers_reauth(
        self,
        hass: HomeAssistant,
    ) -> None:
        """Developer-auth setup without API keys triggers reauth, no clients."""
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="EcoFlow Energy",
            data={
                "mode": MODE_STANDARD,
                "devices": [MOCK_DELTA_DEVICE],
            },
            unique_id="no-keys",
        )
        entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(hass, entry, MOCK_DELTA_DEVICE)
        with patch.object(entry, "async_start_reauth") as mock_reauth:
            await coordinator.async_setup()
        mock_reauth.assert_called_once()
        assert coordinator.mqtt_client is None
        assert coordinator._http_client is None

    async def test_standard_setup_powerocean_no_mqtt_push(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
        mock_iot_api,
        mock_mqtt_client,
        mock_http_client,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """PowerOcean in Standard Mode gets MQTT for SET only (no data push)."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        with caplog.at_level("DEBUG"):
            await coordinator.async_setup()
        assert coordinator.mqtt_client is not None
        assert "Standard Mode: HTTP polling every" in caplog.text

    async def test_start_mqtt_without_client_is_noop(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """_start_mqtt returns silently when no MQTT client exists."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        coordinator._start_mqtt()  # must not raise
        assert coordinator.event_log == []

    async def test_start_mqtt_connect_failure_logs_event(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """_start_mqtt logs mqtt_disconnect when connect() fails."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        mock_mqtt = MagicMock()
        mock_mqtt.create_client.return_value = True
        mock_mqtt.connect.return_value = False
        coordinator._mqtt_client = mock_mqtt

        coordinator._start_mqtt()

        mock_mqtt.start_loop.assert_not_called()
        log = coordinator.event_log
        assert log[-1]["type"] == "mqtt_disconnect"
        assert log[-1]["detail"] == "connect failed"

    async def test_start_mqtt_client_creation_failure_logs_event(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """_start_mqtt logs mqtt_disconnect when create_client() fails."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        mock_mqtt = MagicMock()
        mock_mqtt.create_client.return_value = False
        coordinator._mqtt_client = mock_mqtt

        coordinator._start_mqtt()

        mock_mqtt.connect.assert_not_called()
        log = coordinator.event_log
        assert log[-1]["type"] == "mqtt_disconnect"
        assert log[-1]["detail"] == "client creation failed"


# ===========================================================================
# Message Parsing
# ===========================================================================


class TestMessageParsing:
    async def test_parse_delta_json(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Delta JSON quota messages are parsed."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        # Simulate _parse_message with a JSON quota message
        import json

        topic = "/open/cert_account/SN001/quota"
        payload = json.dumps(
            {
                "typeCode": "pdStatus",
                "params": {"soc": 85, "wattsInSum": 200},
            }
        ).encode()

        result = coordinator._parse_message(topic, payload)
        assert result is not None
        assert result["soc"] == 85.0
        assert result["watts_in_sum"] == 200.0

    async def test_parse_unknown_topic_returns_none(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Non-quota topics return None."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        result = coordinator._parse_message("/some/other/topic", b"data")
        assert result is None

    async def test_delta_mqtt_message_not_blocked(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Delta in Standard Mode passes MQTT data through (gate is open).

        _on_mqtt_message bridges to the event loop via call_soon_threadsafe,
        so we verify the gate doesn't block and _apply_data gets scheduled.
        """
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        import json

        topic = "/open/cert/SN001/quota"
        payload = json.dumps({"typeCode": "pdStatus", "params": {"soc": 85}}).encode()

        with posts_from_this_thread(coordinator.hass) as mock_csf:
            coordinator._on_mqtt_message(topic, payload)
            # Delta MQTT data should reach _apply_data (not blocked by gate)
            mock_csf.assert_called_once()
            args = mock_csf.call_args[0]
            assert args[0] == coordinator._apply_data
            assert args[1]["soc"] == 85.0

    async def test_shutdown_drops_message_instead_of_dispatching(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """A message arriving after shutdown is dropped, not posted to the loop.

        The paho thread outlives the event loop: Home Assistant fires its stop
        event, waits, then closes the loop, and a device pushing every two
        seconds lands in that window. Posting there raises "Event loop is
        closed", which reached the user's log as a warning about something no
        one can act on - 21 of them per restart on a live installation.
        """
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        import json

        topic = "/open/cert/SN001/quota"
        payload = json.dumps({"typeCode": "pdStatus", "params": {"soc": 85}}).encode()

        coordinator._shutdown = True
        with posts_from_this_thread(coordinator.hass) as mock_csf:
            coordinator._on_mqtt_message(topic, payload)
            mock_csf.assert_not_called()

    async def test_closed_loop_drops_message_instead_of_dispatching(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """A closed loop is checked before dispatch, even without the flag.

        The shutdown flag is set by our own teardown. A loop can also be gone
        without it - the stop listener runs per config entry, and anything
        that closed the loop first leaves the flag untouched.
        """
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        import json

        topic = "/open/cert/SN001/quota"
        payload = json.dumps({"typeCode": "pdStatus", "params": {"soc": 85}}).encode()

        with (
            patch.object(coordinator.hass.loop, "is_closed", return_value=True),
            posts_from_this_thread(coordinator.hass) as mock_csf,
        ):
            coordinator._on_mqtt_message(topic, payload)
            mock_csf.assert_not_called()

    async def test_loop_closing_mid_dispatch_is_swallowed(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """The race between asking and posting does not reach the log.

        Both guards report a loop that is open, and it closes before the post
        lands. There is no way to hold it open across those two lines from the
        paho thread, so the exception is the only thing left to handle.
        """
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        import json

        topic = "/open/cert/SN001/quota"
        payload = json.dumps({"typeCode": "pdStatus", "params": {"soc": 85}}).encode()

        with posts_from_this_thread(coordinator.hass) as post:
            post.side_effect = RuntimeError("Event loop is closed")
            # Must not raise: the caller is cloud_mqtt's message handler, and
            # an exception there is what produced the warning in the first
            # place.
            coordinator._on_mqtt_message(topic, payload)
            post.assert_called_once()

    async def test_smartplug_mqtt_data_processed(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Smart Plug in Standard Mode processes MQTT data (gate is open).

        _on_mqtt_message bridges to the event loop via call_soon_threadsafe,
        so we verify the gate doesn't block and _apply_data gets scheduled.
        """
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_SMARTPLUG_DEVICE
        )
        import json

        topic = "/open/cert/SN001/quota"
        payload = json.dumps(
            {
                "params": {"2_1.watts": 150, "2_1.volt": 230},
            }
        ).encode()

        with posts_from_this_thread(coordinator.hass) as mock_csf:
            coordinator._on_mqtt_message(topic, payload)
            # Smart Plug MQTT data should reach _apply_data (not blocked by gate)
            mock_csf.assert_called_once()
            args = mock_csf.call_args[0]
            assert args[0] == coordinator._apply_data
            assert args[1]["power_w"] == pytest.approx(15.0)
            assert args[1]["voltage_v"] == 230.0

    async def test_smartplug_mqtt_direct_fields(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Smart Plug MQTT with direct field names is parsed correctly."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_SMARTPLUG_DEVICE
        )
        import json

        topic = "/open/cert/SN001/quota"
        payload = json.dumps(
            {
                "param": {"watts": 100, "brightness": 512, "switchSta": 1},
            }
        ).encode()

        with posts_from_this_thread(coordinator.hass) as mock_csf:
            coordinator._on_mqtt_message(topic, payload)
            mock_csf.assert_called_once()
            args = mock_csf.call_args[0]
            assert args[1]["power_w"] == pytest.approx(10.0)
            assert args[1]["led_brightness"] == round(512 * 100.0 / 1023.0)
            assert args[1]["switch_state"] == 1

    async def test_device_property_json_delta_typecode(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Delta typeCode report on /app/device/property/{sn} is parsed."""
        import json

        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        topic = f"/app/device/property/{MOCK_DELTA_DEVICE['sn']}"
        payload = json.dumps(
            {
                "typeCode": "pdStatus",
                "params": {"soc": 85, "wattsInSum": 200},
            }
        ).encode()

        result = coordinator._parse_message(topic, payload)
        assert result is not None
        assert result["soc"] == 85.0
        assert result["watts_in_sum"] == 200.0

    async def test_device_property_json_delta_dot_notation(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Delta dot-notation params on /app/device/property/{sn} are parsed."""
        import json

        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        topic = f"/app/device/property/{MOCK_DELTA_DEVICE['sn']}"
        payload = json.dumps({"params": {"pd.soc": 91}}).encode()

        result = coordinator._parse_message(topic, payload)
        assert result is not None
        assert result["soc"] == 91

    async def test_device_property_json_delta_no_params_returns_none(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Delta property JSON without typeCode or dict params returns None."""
        import json

        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        topic = f"/app/device/property/{MOCK_DELTA_DEVICE['sn']}"
        payload = json.dumps({"params": "garbage"}).encode()

        result = coordinator._parse_message(topic, payload)
        assert result is None

    async def test_device_property_json_smartplug_report(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """SmartPlug report on /app/device/property/{sn} is parsed with scaling."""
        import json

        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_SMARTPLUG_DEVICE
        )
        topic = f"/app/device/property/{MOCK_SMARTPLUG_DEVICE['sn']}"
        payload = json.dumps(
            {
                "param": {"watts": 1500, "switchSta": 1, "volt": 230},
            }
        ).encode()

        result = coordinator._parse_message(topic, payload)
        assert result is not None
        assert result["power_w"] == 150.0  # deciWatt / 10
        assert result["switch_state"] == 1
        assert result["voltage_v"] == 230.0

    async def test_device_property_json_smartplug_empty_returns_none(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """SmartPlug property JSON with no known fields returns None."""
        import json

        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_SMARTPLUG_DEVICE
        )
        topic = f"/app/device/property/{MOCK_SMARTPLUG_DEVICE['sn']}"
        payload = json.dumps({"param": {"unknownField": 1}}).encode()

        result = coordinator._parse_message(topic, payload)
        assert result is None

    async def test_device_property_json_other_device_returns_none(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """PowerOcean JSON on the property topic has no handler and returns None."""
        import json

        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        topic = f"/app/device/property/{MOCK_POWEROCEAN_DEVICE['sn']}"
        payload = json.dumps({"params": {"bpSoc": 85}}).encode()

        result = coordinator._parse_message(topic, payload)
        assert result is None

    async def test_powerocean_quota_params_envelope(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """PowerOcean /quota with a params envelope returns the params dict."""
        import json

        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        topic = f"/open/acct/{MOCK_POWEROCEAN_DEVICE['sn']}/quota"
        payload = json.dumps({"params": {"mpptPwr": 1200}}).encode()

        result = coordinator._parse_message(topic, payload)
        assert result == {"mpptPwr": 1200}

    async def test_powerocean_quota_flat_dict(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """PowerOcean /quota flat dict (no params) is returned as-is."""
        import json

        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        topic = f"/open/acct/{MOCK_POWEROCEAN_DEVICE['sn']}/quota"
        payload = json.dumps({"mpptPwr": 900}).encode()

        result = coordinator._parse_message(topic, payload)
        assert result == {"mpptPwr": 900}

    async def test_on_mqtt_message_standard_mode_powerocean_ignored(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Standard-mode PowerOcean ignores MQTT data messages entirely."""
        import json

        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        topic = f"/open/acct/{MOCK_POWEROCEAN_DEVICE['sn']}/quota"
        payload = json.dumps({"params": {"mpptPwr": 1200}}).encode()

        coordinator._on_mqtt_message(topic, payload)

        assert coordinator.device_data == {}
        assert coordinator.last_mqtt_ts == 0.0


# ===========================================================================
# HTTP Polling (_async_update_data)
# ===========================================================================


class TestHTTPPolling:
    async def test_http_update_delta(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
        mock_iot_api,
        mock_mqtt_client,
        mock_http_client,
    ) -> None:
        """HTTP polling parses Delta quota data."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        await coordinator.async_setup()

        data = await coordinator._async_update_data()
        assert "soc" in data
        assert data["soc"] == 75.0

    async def test_http_update_returns_existing_on_empty(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
        mock_iot_api,
        mock_mqtt_client,
        mock_http_client,
    ) -> None:
        """If HTTP returns empty, existing data is preserved."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        await coordinator.async_setup()

        # First successful fetch
        await coordinator._async_update_data()
        assert coordinator.device_data.get("soc") == 75.0

        # Now HTTP returns empty
        mock_http_client.get_quota_all = AsyncMock(return_value=None)
        data = await coordinator._async_update_data()
        # Existing data should be preserved
        assert data.get("soc") == 75.0

    async def test_http_update_powerocean(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """HTTP polling parses a PowerOcean quota into sensor keys."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        coordinator._http_client = MagicMock()
        coordinator._http_client.get_quota_all = AsyncMock(
            return_value={
                "mpptPwr": 1234.0,
                "sysLoadPwr": 800.0,
                "bpPwr": -300.0,
                "sysGridPwr": 150.0,
                "bpSoc": 85,
            }
        )

        data = await coordinator._async_update_data()

        assert data["solar_w"] == 1234.0
        assert data["home_w"] == 800.0
        assert data["batt_w"] == -300.0
        assert data["grid_w"] == 150.0
        assert data["soc_pct"] == 85.0
        # Derived splits from the parser
        assert data["grid_import_power_w"] == 150.0
        assert data["batt_discharge_power_w"] == 300.0
        assert coordinator.snapshot.source == "http"
        assert coordinator.snapshot.key_count == len(coordinator.device_data)

    async def test_http_update_collects_firmware(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """A quota that carries revisions leaves them on the coordinator.

        The quota is the only endpoint that reports a firmware version at all -
        neither device list does - so a poll is the one chance to pick it up.
        """
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        coordinator._http_client = MagicMock()
        coordinator._http_client.get_quota_all = AsyncMock(
            return_value={
                "pd.soc": 75,
                "pd.sysVer": 16975450,
                "inv.sysVer": 33554523,
            }
        )

        await coordinator._async_update_data()

        assert coordinator.firmware["pd.sysVer"]["decoded"] == "v1.3.6.90"
        assert coordinator.firmware["inv.sysVer"]["decoded"] == "v2.0.0.91"
        assert "pd.soc" not in coordinator.firmware

    async def test_http_update_firmware_stays_empty_for_powerocean(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """PowerOcean sends no revision in its quota, so the map stays empty."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        coordinator._http_client = MagicMock()
        coordinator._http_client.get_quota_all = AsyncMock(
            return_value={
                "bpSoc": 85,
                "ems_change_report.pcs10minOverVol": 253.0,
            }
        )

        await coordinator._async_update_data()

        assert coordinator.firmware == {}

    async def test_http_update_smartplug(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """HTTP polling parses a Smart Plug quota with deciWatt scaling."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_SMARTPLUG_DEVICE
        )
        coordinator._http_client = MagicMock()
        coordinator._http_client.get_quota_all = AsyncMock(
            return_value={
                "2_1.watts": 1500,
                "2_1.switchSta": 1,
                "2_1.volt": 230,
            }
        )

        data = await coordinator._async_update_data()

        assert data["power_w"] == 150.0
        assert data["switch_state"] == 1
        assert data["voltage_v"] == 230.0
        assert coordinator.snapshot.source == "http"

    async def test_http_update_unknown_device_type_uses_raw(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Unknown device types pass the raw quota through unparsed."""
        standard_config_entry.add_to_hass(hass)
        device = {
            "sn": "XXZZ0000FICT0003",
            "name": "Mystery",
            "product_name": "Mystery Gadget",
            "device_type": DEVICE_TYPE_UNKNOWN,
            "online": 1,
        }
        coordinator = EcoFlowDeviceCoordinator(hass, standard_config_entry, device)
        coordinator._http_client = MagicMock()
        coordinator._http_client.get_quota_all = AsyncMock(
            return_value={
                "someRawKey": 42,
            }
        )

        data = await coordinator._async_update_data()

        assert data["someRawKey"] == 42
        assert coordinator.snapshot.source == "http"

    async def test_http_update_drops_energy_counter_placeholders(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """The HTTP path guards zero and the uint32 wire maximum (ADR-010).

        Exercised end to end through _async_update_data: the parser drops
        the placeholder, _enforce_monotonic no longer eats a lower device
        reading before set_total sees it, and _integrate_energy writes the
        result back.
        """
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        coordinator._http_client = MagicMock()

        coordinator._http_client.get_quota_all = AsyncMock(
            return_value={
                "ems_change_report.bpTotalChgEnergy": 4294967295,
            }
        )
        data = await coordinator._async_update_data()
        assert "batt_charge_energy_kwh" not in data

        coordinator._http_client.get_quota_all = AsyncMock(
            return_value={
                "ems_change_report.bpTotalChgEnergy": 0,
            }
        )
        data = await coordinator._async_update_data()
        assert "batt_charge_energy_kwh" not in data

        coordinator._http_client.get_quota_all = AsyncMock(
            return_value={
                "ems_change_report.bpTotalChgEnergy": 3667924,
            }
        )
        data = await coordinator._async_update_data()
        # _integrate_energy rounds to 2 decimals on write-back.
        assert data["batt_charge_energy_kwh"] == pytest.approx(3667.92)


# ===========================================================================
# Reauth Suppression (#2)
# ===========================================================================


class TestReauthSuppression:
    """Error 1006 and Enhanced Mode MQTT guard must not trigger false reauth (#2)."""

    async def test_1006_does_not_count_as_a_refusal(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
        mock_iot_api,
        mock_mqtt_client,
        mock_http_client,
    ) -> None:
        """Error 1006 counts toward availability but never as a refusal (#2)."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        await coordinator.async_setup()

        mock_http_client.get_quota_all = AsyncMock(return_value=None)
        mock_http_client.last_error_code = "1006"

        for _ in range(10):
            await coordinator._async_update_data()

        assert coordinator._consecutive_http_refusals == 0

    async def test_1006_does_not_trigger_reauth(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
        mock_iot_api,
        mock_mqtt_client,
        mock_http_client,
    ) -> None:
        """5+ error 1006 responses must not trigger reauth."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        await coordinator.async_setup()

        mock_http_client.get_quota_all = AsyncMock(return_value=None)
        mock_http_client.last_error_code = "1006"

        with patch.object(standard_config_entry, "async_start_reauth") as reauth:
            for _ in range(10):
                await coordinator._async_update_data()

        reauth.assert_not_called()

    async def test_1006_after_five_refusals_does_not_ask_again(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
        mock_iot_api,
        mock_mqtt_client,
        mock_http_client,
    ) -> None:
        """The refusal count stays at five while 1006 polls follow: no second prompt.

        Five real refusals ask once. Every 1006 poll afterwards would meet
        `== 5` again if 1006 reached the refusal block, so each would ask.
        """
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        await coordinator.async_setup()
        coordinator._last_mqtt_ts = 0.0

        mock_http_client.get_quota_all = AsyncMock(return_value=None)
        mock_http_client.last_error_code = "8519"
        with patch.object(standard_config_entry, "async_start_reauth") as reauth:
            for _ in range(5):
                await coordinator._async_update_data()
            assert coordinator._consecutive_http_refusals == 5
            reauth.assert_called_once()

            mock_http_client.last_error_code = "1006"
            for _ in range(4):
                await coordinator._async_update_data()

        reauth.assert_called_once()

    async def test_an_api_error_still_triggers_reauth_standard_mode(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
        mock_iot_api,
        mock_mqtt_client,
        mock_http_client,
    ) -> None:
        """The safety net stays: the API refusing us five times still prompts.

        This test used to drive the same path with `network` and assert a
        prompt, which is the behaviour #289 reported as a bug. An error code
        from the API is the case it was meant to cover, and that one is
        unchanged.
        """
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        await coordinator.async_setup()

        mock_http_client.get_quota_all = AsyncMock(return_value=None)
        mock_http_client.last_error_code = "8519"
        coordinator._last_mqtt_ts = 0.0

        with patch.object(standard_config_entry, "async_start_reauth") as mock_reauth:
            for _ in range(5):
                await coordinator._async_update_data()

            mock_reauth.assert_called_once()

    async def test_an_offline_device_never_asks_for_credentials(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
        mock_iot_api,
        mock_mqtt_client,
        mock_http_client,
    ) -> None:
        """#289: a Stream microinverter at dusk is not an auth problem.

        Every attempt dying on a timeout is what an offline device looks
        like, and the client reports that as `network`. It says nothing
        about the key, so it must not put a credentials prompt in front of
        the user - which it did, several times per evening.
        """
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        await coordinator.async_setup()

        mock_http_client.get_quota_all = AsyncMock(return_value=None)
        mock_http_client.last_error_code = "network"
        coordinator._last_mqtt_ts = 0.0

        with patch.object(standard_config_entry, "async_start_reauth") as mock_reauth:
            for _ in range(8):
                await coordinator._async_update_data()

            mock_reauth.assert_not_called()

    async def test_push_in_standard_mode_suppresses_the_prompt(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
        mock_iot_api,
        mock_mqtt_client,
        mock_http_client,
    ) -> None:
        """The exemption was gated on Enhanced Mode and had no business being.

        Delta, Smart Plug and Stream subscribe to push in Standard Mode too,
        so the flag was false exactly where the exemption was needed. Data
        arriving over MQTT is proof the account still works, whatever the
        quota endpoint is doing.
        """
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        await coordinator.async_setup()

        mock_http_client.get_quota_all = AsyncMock(return_value=None)
        mock_http_client.last_error_code = "8519"
        coordinator._last_mqtt_ts = 1000.0

        with patch.object(standard_config_entry, "async_start_reauth") as mock_reauth:
            for _ in range(8):
                await coordinator._async_update_data()

            mock_reauth.assert_not_called()

    async def test_an_empty_answer_never_asks_for_credentials(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
        mock_iot_api,
        mock_mqtt_client,
        mock_http_client,
    ) -> None:
        """#437: code 0 with no quota is the API accepting the key.

        That is how the quota endpoint answers for a device that is offline,
        a Stream Micro after sunset or one that has been replaced. The
        client returns `{}` for it and clears the error code, and the poll
        read the empty dict as a failure - five of them put a credentials
        prompt in front of the owner, for keys that had just been accepted.
        """
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        await coordinator.async_setup()

        mock_http_client.get_quota_all = AsyncMock(return_value={})
        mock_http_client.last_error_code = None
        coordinator._last_mqtt_ts = 0.0

        with patch.object(standard_config_entry, "async_start_reauth") as mock_reauth:
            for _ in range(8):
                await coordinator._async_update_data()

            mock_reauth.assert_not_called()

    async def test_an_empty_answer_keeps_data_and_still_marks_the_device_offline(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
        mock_iot_api,
        mock_mqtt_client,
        mock_http_client,
    ) -> None:
        """An empty answer is no data, not a reading of nothing.

        Treating it as a success would mark an offline device available and
        overwrite the firmware revisions with the empty set the empty quota
        yields. It keeps what was last read and goes unavailable on the same
        three-poll rule as any other poll that brings nothing.
        """
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        await coordinator.async_setup()
        mock_http_client.get_quota_all = AsyncMock(
            return_value={"pd.soc": 75, "pd.sysVer": 16975450}
        )
        await coordinator._async_update_data()
        assert coordinator.firmware["pd.sysVer"]["decoded"] == "v1.3.6.90"

        mock_http_client.get_quota_all = AsyncMock(return_value={})
        mock_http_client.last_error_code = None
        for _ in range(3):
            data = await coordinator._async_update_data()

        assert data.get("soc") == 75.0
        assert coordinator.firmware["pd.sysVer"]["decoded"] == "v1.3.6.90"
        assert coordinator.device_available is False

    async def test_only_five_api_refusals_in_a_row_ask_for_credentials(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
        mock_iot_api,
        mock_mqtt_client,
        mock_http_client,
    ) -> None:
        """The prompt counts refusals, not polls that brought nothing.

        Four empty answers followed by one API error is one refusal after
        four acceptances of the same key; it used to be the fifth failure
        and prompted. Five refusals running still prompt, once.
        """
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        await coordinator.async_setup()
        coordinator._last_mqtt_ts = 0.0
        empty = AsyncMock(return_value={})
        refused = AsyncMock(return_value=None)

        with patch.object(standard_config_entry, "async_start_reauth") as mock_reauth:
            mock_http_client.get_quota_all = empty
            mock_http_client.last_error_code = None
            for _ in range(4):
                await coordinator._async_update_data()
            mock_http_client.get_quota_all = refused
            mock_http_client.last_error_code = "8519"
            await coordinator._async_update_data()
            mock_reauth.assert_not_called()

            # An empty answer in between starts the count again.
            mock_http_client.get_quota_all = empty
            mock_http_client.last_error_code = None
            await coordinator._async_update_data()
            mock_http_client.get_quota_all = refused
            mock_http_client.last_error_code = "8519"
            for _ in range(4):
                await coordinator._async_update_data()
            mock_reauth.assert_not_called()

            await coordinator._async_update_data()
            mock_reauth.assert_called_once()
            for _ in range(3):
                await coordinator._async_update_data()
            mock_reauth.assert_called_once()

    async def test_a_skipped_poll_is_not_a_refusal(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
        mock_iot_api,
        mock_mqtt_client,
        mock_http_client,
    ) -> None:
        """A poll the client's rate limit skipped never reached the API.

        It used to leave the previous request's error code standing, so a
        skip right after a refusal read as a second refusal. It counts
        toward neither the prompt nor availability.
        """
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        await coordinator.async_setup()
        coordinator._last_mqtt_ts = 0.0
        mock_http_client.get_quota_all = AsyncMock(return_value=None)

        with patch.object(standard_config_entry, "async_start_reauth") as mock_reauth:
            mock_http_client.last_error_code = "8519"
            await coordinator._async_update_data()
            mock_http_client.last_error_code = "rate_limited"
            for _ in range(3):
                await coordinator._async_update_data()
            assert coordinator._consecutive_http_failures == 1
            mock_http_client.last_error_code = "8519"
            for _ in range(3):
                await coordinator._async_update_data()
            mock_reauth.assert_not_called()

            await coordinator._async_update_data()
            mock_reauth.assert_called_once()

    async def test_a_timeout_neither_counts_nor_resets_the_refusals(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
        mock_iot_api,
        mock_mqtt_client,
        mock_http_client,
    ) -> None:
        """A transport failure carries no answer, so it leaves the streak be.

        Four refusals, a timeout, and a fifth refusal are five refusals of
        the key with nothing said in between.
        """
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        await coordinator.async_setup()
        coordinator._last_mqtt_ts = 0.0
        mock_http_client.get_quota_all = AsyncMock(return_value=None)

        with patch.object(standard_config_entry, "async_start_reauth") as mock_reauth:
            mock_http_client.last_error_code = "8519"
            for _ in range(4):
                await coordinator._async_update_data()
            mock_http_client.last_error_code = "network"
            await coordinator._async_update_data()
            mock_reauth.assert_not_called()
            mock_http_client.last_error_code = "8519"
            await coordinator._async_update_data()
            mock_reauth.assert_called_once()

    async def test_a_good_poll_resets_the_refusals(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
        mock_iot_api,
        mock_mqtt_client,
        mock_http_client,
    ) -> None:
        """Four refusals, a good poll, four refusals: never five in a row."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        await coordinator.async_setup()
        coordinator._last_mqtt_ts = 0.0
        refused = AsyncMock(return_value=None)
        mock_http_client.last_error_code = "8519"

        with patch.object(standard_config_entry, "async_start_reauth") as mock_reauth:
            mock_http_client.get_quota_all = refused
            for _ in range(4):
                await coordinator._async_update_data()
            mock_http_client.get_quota_all = AsyncMock(return_value={"pd.soc": 75})
            await coordinator._async_update_data()
            mock_http_client.get_quota_all = refused
            for _ in range(4):
                await coordinator._async_update_data()

            mock_reauth.assert_not_called()

    async def test_app_auth_no_http_polling(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
        mock_enhanced_auth,
        mock_mqtt_client,
    ) -> None:
        """App-auth mode has no HTTP client - _async_update_data returns cached data."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        await coordinator.async_setup()

        # App-auth: no HTTP client
        assert coordinator._http_client is None

        # _async_update_data returns cached data without HTTP call
        result = await coordinator._async_update_data()
        assert result == coordinator._device_data

        await coordinator.async_shutdown()

    async def test_app_auth_reauth_on_login_failure(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
        mock_mqtt_client,
    ) -> None:
        """App-auth mode triggers reauth when login fails."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )

        with patch(
            "custom_components.ecoflow_energy.ecoflow.app_api.AppApiClient",
        ) as cls:
            instance = cls.return_value
            instance.login = AsyncMock(return_value=False)
            instance.unreachable = False

            with patch.object(
                enhanced_config_entry, "async_start_reauth"
            ) as mock_reauth:
                await coordinator.async_setup()
                mock_reauth.assert_called_once()

    async def test_mixed_1006_and_real_failures(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
        mock_iot_api,
        mock_mqtt_client,
        mock_http_client,
    ) -> None:
        """1006 counts as a failed poll, never as a refusal."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        await coordinator.async_setup()

        # 3x 1006 and 2x network error all count as failed polls; neither
        # adds a refusal (1006 is configuration, a network error no answer).
        mock_http_client.get_quota_all = AsyncMock(return_value=None)

        mock_http_client.last_error_code = "1006"
        for _ in range(3):
            await coordinator._async_update_data()

        mock_http_client.last_error_code = "network"
        for _ in range(2):
            await coordinator._async_update_data()

        assert coordinator._consecutive_http_failures == 5
        assert coordinator._consecutive_http_refusals == 0


# ===========================================================================
# SET Commands
# ===========================================================================


class TestSETCommands:
    async def test_send_set_command_success(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
        mock_iot_api,
        mock_mqtt_client,
        mock_http_client,
    ) -> None:
        """SET command is published via MQTT."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        await coordinator.async_setup()

        command = {"moduleType": 1, "operateType": "dcOutCfg", "params": {"enabled": 1}}
        ok = await coordinator.async_send_set_command(command)
        assert ok is True
        mock_mqtt_client.publish.assert_called_once()

    async def test_send_set_command_no_mqtt(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """SET command returns False when MQTT not connected."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        # No async_setup → no MQTT client
        ok = await coordinator.async_send_set_command({"params": {}})
        assert ok is False

    async def test_send_set_command_tcp_topic(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
        mock_iot_api,
        mock_mqtt_client,
        mock_http_client,
    ) -> None:
        """TCP mode (IoT API) publishes to /open/{cert_account}/{SN}/set."""
        standard_config_entry.add_to_hass(hass)
        mock_mqtt_client.wss_mode = False
        mock_mqtt_client.cert_account = "test_cert_account"
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        await coordinator.async_setup()

        command = {"moduleType": 1, "operateType": "dcOutCfg", "params": {"enabled": 1}}
        ok = await coordinator.async_send_set_command(command)
        assert ok is True
        topic = mock_mqtt_client.publish.call_args[0][0]
        assert topic == f"/open/test_cert_account/{MOCK_DELTA_DEVICE['sn']}/set"

    async def test_send_set_command_wss_topic(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
        mock_iot_api,
        mock_mqtt_client,
        mock_http_client,
    ) -> None:
        """WSS mode (app-auth) publishes to /app/{user_id}/{SN}/thing/property/set."""
        standard_config_entry.add_to_hass(hass)
        mock_mqtt_client.wss_mode = True
        mock_mqtt_client.user_id = "test_user_123"
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        await coordinator.async_setup()

        command = {"moduleType": 1, "operateType": "dcOutCfg", "params": {"enabled": 1}}
        ok = await coordinator.async_send_set_command(command)
        assert ok is True
        topic = mock_mqtt_client.publish.call_args[0][0]
        assert (
            topic == f"/app/test_user_123/{MOCK_DELTA_DEVICE['sn']}/thing/property/set"
        )

    async def test_send_set_command_mqtt_disconnected(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
        mock_iot_api,
        mock_mqtt_client,
        mock_http_client,
    ) -> None:
        """SET command returns False when MQTT client exists but is disconnected."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        await coordinator.async_setup()
        mock_mqtt_client.is_connected.return_value = False

        ok = await coordinator.async_send_set_command({"params": {}})
        assert ok is False
        mock_mqtt_client.publish.assert_not_called()

    async def test_send_set_command_publish_failure(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
        mock_iot_api,
        mock_mqtt_client,
        mock_http_client,
    ) -> None:
        """SET command returns False and logs a fail event when publish fails."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        await coordinator.async_setup()
        mock_mqtt_client.publish.return_value = False

        ok = await coordinator.async_send_set_command(
            {"moduleType": 1, "operateType": "dcOutCfg", "params": {"enabled": 1}}
        )
        assert ok is False
        assert coordinator.event_log[-1]["type"] == "set_cmd_fail"

    # --- async_send_proto_set_command -------------------------------------

    async def test_send_proto_set_command_not_connected(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Proto SET without a connected MQTT client returns False, no publish."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        ok = await coordinator.async_send_proto_set_command(b"\x01", "test_label")
        assert ok is False
        assert coordinator.event_log == []

        # Client present but disconnected: same guard
        mock_mqtt = MagicMock()
        mock_mqtt.is_connected.return_value = False
        coordinator._mqtt_client = mock_mqtt
        ok = await coordinator.async_send_proto_set_command(b"\x01", "test_label")
        assert ok is False
        mock_mqtt.send_proto_set.assert_not_called()

    async def test_send_proto_set_command_success(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Proto SET sends the payload and logs a proto_set_{label} ok event."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        mock_mqtt = MagicMock()
        mock_mqtt.is_connected.return_value = True
        mock_mqtt.send_proto_set.return_value = True
        coordinator._mqtt_client = mock_mqtt

        ok = await coordinator.async_send_proto_set_command(b"\x0a\x01", "ac_out")
        assert ok is True
        mock_mqtt.send_proto_set.assert_called_once_with(b"\x0a\x01", wait=True)
        assert coordinator.event_log[-1] == {
            "ts": coordinator.event_log[-1]["ts"],
            "type": "proto_set_ac_out",
            "detail": "ok",
        }

    async def test_send_proto_set_command_failure(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Proto SET failure returns False and logs a proto_set_{label}_fail event."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        mock_mqtt = MagicMock()
        mock_mqtt.is_connected.return_value = True
        mock_mqtt.send_proto_set.return_value = False
        coordinator._mqtt_client = mock_mqtt

        ok = await coordinator.async_send_proto_set_command(b"\x0a\x01", "ac_out")
        assert ok is False
        assert coordinator.event_log[-1]["type"] == "proto_set_ac_out_fail"
        assert coordinator.event_log[-1]["detail"] == ""

    # --- async_set_powerocean_work_mode guards -----------------------------

    async def test_work_mode_requires_enhanced_mode(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Work-mode SET in Standard Mode returns False without sending."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        ok = await coordinator.async_set_powerocean_work_mode(0)
        assert ok is False

    async def test_work_mode_requires_connected_mqtt(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Work-mode SET without connected MQTT returns False."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        ok = await coordinator.async_set_powerocean_work_mode(0)
        assert ok is False

    async def test_work_mode_set_failure_logs_event(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Failed work-mode SET returns False and logs set_work_mode_fail."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        mock_mqtt = MagicMock()
        mock_mqtt.is_connected.return_value = True
        mock_mqtt.send_proto_set.return_value = False
        coordinator._mqtt_client = mock_mqtt

        ok = await coordinator.async_set_powerocean_work_mode(12)
        assert ok is False
        assert coordinator.event_log[-1]["type"] == "set_work_mode_fail"
        assert coordinator.event_log[-1]["detail"] == "12"

    # --- async_set_soc_limits / async_set_powerocean_soc guards ------------

    async def test_soc_limits_set_failure_logs_event(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Failed SoC limits SET returns False and logs set_soc_limits_fail."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        mock_mqtt = MagicMock()
        mock_mqtt.is_connected.return_value = True
        mock_mqtt.send_proto_set.return_value = False
        coordinator._mqtt_client = mock_mqtt

        ok = await coordinator.async_set_soc_limits(100, 10)
        assert ok is False
        assert coordinator.event_log[-1]["type"] == "set_soc_limits_fail"
        assert coordinator.event_log[-1]["detail"] == "max=100, min=10"

    async def test_powerocean_soc_requires_connected_mqtt(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """PowerOcean SoC SET without connected MQTT returns False."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        ok = await coordinator.async_set_powerocean_soc(10, 50)
        assert ok is False

    async def test_powerocean_soc_set_failure_logs_event(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Failed PowerOcean SoC SET returns False and logs the fail event."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        mock_mqtt = MagicMock()
        mock_mqtt.is_connected.return_value = True
        mock_mqtt.send_proto_set.return_value = False
        coordinator._mqtt_client = mock_mqtt

        ok = await coordinator.async_set_powerocean_soc(10, 50)
        assert ok is False
        assert coordinator.event_log[-1]["type"] == "set_powerocean_soc_fail"
        assert coordinator.event_log[-1]["detail"] == "backup=10 solar=50"

    # --- async_send_delta3_set (HTTP channel) ------------------------------

    async def test_delta3_set_http_no_client_returns_false(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Delta 3 SET on a developer entry without HTTP client returns False."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA3_DEVICE
        )
        ok = await coordinator.async_send_delta3_set({"params": {"cfgMaxChgSoc": 80}})
        assert ok is False

    async def test_delta3_set_http_no_response_logs_fail(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Delta 3 SET returns False and logs set_cmd_fail when set_quota fails."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA3_DEVICE
        )
        coordinator._http_client = MagicMock()
        coordinator._http_client.set_quota = AsyncMock(return_value=None)

        ok = await coordinator.async_send_delta3_set({"params": {"cfgMaxChgSoc": 80}})
        assert ok is False
        assert coordinator.event_log[-1]["type"] == "set_cmd_fail"
        assert "cfgMaxChgSoc" in coordinator.event_log[-1]["detail"]

    async def test_delta3_http_action_failure_warns_once_at_coordinator(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The HTTP client stays quiet; the action context owns the warning."""
        import logging

        import aiohttp

        from custom_components.ecoflow_energy.ecoflow.cloud_http import (
            EcoFlowHTTPQuota,
        )

        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA3_DEVICE
        )
        session = MagicMock()
        session.put = MagicMock(side_effect=aiohttp.ClientError("offline"))
        coordinator._http_client = EcoFlowHTTPQuota(
            session=session,
            access_key="ak",
            secret_key="sk",
            device_sn=MOCK_DELTA3_DEVICE["sn"],
            min_interval=0,
        )

        with (
            patch(
                "custom_components.ecoflow_energy.ecoflow.cloud_http.asyncio.sleep",
                new_callable=AsyncMock,
            ),
            caplog.at_level("DEBUG"),
        ):
            ok = await coordinator.async_send_delta3_set(
                {"params": {"cfgMaxChgSoc": 80}}
            )

        assert ok is False
        assert (
            len(
                [
                    record
                    for record in caplog.records
                    if record.levelno == logging.WARNING
                ]
            )
            == 1
        )
        assert not [
            record for record in caplog.records if record.levelno >= logging.ERROR
        ]

    async def test_delta3_http_action_1006_warns_once_at_coordinator(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        import logging

        from custom_components.ecoflow_energy.ecoflow.cloud_http import (
            EcoFlowHTTPQuota,
        )

        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA3_DEVICE
        )
        response = AsyncMock()
        response.ok = True
        response.json = AsyncMock(
            return_value={
                "code": "1006",
                "message": "device not linked",
            }
        )
        request_context = AsyncMock()
        request_context.__aenter__.return_value = response
        session = MagicMock()
        session.put = MagicMock(return_value=request_context)
        coordinator._http_client = EcoFlowHTTPQuota(
            session=session,
            access_key="ak",
            secret_key="sk",
            device_sn=MOCK_DELTA3_DEVICE["sn"],
            min_interval=0,
        )

        with caplog.at_level("DEBUG"):
            ok = await coordinator.async_send_delta3_set(
                {"params": {"cfgMaxChgSoc": 80}}
            )

        assert ok is False
        assert coordinator._http_client.last_error_code == "1006"
        assert (
            len(
                [
                    record
                    for record in caplog.records
                    if record.levelno == logging.WARNING
                ]
            )
            == 1
        )
        assert not [
            record for record in caplog.records if record.levelno >= logging.ERROR
        ]

    # --- _async_send_delta3_set_proto (app channel) ------------------------

    def _delta3_app_coordinator(self, hass: HomeAssistant) -> EcoFlowDeviceCoordinator:
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="EcoFlow Energy",
            data={
                CONF_AUTH_METHOD: AUTH_METHOD_APP,
                CONF_MODE: MODE_ENHANCED,
                CONF_EMAIL: "test@example.com",
                CONF_PASSWORD: "test_password",
                CONF_USER_ID: "user123",
                CONF_DEVICES: [MOCK_DELTA3_DEVICE],
            },
            unique_id="test@example.com",
        )
        entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(hass, entry, MOCK_DELTA3_DEVICE)
        coordinator._auth_method = AUTH_METHOD_APP
        return coordinator

    async def test_delta3_proto_set_not_connected_logs_fail(
        self,
        hass: HomeAssistant,
    ) -> None:
        """App-channel Delta 3 SET without MQTT returns False and logs fail."""
        coordinator = self._delta3_app_coordinator(hass)
        ok = await coordinator.async_send_delta3_set({"params": {"cfgMaxChgSoc": 80}})
        assert ok is False
        assert coordinator.event_log[-1]["type"] == "set_cmd_fail"

    async def test_delta3_proto_set_unsupported_control_logs_fail(
        self,
        hass: HomeAssistant,
    ) -> None:
        """An unmapped control produces no frame: False plus set_cmd_fail."""
        coordinator = self._delta3_app_coordinator(hass)
        mock_mqtt = MagicMock()
        mock_mqtt.is_connected.return_value = True
        coordinator._mqtt_client = mock_mqtt

        ok = await coordinator.async_send_delta3_set({"params": {"unknownControl": 1}})
        assert ok is False
        mock_mqtt.send_proto_set.assert_not_called()
        assert coordinator.event_log[-1]["type"] == "set_cmd_fail"
        assert "unknownControl" in coordinator.event_log[-1]["detail"]

    async def test_delta3_proto_set_send_failure_logs_fail(
        self,
        hass: HomeAssistant,
    ) -> None:
        """A built frame that fails to send returns False plus set_cmd_fail."""
        coordinator = self._delta3_app_coordinator(hass)
        mock_mqtt = MagicMock()
        mock_mqtt.is_connected.return_value = True
        mock_mqtt.send_proto_set.return_value = False
        coordinator._mqtt_client = mock_mqtt

        with patch(
            "custom_components.ecoflow_energy.ecoflow.delta3_commands."
            "build_proto_payload",
            return_value=b"\x0a\x01",
        ):
            ok = await coordinator.async_send_delta3_set(
                {"params": {"cfgMaxChgSoc": 80}}
            )
        assert ok is False
        mock_mqtt.send_proto_set.assert_called_once_with(b"\x0a\x01", wait=True)
        assert coordinator.event_log[-1]["type"] == "set_cmd_fail"


# ===========================================================================
# Shutdown
# ===========================================================================


class TestShutdown:
    async def test_shutdown_sets_flag(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
        mock_iot_api,
        mock_mqtt_client,
        mock_http_client,
    ) -> None:
        """Shutdown sets the _shutdown flag and disconnects MQTT."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        await coordinator.async_setup()
        assert coordinator._shutdown is False

        await coordinator.async_shutdown()
        assert coordinator._shutdown is True
        assert coordinator.mqtt_client is None

    async def test_shutdown_cancels_timers(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
        mock_mqtt_client,
        mock_enhanced_auth,
    ) -> None:
        """Shutdown cancels keepalive and stale check timers."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        await coordinator.async_setup()

        # Enhanced Mode should have scheduled timers
        assert coordinator._keepalive_unsub is not None
        assert coordinator._stale_check_unsub is not None

        await coordinator.async_shutdown()
        assert coordinator._keepalive_unsub is None
        assert coordinator._stale_check_unsub is None


# ===========================================================================
# Stale Detection (_check_stale)
# ===========================================================================


class TestStaleDetection:
    def _cleanup_stale_timer(self, coordinator):
        """Cancel the timer that _check_stale re-schedules."""
        if coordinator._stale_check_unsub is not None:
            coordinator._stale_check_unsub.cancel()
            coordinator._stale_check_unsub = None

    async def test_stale_activates_http_fallback(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """When MQTT is stale, HTTP fallback is activated."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        coordinator._http_client = MagicMock()  # simulate developer-auth with HTTP
        assert coordinator.update_interval is None

        now = 10_000.0
        with patch(
            "custom_components.ecoflow_energy.coordinator.time.monotonic",
            return_value=now,
        ):
            coordinator._last_mqtt_ts = now - STALE_THRESHOLD_S - 10
            coordinator._check_stale()

        assert coordinator.update_interval is not None
        assert coordinator.update_interval.total_seconds() == HTTP_FALLBACK_INTERVAL_S
        self._cleanup_stale_timer(coordinator)

    async def test_stale_recovery_disables_fallback(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """When MQTT recovers, HTTP fallback is disabled."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        coordinator._http_client = MagicMock()  # simulate developer-auth with HTTP
        coordinator.update_interval = timedelta(seconds=HTTP_FALLBACK_INTERVAL_S)
        coordinator._last_mqtt_ts = time.monotonic()

        coordinator._check_stale()

        assert coordinator.update_interval is None
        self._cleanup_stale_timer(coordinator)

    async def test_stale_no_mqtt_ts_is_infinite(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """When last_mqtt_ts is 0, age is infinite - triggers fallback."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        coordinator._http_client = MagicMock()  # simulate developer-auth with HTTP
        coordinator._last_mqtt_ts = 0.0

        coordinator._check_stale()

        assert coordinator.update_interval is not None
        self._cleanup_stale_timer(coordinator)

    async def test_stale_check_noop_when_shutdown(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """_check_stale is a no-op when shutdown flag is set."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        coordinator._shutdown = True
        coordinator._last_mqtt_ts = 0.0

        coordinator._check_stale()

        assert coordinator.update_interval is None
        # No timer scheduled when shutdown

    async def test_app_auth_smartplug_uses_relaxed_stale_threshold(
        self,
        hass: HomeAssistant,
    ) -> None:
        """Smart Plug app-auth uses a higher stale threshold than PowerOcean."""
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="EcoFlow Energy",
            data={
                CONF_AUTH_METHOD: AUTH_METHOD_APP,
                CONF_MODE: MODE_ENHANCED,
                CONF_EMAIL: "test@example.com",
                CONF_PASSWORD: "test_password",
                CONF_USER_ID: "user123",
                CONF_DEVICES: [MOCK_SMARTPLUG_DEVICE],
            },
            unique_id="test@example.com",
        )
        entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(hass, entry, MOCK_SMARTPLUG_DEVICE)

        assert coordinator._stale_threshold_s() == SMARTPLUG_STALE_THRESHOLD_S

    async def test_app_auth_smartplug_not_stale_at_default_threshold(
        self,
        hass: HomeAssistant,
    ) -> None:
        """Smart Plug is not marked unavailable at ~45s MQTT age."""
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="EcoFlow Energy",
            data={
                CONF_AUTH_METHOD: AUTH_METHOD_APP,
                CONF_MODE: MODE_ENHANCED,
                CONF_EMAIL: "test@example.com",
                CONF_PASSWORD: "test_password",
                CONF_USER_ID: "user123",
                CONF_DEVICES: [MOCK_SMARTPLUG_DEVICE],
            },
            unique_id="test@example.com",
        )
        entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(hass, entry, MOCK_SMARTPLUG_DEVICE)
        coordinator._mqtt_client = MagicMock()
        coordinator._mqtt_client.is_connected.return_value = True

        now = 10_000.0
        with patch(
            "custom_components.ecoflow_energy.coordinator.time.monotonic",
            return_value=now,
        ):
            coordinator._last_mqtt_ts = now - STALE_THRESHOLD_S - 10
            coordinator._check_stale()

        assert coordinator.device_available is True
        assert coordinator._last_stale_reconnect_ts == 0.0
        self._cleanup_stale_timer(coordinator)

    async def test_app_auth_stays_available_during_degraded(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """App-auth keeps device available during stale and degraded stages."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        coordinator._mqtt_client = MagicMock()
        coordinator._mqtt_client.is_connected.return_value = False
        coordinator._mqtt_client.try_reconnect.return_value = False
        coordinator._mqtt_client.reconnect_attempts = 0

        now = 10_000.0
        with patch(
            "custom_components.ecoflow_energy.coordinator.time.monotonic",
            return_value=now,
        ):
            # Data age between soft and hard threshold: degraded but available
            coordinator._last_mqtt_ts = now - SOFT_UNAVAILABLE_S - 10
            coordinator._check_stale()

        assert coordinator.device_available is True
        with patch(
            "custom_components.ecoflow_energy.coordinator.time.monotonic",
            return_value=now,
        ):
            assert coordinator.availability_stage == "degraded"
        self._cleanup_stale_timer(coordinator)

    async def test_app_auth_unavailable_after_hard_threshold(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """App-auth marks unavailable only after hard unavailable threshold (10 min).

        A sustained failure (reconnect attempts already pending) logs a WARNING.
        """
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        coordinator._mqtt_client = MagicMock()
        coordinator._mqtt_client.is_connected.return_value = False
        coordinator._mqtt_client.try_reconnect.return_value = False
        # Sustained failure: reconnects already being attempted -> WARNING
        coordinator._mqtt_client.reconnect_attempts = 5

        now = 10_000.0
        with patch(
            "custom_components.ecoflow_energy.coordinator.time.monotonic",
            return_value=now,
        ):
            # Data age beyond hard threshold
            coordinator._last_mqtt_ts = now - HARD_UNAVAILABLE_S - 5
            with caplog.at_level("WARNING"):
                coordinator._check_stale()

            assert coordinator.device_available is False
            assert coordinator.availability_stage == "unavailable"
        assert "became unavailable" in caplog.text
        assert "reconnect_attempts=5" in caplog.text
        # PLAN-124: the line fires at the moment an owner is most likely to
        # copy the log into an issue - it must carry the tag, not the full
        # sixteen-character serial.
        record = next(
            r for r in caplog.records if "became unavailable" in r.getMessage()
        )
        assert "HW52-ae8f" in record.getMessage()
        assert MOCK_POWEROCEAN_DEVICE["sn"] not in record.getMessage()
        self._cleanup_stale_timer(coordinator)

    async def test_app_auth_transient_unavailable_logs_info_not_warning(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A transient interruption (no pending reconnects) must not WARN.

        Reproduces a device that connected but has not pushed a frame yet
        (age is infinite, reconnect_attempts=0). Marking it unavailable is a
        normal graduated-availability transition and must stay at INFO so the
        HA log stays free of WARNING noise (zero-noise-logging policy).
        """
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        coordinator._mqtt_client = MagicMock()
        coordinator._mqtt_client.is_connected.return_value = True
        coordinator._mqtt_client.reconnect_attempts = 0

        now = 10_000.0
        with patch(
            "custom_components.ecoflow_energy.coordinator.time.monotonic",
            return_value=now,
        ):
            # Never received data -> age is infinite, past the hard threshold
            coordinator._last_mqtt_ts = 0.0
            with caplog.at_level("INFO"):
                coordinator._check_stale()

            assert coordinator.device_available is False
            assert coordinator.availability_stage == "unavailable"

        assert "became unavailable" in caplog.text
        assert "no data since connect" in caplog.text
        # The transition must not be logged at WARNING or above
        assert not [
            r
            for r in caplog.records
            if r.levelname in ("WARNING", "ERROR", "CRITICAL")
            and "became unavailable" in r.getMessage()
        ]
        self._cleanup_stale_timer(coordinator)

    async def test_availability_stage_transitions(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Availability stage progresses through healthy -> stale -> degraded ->
        unavailable."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        coordinator._mqtt_client = MagicMock()
        coordinator._mqtt_client.is_connected.return_value = True

        now = 1_000.0
        with patch(
            "custom_components.ecoflow_energy.coordinator.time.monotonic",
            return_value=now,
        ):
            # Healthy: fresh data
            coordinator._last_mqtt_ts = now - 10
            assert coordinator.availability_stage == "healthy"

            # Stale: past stale threshold but before soft unavailable
            coordinator._last_mqtt_ts = now - STALE_THRESHOLD_S - 10
            assert coordinator.availability_stage == "stale"

            # Degraded: past soft unavailable but before hard
            coordinator._last_mqtt_ts = now - SOFT_UNAVAILABLE_S - 10
            assert coordinator.availability_stage == "degraded"

            # Unavailable: past hard threshold
            coordinator._last_mqtt_ts = now - HARD_UNAVAILABLE_S - 10
            assert coordinator.availability_stage == "unavailable"

    async def test_powerocean_survives_600s_gap(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """PowerOcean stays available during a 600s stream gap (observed real
        behavior)."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        coordinator._mqtt_client = MagicMock()
        coordinator._mqtt_client.is_connected.return_value = True
        coordinator._mqtt_client.force_reconnect.return_value = None
        coordinator._mqtt_client.reconnect_attempts = 0

        now = 10_000.0
        with patch(
            "custom_components.ecoflow_energy.coordinator.time.monotonic",
            return_value=now,
        ):
            # 590s gap: between SOFT_UNAVAILABLE (300s) and HARD_UNAVAILABLE (600s)
            coordinator._last_mqtt_ts = now - 590
            coordinator._check_stale()

        assert coordinator.device_available is True
        # Check stage with the same mocked time
        with patch(
            "custom_components.ecoflow_energy.coordinator.time.monotonic",
            return_value=now,
        ):
            assert coordinator.availability_stage == "degraded"
        self._cleanup_stale_timer(coordinator)

    async def test_stale_connected_forces_reconnect(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Connected-but-stale app-auth sessions trigger a forced reconnect.

        Only after the cheap remedy (re-sending the post-connect requests)
        has been tried and the device stayed silent.
        """
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        mock_mqtt = MagicMock()
        mock_mqtt.is_connected.return_value = True
        mock_mqtt.force_reconnect.return_value = True
        mock_mqtt.reconnect_attempts = 0
        coordinator._mqtt_client = mock_mqtt
        coordinator._last_mqtt_ts = 1000.0
        coordinator._last_stale_reconnect_ts = 0.0
        now = 1000.0 + STALE_THRESHOLD_S + 5
        clock = patch(
            "custom_components.ecoflow_energy.coordinator.availability.time.monotonic",
            return_value=now,
        )

        # First stale check: re-activation only, session stays up.
        with clock:
            coordinator._check_stale()
        self._cleanup_stale_timer(coordinator)
        await hass.async_block_till_done()

        mock_mqtt.resend_initial_requests.assert_called_once()
        mock_mqtt.force_reconnect.assert_not_called()
        assert coordinator._last_stale_reconnect_ts == now

        # Still silent one stale interval later: escalate to reconnect.
        coordinator._last_stale_reconnect_ts = 0.0
        with clock:
            coordinator._check_stale()
        self._cleanup_stale_timer(coordinator)
        await hass.async_block_till_done()

        mock_mqtt.force_reconnect.assert_called_once()
        # The next silence starts with the cheap remedy again.
        assert coordinator._stale_reactivate_tried is False
        self._cleanup_stale_timer(coordinator)

    async def test_stale_recovery_resets_escalation(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Recovered data flow resets the escalation state."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        mock_mqtt = MagicMock()
        mock_mqtt.is_connected.return_value = True
        coordinator._mqtt_client = mock_mqtt
        coordinator._stale_reactivate_tried = True
        coordinator._last_mqtt_ts = 1000.0

        with patch(
            "custom_components.ecoflow_energy.coordinator.availability.time.monotonic",
            return_value=1000.0 + 1.0,
        ):
            coordinator._check_stale()

        assert coordinator._stale_reactivate_tried is False
        mock_mqtt.force_reconnect.assert_not_called()
        self._cleanup_stale_timer(coordinator)

    async def test_stale_triggers_reconnect(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Stale check triggers MQTT reconnect when disconnected."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        # Don't call async_setup - just set up a mock MQTT client directly
        mock_mqtt = MagicMock()
        mock_mqtt.is_connected.return_value = False
        mock_mqtt.try_reconnect.return_value = False
        coordinator._mqtt_client = mock_mqtt

        now = 10_000.0
        with patch(
            "custom_components.ecoflow_energy.coordinator.time.monotonic",
            return_value=now,
        ):
            coordinator._last_mqtt_ts = now - STALE_THRESHOLD_S - 10
            coordinator._check_stale()
        self._cleanup_stale_timer(coordinator)
        await hass.async_block_till_done()

        mock_mqtt.try_reconnect.assert_called_once()

    async def test_stale_check_reschedules_with_health_interval(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Stale check timer runs on health interval, not stale threshold."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )

        with patch.object(coordinator.hass.loop, "call_later") as mock_call_later:
            coordinator._schedule_stale_check()

        mock_call_later.assert_called_once()
        scheduled_delay = mock_call_later.call_args.args[0]
        assert scheduled_delay == min(STALE_THRESHOLD_S, MQTT_HEALTH_CHECK_INTERVAL_S)

    async def test_app_auth_recovery_marks_device_available(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """App-auth: fresh data after an outage flips the device back to available."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        coordinator._mqtt_client = MagicMock()
        coordinator._mqtt_client.is_connected.return_value = True
        coordinator._device_available = False
        coordinator._last_stale_reconnect_ts = 900.0
        coordinator._last_mqtt_ts = 1000.0

        with patch(
            "custom_components.ecoflow_energy.coordinator.time.monotonic",
            return_value=1005.0,  # data age 5s, well within stale threshold
        ):
            coordinator._check_stale()

        assert coordinator._device_available is True
        assert coordinator._last_stale_reconnect_ts == 0.0
        log = coordinator.event_log
        assert log[-1]["type"] == "stale_recovered"
        assert log[-1]["detail"] == "device_available"
        self._cleanup_stale_timer(coordinator)

    async def test_stale_unavailable_transition_notifies_listeners(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Going unavailable pushes an update to entities without new data."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        coordinator._mqtt_client = MagicMock()
        coordinator._mqtt_client.is_connected.return_value = False
        coordinator._mqtt_client.try_reconnect.return_value = False
        coordinator._mqtt_client.reconnect_attempts = 0

        now = 10_000.0
        with (
            patch(
                "custom_components.ecoflow_energy.coordinator.time.monotonic",
                return_value=now,
            ),
            patch.object(coordinator, "async_update_listeners") as mock_notify,
        ):
            coordinator._last_mqtt_ts = now - HARD_UNAVAILABLE_S - 5
            coordinator._check_stale()

        assert coordinator._device_available is False
        mock_notify.assert_called_once()
        self._cleanup_stale_timer(coordinator)

    async def test_stale_recovery_transition_notifies_listeners(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Recovery from unavailable pushes an update to entities."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        coordinator._mqtt_client = MagicMock()
        coordinator._mqtt_client.is_connected.return_value = True
        coordinator._device_available = False
        coordinator._last_mqtt_ts = 1000.0

        with (
            patch(
                "custom_components.ecoflow_energy.coordinator.time.monotonic",
                return_value=1005.0,
            ),
            patch.object(coordinator, "async_update_listeners") as mock_notify,
        ):
            coordinator._check_stale()

        assert coordinator._device_available is True
        mock_notify.assert_called_once()
        self._cleanup_stale_timer(coordinator)


# ===========================================================================
# Keepalive (_send_keepalive)
# ===========================================================================


class TestKeepalive:
    async def test_send_keepalive_when_connected(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Keepalive sends EnergyStreamSwitch when MQTT is connected."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        # Set up mock MQTT client directly (no async_setup → no lingering timers)
        mock_mqtt = MagicMock()
        mock_mqtt.is_connected.return_value = True
        coordinator._mqtt_client = mock_mqtt

        coordinator._send_keepalive()

        # Should reschedule
        assert coordinator._keepalive_unsub is not None
        # Cleanup
        coordinator._keepalive_unsub.cancel()
        coordinator._keepalive_unsub = None

    async def test_send_keepalive_noop_when_shutdown(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Keepalive is a no-op when shutdown flag is set."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        coordinator._shutdown = True
        coordinator._send_keepalive()
        # Should not crash, no rescheduling after shutdown return

    async def test_send_keepalive_skips_when_disconnected(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Keepalive skips the send when MQTT is disconnected, but reschedules."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        mock_mqtt = MagicMock()
        mock_mqtt.is_connected.return_value = False
        coordinator._mqtt_client = mock_mqtt

        with patch.object(hass, "async_add_executor_job") as mock_exec:
            coordinator._send_keepalive()
            mock_exec.assert_not_called()

        assert coordinator._keepalive_unsub is not None
        coordinator._keepalive_unsub.cancel()
        coordinator._keepalive_unsub = None


# ===========================================================================
# Enhanced Mode Setup
# ===========================================================================


class TestEnhancedSetup:
    async def test_enhanced_setup_creates_wss_client(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
        mock_mqtt_client,
        mock_enhanced_auth,
    ) -> None:
        """App-auth setup creates WSS MQTT client and schedules timers."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        await coordinator.async_setup()

        assert coordinator.mqtt_client is not None
        assert coordinator._keepalive_unsub is not None
        assert coordinator._stale_check_unsub is not None
        # App-auth has no HTTP client
        assert coordinator._http_client is None
        # Cleanup
        await coordinator.async_shutdown()

    async def test_enhanced_setup_uses_the_broker_from_the_credentials(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
        mock_mqtt_client,
    ) -> None:
        """Accounts outside the default region get their own broker (#184).

        Connecting to the built-in host with credentials issued elsewhere
        fails without a CONNACK, which reads exactly like a device with
        nothing to say.
        """
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        with (
            patch(
                "custom_components.ecoflow_energy.ecoflow.app_api.AppApiClient",
            ) as cls,
            patch(
                "custom_components.ecoflow_energy.coordinator.setup.EcoFlowMQTTClient",
            ) as client_cls,
        ):
            instance = cls.return_value
            instance.login = AsyncMock(return_value=True)
            instance.user_id = "user123"
            instance.get_mqtt_credentials = AsyncMock(
                return_value={
                    "userName": "acc",
                    "password": "pw",
                    "url": "mqtt-a.ecoflow.com",
                    "port": 8085,
                    "path": "/mqtt-us",
                }
            )

            await coordinator.async_setup()

        kwargs = client_cls.call_args.kwargs
        assert kwargs["mqtt_host"] == "mqtt-a.ecoflow.com"
        assert kwargs["mqtt_port"] == 8085
        assert kwargs["wss_path"] == "/mqtt-us"

        await coordinator.async_shutdown()

    async def test_developer_setup_uses_the_broker_from_the_credentials(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
        mock_mqtt_client,
        mock_http_client,
    ) -> None:
        """Standard Mode reads the same field, on its own transport (#184).

        The developer API answers with ``protocol: mqtts``, so this is also
        the case that proves the transport is never taken from the
        response: no websocket path is passed at all.
        """
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        with (
            patch(
                "custom_components.ecoflow_energy.coordinator.setup.IoTApiClient",
            ) as api_cls,
            patch(
                "custom_components.ecoflow_energy.coordinator.setup.EcoFlowMQTTClient",
            ) as client_cls,
        ):
            api_cls.return_value.get_mqtt_credentials = AsyncMock(
                return_value={
                    "certificateAccount": "acc",
                    "certificatePassword": "pw",
                    "url": "mqtt-a.ecoflow.com",
                    "port": "1884",
                    "protocol": "mqtts",
                }
            )
            await coordinator.async_setup()

        kwargs = client_cls.call_args.kwargs
        assert kwargs["mqtt_host"] == "mqtt-a.ecoflow.com"
        assert kwargs["mqtt_port"] == 1884
        assert kwargs["wss_mode"] is False
        assert "wss_path" not in kwargs

        await coordinator.async_shutdown()

    async def test_enhanced_setup_credential_failure(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
        mock_mqtt_client,
    ) -> None:
        """App-auth setup handles MQTT credential fetch failure gracefully."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        with patch(
            "custom_components.ecoflow_energy.ecoflow.app_api.AppApiClient",
        ) as cls:
            instance = cls.return_value
            instance.login = AsyncMock(return_value=True)
            instance.user_id = "user123"
            instance.get_mqtt_credentials = AsyncMock(return_value=None)
            instance.unreachable = False

            await coordinator.async_setup()

        # MQTT client should NOT be created on failure
        assert coordinator.mqtt_client is None


# ===========================================================================
# Apply Data (_apply_data)
# ===========================================================================


class TestApplyData:
    async def test_apply_data_updates_device_data(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """_apply_data updates device_data and last_mqtt_ts."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        before = time.monotonic()
        coordinator._apply_data({"solar_w": 3000, "soc_pct": 85})
        after = time.monotonic()

        assert coordinator.device_data["solar_w"] == 3000
        assert coordinator.device_data["soc_pct"] == 85
        assert before <= coordinator.last_mqtt_ts <= after

    async def test_apply_data_resets_http_failure_counter(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """MQTT data resets both HTTP counters (#2, #437).

        The failure count drives availability, the refusal count the
        credentials prompt; data arriving over MQTT settles both.
        """
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        # Simulate 4 consecutive HTTP failures, all of them refusals
        coordinator._consecutive_http_failures = 4
        coordinator._consecutive_http_refusals = 4
        coordinator._device_available = False

        # MQTT data arrives - proves credentials are valid
        coordinator._apply_data({"soc": 85})

        assert coordinator._consecutive_http_failures == 0
        assert coordinator._consecutive_http_refusals == 0
        assert coordinator._device_available is True

    async def test_apply_data_merges(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """_apply_data merges new data with existing."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        coordinator._apply_data({"solar_w": 3000})
        coordinator._apply_data({"soc_pct": 85})

        # Core keys must be present; energy integration may add extra keys
        assert coordinator.device_data["solar_w"] == 3000
        assert coordinator.device_data["soc_pct"] == 85

    async def test_apply_data_integrates_energy(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """F-005: _apply_data calls _integrate_energy for PowerOcean."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        assert coordinator._energy_integrator is not None

        # Explicitly load state (normally done in async_setup via executor)
        coordinator._energy_integrator.load_state()

        # First call: sets baseline (no energy yet)
        coordinator._apply_data({"solar_w": 3000, "home_w": 1500})
        # Backdate the integrator's internal timestamp to simulate elapsed time
        # (same pattern as tests/test_energy_integrator.py - manipulate _state directly)
        for metric in ("solar_energy_kwh", "home_energy_kwh"):
            if metric in coordinator._energy_integrator._state:
                total, _ts, power = coordinator._energy_integrator._state[metric]
                coordinator._energy_integrator._state[metric] = (
                    total,
                    time.monotonic() - 30,
                    power,
                )
        coordinator._apply_data({"solar_w": 3000, "home_w": 1500})

        # Energy keys should now exist in device_data
        assert "solar_energy_kwh" in coordinator.device_data
        # The rounded value (3 decimals) may be 0.000 for short intervals,
        # so check the raw integrator total which has full precision
        raw_total = coordinator._energy_integrator.get_total("solar_energy_kwh")
        assert raw_total is not None and raw_total > 0

    async def test_apply_data_restores_stored_total_over_a_rejected_reading(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """A candidate-triggering device total does not reach the sensor (ADR-010).

        The integrator already holds 2603 kWh. A reading at the uint32 wire
        maximum (in kWh, after the parser's /1000) is far beyond tolerance,
        so it becomes an unconfirmed candidate rather than the new total -
        and the sensor must show the last good value, not the raw reading
        that state_apply.py used to write straight into _device_data.
        """
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        coordinator._energy_integrator._state["batt_charge_energy_kwh"] = (
            2603.0,
            time.monotonic(),
            0.0,
        )

        coordinator._apply_data({"batt_charge_energy_kwh": 4_294_967.295})

        assert coordinator.device_data["batt_charge_energy_kwh"] == 2603.0

    async def test_apply_data_lets_a_device_correction_reach_set_total(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """A poisoned _device_data value must not block a real device reading.

        Before the _enforce_monotonic exemption, a lower reading was deleted
        from `parsed` before the integrator ever saw it, so a poisoned
        display value could never be corrected. With the exemption, the
        first device reading is a brand-new metric for the integrator (it
        was never told about the 4,000,000 poison) and is accepted at once;
        the second, a small step, is accepted immediately too.
        """
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        coordinator._device_data["batt_charge_energy_kwh"] = 4_000_000.0

        coordinator._apply_data({"batt_charge_energy_kwh": 2603.0})
        coordinator._apply_data({"batt_charge_energy_kwh": 2603.4})

        assert coordinator.device_data["batt_charge_energy_kwh"] == 2603.4

    async def test_apply_data_derives_battery_state_charging(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Battery state: avg batt_w > 150W over the window -> charging."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        _feed_samples(coordinator, [900.0] * 10)
        assert coordinator.device_data["batt_charge_discharge_state"] == "charging"

    async def test_apply_data_derives_battery_state_discharging(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Battery state: avg batt_w < -150W over the window -> discharging."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        _feed_samples(coordinator, [-1500.0] * 10)
        assert coordinator.device_data["batt_charge_discharge_state"] == "discharging"

    async def test_apply_data_derives_battery_state_standby(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Battery state: |avg batt_w| < 50W over the window -> standby."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        _feed_samples(
            coordinator, [10.0, -5.0, 20.0, 0.0, 15.0, -10.0, 5.0, 30.0, -15.0, 25.0]
        )
        assert coordinator.device_data["batt_charge_discharge_state"] == "standby"

    async def test_apply_data_needs_min_samples_before_deriving(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Fewer than BATT_MIN_SAMPLES samples -> no derivation."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        _feed_samples(coordinator, [900.0] * 5)  # below min
        assert coordinator.device_data.get("batt_charge_discharge_state") is None

    async def test_apply_data_short_spike_does_not_flip(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """A brief high-power spike does not flip state when averaged over the window.

        Prod scenario 2026-04-20 06:51: batt_w peaked at 1180W for ~15s then
        crashed to 10W. The old logic treated those 3 consecutive high samples
        as a confirmed charging state. The rolling average treats the peak as
        a minor contribution and keeps the dominant standby state.
        """
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        # Establish standby with 60 samples (3 min at 3s dt)
        _feed_samples(coordinator, [10.0] * 60)
        assert coordinator.device_data["batt_charge_discharge_state"] == "standby"
        # Brief 5-sample (15s) spike at 1200W - avg stays around 105W, still standby
        _feed_samples(coordinator, [1200.0] * 5, start_ts=1000.0 + 60 * 3.0)
        # Avg over trailing 3 min window: mostly 10W with a handful of 1200W -> ~100W
        # That's deadband, so state holds at standby.
        assert coordinator.device_data["batt_charge_discharge_state"] == "standby"

    async def test_apply_data_min_hold_time_blocks_rapid_flip(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """After a transition, next transition requires BATT_MIN_HOLD_S elapsed."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        # Bootstrap to charging
        _feed_samples(coordinator, [900.0] * 10)
        assert coordinator.device_data["batt_charge_discharge_state"] == "charging"
        # Rapid swing to strongly-discharging samples within the hold window
        # (dt=3s, 10 samples = 30s total, still < 120s hold)
        _feed_samples(coordinator, [-900.0] * 10, start_ts=1000.0 + 10 * 3.0)
        assert coordinator.device_data["batt_charge_discharge_state"] == "charging"

    async def test_apply_data_ems_raw_state_does_not_overwrite_derived(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """EMS bp_chg_dsg_sta must not leak into device_data (#50)."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        # Bootstrap to standby
        _feed_samples(coordinator, [0.0] * 10)
        assert coordinator.device_data["batt_charge_discharge_state"] == "standby"

        # Simulate EMS injecting "discharging" raw value - must be stripped
        with patch(
            "custom_components.ecoflow_energy.coordinator.time.monotonic",
            return_value=2000.0,
        ):
            coordinator._apply_data(
                {
                    "batt_w": 0.0,
                    "batt_charge_discharge_state": "discharging",
                }
            )
        assert coordinator.device_data["batt_charge_discharge_state"] == "standby"

    async def test_apply_data_ems_raw_state_stripped_from_device_data(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """EMS raw field without power data must not appear in device_data."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        coordinator._apply_data({"batt_charge_discharge_state": "discharging"})
        assert coordinator.device_data.get("batt_charge_discharge_state") is None

    async def test_apply_data_batt_w_preferred_over_split_fields(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """When batt_w is present, it is the source of truth."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        with patch(
            "custom_components.ecoflow_energy.coordinator.time.monotonic"
        ) as mock_mono:
            for i in range(10):
                mock_mono.return_value = 1000.0 + i * 3.0
                coordinator._apply_data(
                    {
                        "batt_w": -500.0,
                        "batt_charge_power_w": 0.0,
                        "batt_discharge_power_w": 0.0,
                    }
                )
        assert coordinator.device_data["batt_charge_discharge_state"] == "discharging"

    async def test_apply_data_split_fields_fallback_when_no_batt_w(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """HTTP-only paths without batt_w still work via split fields."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        with patch(
            "custom_components.ecoflow_energy.coordinator.time.monotonic"
        ) as mock_mono:
            for i in range(10):
                mock_mono.return_value = 1000.0 + i * 3.0
                coordinator._apply_data(
                    {
                        "batt_charge_power_w": 800.0,
                        "batt_discharge_power_w": 0.0,
                    }
                )
        assert coordinator.device_data["batt_charge_discharge_state"] == "charging"

    async def test_apply_data_prod_timeline_few_flips(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Replay of real PowerOcean batt_w timeline (2026-04-20 06:45-07:00 UTC).

        The old beta.16 logic produced 8 flips over this 15-min window.
        With rolling-average derivation the count drops to at most 3 transitions,
        reflecting the real morning dynamic (charging -> standby/light discharge
        -> charging again) rather than every momentary swing.
        """
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        transitions: list[str] = []

        def _record() -> None:
            s = coordinator.device_data.get("batt_charge_discharge_state")
            if s and (not transitions or transitions[-1] != s):
                transitions.append(s)

        with patch(
            "custom_components.ecoflow_energy.coordinator.time.monotonic"
        ) as mock_mono:
            for ts_offset, batt_w in _PROD_TIMELINE_2026_04_20:
                mock_mono.return_value = 1000.0 + ts_offset
                coordinator._apply_data({"batt_w": float(batt_w)})
                _record()

        # At most 3 distinct state phases over 15 minutes (generous upper bound).
        # Old logic produced 8+ in the same window.
        assert len(transitions) <= 3, f"Expected <=3 transitions, got: {transitions}"
        assert transitions  # must have derived at least one state

    # -------------------------------------------------------------------
    # Confirmation-time gate (#50): a diverging candidate must persist
    # BATT_CONFIRM_S before the state commits. Synthetic sequences modeled
    # on real Prod flip classes (dawn oscillation, cloud swing, load
    # cycling) with relative times and rounded values.
    # -------------------------------------------------------------------

    async def test_battery_confirm_dawn_oscillation_no_flip(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Dawn pattern: batt_w oscillates within +-150W around zero for
        several minutes. No candidate persists BATT_CONFIRM_S, so the
        state never leaves discharging."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        points: list[tuple[float, float]] = []
        # Bootstrap: steady discharge (first derived state commits)
        points += [(i * 10.0, -300.0) for i in range(15)]  # t=0..140
        # Oscillation around zero for ~500s (< BATT_CONFIRM_S)
        for i in range(50):  # t=150..640
            points.append((150.0 + i * 10.0, 140.0 if i % 2 == 0 else -140.0))
        # Back to steady discharge (candidate dropped via derived == prev)
        points += [(650.0 + i * 10.0, -300.0) for i in range(12)]  # t=650..760
        states = _feed_timeline(coordinator, points)
        assert states == ["discharging"], f"Unexpected flips: {states}"

    async def test_battery_confirm_cloud_swing_no_flip(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Cloud pattern: a multi-kW swing from discharge to charge that
        lasts under BATT_CONFIRM_S does not commit a transition."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        points: list[tuple[float, float]] = []
        points += [(i * 10.0, -400.0) for i in range(15)]  # t=0..140
        # Ramp -400W -> +1700W over 300s, then hold +1700W for ~180s
        for i in range(30):  # t=150..440
            points.append((150.0 + i * 10.0, -400.0 + (i + 1) * 70.0))
        points += [(460.0 + i * 10.0, 1700.0) for i in range(19)]  # t=460..640
        states = _feed_timeline(coordinator, points)
        assert states == ["discharging"], f"Unexpected flips: {states}"

    async def test_battery_confirm_load_cycling_no_flip(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Load-cycling pattern: a ~90s -1700W appliance burst inside a
        charging phase does not flip the state."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        points: list[tuple[float, float]] = []
        points += [(i * 10.0, 1000.0) for i in range(15)]  # t=0..140
        points += [(150.0 + i * 10.0, -1700.0) for i in range(10)]  # t=150..240
        points += [(250.0 + i * 10.0, 600.0) for i in range(26)]  # t=250..500
        states = _feed_timeline(coordinator, points)
        assert states == ["charging"], f"Unexpected flips: {states}"

    async def test_battery_confirm_sustained_change_commits(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """A sustained regime change commits after BATT_CONFIRM_S and is
        not swallowed."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        points: list[tuple[float, float]] = []
        points += [(i * 10.0, 900.0) for i in range(15)]  # t=0..140
        points += [(150.0 + i * 10.0, -900.0) for i in range(67)]  # t=150..810
        _feed_timeline(coordinator, points)
        # Candidate registered at ~t=220 (first avg < -150 past hold);
        # 600s not yet elapsed at t=810 -> still charging.
        assert coordinator.device_data["batt_charge_discharge_state"] == "charging"
        # One more sample past the confirmation window -> commit.
        _feed_timeline(coordinator, [(0.0, -900.0)], start_ts=1000.0 + 830.0)
        assert coordinator.device_data["batt_charge_discharge_state"] == "discharging"

    async def test_battery_confirm_deadband_does_not_reset_timer(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """noreset semantics: while a candidate is pending, a dip of the
        average into the deadband keeps the confirmation timer running.
        The commit happens BATT_CONFIRM_S after the candidate first
        appeared, not after the deadband excursion."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        points: list[tuple[float, float]] = []
        points += [(i * 10.0, 0.0) for i in range(15)]  # t=0..140 standby
        points += [(150.0 + i * 10.0, 900.0) for i in range(7)]  # t=150..210 candidate
        # Deadband excursion: window average settles at 100W (50..150)
        points += [(220.0 + i * 10.0, 100.0) for i in range(13)]  # t=220..340
        # Candidate band again until just before the 600s confirmation
        points += [(350.0 + i * 10.0, 900.0) for i in range(46)]  # t=350..800
        _feed_timeline(coordinator, points)
        # Pending since ~t=210; at t=800 confirmation not yet elapsed.
        assert coordinator.device_data["batt_charge_discharge_state"] == "standby"
        # t=820 -> more than 600s since the candidate appeared -> commit,
        # proving the deadband excursion did not restart the timer.
        _feed_timeline(coordinator, [(0.0, 900.0)], start_ts=1000.0 + 820.0)
        assert coordinator.device_data["batt_charge_discharge_state"] == "charging"

    async def test_battery_confirm_return_to_prev_drops_pending(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Returning to the previous state's band drops the pending
        candidate; a later candidate starts a fresh confirmation timer."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        points: list[tuple[float, float]] = []
        points += [(i * 10.0, 0.0) for i in range(15)]  # t=0..140 standby
        points += [(150.0 + i * 10.0, 900.0) for i in range(16)]  # t=150..300 candidate
        points += [
            (310.0 + i * 10.0, 0.0) for i in range(16)
        ]  # t=310..460 back to standby
        _feed_timeline(coordinator, points)
        assert coordinator._batt_pending_state is None
        # Fresh candidate from t=470; old timer (started ~t=210) would
        # have committed at ~t=810 - the state must still be standby well
        # past that point.
        points_d = [(470.0 + i * 10.0, 900.0) for i in range(60)]  # t=470..1060
        _feed_timeline(coordinator, points_d)
        assert coordinator.device_data["batt_charge_discharge_state"] == "standby"
        # The fresh timer commits ~600s after the new candidate appeared.
        points_e = [(1070.0 + i * 10.0, 900.0) for i in range(9)]  # t=1070..1150
        _feed_timeline(coordinator, points_e)
        assert coordinator.device_data["batt_charge_discharge_state"] == "charging"

    async def test_battery_confirm_first_state_commits_immediately(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """First derived state (no previous state) commits without
        confirmation delay."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        _feed_samples(coordinator, [-900.0] * 10)
        assert coordinator.device_data["batt_charge_discharge_state"] == "discharging"
        assert coordinator._batt_pending_state is None

    async def test_battery_confirm_hold_gate_still_active(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Within BATT_MIN_HOLD_S after a confirmed commit, no new
        transition starts - the hold gate blocks even candidate
        registration."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        points: list[tuple[float, float]] = []
        points += [(i * 10.0, 900.0) for i in range(15)]  # t=0..140 charging
        points += [
            (150.0 + i * 10.0, -900.0) for i in range(69)
        ]  # t=150..830 confirm+commit
        _feed_timeline(coordinator, points)
        assert coordinator.device_data["batt_charge_discharge_state"] == "discharging"
        # Strong opposite swing right after the commit (t=840..930, within
        # the 120s hold window) -> blocked, and no pending timer starts.
        swing = [(840.0 + i * 10.0, 900.0) for i in range(10)]  # t=840..930
        _feed_timeline(coordinator, swing)
        assert coordinator.device_data["batt_charge_discharge_state"] == "discharging"
        assert coordinator._batt_pending_state is None

    async def test_integrate_energy_prefers_api_total(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """An API-provided energy total is stored via set_total, not integrated."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        coordinator._energy_integrator = MagicMock()
        coordinator._energy_integrator.integrate.return_value = None

        coordinator._integrate_energy({"batt_charge_energy_kwh": 12.5})

        coordinator._energy_integrator.set_total.assert_called_once_with(
            "batt_charge_energy_kwh",
            12.5,
        )

    async def test_first_reading_after_state_loss_publishes_nothing(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """A lost energy state file must not publish a fabricated zero.

        The first reading for a metric only seeds the integrator, it produces
        no total. Publishing 0.0 for it lands on a total_increasing sensor
        whose restored total Home Assistant still holds, which reads as a
        meter reset: the restored value is then counted a second time when the
        next reading brings it back, so the long-term statistics end up at
        exactly twice the real energy.
        """
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )

        clock = (
            "custom_components.ecoflow_energy.ecoflow.energy_integrator.time.monotonic"
        )
        reading = {"solar_w": 3000.0, "batt_charge_power_w": 2000.0}

        with patch(clock, return_value=1000.0):
            coordinator._integrate_energy(dict(reading))

        # Riemann path and the device-total fallback path alike.
        assert "solar_energy_kwh" not in coordinator.device_data
        assert "batt_charge_energy_kwh" not in coordinator.device_data

        # The second reading has a reference point and does publish.
        with patch(clock, return_value=1030.0):
            coordinator._integrate_energy(dict(reading))

        assert coordinator.device_data["solar_energy_kwh"] > 0
        assert coordinator.device_data["batt_charge_energy_kwh"] > 0

    async def test_device_total_keeps_integration_off_the_seed_path(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """A device-reported total seeds the integrator with its own value.

        This is why the fabricated zero cannot occur on the device-total
        branch: set_total stores the reported total, so a device that later
        stops sending it switches to integration with a reference point
        already in place and never reaches the seeding branch.
        """
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )

        clock = (
            "custom_components.ecoflow_energy.ecoflow.energy_integrator.time.monotonic"
        )

        with patch(clock, return_value=1000.0):
            coordinator._integrate_energy({"batt_charge_energy_kwh": 6.0})

        state = coordinator._energy_integrator._state["batt_charge_energy_kwh"]
        assert state[0] == 6.0

        # The device stops reporting the total: integration continues from it.
        with patch(clock, return_value=1030.0):
            coordinator._integrate_energy({"batt_charge_power_w": 2000.0})

        assert coordinator.device_data["batt_charge_energy_kwh"] >= 6.0


# ===========================================================================
# Protobuf Key Remapping (_remap_proto_keys) - F-001
# ===========================================================================


class TestProtoKeyRemapping:
    async def test_remap_energy_stream_keys(
        self,
    ) -> None:
        """Protobuf keys are remapped to sensor keys."""
        raw = {
            "solar": 3200,
            "home_direct": 1500,
            "batt_pb": -800,
            "grid_raw_f2": 200,
            "soc": 72.0,
        }
        result = remap_proto_keys(raw)

        assert result["solar_w"] == 3200
        assert result["home_w"] == 1500
        assert result["batt_w"] == -800
        assert result["grid_w"] == 200
        assert result["soc_pct"] == 72.0

    async def test_remap_derives_grid_import_export(
        self,
    ) -> None:
        """Grid import/export splits are computed from grid_w."""
        # Positive grid_w = import
        result = remap_proto_keys({"grid_raw_f2": 500})
        assert result["grid_import_power_w"] == 500
        assert result["grid_export_power_w"] == 0.0

        # Negative grid_w = export
        result = remap_proto_keys({"grid_raw_f2": -300})
        assert result["grid_import_power_w"] == 0.0
        assert result["grid_export_power_w"] == 300

    async def test_remap_derives_batt_charge_discharge(
        self,
    ) -> None:
        """Battery charge/discharge splits are computed from batt_w."""
        # Positive batt_w = charging
        result = remap_proto_keys({"batt_pb": 1200})
        assert result["batt_charge_power_w"] == 1200
        assert result["batt_discharge_power_w"] == 0.0

        # Negative batt_w = discharging
        result = remap_proto_keys({"batt_pb": -900})
        assert result["batt_charge_power_w"] == 0.0
        assert result["batt_discharge_power_w"] == 900

    async def test_remap_preserves_unknown_keys(
        self,
    ) -> None:
        """Keys not in the mapping are passed through unchanged."""
        result = remap_proto_keys({"solar": 100, "some_new_field": 42})
        assert result["solar_w"] == 100
        assert result["some_new_field"] == 42

    async def test_remap_zero_values(
        self,
    ) -> None:
        """Zero power values produce zero derived splits."""
        result = remap_proto_keys({"grid_raw_f2": 0.0, "batt_pb": 0.0})
        assert result["grid_w"] == 0.0
        assert result["grid_import_power_w"] == 0.0
        assert result["grid_export_power_w"] == 0.0
        assert result["batt_w"] == 0.0
        assert result["batt_charge_power_w"] == 0.0
        assert result["batt_discharge_power_w"] == 0.0


# ===========================================================================
# Heartbeat Nested Extraction (_flatten_heartbeat) - MPPT, Grid Phases
# ===========================================================================


class TestHeartbeatExtraction:
    async def test_mppt_per_string(
        self,
    ) -> None:
        """MPPT per-string data extracted from nested mppt_heart_beat."""
        raw = {
            "mppt_heart_beat": [
                {
                    "mppt_pv": [
                        {"pwr": 2500, "vol": 480.0, "amp": 5.2},
                        {"pwr": 2400, "vol": 485.0, "amp": 4.9},
                    ]
                }
            ],
            "pcs_ac_freq": 50.01,
        }
        result = flatten_heartbeat(raw)

        assert result["mppt_pv1_power_w"] == 2500.0
        assert result["mppt_pv1_voltage_v"] == 480.0
        assert result["mppt_pv1_current_a"] == 5.2
        assert result["mppt_pv2_power_w"] == 2400.0
        assert result["mppt_pv2_voltage_v"] == 485.0
        assert result["mppt_pv2_current_a"] == 4.9
        assert result["pcs_ac_freq_hz"] == 50.01

    async def test_grid_phase_from_load_info(
        self,
    ) -> None:
        """Grid phase data extracted from pcs_load_info nested array."""
        raw = {
            "pcs_load_info": [
                {"vol": 230.5, "amp": 10.2, "pwr": 2300.0},
                {"vol": 231.0, "amp": 11.0, "pwr": 2500.0},
                {"vol": 229.8, "amp": 9.5, "pwr": 2100.0},
            ]
        }
        result = flatten_heartbeat(raw)

        assert result["grid_phase_a_voltage_v"] == 230.5
        assert result["grid_phase_a_current_a"] == 10.2
        assert result["grid_phase_a_active_power_w"] == 2300.0
        assert result["grid_phase_b_voltage_v"] == 231.0
        assert result["grid_phase_c_voltage_v"] == 229.8

    async def test_grid_phase_from_pcs_phase(
        self,
    ) -> None:
        """Grid phase data from pcs_a/b/c_phase fallback."""
        raw = {
            "pcs_a_phase": {"vol": 230.0, "amp": 10.0, "act_pwr": -2200.0},
            "pcs_b_phase": {"vol": 231.0, "amp": 11.0, "act_pwr": -2500.0},
        }
        result = flatten_heartbeat(raw)

        assert result["grid_phase_a_voltage_v"] == 230.0
        assert result["grid_phase_a_current_a"] == 10.0
        assert result["grid_phase_a_active_power_w"] == -2200.0
        assert result["grid_phase_b_voltage_v"] == 231.0

    async def test_live_phase_voltage_does_not_establish_grid_status(
        self,
    ) -> None:
        """Live backup voltage must not establish grid connection."""
        raw = {"pcs_a_phase": {"vol": 230.0, "amp": 10.0, "act_pwr": -2000.0}}
        result = flatten_heartbeat(raw)
        assert "grid_status" not in result

    async def test_low_phase_voltage_does_not_establish_grid_status(
        self,
    ) -> None:
        """Low voltage alone must not establish grid connection."""
        raw = {"pcs_a_phase": {"vol": 0.0, "amp": 0.0, "act_pwr": 0.0}}
        result = flatten_heartbeat(raw)
        assert "grid_status" not in result

    async def test_empty_heartbeat(
        self,
    ) -> None:
        """Empty heartbeat produces empty result."""
        result = flatten_heartbeat({})
        assert result == {}


# ===========================================================================
# Battery / EMS Remapping (_remap_bp_keys)
# ===========================================================================


class TestBpRemapping:
    async def test_battery_keys_remapped(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Battery heartbeat keys mapped to sensor keys."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        raw = {"bp_soh": 98, "bp_cycles": 42, "bp_vol": 52.1, "bp_env_temp": 25}
        result = remap_bp_keys(raw, coordinator._bp_sn_to_index, coordinator.device_sn)

        assert result["bp_soh_pct"] == 98.0
        assert result["bp_cycles"] == 42.0
        assert result["bp_voltage_v"] == 52.1
        assert result["bp_env_temp_c"] == 25.0

    async def test_ems_change_keys_remapped(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """EMS change report keys mapped to sensor keys."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        raw = {"bp_online_sum": 2, "ems_feed_mode": 1, "sys_grid_sta": 0}
        result = remap_bp_keys(raw, coordinator._bp_sn_to_index, coordinator.device_sn)

        assert result["bp_online_sum"] == 2.0
        assert result["ems_feed_mode"] == "no_limit"
        assert result["grid_status"] == "ok"

    async def test_ems_change_no_false_defaults(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """EMS change reports must not inject defaults for absent fields.

        Most EMS change reports contain only bp_soc or are empty.
        Injecting defaults would overwrite correct values from HTTP.
        """
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        raw = {"bp_online_sum": 2}
        result = remap_bp_keys(raw, coordinator._bp_sn_to_index, coordinator.device_sn)

        assert result["bp_online_sum"] == 2.0
        # Enum fields not in raw must NOT be injected
        assert "grid_status" not in result
        assert "ems_work_mode" not in result
        assert "wifi_status" not in result

    async def test_ems_change_maps_present_enum_fields(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """When enum fields are present in EMS change, they get mapped correctly."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        raw = {
            "sys_grid_sta": 1,
            "bp_chg_dsg_sta": 2,
            "ems_feed_mode": 0,
            "ems_work_mode": 0,
            "pcs_run_sta": 1,
        }
        result = remap_bp_keys(raw, coordinator._bp_sn_to_index, coordinator.device_sn)

        assert result["grid_status"] == "not_detected"
        assert result["batt_charge_discharge_state"] == "discharging"
        assert result["ems_feed_mode"] == "off"
        assert result["ems_work_mode"] == "self_use"
        assert result["pcs_run_state"] == "running"

    async def test_ems_work_state_via_proto(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """ems_work_state from proto EMS change report (field 205) maps correctly."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        raw = {"ems_work_state": 7}
        result = remap_bp_keys(raw, coordinator._bp_sn_to_index, coordinator.device_sn)
        assert result["ems_work_state"] == "running"

    async def test_ems_work_state_zero_via_proto(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """ems_work_state=0 maps to 'none' (not lost by zero-omission thanks to
        oneof)."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        raw = {"ems_work_state": 0}
        result = remap_bp_keys(raw, coordinator._bp_sn_to_index, coordinator.device_sn)
        assert result["ems_work_state"] == "none"

    async def test_energized_flag_does_not_override_explicit_off_grid(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """An energized backup output must not override explicit off-grid state."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        # Backup can stay energized while EMS explicitly reports off-grid.
        raw = {"sys_grid_sta": 1, "grid_is_energized": True}
        result = remap_bp_keys(raw, coordinator._bp_sn_to_index, coordinator.device_sn)
        assert result["grid_status"] == "not_detected"
        assert "grid_is_energized" not in result  # consumed, not passed through

    async def test_energized_flag_false_alone_sets_no_grid_status(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """The energized flag alone does not establish grid connection."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        raw = {"grid_is_energized": False}
        result = remap_bp_keys(raw, coordinator._bp_sn_to_index, coordinator.device_sn)
        assert "grid_status" not in result

    async def test_energy_totals_wh_to_kwh(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """EMS change report energy totals converted from Wh to kWh."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        raw = {"bp_total_chg_energy": 15000, "bp_total_dsg_energy": 12000}
        result = remap_bp_keys(raw, coordinator._bp_sn_to_index, coordinator.device_sn)

        assert result["batt_charge_energy_kwh"] == 15.0
        assert result["batt_discharge_energy_kwh"] == 12.0

    async def test_multi_pack_proto_extraction(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """all_packs in proto heartbeat extracts per-pack sensors."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        raw = {
            "all_packs": [
                {
                    "bp_soc": 76,
                    "bp_pwr": 2486.48,
                    "bp_vol": 54.671,
                    "bp_accu_chg_energy": 2238706,
                },
                {
                    "bp_soc": 74,
                    "bp_pwr": 2529.19,
                    "bp_vol": 54.698,
                    "bp_accu_chg_energy": 2207455,
                },
            ],
            "bp_soh": 100,
        }
        result = remap_bp_keys(raw, coordinator._bp_sn_to_index, coordinator.device_sn)

        # Pack 1
        assert result["pack1_soc"] == 76.0
        assert result["pack1_power_w"] == 2486.48
        assert result["pack1_voltage_v"] == 54.671
        assert abs(result["pack1_accu_chg_energy_kwh"] - 2238.706) < 0.01

        # Pack 2
        assert result["pack2_soc"] == 74.0
        assert result["pack2_power_w"] == 2529.19
        assert result["pack2_voltage_v"] == 54.698
        assert abs(result["pack2_accu_chg_energy_kwh"] - 2207.455) < 0.01

        # Existing bp_* still mapped
        assert result["bp_soh_pct"] == 100.0

    async def test_per_pack_lifetime_energy_drops_zero_and_placeholder(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Per-pack accu_chg/dsg_energy get the same zero/placeholder guard
        as the EMS-change-report lifetime counters (F4,
        plan-051-052-energy-guards review): a fresh restart has nothing in
        `_device_data` for `_enforce_monotonic` to compare against, so an
        unguarded zero or placeholder here would publish as a meter reset.
        """
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        raw = {
            "all_packs": [
                {
                    "bp_soc": 76,
                    "bp_accu_chg_energy": 0,
                    "bp_accu_dsg_energy": 4_294_967_295,
                },
                {
                    "bp_soc": 74,
                    "bp_accu_chg_energy": 2207455,
                    "bp_accu_dsg_energy": 2122737,
                },
            ],
        }
        result = remap_bp_keys(raw, coordinator._bp_sn_to_index, coordinator.device_sn)

        # Pack 1: zero and placeholder both dropped, not published as 0.0
        assert "pack1_accu_chg_energy_kwh" not in result
        assert "pack1_accu_dsg_energy_kwh" not in result

        # Pack 2: a real reading still passes through
        assert abs(result["pack2_accu_chg_energy_kwh"] - 2207.455) < 0.01
        assert abs(result["pack2_accu_dsg_energy_kwh"] - 2122.737) < 0.01

    async def test_packs_beyond_the_cap_are_dropped(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Only the first 6 packs are extracted from all_packs."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        raw = {
            "all_packs": [{"bp_soc": i * 10} for i in range(1, 8)],  # 7 packs
        }
        result = remap_bp_keys(raw, coordinator._bp_sn_to_index, coordinator.device_sn)

        assert "pack1_soc" in result
        assert "pack5_soc" in result
        assert "pack6_soc" in result
        assert "pack7_soc" not in result

    async def test_phantom_empty_pack_skipped(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Phantom pack (empty dict from EMS module) is skipped in numbering."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        raw = {
            "all_packs": [
                {},  # phantom: EMS module placeholder (no battery identity keys)
                {"bp_soc": 76, "bp_pwr": 2486.48, "bp_vol": 54.671},  # real pack
                {"bp_soc": 74, "bp_pwr": 2529.19, "bp_vol": 54.698},  # real pack
            ],
        }
        result = remap_bp_keys(raw, coordinator._bp_sn_to_index, coordinator.device_sn)

        # Phantom skipped - real packs are pack1 and pack2
        assert result["pack1_soc"] == 76.0
        assert result["pack1_power_w"] == 2486.48
        assert result["pack2_soc"] == 74.0
        assert result["pack2_power_w"] == 2529.19
        assert "pack3_soc" not in result

    async def test_phantom_only_packs(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """All packs are empty dicts (EMS module placeholders) - no pack sensors
        produced."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        raw: dict[str, Any] = {
            "all_packs": [
                {},  # phantom
                {},  # phantom
            ],
        }
        result = remap_bp_keys(raw, coordinator._bp_sn_to_index, coordinator.device_sn)

        assert "pack1_soc" not in result
        assert "pack2_soc" not in result

    async def test_bp_remain_watth_summed_across_packs(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """bp_remain_watth is aggregated from accumulated device_data in _apply_data."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        raw = {
            "all_packs": [
                {"bp_soc": 76, "bp_pwr": 2486, "bp_remain_watth": 2400},
                {"bp_soc": 74, "bp_pwr": 2529, "bp_remain_watth": 2600},
            ],
        }
        parsed = remap_bp_keys(raw, coordinator._bp_sn_to_index, coordinator.device_sn)
        # Per-pack values extracted by _remap_bp_keys
        assert parsed["pack1_remain_watth"] == 2400.0
        assert parsed["pack2_remain_watth"] == 2600.0
        # Aggregate is NOT in _remap_bp_keys output - it's computed in _apply_data
        assert "bp_remain_watth" not in parsed

        # _apply_data computes the aggregate from accumulated device_data
        coordinator._apply_data(parsed)
        assert coordinator.device_data["bp_remain_watth"] == 5000.0

    async def test_bp_remain_watth_single_pack(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Single pack: bp_remain_watth equals that pack's value via _apply_data."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        raw = {
            "all_packs": [
                {"bp_soc": 76, "bp_pwr": 2486, "bp_remain_watth": 4800},
            ],
        }
        parsed = remap_bp_keys(raw, coordinator._bp_sn_to_index, coordinator.device_sn)
        coordinator._apply_data(parsed)

        assert coordinator.device_data["bp_remain_watth"] == 4800.0

    async def test_bp_remain_watth_not_in_bp_to_sensor(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Raw bp_remain_watth from single-pack field does not overwrite sum."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        raw = {
            "all_packs": [
                {"bp_soc": 76, "bp_pwr": 2486, "bp_remain_watth": 2400},
                {"bp_soc": 74, "bp_pwr": 2529, "bp_remain_watth": 2600},
            ],
            # This raw key should NOT be mapped since it's excluded from _BP_TO_SENSOR
            "bp_remain_watth": 2400,
        }
        parsed = remap_bp_keys(raw, coordinator._bp_sn_to_index, coordinator.device_sn)
        coordinator._apply_data(parsed)

        # Sum of packs (from _apply_data aggregation), not the raw single-pack value
        assert coordinator.device_data["bp_remain_watth"] == 5000.0

    async def test_idle_pack_not_filtered_as_phantom(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Idle pack with zero SoC/power is still recognized as real (#10).

        Proto3 MessageToDict omits zero-valued fields, but a real battery pack
        always has bp_design_cap/bp_full_cap > 0 (present in dict).  The identity
        key check ensures idle packs are not rejected.
        """
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        raw = {
            "all_packs": [
                # Pack 1: active (non-zero power)
                {
                    "bp_soc": 76,
                    "bp_pwr": 2486.48,
                    "bp_vol": 54.671,
                    "bp_design_cap": 100000,
                    "bp_full_cap": 100000,
                    "bp_remain_watth": 3891.2,
                },
                # Pack 2: idle - proto3 omits bp_soc=0, bp_pwr=0.0 but
                # bp_design_cap/bp_full_cap are >0 so they survive MessageToDict
                {
                    "bp_design_cap": 100000,
                    "bp_full_cap": 100000,
                    "bp_remain_watth": 2000.0,
                },
            ],
        }
        parsed = remap_bp_keys(raw, coordinator._bp_sn_to_index, coordinator.device_sn)

        # Both packs recognized - idle pack is NOT filtered
        assert parsed["pack1_soc"] == 76.0
        assert parsed["pack1_remain_watth"] == pytest.approx(3891.2)
        assert parsed["pack2_remain_watth"] == 2000.0
        assert "pack3_soc" not in parsed

    async def test_partial_heartbeat_preserves_accumulated_remain(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Separate heartbeats per pack preserve accumulated remain_watth (#10).

        The device sends one pack per heartbeat (~1s apart).  SN-based indexing
        ensures each pack maps to a stable pack{n}_* key, and the aggregate
        bp_remain_watth always sums all known packs from _device_data.
        """
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )

        # First heartbeat: Pack A reports (SN=AAA)
        msg1 = remap_bp_keys(
            {
                "all_packs": [
                    {
                        "bp_sn": "AAA",
                        "bp_soc": 76,
                        "bp_pwr": 2486,
                        "bp_remain_watth": 2400,
                    },
                ],
            },
            coordinator._bp_sn_to_index,
            coordinator.device_sn,
        )
        coordinator._apply_data(msg1)
        assert coordinator.device_data["pack1_remain_watth"] == 2400.0

        # Second heartbeat: Pack B reports (SN=BBB) - different SN → pack2
        msg2 = remap_bp_keys(
            {
                "all_packs": [
                    {
                        "bp_sn": "BBB",
                        "bp_soc": 74,
                        "bp_pwr": 2529,
                        "bp_remain_watth": 2600,
                    },
                ],
            },
            coordinator._bp_sn_to_index,
            coordinator.device_sn,
        )
        coordinator._apply_data(msg2)

        # Both packs in device_data, aggregate is sum
        assert coordinator.device_data["pack1_remain_watth"] == 2400.0
        assert coordinator.device_data["pack2_remain_watth"] == 2600.0
        assert coordinator.device_data["bp_remain_watth"] == 5000.0

        # Third heartbeat: Pack A again with updated value
        msg3 = remap_bp_keys(
            {
                "all_packs": [
                    {
                        "bp_sn": "AAA",
                        "bp_soc": 75,
                        "bp_pwr": 2400,
                        "bp_remain_watth": 2300,
                    },
                ],
            },
            coordinator._bp_sn_to_index,
            coordinator.device_sn,
        )
        coordinator._apply_data(msg3)

        # Pack 1 updated to 2300, Pack 2 retains 2600 → total 4900
        assert coordinator.device_data["pack1_remain_watth"] == 2300.0
        assert coordinator.device_data["pack2_remain_watth"] == 2600.0
        assert coordinator.device_data["bp_remain_watth"] == 4900.0

    async def test_empty_dict_phantom_still_filtered(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Empty dict packs (true EMS module phantoms) are filtered out."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        raw = {
            "all_packs": [
                {},  # EMS module placeholder
                {"bp_soc": 76, "bp_pwr": 2486.48, "bp_design_cap": 100000},
            ],
        }
        result = remap_bp_keys(raw, coordinator._bp_sn_to_index, coordinator.device_sn)

        assert result["pack1_soc"] == 76.0
        assert "pack2_soc" not in result

    async def test_non_identity_keys_only_is_phantom(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Pack with only non-identity keys (e.g. timestamps) is treated as phantom."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        raw = {
            "all_packs": [
                {"bp_timestamp": 1234567890, "bp_heartbeat_ver": 1},  # no identity keys
                {"bp_soc": 76, "bp_pwr": 2486.48},  # real
            ],
        }
        result = remap_bp_keys(raw, coordinator._bp_sn_to_index, coordinator.device_sn)

        assert result["pack1_soc"] == 76.0
        assert "pack2_soc" not in result

    async def test_no_reaggregate_without_pack_remain_keys(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """_apply_data does not re-aggregate when no pack remain_watth keys in
        parsed."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        # Pre-populate with existing pack data
        coordinator._device_data["pack1_remain_watth"] = 2400.0
        coordinator._device_data["pack2_remain_watth"] = 2600.0
        coordinator._device_data["bp_remain_watth"] = 5000.0

        # EMS change report: no pack remain_watth keys
        coordinator._apply_data({"ems_feed_mode": 1, "grid_status": 0})

        # bp_remain_watth unchanged (no re-aggregation triggered)
        assert coordinator.device_data["bp_remain_watth"] == 5000.0

    async def test_bp_remain_watth_zero_total_written(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """bp_remain_watth is written as 0 when all packs are fully discharged.

        Ensures measurement sensors are updated to 0 rather than retaining
        stale non-zero values.
        """
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        # Simulate fully discharged state
        parsed = remap_bp_keys(
            {
                "all_packs": [
                    {
                        "bp_design_cap": 100000,
                        "bp_full_cap": 100000,
                        "bp_remain_watth": 0.0,
                    },
                    {
                        "bp_design_cap": 100000,
                        "bp_full_cap": 100000,
                        "bp_remain_watth": 0.0,
                    },
                ],
            },
            coordinator._bp_sn_to_index,
            coordinator.device_sn,
        )
        coordinator._apply_data(parsed)

        assert coordinator.device_data["bp_remain_watth"] == 0.0


# ===========================================================================
# Monotonic Filter (_enforce_monotonic) - total_increasing regression guard
# ===========================================================================


class TestMonotonicFilter:
    async def test_all_total_increasing_keys_are_guarded(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Every total_increasing sensor key in const.py is monotonic-guarded.

        _MONOTONIC_KEYS is derived from the sensor definitions, so a new
        total_increasing sensor can never be missed by the guard.
        """
        import re as _re

        from custom_components.ecoflow_energy import const as _const
        from custom_components.ecoflow_energy.coordinator.mqtt_ingest import (
            _RESETS_BY_DESIGN,
            MqttIngestMixin,
        )

        expected: set[str] = set()
        for name in dir(_const):
            if not _re.fullmatch(r"[A-Z0-9]+_SENSORS", name):
                continue
            for item in getattr(_const, name):
                if item.state_class == "total_increasing":
                    expected.add(item.key)

        assert expected, "no total_increasing sensors found - collection broken"
        # Keys that restart at 0 by design are total_increasing but not guarded.
        assert expected - set(_RESETS_BY_DESIGN) == set(MqttIngestMixin._MONOTONIC_KEYS)
        # Keys the hand-maintained set used to miss
        for key in (
            "slave1_cycles",
            "slave2_cycles",
            "batt_charge_capacity_ah",
            "batt_discharge_capacity_ah",
        ):
            assert key in MqttIngestMixin._MONOTONIC_KEYS

        # The comparison above builds `expected` with the same rule the
        # production side uses, so it cannot catch a change to that rule.
        # These name the outcome directly instead, on both sides, for the
        # meter whose classes were decided by direction rather than period
        # (PLAN-123): the two directional counters are guarded, and the four
        # net figures must not be, because a net figure falls on export and
        # the guard would freeze it at the earlier, higher value.
        for guarded in ("grid_import_energy_wh", "grid_export_energy_wh"):
            assert guarded in MqttIngestMixin._MONOTONIC_KEYS
        for unguarded in (
            "grid_net_energy_wh",
            "grid_l1_net_energy_wh",
            "grid_l2_net_energy_wh",
            "grid_l3_net_energy_wh",
        ):
            assert unguarded not in MqttIngestMixin._MONOTONIC_KEYS

    async def test_session_energy_reset_passes_but_lifetime_dip_is_dropped(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """The session energy restarts at 0 and HA must see that reset; a dip
        on the lifetime wallbox counter is still dropped."""
        from custom_components.ecoflow_energy.coordinator.mqtt_ingest import (
            _RESETS_BY_DESIGN,
            MqttIngestMixin,
        )

        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        coordinator._device_data["ev_session_energy_wh"] = 916
        coordinator._device_data["ev_total_energy_wh"] = 5000

        parsed = {"ev_session_energy_wh": 0, "ev_total_energy_wh": 4990}
        coordinator._enforce_monotonic(parsed)

        assert parsed["ev_session_energy_wh"] == 0
        assert "ev_total_energy_wh" not in parsed

        # A drop below 90 % is a reset HA books as a new cycle and passes. A
        # smaller drop is a dip, a negative step in the statistics, and is
        # still dropped. A short session that starts at or above 90 % of the
        # last one is the known edge: it is held back until the value rises.
        for key in (
            "ev_session_energy_wh",
            "ev_session_solar_energy_wh",
            "ev_session_grid_energy_wh",
            "ev_session_battery_energy_wh",
        ):
            for new_value, kept in (
                (100, True),
                (824, True),
                (825, False),
                (915, False),
            ):
                coordinator._device_data[key] = 916
                parsed = {key: new_value}
                coordinator._enforce_monotonic(parsed)
                assert (key in parsed) is kept, (key, new_value)
            assert key not in MqttIngestMixin._MONOTONIC_KEYS, key
        assert "ev_total_energy_wh" in MqttIngestMixin._MONOTONIC_KEYS
        assert set(_RESETS_BY_DESIGN) == {
            "ev_session_energy_wh",
            "ev_session_solar_energy_wh",
            "ev_session_grid_energy_wh",
            "ev_session_battery_energy_wh",
        }

    async def test_regression_dropped(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Values that decrease a total_increasing sensor are dropped -
        except an energy-integrator-managed key (ADR-010). set_total is the
        sole monotonic authority for those: dropping a lower reading here,
        before set_total ever sees it, is what kept a poisoned total from
        ever recovering. bp_cycles is not integrator-managed and is still
        dropped exactly as before.
        """
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        # Seed existing data
        coordinator._device_data["bp_cycles"] = 461.0
        coordinator._device_data["solar_energy_kwh"] = 100.5

        parsed = {"bp_cycles": 460.0, "solar_energy_kwh": 100.499, "solar_w": 3000}
        coordinator._enforce_monotonic(parsed)

        # Non-integrator regression removed, integrator-managed key passed
        # through for set_total to arbitrate, non-monotonic key preserved.
        assert "bp_cycles" not in parsed
        assert parsed["solar_energy_kwh"] == 100.499
        assert parsed["solar_w"] == 3000

    async def test_increase_allowed(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Values that increase are kept."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        coordinator._device_data["bp_cycles"] = 460.0

        parsed = {"bp_cycles": 461.0}
        coordinator._enforce_monotonic(parsed)

        assert parsed["bp_cycles"] == 461.0

    async def test_equal_value_kept(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Equal values are kept (not a regression)."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        coordinator._device_data["bp_cycles"] = 460.0

        parsed = {"bp_cycles": 460.0}
        coordinator._enforce_monotonic(parsed)

        assert parsed["bp_cycles"] == 460.0

    async def test_no_existing_data_passes(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """First value is always accepted (no previous data)."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        parsed = {"bp_cycles": 460.0}
        coordinator._enforce_monotonic(parsed)

        assert parsed["bp_cycles"] == 460.0

    async def test_delta_bms_cycles(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Delta bms_cycles regression is also filtered."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        coordinator._device_data["bms_cycles"] = 150.0

        parsed = {"bms_cycles": 149.0, "soc": 85.0}
        coordinator._enforce_monotonic(parsed)

        assert "bms_cycles" not in parsed
        assert parsed["soc"] == 85.0

    async def test_returns_same_dict_instance(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """_enforce_monotonic mutates and returns the same dict object."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        coordinator._device_data["bp_cycles"] = 461.0
        parsed = {"bp_cycles": 460.0}
        result = coordinator._enforce_monotonic(parsed)
        assert result is parsed
        assert result == {}

    async def test_non_numeric_old_value_keeps_new(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """A non-numeric stored value never blocks the incoming value."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        coordinator._device_data["bp_cycles"] = "corrupt"
        parsed = {"bp_cycles": 100.0}
        coordinator._enforce_monotonic(parsed)
        assert parsed["bp_cycles"] == 100.0

    async def test_non_numeric_new_value_kept(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """A non-numeric incoming value is passed through unchanged."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        coordinator._device_data["bp_cycles"] = 100.0
        parsed = {"bp_cycles": "corrupt"}
        coordinator._enforce_monotonic(parsed)
        assert parsed["bp_cycles"] == "corrupt"

    async def test_key_not_tracked_never_filtered(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Keys outside the monotonic set may decrease freely."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        coordinator._device_data["solar_w"] = 3000.0
        parsed = {"solar_w": 100.0}
        coordinator._enforce_monotonic(parsed)
        assert parsed["solar_w"] == 100.0


# ===========================================================================
# Quotas Poll (_send_quotas_poll)
# ===========================================================================


class TestQuotasPoll:
    async def test_send_quotas_poll_when_connected(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """_send_quotas_poll sends latestQuotas when MQTT is connected."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        mock_mqtt = MagicMock()
        mock_mqtt.is_connected.return_value = True
        coordinator._mqtt_client = mock_mqtt

        with patch.object(hass, "async_add_executor_job") as mock_exec:
            coordinator._send_quotas_poll()
            mock_exec.assert_called_once_with(mock_mqtt.send_latest_quotas)

        # Should reschedule
        assert coordinator._quotas_unsub is not None
        # Cleanup: cancel the rescheduled timer
        coordinator._quotas_unsub.cancel()
        coordinator._quotas_unsub = None

    async def test_send_quotas_poll_noop_when_shutdown(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """_send_quotas_poll is a no-op when shutdown flag is set."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        coordinator._shutdown = True
        mock_mqtt = MagicMock()
        mock_mqtt.is_connected.return_value = True
        coordinator._mqtt_client = mock_mqtt

        coordinator._send_quotas_poll()

        # Should not schedule anything when shutdown
        assert coordinator._quotas_unsub is None

    async def test_send_quotas_poll_skips_when_disconnected(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """_send_quotas_poll skips send when MQTT is disconnected."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        mock_mqtt = MagicMock()
        mock_mqtt.is_connected.return_value = False
        coordinator._mqtt_client = mock_mqtt

        with patch.object(hass, "async_add_executor_job") as mock_exec:
            coordinator._send_quotas_poll()
            mock_exec.assert_not_called()

        # Should still reschedule
        assert coordinator._quotas_unsub is not None
        coordinator._quotas_unsub.cancel()
        coordinator._quotas_unsub = None

    async def test_smartplug_send_quotas_poll_triggers_get_all_initially(
        self,
        hass: HomeAssistant,
    ) -> None:
        """Smart Plug app-auth sends latestQuotas + get-all on first poll."""
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="EcoFlow Energy",
            data={
                CONF_AUTH_METHOD: AUTH_METHOD_APP,
                CONF_MODE: MODE_ENHANCED,
                CONF_EMAIL: "test@example.com",
                CONF_PASSWORD: "test_password",
                CONF_USER_ID: "user123",
                CONF_DEVICES: [MOCK_SMARTPLUG_DEVICE],
            },
            unique_id="test@example.com",
        )
        entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(hass, entry, MOCK_SMARTPLUG_DEVICE)
        mock_mqtt = MagicMock()
        mock_mqtt.is_connected.return_value = True
        coordinator._mqtt_client = mock_mqtt

        with patch.object(hass, "async_add_executor_job") as mock_exec:
            coordinator._send_quotas_poll()
            mock_exec.assert_has_calls(
                [call(mock_mqtt.send_latest_quotas), call(mock_mqtt.send_get_all)],
                any_order=False,
            )

        assert coordinator._quotas_unsub is not None
        coordinator._quotas_unsub.cancel()
        coordinator._quotas_unsub = None

    async def test_smartplug_send_quotas_poll_throttles_get_all(
        self,
        hass: HomeAssistant,
    ) -> None:
        """Smart Plug get-all is throttled between keepalive windows."""
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="EcoFlow Energy",
            data={
                CONF_AUTH_METHOD: AUTH_METHOD_APP,
                CONF_MODE: MODE_ENHANCED,
                CONF_EMAIL: "test@example.com",
                CONF_PASSWORD: "test_password",
                CONF_USER_ID: "user123",
                CONF_DEVICES: [MOCK_SMARTPLUG_DEVICE],
            },
            unique_id="test@example.com",
        )
        entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(hass, entry, MOCK_SMARTPLUG_DEVICE)
        mock_mqtt = MagicMock()
        mock_mqtt.is_connected.return_value = True
        coordinator._mqtt_client = mock_mqtt
        coordinator._last_smartplug_get_all_ts = 1000.0

        with (
            patch(
                "custom_components.ecoflow_energy.coordinator.time.monotonic",
                return_value=1000.0,
            ),
            patch.object(hass, "async_add_executor_job") as mock_exec,
        ):
            coordinator._send_quotas_poll()
            mock_exec.assert_called_once_with(mock_mqtt.send_latest_quotas)

        assert coordinator._quotas_unsub is not None
        coordinator._quotas_unsub.cancel()
        coordinator._quotas_unsub = None

    async def test_smartplug_send_quotas_poll_get_all_after_interval(
        self,
        hass: HomeAssistant,
    ) -> None:
        """Smart Plug get-all is sent again once keepalive interval has elapsed."""
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="EcoFlow Energy",
            data={
                CONF_AUTH_METHOD: AUTH_METHOD_APP,
                CONF_MODE: MODE_ENHANCED,
                CONF_EMAIL: "test@example.com",
                CONF_PASSWORD: "test_password",
                CONF_USER_ID: "user123",
                CONF_DEVICES: [MOCK_SMARTPLUG_DEVICE],
            },
            unique_id="test@example.com",
        )
        entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(hass, entry, MOCK_SMARTPLUG_DEVICE)
        mock_mqtt = MagicMock()
        mock_mqtt.is_connected.return_value = True
        coordinator._mqtt_client = mock_mqtt
        coordinator._last_smartplug_get_all_ts = 1000.0

        with (
            patch(
                "custom_components.ecoflow_energy.coordinator.time.monotonic",
                return_value=1000.0 + SMARTPLUG_GET_ALL_KEEPALIVE_S + 1.0,
            ),
            patch.object(hass, "async_add_executor_job") as mock_exec,
        ):
            coordinator._send_quotas_poll()
            mock_exec.assert_has_calls(
                [call(mock_mqtt.send_latest_quotas), call(mock_mqtt.send_get_all)],
                any_order=False,
            )

        assert coordinator._quotas_unsub is not None
        coordinator._quotas_unsub.cancel()
        coordinator._quotas_unsub = None


class TestShp2BatteryRefresh:
    """Smart Home Panel 2 asks for a full state on the quotas poll (#754)."""

    @staticmethod
    def _poll(
        hass: HomeAssistant,
        device: dict[str, Any],
        last_ts: float,
        now: float,
    ) -> tuple[EcoFlowDeviceCoordinator, MagicMock, MagicMock]:
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="EcoFlow Energy",
            data={
                CONF_AUTH_METHOD: AUTH_METHOD_APP,
                CONF_MODE: MODE_ENHANCED,
                CONF_EMAIL: "test@example.com",
                CONF_PASSWORD: "test_password",
                CONF_USER_ID: "user123",
                CONF_DEVICES: [device],
            },
            unique_id="test@example.com",
        )
        entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(hass, entry, device)
        mqtt = MagicMock()
        mqtt.is_connected.return_value = True
        coordinator._mqtt_client = mqtt
        coordinator._last_shp2_battery_refresh_ts = last_ts
        with (
            patch(
                "custom_components.ecoflow_energy.coordinator.time.monotonic",
                return_value=now,
            ),
            patch.object(hass, "async_add_executor_job") as mock_exec,
        ):
            coordinator._send_quotas_poll()
        assert coordinator._quotas_unsub is not None
        coordinator._quotas_unsub.cancel()
        coordinator._quotas_unsub = None
        return coordinator, mqtt, mock_exec

    @staticmethod
    def _shp2_device() -> dict[str, Any]:
        return {
            "sn": "SHP2TEST00000001",
            "name": "Smart Home Panel 2",
            "product_name": "Smart Home Panel 2",
            "device_type": DEVICE_TYPE_SMART_HOME_PANEL_2,
            "online": 1,
        }

    async def test_poll_after_interval_requests_the_full_state(
        self, hass: HomeAssistant
    ) -> None:
        """The battery block only comes in a get_reply, so the poll asks."""
        coordinator, mqtt, mock_exec = self._poll(
            hass, self._shp2_device(), 1000.0, 1000.0 + SHP2_BATTERY_REFRESH_S
        )
        mock_exec.assert_has_calls(
            [call(mqtt.send_latest_quotas), call(mqtt.send_get_all)],
            any_order=False,
        )
        # The poll already sent latestQuotas; a second full re-send would
        # double it every refresh interval.
        mqtt.resend_initial_requests.assert_not_called()
        assert (
            coordinator._last_shp2_battery_refresh_ts == 1000.0 + SHP2_BATTERY_REFRESH_S
        )

    async def test_poll_within_interval_does_not_request_again(
        self, hass: HomeAssistant
    ) -> None:
        coordinator, mqtt, mock_exec = self._poll(
            hass, self._shp2_device(), 1000.0, 1000.0 + SHP2_BATTERY_REFRESH_S - 1.0
        )
        mock_exec.assert_called_once_with(mqtt.send_latest_quotas)
        assert coordinator._last_shp2_battery_refresh_ts == 1000.0

    async def test_first_poll_arms_the_clock_without_doubling_the_connect_request(
        self, hass: HomeAssistant
    ) -> None:
        """The post-connect request already fetched the full state."""
        coordinator, mqtt, mock_exec = self._poll(hass, self._shp2_device(), 0.0, 500.0)
        mock_exec.assert_called_once_with(mqtt.send_latest_quotas)
        assert coordinator._last_shp2_battery_refresh_ts == 500.0

    async def test_other_device_types_never_request_the_full_state(
        self, hass: HomeAssistant
    ) -> None:
        coordinator, mqtt, mock_exec = self._poll(
            hass, MOCK_DELTA_DEVICE, 1000.0, 1000.0 + 10 * SHP2_BATTERY_REFRESH_S
        )
        mock_exec.assert_called_once_with(mqtt.send_latest_quotas)
        assert coordinator._last_shp2_battery_refresh_ts == 1000.0


# ===========================================================================
# Ping Heartbeat (_send_ping)
# ===========================================================================


class TestPing:
    async def test_send_ping_when_connected(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """_send_ping sends ping when MQTT is connected."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        mock_mqtt = MagicMock()
        mock_mqtt.is_connected.return_value = True
        coordinator._mqtt_client = mock_mqtt

        with patch.object(hass, "async_add_executor_job") as mock_exec:
            coordinator._send_ping()
            mock_exec.assert_called_once_with(mock_mqtt.send_ping)

        # Should reschedule
        assert coordinator._ping_unsub is not None
        # Cleanup
        coordinator._ping_unsub.cancel()
        coordinator._ping_unsub = None

    async def test_send_ping_noop_when_shutdown(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """_send_ping is a no-op when shutdown flag is set."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        coordinator._shutdown = True
        mock_mqtt = MagicMock()
        mock_mqtt.is_connected.return_value = True
        coordinator._mqtt_client = mock_mqtt

        coordinator._send_ping()

        # Should not schedule anything when shutdown
        assert coordinator._ping_unsub is None

    async def test_send_ping_skips_when_disconnected(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """_send_ping skips send when MQTT is disconnected."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        mock_mqtt = MagicMock()
        mock_mqtt.is_connected.return_value = False
        coordinator._mqtt_client = mock_mqtt

        with patch.object(hass, "async_add_executor_job") as mock_exec:
            coordinator._send_ping()
            mock_exec.assert_not_called()

        # Should still reschedule
        assert coordinator._ping_unsub is not None
        coordinator._ping_unsub.cancel()
        coordinator._ping_unsub = None


# ===========================================================================
# _parse_message Protobuf Branch
# ===========================================================================


class TestParseMessageProtobuf:
    async def test_parse_protobuf_energy_stream(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """_parse_message decodes a protobuf energy_stream frame for PowerOcean."""
        from custom_components.ecoflow_energy.ecoflow.proto.ecocharge_pb2 import (
            JTS1EnergyStreamReport,
        )
        from custom_components.ecoflow_energy.ecoflow.proto_encoding import (
            encode_field_bytes,
            encode_field_varint,
        )

        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )

        # Build a real protobuf energy stream frame
        msg = JTS1EnergyStreamReport()
        msg.mppt_pwr = 4200.0
        msg.sys_load_pwr = 1800.0
        msg.bp_pwr = -500.0
        msg.sys_grid_pwr = 300.0
        msg.bp_soc = 65
        inner = msg.SerializeToString()

        # Wrap in HeaderMessage frame (cmd_func=96, cmd_id=33)
        header = bytearray()
        header.extend(encode_field_bytes(1, inner))
        header.extend(encode_field_varint(8, 96))
        header.extend(encode_field_varint(9, 33))
        frame = encode_field_bytes(1, bytes(header))

        topic = "/app/device/property/HW52TEST00000001"
        result = coordinator._parse_message(topic, frame)

        assert result is not None
        assert result["solar_w"] == 4200.0
        assert result["home_w"] == 1800.0
        assert result["batt_w"] == -500.0
        assert result["grid_w"] == 300.0
        assert result["soc_pct"] == 65.0
        # Derived splits should be computed
        assert result["grid_import_power_w"] == 300.0
        assert result["grid_export_power_w"] == 0.0

    async def test_parse_protobuf_malformed_graceful(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """_parse_message handles malformed protobuf data without raising."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )

        # Data with 0x0a in first 4 bytes triggers protobuf path, but is invalid
        malformed = b"\x0a\xff\xfe\x01garbage_data_here"
        topic = "/app/device/property/HW52TEST00000001"
        result = coordinator._parse_message(topic, malformed)

        assert result is None

    async def test_parse_protobuf_bp_heartbeat_multi_pack(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """E2E: bp_heartbeat proto frame with 2 packs survives underscore filter."""
        from custom_components.ecoflow_energy.ecoflow.proto.ecocharge_pb2 import (
            JTS1BpHeartbeatReport,
        )
        from custom_components.ecoflow_energy.ecoflow.proto_encoding import (
            encode_field_bytes,
            encode_field_varint,
        )

        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )

        # Build a real protobuf bp_heartbeat frame with 2 battery packs
        msg = JTS1BpHeartbeatReport()
        pack1 = msg.bp_heart_beat.add()
        pack1.bp_soc = 76
        pack1.bp_pwr = 2486.0
        pack1.bp_vol = 54.67
        pack2 = msg.bp_heart_beat.add()
        pack2.bp_soc = 74
        pack2.bp_pwr = 2529.0
        pack2.bp_vol = 54.70
        inner = msg.SerializeToString()

        # Wrap in HeaderMessage frame (cmd_func=96, cmd_id=7)
        header = bytearray()
        header.extend(encode_field_bytes(1, inner))
        header.extend(encode_field_varint(8, 96))
        header.extend(encode_field_varint(9, 7))
        frame = encode_field_bytes(1, bytes(header))

        topic = "/app/device/property/HW52TEST00000001"
        result = coordinator._parse_message(topic, frame)

        assert result is not None
        # Pack-specific sensors must survive the underscore filter
        assert result["pack1_soc"] == 76.0
        assert result["pack1_power_w"] == 2486.0
        assert result["pack1_voltage_v"] == pytest.approx(54.67, abs=0.01)
        assert result["pack2_soc"] == 74.0
        assert result["pack2_power_w"] == 2529.0
        assert result["pack2_voltage_v"] == pytest.approx(54.70, abs=0.01)

    async def test_parse_protobuf_decoder_exception_returns_none(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """A decoder exception on the Paho thread is swallowed and yields None."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        topic = "/app/device/property/HW52TEST00000001"
        with patch(
            "custom_components.ecoflow_energy.coordinator.mqtt_ingest.decode_proto_runtime_frame",
            side_effect=RuntimeError("decoder blew up"),
        ):
            result = coordinator._parse_message(topic, b"\x0a\x02\x08\x01")
        assert result is None

    async def test_parse_protobuf_truncated_frame_returns_none(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Truncated bytes that look like a proto frame yield None, no raise."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        topic = "/app/device/property/HW52TEST00000001"
        # Length prefix claims 200 bytes but the payload ends immediately
        result = coordinator._parse_message(topic, b"\x0a\xc8\x01")
        assert result is None

    async def test_parse_protobuf_ems_heartbeat_flattened(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """An EMS heartbeat frame (96, 1) is flattened into sensor keys."""
        from custom_components.ecoflow_energy.ecoflow.proto.ecocharge_pb2 import (
            JTS1EmsHeartbeat,
        )

        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        msg = JTS1EmsHeartbeat()
        msg.pcs_ac_freq = 50.02
        frame = _build_proto_frame(96, 1, msg.SerializeToString())

        topic = "/app/device/property/HW52TEST00000001"
        result = coordinator._parse_message(topic, frame)
        assert result is not None
        assert result["pcs_ac_freq_hz"] == pytest.approx(50.02, abs=0.01)

    async def test_parse_protobuf_ems_param_change_passthrough(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """A param-change frame (96, 13) passes ems_app_surplus_pct through."""
        from custom_components.ecoflow_energy.ecoflow.proto.ecocharge_pb2 import (
            JTS1EmsParamChangeReport,
        )

        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        msg = JTS1EmsParamChangeReport()
        msg.dev_soc = 42
        frame = _build_proto_frame(96, 13, msg.SerializeToString())

        topic = "/app/device/property/HW52TEST00000001"
        result = coordinator._parse_message(topic, frame)
        assert result == {"ems_app_surplus_pct": 42}

    async def test_parse_protobuf_ems_param_change_placeholder_becomes_none(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """The second _is_ems_param_change call site also gets the guard.

        Reached through _parse_message, the entrypoint used in production,
        as opposed to test_param_change_placeholder_surplus_becomes_none
        which calls _parse_powerocean_proto_frame directly (ADR-011).
        """
        from custom_components.ecoflow_energy.ecoflow.proto.ecocharge_pb2 import (
            JTS1EmsParamChangeReport,
        )

        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        msg = JTS1EmsParamChangeReport()
        msg.dev_soc = 4294967295
        frame = _build_proto_frame(96, 13, msg.SerializeToString())

        topic = "/app/device/property/HW52TEST00000001"
        result = coordinator._parse_message(topic, frame)
        assert result == {"ems_app_surplus_pct": None}

    async def test_parse_protobuf_empty_ems_param_change_returns_none(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """An empty param-change frame yields None (no keys to apply)."""
        from custom_components.ecoflow_energy.ecoflow.proto.ecocharge_pb2 import (
            JTS1EmsParamChangeReport,
        )

        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        frame = _build_proto_frame(
            96, 13, JTS1EmsParamChangeReport().SerializeToString()
        )

        topic = "/app/device/property/HW52TEST00000001"
        result = coordinator._parse_message(topic, frame)
        assert result is None

    async def test_parse_protobuf_empty_ems_change_returns_none(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """An empty EMS change frame (96, 8) yields None."""
        from custom_components.ecoflow_energy.ecoflow.proto.ecocharge_pb2 import (
            JTS1EmsChangeReport,
        )

        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        frame = _build_proto_frame(96, 8, JTS1EmsChangeReport().SerializeToString())

        topic = "/app/device/property/HW52TEST00000001"
        result = coordinator._parse_message(topic, frame)
        assert result is None

    async def test_parse_proto_device_data_smartplug_heartbeat_auto_decode(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """_parse_proto_device_data with headers=None decodes a plug heartbeat."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_SMARTPLUG_DEVICE
        )
        inner = bytearray()
        inner.extend(encode_field_varint(10, 1500))  # watts (deciWatt)
        inner.extend(encode_field_varint(11, 1))  # switchSta
        inner.extend(encode_field_varint(9, 230))  # volt
        inner.extend(encode_field_varint(8, 500))  # current (mA)
        frame = _build_proto_frame(2, 1, bytes(inner))

        result = coordinator._parse_proto_device_data(frame)
        assert result is not None
        assert result["power_w"] == 150.0
        assert result["switch_state"] == 1
        assert result["voltage_v"] == 230.0
        assert result["current_a"] == 0.5

    async def test_parse_proto_device_data_no_pdata_returns_none(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """A frame whose headers carry no pdata yields None."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_SMARTPLUG_DEVICE
        )
        header = bytearray()
        header.extend(encode_field_varint(8, 2))  # cmd_func only, no pdata
        header.extend(encode_field_varint(9, 1))
        frame = encode_field_bytes(1, bytes(header))

        result = coordinator._parse_proto_device_data(frame)
        assert result is None

    async def test_parse_protobuf_ems_change_empty_after_filter_returns_none(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """An ems_change decode whose payload is only flags yields None."""
        from types import SimpleNamespace

        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        fake_result = SimpleNamespace(
            mapped={"_is_ems_change": True},
            headers=[],
        )
        with patch(
            "custom_components.ecoflow_energy.coordinator.mqtt_ingest."
            "decode_proto_runtime_frame",
            return_value=fake_result,
        ):
            result = coordinator._parse_message(
                "/app/device/property/HW52TEST00000001",
                b"\x0a\x02\x08\x01",
            )
        assert result is None

    async def test_parse_proto_device_data_stream_routes_to_stream_parser(
        self,
        hass: HomeAssistant,
    ) -> None:
        """_parse_proto_device_data for a Stream device uses the BK31 mapper."""
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="EcoFlow Energy",
            data={
                "access_key": "ak",
                "secret_key": "sk",
                "mode": MODE_STANDARD,
                "devices": [MOCK_STREAM_DEVICE],
            },
            unique_id="ak_stream_proto",
        )
        entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(hass, entry, MOCK_STREAM_DEVICE)

        inner = bytearray()
        inner.extend(
            encode_field_varint(242, 19)
        )  # unit_soc_pct: field 242 is this unit's own BMS SoC (#323)
        frame = _build_proto_frame(254, 21, bytes(inner))

        result = coordinator._parse_proto_device_data(frame)
        assert result is not None
        assert result.get("unit_soc_pct") == 19

    async def test_parse_proto_device_data_invalid_pdata_hex_skipped(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Headers carrying non-hex pdata are skipped without raising."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_SMARTPLUG_DEVICE
        )
        result = coordinator._parse_proto_device_data(
            b"",
            headers=[{"pdata": "zznothex"}],
        )
        assert result is None


# ===========================================================================
# _parse_message JSON Decode Error Path
# ===========================================================================


class TestParseMessageJsonError:
    async def test_json_decode_error_returns_none(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Malformed JSON on a /quota topic returns None without raising."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        topic = "/open/cert_account/SN001/quota"
        malformed = b"\xff\xfe malformed json {"

        result = coordinator._parse_message(topic, malformed)
        assert result is None

    async def test_non_dict_json_returns_none(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Valid JSON that is not a dict returns None."""
        import json

        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        topic = "/open/cert_account/SN001/quota"
        payload = json.dumps([1, 2, 3]).encode()

        result = coordinator._parse_message(topic, payload)
        assert result is None

    async def test_device_property_malformed_json_returns_none(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Malformed JSON on the device/property topic returns None."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        topic = f"/app/device/property/{MOCK_DELTA_DEVICE['sn']}"
        # Starts with '{' so it enters the JSON branch, then fails to parse
        result = coordinator._parse_message(topic, b"{malformed json")
        assert result is None


# ===========================================================================
# get_reply parsing (app-auth latestQuotas response)
# ===========================================================================


class TestParseMessageGetReply:
    """Tests for _parse_message handling of get_reply topic (latestQuotas response)."""

    async def test_delta_get_reply_parsed(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Delta get_reply with quotaMap is parsed via delta_http_quota parser."""
        import json as json_mod

        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        topic = "/app/user123/SN001/thing/property/get_reply"
        payload = json_mod.dumps(
            {
                "operateType": "latestQuotas",
                "data": {
                    "quotaMap": {
                        "pd.soc": 75,
                        "pd.wattsInSum": 200,
                        "pd.wattsOutSum": 100,
                        "inv.outputWatts": 142,
                    }
                },
            }
        ).encode()

        result = coordinator._parse_message(topic, payload)
        assert result is not None
        assert result.get("soc") == 75
        assert result.get("watts_in_sum") == 200

    async def test_smartplug_get_reply_parsed(
        self,
        hass: HomeAssistant,
    ) -> None:
        """SmartPlug get_reply with quotaMap is parsed via smartplug_http_quota
        parser."""
        import json as json_mod

        from .conftest import MOCK_SMARTPLUG_DEVICE

        entry = MockConfigEntry(
            domain=DOMAIN,
            title="EcoFlow Energy",
            data={
                "access_key": "ak",
                "secret_key": "sk",
                "mode": MODE_STANDARD,
                "devices": [MOCK_SMARTPLUG_DEVICE],
            },
            unique_id="ak_plug",
        )
        entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(hass, entry, MOCK_SMARTPLUG_DEVICE)
        topic = "/app/user123/SN001/thing/property/get_reply"
        payload = json_mod.dumps(
            {
                "operateType": "latestQuotas",
                "data": {
                    "quotaMap": {
                        "2_1.watts": 1500,
                        "2_1.voltage": 2300,
                        "2_1.switchSta": 1,
                    }
                },
            }
        ).encode()

        result = coordinator._parse_message(topic, payload)
        assert result is not None
        assert result.get("power_w") == 150.0  # 1500 / 10 (deciWatt)
        assert result.get("switch_state") == 1

    async def test_stream_proto_get_reply_parsed(
        self,
        hass: HomeAssistant,
    ) -> None:
        """Stream get_reply protobuf is parsed via the BK31 proto mapper."""
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="EcoFlow Energy",
            data={
                CONF_AUTH_METHOD: AUTH_METHOD_APP,
                CONF_MODE: MODE_ENHANCED,
                CONF_EMAIL: "stream-test@example.invalid",
                CONF_PASSWORD: "test_password",
                CONF_USER_ID: "user123",
                CONF_DEVICES: [MOCK_STREAM_DEVICE],
            },
            unique_id="stream-test@example.invalid",
        )
        entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(hass, entry, MOCK_STREAM_DEVICE)

        inner = bytearray()
        inner.extend(encode_field_varint(242, 19))
        inner.extend(encode_field_varint(461, 20))
        inner.extend(_encode_fixed32_field(518, -304.15))
        inner.extend(_encode_fixed32_field(613, 227.8))
        inner.extend(_encode_fixed32_field(615, 49.99))
        payload = _build_proto_frame(254, 21, bytes(inner))
        topic = "/app/user123/BK31_TEST_DEVICE/thing/property/get_reply"

        result = coordinator._parse_message(topic, payload)

        assert result is not None
        assert result.get("unit_soc_pct") == 19
        assert result.get("backup_reserve_pct") == 20
        # Field 518 is the system battery power the app shows (#710).
        assert result.get("batt_w") == pytest.approx(-304.15, rel=1e-5)
        assert result.get("batt_discharge_power_w") == pytest.approx(304.15, rel=1e-5)
        assert result.get("ac_voltage_v") == pytest.approx(227.8, rel=1e-5)
        assert result.get("ac_frequency_hz") == pytest.approx(49.99, rel=1e-5)

        # The unit's own pack power arrives in the BMS frame (cmd 32/50) and
        # stays on the unit key, never on the system one.
        bms = bytearray()
        bms.extend(encode_field_varint(26, 0))
        bms.extend(encode_field_varint(27, 304))
        bms_result = coordinator._parse_message(
            topic, _build_proto_frame(32, 50, bytes(bms))
        )

        assert bms_result is not None
        assert bms_result.get("unit_batt_w") == -304.0
        assert "batt_w" not in bms_result
        assert "batt_discharge_power_w" not in bms_result

    async def test_stream_coordinator_power_to_energy_mapping(
        self,
        hass: HomeAssistant,
    ) -> None:
        """A Stream coordinator wires STREAM_POWER_TO_ENERGY (not empty)."""
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="EcoFlow Energy",
            data={
                CONF_AUTH_METHOD: AUTH_METHOD_APP,
                CONF_MODE: MODE_ENHANCED,
                CONF_EMAIL: "stream-test@example.invalid",
                CONF_PASSWORD: "test_password",
                CONF_USER_ID: "user123",
                CONF_DEVICES: [MOCK_STREAM_DEVICE],
            },
            unique_id="stream-test@example.invalid",
        )
        entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(hass, entry, MOCK_STREAM_DEVICE)

        assert coordinator._power_to_energy == STREAM_POWER_TO_ENERGY
        assert coordinator._power_to_energy  # not empty
        # The four Stream power → energy keys must be present.
        assert coordinator._power_to_energy["solar_w"] == "solar_energy_kwh"
        assert coordinator._power_to_energy["home_w"] == "home_energy_kwh"
        assert (
            coordinator._power_to_energy["batt_charge_power_w"]
            == "batt_charge_energy_kwh"
        )
        assert (
            coordinator._power_to_energy["batt_discharge_power_w"]
            == "batt_discharge_energy_kwh"
        )
        assert (
            coordinator._power_to_energy["unit_batt_charge_power_w"]
            == "unit_batt_charge_energy_kwh"
        )
        assert (
            coordinator._power_to_energy["unit_batt_discharge_power_w"]
            == "unit_batt_discharge_energy_kwh"
        )

    async def test_stream_follower_battery_power_survives_telemetry_frames(
        self,
        hass: HomeAssistant,
    ) -> None:
        """A follower's own pack power comes from the BMS frame and stays put.

        The telemetry frame of a follower carries 0.0 in the group fields
        (#486): the system battery power reads unknown, and the unit reading
        from the BMS frame, split and integrated on the unit keys (#710),
        stays. A BMS frame without the power fields must not wipe it.
        """
        from custom_components.ecoflow_energy.ecoflow.parsers.stream_proto import (
            parse_stream_proto_message,
        )
        from custom_components.ecoflow_energy.ecoflow.proto_encoding import (
            encode_field_fixed32,
        )

        entry = MockConfigEntry(
            domain=DOMAIN,
            title="EcoFlow Energy",
            data={
                CONF_AUTH_METHOD: AUTH_METHOD_APP,
                CONF_MODE: MODE_ENHANCED,
                CONF_EMAIL: "stream-test@example.invalid",
                CONF_PASSWORD: "test_password",
                CONF_USER_ID: "user123",
                CONF_DEVICES: [MOCK_STREAM_DEVICE],
            },
            unique_id="stream-test@example.invalid",
        )
        entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(hass, entry, MOCK_STREAM_DEVICE)

        def _parsed(cmd_func: int, cmd_id: int, inner: bytes) -> dict[str, Any]:
            result = parse_stream_proto_message(
                _build_proto_frame(cmd_func, cmd_id, inner)
            )
            assert result is not None
            return result

        bms_discharge = _parsed(
            32, 50, encode_field_varint(26, 0) + encode_field_varint(27, 885)
        )
        follower_telemetry = _parsed(
            254,
            21,
            encode_field_fixed32(262, 0.0)
            + encode_field_fixed32(242, 99.0)
            + encode_field_fixed32(518, 0.0)
            + encode_field_fixed32(616, 791.04),
        )
        bms_without_power = _parsed(32, 50, encode_field_varint(7, 20343))

        with patch(
            "custom_components.ecoflow_energy.coordinator.time.monotonic"
        ) as mock_mono:
            mock_mono.return_value = 1000.0
            coordinator._apply_data(bms_discharge)
            assert coordinator._device_data["unit_batt_w"] == -885.0
            assert coordinator._device_data["unit_batt_discharge_power_w"] == 885.0
            assert coordinator._device_data["unit_batt_charge_power_w"] == 0.0
            assert "batt_w" not in coordinator._device_data

            mock_mono.return_value = 1003.0
            coordinator._apply_data(follower_telemetry)
            coordinator._apply_data(bms_without_power)
            assert coordinator._device_data["unit_batt_w"] == -885.0
            assert coordinator._device_data["unit_batt_discharge_power_w"] == 885.0
            assert coordinator._device_data.get("batt_w") is None
            assert coordinator._device_data.get("batt_discharge_power_w") is None

            # A minute later the next BMS frame integrates the elapsed time.
            mock_mono.return_value = 1063.0
            coordinator._apply_data(bms_discharge)

        # 885 W over 63 s is 0.0155 kWh; the counter is rounded to 2 decimals.
        assert coordinator._device_data[
            "unit_batt_discharge_energy_kwh"
        ] == pytest.approx(885.0 * 63.0 / 3_600_000.0, abs=0.005)

    async def test_get_reply_empty_quota_map_returns_none(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """get_reply with empty quotaMap returns None."""
        import json as json_mod

        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        topic = "/app/user123/SN001/thing/property/get_reply"
        payload = json_mod.dumps(
            {"operateType": "latestQuotas", "data": {"quotaMap": {}}}
        ).encode()

        result = coordinator._parse_message(topic, payload)
        assert result is None

    async def test_get_reply_no_data_returns_none(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """get_reply without data field returns None."""
        import json as json_mod

        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        topic = "/app/user123/SN001/thing/property/get_reply"
        payload = json_mod.dumps({"operateType": "latestQuotas"}).encode()

        result = coordinator._parse_message(topic, payload)
        assert result is None

    async def test_powerocean_get_reply_json_parsed(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """PowerOcean JSON get_reply with quotaMap is parsed via powerocean_http_quota
        parser."""
        import json as json_mod

        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        topic = "/app/user123/SN001/thing/property/get_reply"
        payload = json_mod.dumps(
            {
                "operateType": "latestQuotas",
                "data": {
                    "quotaMap": {
                        "bpSoc": 85,
                        "ems_change_report.emsFeedMode": 3,
                        "ems_change_report.sysGridSta": 1,
                        "pcs_change_report.gridFreq": 50.01,
                    }
                },
            }
        ).encode()

        result = coordinator._parse_message(topic, payload)
        assert result is not None
        assert result.get("soc_pct") == 85
        assert result.get("ems_feed_mode") == "limit"
        assert result.get("grid_status") == "not_detected"
        assert result.get("pcs_ac_freq_hz") == 50.01

    async def test_powerocean_get_reply_proto_parsed(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """PowerOcean proto get_reply extracts EmsChangeReport (cmd_func=96,
        cmd_id=8)."""
        from custom_components.ecoflow_energy.ecoflow.proto.ecocharge_pb2 import (
            JTS1EmsChangeReport,
        )
        from custom_components.ecoflow_energy.ecoflow.proto_encoding import (
            encode_field_bytes,
            encode_field_varint,
        )

        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )

        # Build an EmsChangeReport with connectivity and enum fields
        msg = JTS1EmsChangeReport()
        msg.wifi_sta_stat = 0  # connected
        msg.eth_wan_stat = 1  # disconnected
        msg.iot_4g_sta = 1  # connected
        msg.bp_soc = 75
        inner = msg.SerializeToString()

        # Wrap in HeaderMessage frame: cmd_func=96, cmd_id=8
        header = bytearray()
        header.extend(encode_field_bytes(1, inner))  # pdata
        header.extend(encode_field_varint(8, 96))  # cmd_func
        header.extend(encode_field_varint(9, 8))  # cmd_id
        payload = encode_field_bytes(1, bytes(header))

        result = coordinator._parse_powerocean_get_reply(payload)
        assert result is not None
        assert result.get("wifi_status") == "connected"
        assert result.get("ethernet_status") == "disconnected"
        assert result.get("cellular_status") == "connected"

    async def test_powerocean_get_reply_no_ems_change_returns_none(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Proto get_reply without cmd_func=96/cmd_id=8 header returns None."""
        from custom_components.ecoflow_energy.ecoflow.proto_encoding import (
            encode_field_bytes,
            encode_field_varint,
        )

        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )

        # Build a frame with wrong cmd_id (not 8)
        header = bytearray()
        header.extend(encode_field_bytes(1, b"\x08\x01"))  # some pdata
        header.extend(encode_field_varint(8, 96))  # cmd_func=96
        header.extend(encode_field_varint(9, 1))  # cmd_id=1 (heartbeat, not change)
        payload = encode_field_bytes(1, bytes(header))

        result = coordinator._parse_powerocean_get_reply(payload)
        assert result is None

    async def test_get_reply_quota_map_stream_is_mapped(
        self,
        hass: HomeAssistant,
    ) -> None:
        """A Stream get_reply goes through the field map, raw keys are dropped."""
        import json as json_mod

        entry = MockConfigEntry(
            domain=DOMAIN,
            title="EcoFlow Energy",
            data={
                "access_key": "ak",
                "secret_key": "sk",
                "mode": MODE_STANDARD,
                "devices": [MOCK_STREAM_DEVICE],
            },
            unique_id="ak_stream",
        )
        entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(hass, entry, MOCK_STREAM_DEVICE)
        topic = "/app/user123/SN001/thing/property/get_reply"
        payload = json_mod.dumps(
            {"data": {"quotaMap": {"powGetPv": 518, "someRawKey": 7}}}
        ).encode()

        result = coordinator._parse_message(topic, payload)
        assert result == {"pv1_w": 518.0}

    async def test_quota_push_stream_fills_the_ac_readings(
        self,
        hass: HomeAssistant,
    ) -> None:
        """The Standard Mode `/quota` push reaches the same keys as the poll (#659)."""
        import json as json_mod

        entry = MockConfigEntry(
            domain=DOMAIN,
            title="EcoFlow Energy",
            data={
                "access_key": "ak",
                "secret_key": "sk",
                "mode": MODE_STANDARD,
                "devices": [MOCK_STREAM_DEVICE],
            },
            unique_id="ak_stream_quota",
        )
        entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(hass, entry, MOCK_STREAM_DEVICE)
        payload = json_mod.dumps(
            {
                "params": {
                    "gridConnectionPower": 303.5,
                    "gridConnectionVol": 239.6,
                    "gridConnectionFreq": 49.92,
                    "relay2Onoff": True,
                    "relay3Onoff": False,
                }
            }
        ).encode()

        result = coordinator._parse_message("/open/cert/SN001/quota", payload)

        assert result == {
            "ac_grid_connection_power_w": 303.5,
            "ac_voltage_v": 239.6,
            "ac_frequency_hz": 49.92,
            "ac_outlet_1_enabled": True,
            "ac_outlet_2_enabled": False,
        }

    async def test_powerocean_proto_get_reply_routed_via_parse_message(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Binary get_reply for PowerOcean routes to _parse_powerocean_get_reply."""
        from custom_components.ecoflow_energy.ecoflow.proto.ecocharge_pb2 import (
            JTS1EmsChangeReport,
        )

        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        msg = JTS1EmsChangeReport()
        msg.wifi_sta_stat = 0
        payload = _build_proto_frame(96, 8, msg.SerializeToString())

        topic = "/app/user123/SN001/thing/property/get_reply"
        result = coordinator._parse_message(topic, payload)
        assert result is not None
        assert result.get("wifi_status") == "connected"

    async def test_powerocean_get_reply_wrong_cmd_func_returns_none(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Sub-messages with cmd_func != 96 are skipped entirely."""
        from custom_components.ecoflow_energy.ecoflow.proto.ecocharge_pb2 import (
            JTS1EmsChangeReport,
        )

        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        msg = JTS1EmsChangeReport()
        msg.wifi_sta_stat = 0
        payload = _build_proto_frame(254, 8, msg.SerializeToString())

        result = coordinator._parse_powerocean_get_reply(payload)
        assert result is None

    async def test_powerocean_get_reply_missing_pdata_returns_none(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """A header without pdata is skipped."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        header = bytearray()
        header.extend(encode_field_varint(8, 96))
        header.extend(encode_field_varint(9, 8))
        payload = encode_field_bytes(1, bytes(header))

        result = coordinator._parse_powerocean_get_reply(payload)
        assert result is None

    async def test_powerocean_get_reply_invalid_pdata_hex_returns_none(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """A non-hex pdata string is skipped without raising."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        with patch(
            "custom_components.ecoflow_energy.ecoflow.proto.decoder."
            "decode_header_message",
            return_value=(
                [{"cmd_func": 96, "cmd_id": 8, "pdata": "zznothex"}],
                None,
            ),
        ):
            result = coordinator._parse_powerocean_get_reply(b"\x0a\x00")
        assert result is None

    async def test_powerocean_get_reply_corrupt_pdata_returns_none(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Corrupt pdata bytes hit the decode exception handler and yield None."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        with patch(
            "custom_components.ecoflow_energy.ecoflow.proto.decoder."
            "decode_header_message",
            return_value=(
                [{"cmd_func": 96, "cmd_id": 8, "pdata": "ffffffffffff"}],
                None,
            ),
        ):
            result = coordinator._parse_powerocean_get_reply(b"\x0a\x00")
        assert result is None

    async def test_powerocean_get_reply_empty_fields_returns_none(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """An empty EmsChangeReport produces no fields and yields None."""
        from custom_components.ecoflow_energy.ecoflow.proto.ecocharge_pb2 import (
            JTS1EmsChangeReport,
        )

        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        payload = _build_proto_frame(96, 8, JTS1EmsChangeReport().SerializeToString())

        result = coordinator._parse_powerocean_get_reply(payload)
        assert result is None

    async def test_powerocean_get_reply_ems_word_mode_renamed(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """ems_word_mode from cmd_id=8 is renamed and enum-mapped to work mode."""
        from custom_components.ecoflow_energy.ecoflow.proto.ecocharge_pb2 import (
            JTS1EmsChangeReport,
        )

        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        msg = JTS1EmsChangeReport()
        msg.ems_word_mode = 12  # AI_SCHEDULE
        payload = _build_proto_frame(96, 8, msg.SerializeToString())

        result = coordinator._parse_powerocean_get_reply(payload)
        assert result is not None
        assert result.get("ems_work_mode") == "ai_schedule"

    async def test_powerocean_get_reply_dev_soc_renamed(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """dev_soc from cmd_id=13 surfaces as ems_app_surplus_pct."""
        from custom_components.ecoflow_energy.ecoflow.proto.ecocharge_pb2 import (
            JTS1EmsParamChangeReport,
        )

        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        msg = JTS1EmsParamChangeReport()
        msg.dev_soc = 55
        payload = _build_proto_frame(96, 13, msg.SerializeToString())

        result = coordinator._parse_powerocean_get_reply(payload)
        assert result == {"ems_app_surplus_pct": 55}

    async def test_smartplug_proto_get_reply_parsed(
        self,
        hass: HomeAssistant,
    ) -> None:
        """Binary SmartPlug get_reply routes through _parse_proto_device_data."""
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="EcoFlow Energy",
            data={
                "access_key": "ak",
                "secret_key": "sk",
                "mode": MODE_STANDARD,
                "devices": [MOCK_SMARTPLUG_DEVICE],
            },
            unique_id="ak_plug_proto",
        )
        entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(hass, entry, MOCK_SMARTPLUG_DEVICE)

        inner = bytearray()
        inner.extend(encode_field_varint(10, 1500))  # watts (deciWatt)
        inner.extend(encode_field_varint(11, 1))  # switchSta
        payload = _build_proto_frame(2, 1, bytes(inner))

        topic = "/app/user123/SN001/thing/property/get_reply"
        result = coordinator._parse_message(topic, payload)
        assert result is not None
        assert result["power_w"] == 150.0
        assert result["switch_state"] == 1

    async def test_powerocean_get_reply_unknown_fields_only_returns_none(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """pdata with only unknown proto fields decodes to no fields: None."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        # Field number 1000 exists in no EmsChangeReport mapping; the
        # protobuf parser keeps it as an unknown field and MessageToDict
        # yields an empty dict.
        unknown_field = bytes(encode_field_varint(1000, 1)).hex()
        with patch(
            "custom_components.ecoflow_energy.ecoflow.proto.decoder."
            "decode_header_message",
            return_value=(
                [{"cmd_func": 96, "cmd_id": 8, "pdata": unknown_field}],
                None,
            ),
        ):
            result = coordinator._parse_powerocean_get_reply(b"\x0a\x00")
        assert result is None


# ===========================================================================
# Diagnostic Properties (mqtt_status, connection_mode)
# ===========================================================================


class TestDiagnosticProperties:
    async def test_mqtt_status_not_configured(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """mqtt_status returns 'not_configured' when no MQTT client."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        assert coordinator.mqtt_status == "not_configured"

    async def test_mqtt_status_receiving(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """mqtt_status returns 'receiving' when connected and data is fresh."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        mock_mqtt = MagicMock()
        mock_mqtt.is_connected.return_value = True
        coordinator._mqtt_client = mock_mqtt
        coordinator._last_mqtt_ts = time.monotonic()
        assert coordinator.mqtt_status == "receiving"

    async def test_mqtt_status_connected_stale(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """mqtt_status returns 'connected_stale' when connected but data is old."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        mock_mqtt = MagicMock()
        mock_mqtt.is_connected.return_value = True
        coordinator._mqtt_client = mock_mqtt
        now = 10_000.0
        with patch(
            "custom_components.ecoflow_energy.coordinator.time.monotonic",
            return_value=now,
        ):
            coordinator._last_mqtt_ts = now - STALE_THRESHOLD_S - 10
            assert coordinator.mqtt_status == "connected_stale"

    async def test_mqtt_status_disconnected(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """mqtt_status returns 'disconnected' when MQTT client is not connected."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        mock_mqtt = MagicMock()
        mock_mqtt.is_connected.return_value = False
        coordinator._mqtt_client = mock_mqtt
        assert coordinator.mqtt_status == "disconnected"

    async def test_connection_mode_standard(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """connection_mode returns 'standard' for Standard Mode."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        assert coordinator.connection_mode == "standard"

    async def test_connection_mode_enhanced(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """connection_mode returns 'enhanced' for Enhanced Mode without fallback."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        assert coordinator.connection_mode == "enhanced"

    async def test_connection_mode_enhanced_fallback(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """connection_mode returns 'enhanced_fallback' when HTTP fallback is active."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        coordinator.update_interval = timedelta(seconds=30)
        assert coordinator.connection_mode == "enhanced_fallback"


# ===========================================================================
# Event Log (_log_event, event_log)
# ===========================================================================


class TestEventLog:
    async def test_event_log_initially_empty(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Event log starts empty."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        assert coordinator.event_log == []

    async def test_log_event_adds_entry(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """_log_event appends an entry to the event log."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        coordinator._log_event("http_ok", "keys=42")
        log = coordinator.event_log
        assert len(log) == 1
        assert log[0]["type"] == "http_ok"
        assert log[0]["detail"] == "keys=42"
        assert "ts" in log[0]

    async def test_event_log_bounded(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Event log is bounded to maxlen=50."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        for i in range(60):
            coordinator._log_event("test", f"entry_{i}")
        log = coordinator.event_log
        assert len(log) == 50
        # Oldest entries evicted: 60 inserts - 50 capacity = first surviving is entry_10
        assert log[0]["detail"] == "entry_10"

    async def test_event_log_returns_copy(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """event_log property returns a copy, not the internal deque."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        coordinator._log_event("test", "entry_1")
        log = coordinator.event_log
        log.append({"ts": 0, "type": "fake", "detail": "injected"})
        assert len(coordinator.event_log) == 1  # internal unchanged

    async def test_apply_data_logs_mqtt_event(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """_apply_data logs rate-limited mqtt_data event."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        # First call logs (no previous timestamp) once the host is up for 60 s
        with patch(
            "custom_components.ecoflow_energy.coordinator.time.monotonic",
            return_value=10_000.0,
        ):
            coordinator._apply_data({"solar_w": 3000})

        log = coordinator.event_log
        assert any(e["type"] == "mqtt_data" for e in log)

    async def test_set_reply_logged(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """SET reply messages are logged as events."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        topic = f"/open/cert_account/{coordinator.device_sn}/set_reply"
        payload = b'{"id":12345,"code":"0"}'

        coordinator._on_mqtt_message(topic, payload)

        log = coordinator.event_log
        assert len(log) == 1
        assert log[0]["type"] == "set_reply"

    async def test_set_reply_debug_line_masks_the_serial_before_truncating(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The reply body echoes the full serial, and debug logs go public.

        The serial is placed across the 200-byte truncation point on purpose:
        truncating first would leave a head fragment too short for the
        shape-based mask to recognize, so only the masked-then-truncated
        order keeps the line clean.
        """
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        sn = MOCK_DELTA_DEVICE["sn"]
        # Pad so the serial starts at byte 190 and the cut lands inside it.
        payload = b'{"pad":"' + b"x" * 174 + b'","sn":"' + sn.encode() + b'"}'
        assert payload.index(sn.encode()) == 190

        with caplog.at_level("DEBUG"):
            coordinator._on_mqtt_message(f"/open/cert_account/{sn}/set_reply", payload)

        assert sn not in caplog.text
        assert sn[:10] not in caplog.text

    async def test_stale_detection_logs_event(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """_check_stale logs 'stale_detected' when HTTP fallback activates."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        coordinator._http_client = MagicMock()

        now = 10_000.0
        with patch(
            "custom_components.ecoflow_energy.coordinator.time.monotonic",
            return_value=now,
        ):
            coordinator._last_mqtt_ts = now - STALE_THRESHOLD_S - 10
            coordinator._check_stale()

        log = coordinator.event_log
        assert any(e["type"] == "stale_detected" for e in log)

        if coordinator._stale_check_unsub is not None:
            coordinator._stale_check_unsub.cancel()

    async def test_stale_recovery_logs_event(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """_check_stale logs 'stale_recovered' when HTTP fallback is disabled."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        coordinator._http_client = MagicMock()
        coordinator.update_interval = timedelta(seconds=HTTP_FALLBACK_INTERVAL_S)
        coordinator._last_mqtt_ts = time.monotonic()

        coordinator._check_stale()

        log = coordinator.event_log
        assert any(e["type"] == "stale_recovered" for e in log)

        if coordinator._stale_check_unsub is not None:
            coordinator._stale_check_unsub.cancel()

    async def test_stale_force_reconnect_logs_event(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """_check_stale logs 'stale_force_reconnect' on connected-but-silent."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        coordinator._mqtt_client = MagicMock()
        coordinator._mqtt_client.is_connected.return_value = True
        coordinator._mqtt_client.try_reconnect.return_value = None
        coordinator._mqtt_client.force_reconnect.return_value = None
        coordinator._mqtt_client.reconnect_attempts = 0
        coordinator._last_stale_reconnect_ts = 0.0
        # Re-activation already tried, so this check escalates.
        coordinator._stale_reactivate_tried = True

        now = 10_000.0
        with patch(
            "custom_components.ecoflow_energy.coordinator.time.monotonic",
            return_value=now,
        ):
            coordinator._last_mqtt_ts = now - STALE_THRESHOLD_S - 10
            coordinator._check_stale()

        log = coordinator.event_log
        assert any(e["type"] == "stale_force_reconnect" for e in log)

        if coordinator._stale_check_unsub is not None:
            coordinator._stale_check_unsub.cancel()


# ===========================================================================
# App-Auth Mode
# ===========================================================================


class TestAppAuthMode:
    """Tests for app-auth coordinator behavior."""

    def _create_app_auth_entry(
        self, hass: HomeAssistant, device: dict | None = None
    ) -> MockConfigEntry:
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="EcoFlow Energy",
            data={
                CONF_AUTH_METHOD: AUTH_METHOD_APP,
                CONF_MODE: MODE_ENHANCED,
                CONF_EMAIL: "test@example.com",
                CONF_PASSWORD: "test_password",
                CONF_USER_ID: "user123",
                CONF_DEVICES: [device or MOCK_POWEROCEAN_DEVICE],
            },
            unique_id="test@example.com",
        )
        entry.add_to_hass(hass)
        return entry

    async def test_app_auth_powerocean_is_enhanced(
        self,
        hass: HomeAssistant,
    ) -> None:
        """App-auth PowerOcean has enhanced_mode=True, no polling."""
        entry = self._create_app_auth_entry(hass)
        coordinator = EcoFlowDeviceCoordinator(hass, entry, MOCK_POWEROCEAN_DEVICE)
        assert coordinator.enhanced_mode is True
        assert coordinator.update_interval is None

    async def test_app_auth_delta_is_enhanced(
        self,
        hass: HomeAssistant,
    ) -> None:
        """App-auth Delta also has enhanced_mode=True (WSS, no HTTP)."""
        entry = self._create_app_auth_entry(hass, MOCK_DELTA_DEVICE)
        coordinator = EcoFlowDeviceCoordinator(hass, entry, MOCK_DELTA_DEVICE)
        assert coordinator.enhanced_mode is True
        assert coordinator.update_interval is None

    async def test_app_auth_smartplug_is_enhanced(
        self,
        hass: HomeAssistant,
    ) -> None:
        """App-auth SmartPlug also has enhanced_mode=True (WSS, no HTTP)."""
        entry = self._create_app_auth_entry(hass, MOCK_SMARTPLUG_DEVICE)
        coordinator = EcoFlowDeviceCoordinator(hass, entry, MOCK_SMARTPLUG_DEVICE)
        assert coordinator.enhanced_mode is True
        assert coordinator.update_interval is None

    async def test_app_auth_setup_calls_login(
        self,
        hass: HomeAssistant,
        mock_mqtt_client,
    ) -> None:
        """App-auth setup calls enhanced_login and get_enhanced_credentials."""
        entry = self._create_app_auth_entry(hass)
        coordinator = EcoFlowDeviceCoordinator(hass, entry, MOCK_POWEROCEAN_DEVICE)

        mock_app_api = MagicMock()
        mock_app_api.login = AsyncMock(return_value=True)
        mock_app_api.user_id = "uid"
        mock_app_api.get_mqtt_credentials = AsyncMock(
            return_value={
                "userName": "app-user",
                "password": "app-pass",
            }
        )

        with patch(
            "custom_components.ecoflow_energy.ecoflow.app_api.AppApiClient",
            return_value=mock_app_api,
        ):
            await coordinator.async_setup()

        mock_app_api.login.assert_called_once()
        mock_app_api.get_mqtt_credentials.assert_called_once()

        # Clean up timers to avoid lingering handles
        await coordinator.async_shutdown()

    async def test_app_auth_login_failure_triggers_reauth(
        self,
        hass: HomeAssistant,
    ) -> None:
        """App-auth login failure triggers re-authentication."""
        entry = self._create_app_auth_entry(hass)
        coordinator = EcoFlowDeviceCoordinator(hass, entry, MOCK_POWEROCEAN_DEVICE)

        mock_app_api = MagicMock()
        mock_app_api.login = AsyncMock(return_value=False)
        mock_app_api.unreachable = False

        with (
            patch(
                "custom_components.ecoflow_energy.ecoflow.app_api.AppApiClient",
                return_value=mock_app_api,
            ),
            patch.object(entry, "async_start_reauth") as mock_reauth,
        ):
            await coordinator.async_setup()

        mock_reauth.assert_called_once()

    async def test_app_auth_unreachable_login_retries_without_reauth(
        self,
        hass: HomeAssistant,
    ) -> None:
        """No internet at startup is retried by HA, not turned into reauth (#531)."""
        from homeassistant.exceptions import ConfigEntryNotReady

        entry = self._create_app_auth_entry(hass)
        coordinator = EcoFlowDeviceCoordinator(hass, entry, MOCK_POWEROCEAN_DEVICE)

        mock_app_api = MagicMock()
        mock_app_api.login = AsyncMock(return_value=False)
        mock_app_api.unreachable = True

        with (
            patch(
                "custom_components.ecoflow_energy.ecoflow.app_api.AppApiClient",
                return_value=mock_app_api,
            ),
            patch.object(entry, "async_start_reauth") as mock_reauth,
            pytest.raises(ConfigEntryNotReady),
        ):
            await coordinator.async_setup()

        mock_reauth.assert_not_called()

    async def test_app_auth_unreachable_credentials_retries_without_reauth(
        self,
        hass: HomeAssistant,
    ) -> None:
        """The credential fetch after a good login follows the same rule (#531)."""
        from homeassistant.exceptions import ConfigEntryNotReady

        entry = self._create_app_auth_entry(hass)
        coordinator = EcoFlowDeviceCoordinator(hass, entry, MOCK_POWEROCEAN_DEVICE)

        mock_app_api = MagicMock()
        mock_app_api.login = AsyncMock(return_value=True)
        mock_app_api.user_id = "uid"
        mock_app_api.get_mqtt_credentials = AsyncMock(return_value=None)
        mock_app_api.unreachable = True

        with (
            patch(
                "custom_components.ecoflow_energy.ecoflow.app_api.AppApiClient",
                return_value=mock_app_api,
            ),
            patch.object(entry, "async_start_reauth") as mock_reauth,
            pytest.raises(ConfigEntryNotReady),
        ):
            await coordinator.async_setup()

        mock_reauth.assert_not_called()

    @pytest.mark.parametrize(
        ("status", "body", "html", "asks"),
        [
            (503, {"code": "1234", "message": "busy"}, False, False),
            (429, {"code": "429"}, False, False),
            (200, {"code": "8521", "message": "sign"}, False, False),
            (403, None, True, False),
            (200, None, False, False),
            (401, None, True, True),
            (200, {"code": "2026", "message": "wrong password"}, False, True),
            (200, {"code": "8513", "message": "invalid"}, False, True),
        ],
        ids=[
            "overloaded_json",
            "too_many_requests",
            "code_8521",
            "html_403",
            "null_body",
            "html_401",
            "wrong_password",
            "code_8513",
        ],
    )
    async def test_start_asks_for_sign_in_only_after_a_refusal(
        self,
        hass: HomeAssistant,
        status: int,
        body: Any,
        html: bool,
        asks: bool,
    ) -> None:
        """Enhanced start through the real app client (#531).

        An overloaded or unusable sign-in answer is retried by Home Assistant,
        a wrong password or a revoked key still asks for a new sign-in.
        """
        import aiohttp
        from homeassistant.exceptions import ConfigEntryNotReady

        resp = MagicMock()
        resp.status = status
        if html:
            resp.json = AsyncMock(side_effect=aiohttp.ContentTypeError(MagicMock(), ()))
        else:
            resp.json = AsyncMock(return_value=body)
        ctx = MagicMock()
        ctx.__aenter__ = AsyncMock(return_value=resp)
        ctx.__aexit__ = AsyncMock(return_value=False)
        session = MagicMock()
        session.post = MagicMock(return_value=ctx)

        entry = self._create_app_auth_entry(hass)
        coordinator = EcoFlowDeviceCoordinator(hass, entry, MOCK_POWEROCEAN_DEVICE)

        with (
            patch(
                "custom_components.ecoflow_energy.coordinator.setup."
                "async_get_clientsession",
                return_value=session,
            ),
            patch.object(entry, "async_start_reauth") as mock_reauth,
        ):
            if asks:
                await coordinator.async_setup()
                mock_reauth.assert_called_once()
            else:
                with pytest.raises(ConfigEntryNotReady):
                    await coordinator.async_setup()
                mock_reauth.assert_not_called()

        assert session.post.call_count == 2  # both regions were asked

    async def test_app_auth_no_http_fallback_on_stale(
        self,
        hass: HomeAssistant,
    ) -> None:
        """App-auth mode does not switch to HTTP fallback when MQTT is stale."""
        entry = self._create_app_auth_entry(hass)
        coordinator = EcoFlowDeviceCoordinator(hass, entry, MOCK_POWEROCEAN_DEVICE)
        coordinator._mqtt_client = MagicMock()
        coordinator._mqtt_client.is_connected.return_value = False
        coordinator._mqtt_client.try_reconnect.return_value = None
        coordinator._mqtt_client.reconnect_attempts = 0

        # Simulate stale MQTT (no data received)
        coordinator._last_mqtt_ts = 0.0

        coordinator._check_stale()

        # App-auth should NOT enable HTTP polling
        assert coordinator.update_interval is None

        # Clean up the re-scheduled timer
        await coordinator.async_shutdown()

    async def test_app_auth_mqtt_has_auth_error_handler(
        self,
        hass: HomeAssistant,
    ) -> None:
        """App-auth MQTT client must have auth_error_handler wired."""
        entry = self._create_app_auth_entry(hass)
        coordinator = EcoFlowDeviceCoordinator(hass, entry, MOCK_POWEROCEAN_DEVICE)

        mock_app_api = MagicMock()
        mock_app_api.login = AsyncMock(return_value=True)
        mock_app_api.user_id = "uid"
        mock_app_api.get_mqtt_credentials = AsyncMock(
            return_value={
                "userName": "app-user",
                "password": "app-pass",
            }
        )

        with (
            patch(
                "custom_components.ecoflow_energy.ecoflow.app_api.AppApiClient",
                return_value=mock_app_api,
            ),
            patch(
                "custom_components.ecoflow_energy.coordinator.setup.EcoFlowMQTTClient",
            ) as mqtt_cls,
        ):
            instance = mqtt_cls.return_value
            instance.create_client.return_value = True
            instance.connect.return_value = True
            instance.start_loop.return_value = None
            instance.is_connected.return_value = True
            instance.disconnect.return_value = None
            instance.reconnect_attempts = 0
            instance.publish.return_value = True
            instance.send_energy_stream_switch.return_value = None
            instance.try_reconnect.return_value = None

            await coordinator.async_setup()

            # The MQTT client constructor must have auth_error_handler set
            assert mqtt_cls.call_args is not None
            assert "auth_error_handler" in mqtt_cls.call_args.kwargs
            assert mqtt_cls.call_args.kwargs["auth_error_handler"] is not None
            # The broker disconnect reaches the coordinator directly, so a
            # connection-bound value is dropped even when the reconnect
            # completes between two health checks.
            assert (
                mqtt_cls.call_args.kwargs.get("status_handler")
                == coordinator._on_mqtt_status
            )

        await coordinator.async_shutdown()

    async def test_app_auth_rc5_triggers_credential_refresh(
        self,
        hass: HomeAssistant,
    ) -> None:
        """App-auth rc=5 triggers login + credential refresh."""
        entry = self._create_app_auth_entry(hass)
        coordinator = EcoFlowDeviceCoordinator(hass, entry, MOCK_POWEROCEAN_DEVICE)

        mock_app_api = MagicMock()
        mock_app_api.login = AsyncMock(return_value=True)
        mock_app_api.user_id = "uid"
        mock_app_api.get_mqtt_credentials = AsyncMock(
            return_value={
                "userName": "app-user",
                "password": "app-pass",
            }
        )

        with (
            patch(
                "custom_components.ecoflow_energy.ecoflow.app_api.AppApiClient",
                return_value=mock_app_api,
            ),
            patch(
                "custom_components.ecoflow_energy.coordinator.setup.EcoFlowMQTTClient",
            ) as mqtt_cls,
        ):
            instance = mqtt_cls.return_value
            instance.create_client.return_value = True
            instance.connect.return_value = True
            instance.start_loop.return_value = None
            instance.is_connected.return_value = True
            instance.disconnect.return_value = None
            instance.reconnect_attempts = 0
            instance.publish.return_value = True
            instance.send_energy_stream_switch.return_value = None
            instance.try_reconnect.return_value = None

            await coordinator.async_setup()

            # Capture the auth_error_handler callback
            handler = mqtt_cls.call_args.kwargs["auth_error_handler"]

        # Simulate rc=5 by calling the handler
        mock_refresh_api = MagicMock()
        mock_refresh_api.login = AsyncMock(return_value=True)
        mock_refresh_api.get_mqtt_credentials = AsyncMock(
            return_value={
                "certificateAccount": "new-user",
                "certificatePassword": "new-pass",
            }
        )

        with patch(
            "custom_components.ecoflow_energy.ecoflow.app_api.AppApiClient",
            return_value=mock_refresh_api,
        ):
            handler()
            await hass.async_block_till_done()

        # Credentials should have been refreshed
        mock_refresh_api.login.assert_called_once()
        mock_refresh_api.get_mqtt_credentials.assert_called_once()

        await coordinator.async_shutdown()

    async def test_credential_age_check_fresh(
        self,
        hass: HomeAssistant,
    ) -> None:
        """Credential check does not refresh when credentials are fresh."""
        entry = self._create_app_auth_entry(hass)
        coordinator = EcoFlowDeviceCoordinator(hass, entry, MOCK_POWEROCEAN_DEVICE)
        coordinator._mqtt_client = MagicMock()
        coordinator._mqtt_client.cert_account = "test"
        coordinator._credential_obtained_ts = time.monotonic()  # just obtained

        coordinator._check_credential_age()

        log = coordinator.event_log
        assert not any(e["type"] == "credential_proactive_refresh" for e in log)

        # Clean up re-scheduled timer
        if coordinator._credential_refresh_unsub is not None:
            coordinator._credential_refresh_unsub.cancel()

    async def test_credential_age_check_old_triggers_refresh(
        self,
        hass: HomeAssistant,
    ) -> None:
        """Credential check triggers proactive refresh when credentials are old."""
        entry = self._create_app_auth_entry(hass)
        coordinator = EcoFlowDeviceCoordinator(hass, entry, MOCK_POWEROCEAN_DEVICE)
        coordinator._auth_method = "app"
        coordinator._mqtt_client = MagicMock()
        coordinator._mqtt_client.cert_account = "old-account"
        coordinator._mqtt_client.update_credentials.return_value = None
        coordinator._mqtt_client.force_reconnect.return_value = None

        mock_app_api = MagicMock()
        mock_app_api.login = AsyncMock(return_value=True)
        mock_app_api.get_mqtt_credentials = AsyncMock(
            return_value={
                "certificateAccount": "new-account",
                "certificatePassword": "new-pass",
            }
        )

        # Call proactive refresh directly instead of going through
        # _check_credential_age -> async_create_task (avoids timing issues in CI)
        with patch(
            "custom_components.ecoflow_energy.ecoflow.app_api.AppApiClient",
            return_value=mock_app_api,
        ):
            await coordinator._proactive_credential_refresh()

        log = coordinator.event_log
        assert any(e["type"] == "credential_proactive_ok" for e in log)
        mock_app_api.login.assert_called_once()
        mock_app_api.get_mqtt_credentials.assert_called_once()

    async def test_credential_age_check_schedules_refresh_when_old(
        self,
        hass: HomeAssistant,
    ) -> None:
        """_check_credential_age logs event when credentials are old enough."""
        entry = self._create_app_auth_entry(hass)
        coordinator = EcoFlowDeviceCoordinator(hass, entry, MOCK_POWEROCEAN_DEVICE)
        # Use a fixed monotonic value far in the past via mock to guarantee
        # age > CREDENTIAL_MAX_AGE_S regardless of CI system clock.
        coordinator._credential_obtained_ts = 1.0  # fixed positive value

        # Replace the coroutine method with a sync no-op to avoid async scheduling
        # issues. Deliberate: the replacement is sync on purpose (so calling it
        # here does not leave an unawaited coroutine behind), which is exactly
        # what these two codes complain about.
        coordinator._proactive_credential_refresh = (
            lambda: None  # type: ignore[assignment, return-value]
        )
        with (
            patch.object(hass, "async_create_task") as mock_task,
            patch(
                "custom_components.ecoflow_energy.coordinator.time.monotonic",
                return_value=1.0 + CREDENTIAL_MAX_AGE_S + 100,
            ),
        ):
            coordinator._check_credential_age()

        log = coordinator.event_log
        assert any(e["type"] == "credential_proactive_refresh" for e in log)
        mock_task.assert_called_once()

        # Clean up re-scheduled timer
        if coordinator._credential_refresh_unsub is not None:
            coordinator._credential_refresh_unsub.cancel()

    async def test_proactive_refresh_failure_graceful(
        self,
        hass: HomeAssistant,
    ) -> None:
        """Proactive refresh failure does not mark device unavailable."""
        entry = self._create_app_auth_entry(hass)
        coordinator = EcoFlowDeviceCoordinator(hass, entry, MOCK_POWEROCEAN_DEVICE)
        coordinator._auth_method = "app"
        coordinator._mqtt_client = MagicMock()
        coordinator._mqtt_client.cert_account = "old"
        coordinator._device_available = True

        mock_app_api = MagicMock()
        mock_app_api.login = AsyncMock(return_value=False)

        with patch(
            "custom_components.ecoflow_energy.ecoflow.app_api.AppApiClient",
            return_value=mock_app_api,
        ):
            await coordinator._proactive_credential_refresh()

        # Device must still be available after failed proactive refresh
        assert coordinator._device_available is True
        log = coordinator.event_log
        assert any(e["type"] == "credential_proactive_fail" for e in log)

    async def test_schedule_credential_refresh_noop_when_shutdown(
        self,
        hass: HomeAssistant,
    ) -> None:
        """_schedule_credential_refresh does nothing after shutdown."""
        entry = self._create_app_auth_entry(hass)
        coordinator = EcoFlowDeviceCoordinator(hass, entry, MOCK_POWEROCEAN_DEVICE)
        coordinator._shutdown = True
        coordinator._schedule_credential_refresh()
        assert coordinator._credential_refresh_unsub is None

    async def test_check_credential_age_noop_when_shutdown(
        self,
        hass: HomeAssistant,
    ) -> None:
        """_check_credential_age returns early after shutdown (no reschedule)."""
        entry = self._create_app_auth_entry(hass)
        coordinator = EcoFlowDeviceCoordinator(hass, entry, MOCK_POWEROCEAN_DEVICE)
        coordinator._shutdown = True
        coordinator._credential_obtained_ts = 1.0
        with patch(
            "custom_components.ecoflow_energy.coordinator.time.monotonic",
            return_value=1.0 + CREDENTIAL_MAX_AGE_S + 100,
        ):
            coordinator._check_credential_age()
        assert coordinator._credential_refresh_unsub is None
        assert coordinator.event_log == []

    def _app_auth_coordinator_no_creds(
        self, hass: HomeAssistant
    ) -> tuple[EcoFlowDeviceCoordinator, MockConfigEntry]:
        """Coordinator on an app-auth entry with empty email/password."""
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="EcoFlow Energy",
            data={
                CONF_AUTH_METHOD: AUTH_METHOD_APP,
                CONF_MODE: MODE_ENHANCED,
                CONF_EMAIL: "",
                CONF_PASSWORD: "",
                CONF_USER_ID: "user123",
                CONF_DEVICES: [MOCK_POWEROCEAN_DEVICE],
            },
            unique_id="no-creds-refresh",
        )
        entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(hass, entry, MOCK_POWEROCEAN_DEVICE)
        coordinator._auth_method = AUTH_METHOD_APP
        coordinator._mqtt_client = MagicMock()
        coordinator._mqtt_client.cert_account = "old-account"
        coordinator._mqtt_client.wss_mode = False
        # The address is unchanged unless a test says otherwise. A bare
        # MagicMock is truthy, which would make every refresh look like the
        # account had been moved to another server.
        coordinator._mqtt_client.update_broker.return_value = False
        return coordinator, entry

    async def test_reactive_refresh_missing_credentials_triggers_reauth(
        self,
        hass: HomeAssistant,
    ) -> None:
        """App-auth reactive refresh without stored credentials goes to reauth."""
        coordinator, entry = self._app_auth_coordinator_no_creds(hass)
        with patch.object(entry, "async_start_reauth") as mock_reauth:
            await coordinator._refresh_mqtt_credentials()
        mock_reauth.assert_called_once()
        assert isinstance(coordinator._mqtt_client, MagicMock)
        coordinator._mqtt_client.update_credentials.assert_not_called()

    async def test_reactive_refresh_login_failure_triggers_reauth(
        self,
        hass: HomeAssistant,
    ) -> None:
        """App-auth reactive refresh with failing login goes to reauth."""
        entry = self._create_app_auth_entry(hass)
        coordinator = EcoFlowDeviceCoordinator(hass, entry, MOCK_POWEROCEAN_DEVICE)
        coordinator._auth_method = AUTH_METHOD_APP
        coordinator._mqtt_client = MagicMock()

        mock_app_api = MagicMock()
        mock_app_api.login = AsyncMock(return_value=False)
        mock_app_api.unreachable = False  # a refusal, not a missing answer
        with (
            patch(
                "custom_components.ecoflow_energy.ecoflow.app_api.AppApiClient",
                return_value=mock_app_api,
            ),
            patch.object(entry, "async_start_reauth") as mock_reauth,
        ):
            await coordinator._refresh_mqtt_credentials()
        mock_reauth.assert_called_once()
        coordinator._mqtt_client.update_credentials.assert_not_called()

    async def test_reactive_refresh_no_credentials_logs_fail_and_reauth(
        self,
        hass: HomeAssistant,
    ) -> None:
        """App-auth reactive refresh with no portal creds logs fail + reauth."""
        entry = self._create_app_auth_entry(hass)
        coordinator = EcoFlowDeviceCoordinator(hass, entry, MOCK_POWEROCEAN_DEVICE)
        coordinator._auth_method = AUTH_METHOD_APP
        coordinator._mqtt_client = MagicMock()

        mock_app_api = MagicMock()
        mock_app_api.login = AsyncMock(return_value=True)
        mock_app_api.get_mqtt_credentials = AsyncMock(return_value=None)
        mock_app_api.unreachable = False  # a refusal, not a missing answer
        with (
            patch(
                "custom_components.ecoflow_energy.ecoflow.app_api.AppApiClient",
                return_value=mock_app_api,
            ),
            patch.object(entry, "async_start_reauth") as mock_reauth,
        ):
            await coordinator._refresh_mqtt_credentials()
        mock_reauth.assert_called_once()
        assert coordinator.event_log[-1]["type"] == "credential_refresh_fail"
        assert coordinator.event_log[-1]["detail"] == "app-auth, no credentials"

    async def test_proactive_refresh_without_mqtt_client_is_noop(
        self,
        hass: HomeAssistant,
    ) -> None:
        """Proactive refresh without an MQTT client returns silently."""
        entry = self._create_app_auth_entry(hass)
        coordinator = EcoFlowDeviceCoordinator(hass, entry, MOCK_POWEROCEAN_DEVICE)
        await coordinator._proactive_credential_refresh()
        assert coordinator.event_log == []

    async def test_proactive_refresh_missing_credentials_is_noop(
        self,
        hass: HomeAssistant,
    ) -> None:
        """Proactive app-auth refresh without stored credentials does nothing."""
        coordinator, entry = self._app_auth_coordinator_no_creds(hass)
        with patch.object(entry, "async_start_reauth") as mock_reauth:
            await coordinator._proactive_credential_refresh()
        mock_reauth.assert_not_called()
        assert isinstance(coordinator._mqtt_client, MagicMock)
        coordinator._mqtt_client.update_credentials.assert_not_called()
        assert coordinator.event_log == []

    async def test_proactive_refresh_no_credentials_logs_fail(
        self,
        hass: HomeAssistant,
    ) -> None:
        """Proactive app-auth refresh with no portal creds logs the fail event."""
        entry = self._create_app_auth_entry(hass)
        coordinator = EcoFlowDeviceCoordinator(hass, entry, MOCK_POWEROCEAN_DEVICE)
        coordinator._auth_method = AUTH_METHOD_APP
        coordinator._mqtt_client = MagicMock()
        coordinator._mqtt_client.cert_account = "old-account"

        mock_app_api = MagicMock()
        mock_app_api.login = AsyncMock(return_value=True)
        mock_app_api.get_mqtt_credentials = AsyncMock(return_value=None)
        with patch(
            "custom_components.ecoflow_energy.ecoflow.app_api.AppApiClient",
            return_value=mock_app_api,
        ):
            await coordinator._proactive_credential_refresh()
        assert coordinator.event_log[-1]["type"] == "credential_proactive_fail"
        assert coordinator.event_log[-1]["detail"] == "no credentials"
        coordinator._mqtt_client.update_credentials.assert_not_called()


# ===========================================================================
# Snapshot Continuity Layer
# ===========================================================================


class TestSnapshotContinuity:
    """DeviceSnapshot captures, persistence, expiry, and recovery."""

    async def test_snapshot_initial_state(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """New coordinator has an empty snapshot."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        snapshot = coordinator.snapshot
        assert snapshot.data == {}
        assert snapshot.captured_at == 0.0
        assert snapshot.source == ""
        assert snapshot.key_count == 0

    async def test_snapshot_capture_on_mqtt(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """_apply_data captures a snapshot with source='mqtt'."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        with patch.object(coordinator, "async_set_updated_data"):
            coordinator._apply_data({"soc": 85.0, "watts_in_sum": 200.0})

        snapshot = coordinator.snapshot
        assert snapshot.data == {"soc": 85.0, "watts_in_sum": 200.0}
        assert snapshot.source == "mqtt"
        assert snapshot.captured_at > 0
        assert snapshot.key_count == 2

    async def test_snapshot_capture_on_http(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
        mock_iot_api,
        mock_mqtt_client,
        mock_http_client,
    ) -> None:
        """HTTP polling captures a snapshot with source='http'."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        await coordinator.async_setup()

        data = await coordinator._async_update_data()
        assert data  # sanity check

        snapshot = coordinator.snapshot
        assert snapshot.source == "http"
        assert snapshot.captured_at > 0
        assert snapshot.key_count > 0
        assert "soc" in snapshot.data

    async def test_snapshot_persists_during_stale(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Snapshot data remains populated when MQTT goes stale."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        # Simulate data received
        with patch.object(coordinator, "async_set_updated_data"):
            coordinator._apply_data({"solar_w": 1500.0})

        # Push time past stale threshold (but before hard unavailable)
        coordinator._last_mqtt_ts = 1000.0
        coordinator._mqtt_client = MagicMock()
        coordinator._mqtt_client.is_connected.return_value = True
        coordinator._mqtt_client.reconnect_attempts = 0
        coordinator._last_stale_reconnect_ts = 0.0

        with patch(
            "custom_components.ecoflow_energy.coordinator.time.monotonic",
            return_value=1000.0 + STALE_THRESHOLD_S + 10,
        ):
            coordinator._check_stale()
            assert coordinator._stale_check_unsub is not None
            coordinator._stale_check_unsub.cancel()

        # Snapshot data must still be available (stale, not hard unavailable)
        assert coordinator.snapshot.data != {}
        assert coordinator.snapshot.key_count > 0

    async def test_snapshot_persists_during_degraded(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Snapshot data remains populated during the degraded stage."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        with patch.object(coordinator, "async_set_updated_data"):
            coordinator._apply_data({"solar_w": 1200.0})

        # Push time past soft_unavailable (degraded) but before hard_unavailable
        coordinator._last_mqtt_ts = 1000.0
        coordinator._mqtt_client = MagicMock()
        coordinator._mqtt_client.is_connected.return_value = True
        coordinator._mqtt_client.reconnect_attempts = 0
        coordinator._last_stale_reconnect_ts = 0.0

        with patch(
            "custom_components.ecoflow_energy.coordinator.time.monotonic",
            return_value=1000.0 + SOFT_UNAVAILABLE_S + 10,
        ):
            coordinator._check_stale()
            assert coordinator._stale_check_unsub is not None
            coordinator._stale_check_unsub.cancel()

        # Data should persist in degraded stage (not yet hard unavailable)
        assert coordinator.snapshot.data != {}
        assert coordinator._device_available is True  # degraded, not unavailable

    async def test_snapshot_expires_at_hard_unavailable(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Snapshot data is cleared at hard unavailable, but metadata preserved."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        with patch.object(coordinator, "async_set_updated_data"):
            coordinator._apply_data({"solar_w": 900.0})

        original_captured_at = coordinator.snapshot.captured_at
        original_source = coordinator.snapshot.source

        # Push time past hard_unavailable
        coordinator._last_mqtt_ts = 1000.0
        coordinator._mqtt_client = MagicMock()
        coordinator._mqtt_client.is_connected.return_value = True
        coordinator._mqtt_client.reconnect_attempts = 0
        coordinator._last_stale_reconnect_ts = 0.0

        with patch(
            "custom_components.ecoflow_energy.coordinator.time.monotonic",
            return_value=1000.0 + HARD_UNAVAILABLE_S + 10,
        ):
            coordinator._check_stale()
            assert coordinator._stale_check_unsub is not None
            coordinator._stale_check_unsub.cancel()

        # Data should be expired
        assert coordinator.snapshot.data == {}
        assert coordinator.snapshot.key_count == 0
        # Metadata should be preserved
        assert coordinator.snapshot.captured_at == original_captured_at
        assert coordinator.snapshot.source == original_source
        assert coordinator._device_available is False

    async def test_snapshot_recovers_on_fresh_data(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """After expiry, fresh MQTT data re-populates the snapshot."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        # Initial data + expiry
        with patch.object(coordinator, "async_set_updated_data"):
            coordinator._apply_data({"solar_w": 500.0})

        coordinator._last_mqtt_ts = 1000.0
        coordinator._mqtt_client = MagicMock()
        coordinator._mqtt_client.is_connected.return_value = True
        coordinator._mqtt_client.reconnect_attempts = 0
        coordinator._last_stale_reconnect_ts = 0.0

        with patch(
            "custom_components.ecoflow_energy.coordinator.time.monotonic",
            return_value=1000.0 + HARD_UNAVAILABLE_S + 10,
        ):
            coordinator._check_stale()
            assert coordinator._stale_check_unsub is not None
            coordinator._stale_check_unsub.cancel()

        assert coordinator.snapshot.data == {}

        # Recovery: fresh data arrives
        with patch.object(coordinator, "async_set_updated_data"):
            coordinator._apply_data({"solar_w": 1800.0, "grid_w": -200.0})

        snapshot = coordinator.snapshot
        assert snapshot.data != {}
        assert snapshot.source == "mqtt"
        assert snapshot.captured_at > 0
        # key_count may be > 2 due to energy integrator adding derived keys
        assert snapshot.key_count >= 2
        assert snapshot.data["solar_w"] == 1800.0

    async def test_snapshot_diagnostics(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Diagnostics output includes snapshot metadata."""
        from custom_components.ecoflow_energy.diagnostics import _device_diagnostics

        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        with patch.object(coordinator, "async_set_updated_data"):
            coordinator._apply_data({"soc": 75.0})

        result = _device_diagnostics(coordinator)

        assert "snapshot" in result
        snap_diag = result["snapshot"]
        assert snap_diag["source"] == "mqtt"
        assert snap_diag["captured"] is True
        assert snap_diag["key_count"] >= 1
        assert isinstance(snap_diag["age_s"], float)
        assert snap_diag["age_s"] >= 0

    async def test_snapshot_diagnostics_initial(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Diagnostics for a fresh coordinator shows no snapshot."""
        from custom_components.ecoflow_energy.diagnostics import _device_diagnostics

        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        result = _device_diagnostics(coordinator)

        snap_diag = result["snapshot"]
        assert snap_diag["source"] == "none"
        assert snap_diag["captured"] is False
        assert snap_diag["age_s"] is None
        assert snap_diag["key_count"] == 0


# ===========================================================================
# Delta 3 MQTT message parsing (_parse_message)
# ===========================================================================


class TestDelta3ParseMessage:
    """Delta 3 push and get_reply routing through _parse_message."""

    @staticmethod
    def _encode(obj: dict) -> bytes:
        import json

        return json.dumps(obj).encode()

    def _coordinator(
        self, hass: HomeAssistant, entry: MockConfigEntry
    ) -> EcoFlowDeviceCoordinator:
        return EcoFlowDeviceCoordinator(hass, entry, MOCK_DELTA3_DEVICE)

    async def test_quota_push_param_wrapper(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """A /quota push with a `param` wrapper is mapped through the field map."""
        standard_config_entry.add_to_hass(hass)
        coordinator = self._coordinator(hass, standard_config_entry)

        topic = "/open/acct/D3M1TEST00000001/quota"
        payload = self._encode(
            {"cmdId": 1, "cmdFunc": 254, "param": {"cmsBattSoc": 82, "powInSumW": 640}}
        )

        parsed = coordinator._parse_message(topic, payload)
        assert parsed == {"cms_batt_soc": 82, "pow_in_sum_w": 640}

    async def test_quota_push_params_wrapper(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """A /quota push with a `params` wrapper (no `param`) is mapped too."""
        standard_config_entry.add_to_hass(hass)
        coordinator = self._coordinator(hass, standard_config_entry)

        topic = "/open/acct/D3M1TEST00000001/quota"
        payload = self._encode({"params": {"cmsBattSoc": 55}})

        parsed = coordinator._parse_message(topic, payload)
        assert parsed == {"cms_batt_soc": 55}

    async def test_quota_push_flat_dict_fallback(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """A flat /quota push (no param/params) falls back to the top-level dict."""
        standard_config_entry.add_to_hass(hass)
        coordinator = self._coordinator(hass, standard_config_entry)

        topic = "/open/acct/D3M1TEST00000001/quota"
        payload = self._encode({"cmsBattSoc": 73, "flowInfo12v": 14})

        parsed = coordinator._parse_message(topic, payload)
        assert parsed == {"cms_batt_soc": 73, "dc_12v_out_flow": 1}

    async def test_quota_push_non_dict_param_falls_through(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """A non-dict `param` value does not crash; parsing falls back safely."""
        standard_config_entry.add_to_hass(hass)
        coordinator = self._coordinator(hass, standard_config_entry)

        topic = "/open/acct/D3M1TEST00000001/quota"
        payload = self._encode({"param": "garbage", "cmsBattSoc": 61})

        parsed = coordinator._parse_message(topic, payload)
        assert parsed == {"cms_batt_soc": 61}

    async def test_get_reply_quota_map(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """A get_reply with a quotaMap is mapped through the field map."""
        standard_config_entry.add_to_hass(hass)
        coordinator = self._coordinator(hass, standard_config_entry)

        topic = "/app/user123/D3M1TEST00000001/thing/property/get_reply"
        payload = self._encode(
            {"data": {"quotaMap": {"cmsBattSoc": 90, "powOutSumW": 120}}}
        )

        parsed = coordinator._parse_message(topic, payload)
        assert parsed == {"cms_batt_soc": 90, "pow_out_sum_w": 120}

    async def test_set_ack_unparseable_payload_is_silent(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """A set_reply payload that is not a ConfigWriteAck logs nothing extra."""
        standard_config_entry.add_to_hass(hass)
        coordinator = self._coordinator(hass, standard_config_entry)

        coordinator._check_config_write_ack(b"\x00garbage-not-a-frame")

        assert not any(e["type"] == "set_rejected" for e in coordinator.event_log)

    async def test_set_ack_applied_is_silent(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """An applied ack (config_ok=1) produces no set_rejected event."""
        standard_config_entry.add_to_hass(hass)
        coordinator = self._coordinator(hass, standard_config_entry)

        pdata = bytes(
            bytearray(encode_field_varint(1, 33)) + bytearray(encode_field_varint(2, 1))
        )
        payload = _build_proto_frame(254, 18, pdata)

        coordinator._check_config_write_ack(payload)

        assert not any(e["type"] == "set_rejected" for e in coordinator.event_log)

    async def test_set_ack_rejected_logs_event(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """A rejected ack (config_ok != 1) logs a set_rejected event."""
        standard_config_entry.add_to_hass(hass)
        coordinator = self._coordinator(hass, standard_config_entry)

        pdata = bytes(
            bytearray(encode_field_varint(1, 33)) + bytearray(encode_field_varint(2, 2))
        )
        payload = _build_proto_frame(254, 18, pdata)

        coordinator._check_config_write_ack(payload)

        log = coordinator.event_log
        assert log[-1]["type"] == "set_rejected"
        assert log[-1]["detail"] == "field=33"

    async def test_set_reply_topic_routes_to_ack_check(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """A Delta 3 set_reply message triggers the ack check via _on_mqtt_message."""
        standard_config_entry.add_to_hass(hass)
        coordinator = self._coordinator(hass, standard_config_entry)

        pdata = bytes(
            bytearray(encode_field_varint(1, 34)) + bytearray(encode_field_varint(2, 0))
        )
        payload = _build_proto_frame(254, 18, pdata)
        topic = "/app/user123/D3M1TEST00000001/thing/property/set_reply"

        coordinator._on_mqtt_message(topic, payload)

        types = [e["type"] for e in coordinator.event_log]
        assert "set_reply" in types
        assert "set_rejected" in types


# ===========================================================================
# Developer-auth credential refresh (reactive + proactive)
# ===========================================================================


class TestDeveloperCredentialRefresh:
    """Developer-auth branches of _refresh_mqtt_credentials and
    _proactive_credential_refresh (IoT API instead of app login)."""

    def _coordinator(
        self, hass: HomeAssistant, entry: MockConfigEntry
    ) -> EcoFlowDeviceCoordinator:
        entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(hass, entry, MOCK_DELTA_DEVICE)
        coordinator._mqtt_client = MagicMock()
        coordinator._mqtt_client.cert_account = "old-account"
        coordinator._mqtt_client.wss_mode = False
        # The address is unchanged unless a test says otherwise. A bare
        # MagicMock is truthy, which would make every refresh look like the
        # account had been moved to another server.
        coordinator._mqtt_client.update_broker.return_value = False
        return coordinator

    async def test_reactive_refresh_without_mqtt_client_is_noop(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """_refresh_mqtt_credentials without an MQTT client returns silently."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        await coordinator._refresh_mqtt_credentials()
        assert coordinator.event_log == []

    async def test_reactive_refresh_without_iot_api_is_noop(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Developer-auth refresh without an IoT API client returns silently."""
        coordinator = self._coordinator(hass, standard_config_entry)
        coordinator._iot_api = None

        await coordinator._refresh_mqtt_credentials()

        assert isinstance(coordinator._mqtt_client, MagicMock)
        coordinator._mqtt_client.update_credentials.assert_not_called()
        assert coordinator.event_log == []

    async def test_reactive_refresh_success_updates_credentials(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Successful refresh updates the MQTT credentials and bumps the ts."""
        coordinator = self._coordinator(hass, standard_config_entry)
        coordinator._iot_api = MagicMock()
        coordinator._iot_api.refresh_credentials = AsyncMock(
            return_value={
                "certificateAccount": "new-account",
                "certificatePassword": "test_password",
            }
        )

        with (
            patch.object(standard_config_entry, "async_start_reauth") as mock_reauth,
            patch(
                "custom_components.ecoflow_energy.coordinator.time.monotonic",
                return_value=5000.0,
            ),
        ):
            await coordinator._refresh_mqtt_credentials()

        assert isinstance(coordinator._mqtt_client, MagicMock)
        coordinator._mqtt_client.update_credentials.assert_called_once_with(
            "new-account",
            "test_password",
        )
        assert coordinator._credential_obtained_ts == 5000.0
        assert coordinator.event_log[-1]["type"] == "credential_refresh_ok"
        assert coordinator.event_log[-1]["detail"] == "developer-auth"
        mock_reauth.assert_not_called()

    async def test_reactive_refresh_failure_triggers_reauth(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Failed refresh logs a fail event and triggers re-authentication."""
        coordinator = self._coordinator(hass, standard_config_entry)
        coordinator._iot_api = MagicMock()
        coordinator._iot_api.refresh_credentials = AsyncMock(return_value=None)
        coordinator._iot_api.unreachable = False  # a refusal, not a missing answer

        with patch.object(standard_config_entry, "async_start_reauth") as mock_reauth:
            await coordinator._refresh_mqtt_credentials()

        assert isinstance(coordinator._mqtt_client, MagicMock)
        coordinator._mqtt_client.update_credentials.assert_not_called()
        assert coordinator.event_log[-1]["type"] == "credential_refresh_fail"
        assert coordinator.event_log[-1]["detail"] == "developer-auth"
        mock_reauth.assert_called_once()

    async def test_proactive_refresh_without_iot_api_is_noop(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Proactive developer refresh without an IoT API client returns silently."""
        coordinator = self._coordinator(hass, standard_config_entry)
        coordinator._iot_api = None

        await coordinator._proactive_credential_refresh()

        assert isinstance(coordinator._mqtt_client, MagicMock)
        coordinator._mqtt_client.update_credentials.assert_not_called()
        assert coordinator.event_log == []

    async def test_refresh_adopts_a_broker_that_moved(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """A rotated certificate can name a different server (#184).

        Adopting the new credentials while keeping the old address is the
        one combination that cannot work, so a moved address forces a
        reconnect exactly like a changed account does.
        """
        coordinator = self._coordinator(hass, standard_config_entry)
        assert isinstance(coordinator._mqtt_client, MagicMock)
        coordinator._mqtt_client.update_broker.return_value = True
        coordinator._iot_api = MagicMock()
        coordinator._iot_api.refresh_credentials = AsyncMock(
            return_value={
                "certificateAccount": "old-account",
                "certificatePassword": "test_rotated_password",
                "url": "mqtt-a.ecoflow.com",
                "port": 8085,
                "protocol": "mqtts",
            }
        )

        with (
            patch.object(hass, "async_add_executor_job") as mock_exec,
            patch(
                "custom_components.ecoflow_energy.coordinator.time.monotonic",
                return_value=6000.0,
            ),
        ):
            await coordinator._proactive_credential_refresh()

        coordinator._mqtt_client.update_broker.assert_called_once_with(
            ("mqtt-a.ecoflow.com", 8085, "/mqtt")
        )
        mock_exec.assert_called_once_with(coordinator._mqtt_client.force_reconnect)

    async def test_reactive_refresh_adopts_the_broker_too(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """The path taken after an auth failure reads the same field."""
        coordinator = self._coordinator(hass, standard_config_entry)
        coordinator._iot_api = MagicMock()
        coordinator._iot_api.refresh_credentials = AsyncMock(
            return_value={
                "certificateAccount": "new-account",
                "certificatePassword": "pw",
                "url": "mqtt-a.ecoflow.com",
                "port": 8085,
                "protocol": "mqtts",
            }
        )

        await coordinator._refresh_mqtt_credentials()

        assert isinstance(coordinator._mqtt_client, MagicMock)
        coordinator._mqtt_client.update_broker.assert_called_once_with(
            ("mqtt-a.ecoflow.com", 8085, "/mqtt")
        )

    async def test_proactive_refresh_same_account_no_reconnect(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Unchanged account: credentials updated, but NO forced reconnect.

        This asymmetry is intentional: only an account change forces a
        reconnect, unlike the reactive path which never reconnects itself.
        """
        coordinator = self._coordinator(hass, standard_config_entry)
        coordinator._iot_api = MagicMock()
        coordinator._iot_api.refresh_credentials = AsyncMock(
            return_value={
                "certificateAccount": "old-account",
                "certificatePassword": "test_rotated_password",
            }
        )

        with (
            patch.object(hass, "async_add_executor_job") as mock_exec,
            patch(
                "custom_components.ecoflow_energy.coordinator.time.monotonic",
                return_value=6000.0,
            ),
        ):
            await coordinator._proactive_credential_refresh()

        assert isinstance(coordinator._mqtt_client, MagicMock)
        coordinator._mqtt_client.update_credentials.assert_called_once_with(
            "old-account",
            "test_rotated_password",
        )
        assert coordinator._credential_obtained_ts == 6000.0
        assert coordinator.event_log[-1]["type"] == "credential_proactive_ok"
        assert coordinator.event_log[-1]["detail"] == "developer-auth"
        mock_exec.assert_not_called()

    async def test_proactive_refresh_account_change_forces_reconnect(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Changed account: credentials updated AND force_reconnect dispatched."""
        coordinator = self._coordinator(hass, standard_config_entry)
        coordinator._iot_api = MagicMock()
        coordinator._iot_api.refresh_credentials = AsyncMock(
            return_value={
                "certificateAccount": "new-account",
                "certificatePassword": "test_password",
            }
        )

        with patch.object(hass, "async_add_executor_job") as mock_exec:
            await coordinator._proactive_credential_refresh()

        assert isinstance(coordinator._mqtt_client, MagicMock)
        coordinator._mqtt_client.update_credentials.assert_called_once_with(
            "new-account",
            "test_password",
        )
        mock_exec.assert_called_once_with(
            coordinator._mqtt_client.force_reconnect,
        )
        assert coordinator.event_log[-1]["type"] == "credential_proactive_ok"

    async def test_proactive_refresh_failure_no_reauth(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Failed proactive refresh logs a fail event but never triggers reauth."""
        coordinator = self._coordinator(hass, standard_config_entry)
        coordinator._iot_api = MagicMock()
        coordinator._iot_api.refresh_credentials = AsyncMock(return_value=None)

        with patch.object(standard_config_entry, "async_start_reauth") as mock_reauth:
            await coordinator._proactive_credential_refresh()

        assert isinstance(coordinator._mqtt_client, MagicMock)
        coordinator._mqtt_client.update_credentials.assert_not_called()
        assert coordinator.event_log[-1]["type"] == "credential_proactive_fail"
        assert coordinator.event_log[-1]["detail"] == "api failed"
        mock_reauth.assert_not_called()


# ===========================================================================
# A refresh with no answer asks for nothing, and stops at unload
# ===========================================================================

_REFRESHED_CREDS = {
    "certificateAccount": "new-account",
    "certificatePassword": "test_password",
}
_APP_PATH = "custom_components.ecoflow_energy.ecoflow.app_api.AppApiClient"


class TestCredentialRefreshNoAnswerAndUnload:
    """Only a refusal asks for a sign-in; a refresh never outlives its entry."""

    def _coordinator(
        self,
        hass: HomeAssistant,
        mode: str,
        standard_entry: MockConfigEntry,
    ) -> tuple[EcoFlowDeviceCoordinator, MockConfigEntry, MagicMock]:
        """A coordinator for one auth mode and the mock its refresh awaits."""
        if mode == "app":
            entry = MockConfigEntry(
                domain=DOMAIN,
                title="EcoFlow Energy",
                data={
                    CONF_AUTH_METHOD: AUTH_METHOD_APP,
                    CONF_MODE: MODE_ENHANCED,
                    CONF_EMAIL: "test@example.com",
                    CONF_PASSWORD: "test_password",
                    CONF_USER_ID: "user123",
                    CONF_DEVICES: [MOCK_POWEROCEAN_DEVICE],
                },
                unique_id="test@example.com",
            )
            device = MOCK_POWEROCEAN_DEVICE
        else:
            entry = standard_entry
            device = MOCK_DELTA_DEVICE
        entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(hass, entry, device)
        if mode == "app":
            coordinator._auth_method = AUTH_METHOD_APP
        coordinator._mqtt_client = MagicMock()
        coordinator._mqtt_client.cert_account = "old-account"
        coordinator._mqtt_client.wss_mode = False
        coordinator._mqtt_client.update_broker.return_value = False
        api = MagicMock()
        api.unreachable = False
        if mode == "app":
            api.login = AsyncMock(return_value=True)
            api.get_mqtt_credentials = AsyncMock(return_value=_REFRESHED_CREDS)
        else:
            coordinator._iot_api = api
            api.refresh_credentials = AsyncMock(return_value=_REFRESHED_CREDS)
        return coordinator, entry, api

    @pytest.mark.parametrize(
        ("mode", "stage", "detail"),
        [
            ("app", "login", "app-auth, no answer"),
            ("app", "certificate", "app-auth, no answer"),
            ("developer", "refresh", "developer-auth, no answer"),
        ],
    )
    async def test_reactive_refresh_without_an_answer_does_not_ask_for_sign_in(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
        caplog: pytest.LogCaptureFixture,
        mode: str,
        stage: str,
        detail: str,
    ) -> None:
        """No answer from the login or key service is not a refusal."""
        coordinator, entry, api = self._coordinator(hass, mode, standard_config_entry)
        api.unreachable = True
        if stage == "login":
            api.login = AsyncMock(return_value=False)
        elif stage == "certificate":
            api.get_mqtt_credentials = AsyncMock(return_value=None)
        else:
            api.refresh_credentials = AsyncMock(return_value=None)

        with (
            patch(_APP_PATH, return_value=api),
            patch.object(entry, "async_start_reauth") as mock_reauth,
            caplog.at_level(logging.WARNING),
        ):
            await coordinator._refresh_mqtt_credentials()

        mock_reauth.assert_not_called()
        assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []
        assert isinstance(coordinator._mqtt_client, MagicMock)
        coordinator._mqtt_client.update_credentials.assert_not_called()
        assert coordinator.event_log[-1]["type"] == "credential_refresh_retry"
        assert coordinator.event_log[-1]["detail"] == detail

    async def test_the_next_refusal_after_an_outage_refreshes_the_credentials(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """An outage leaves nothing behind: the next call refreshes, and a
        refusal after it still asks for a sign-in."""
        coordinator, entry, api = self._coordinator(
            hass, "developer", standard_config_entry
        )
        answers = iter([(None, True), (_REFRESHED_CREDS, False), (None, False)])

        async def refresh() -> dict[str, str] | None:
            creds, unreachable = next(answers)
            api.unreachable = unreachable
            return creds

        api.refresh_credentials = refresh

        with patch.object(entry, "async_start_reauth") as mock_reauth:
            await coordinator._refresh_mqtt_credentials()
            mock_reauth.assert_not_called()
            assert isinstance(coordinator._mqtt_client, MagicMock)
            coordinator._mqtt_client.update_credentials.assert_not_called()

            await coordinator._refresh_mqtt_credentials()
            coordinator._mqtt_client.update_credentials.assert_called_once_with(
                "new-account", "test_password"
            )
            assert coordinator.event_log[-1]["type"] == "credential_refresh_ok"
            mock_reauth.assert_not_called()

            await coordinator._refresh_mqtt_credentials()
            mock_reauth.assert_called_once()

    @pytest.mark.parametrize("how", ["client_gone", "shutdown_flag"])
    @pytest.mark.parametrize(
        "method", ["_refresh_mqtt_credentials", "_proactive_credential_refresh"]
    )
    @pytest.mark.parametrize(
        ("mode", "stage", "succeeds"),
        [
            ("app", "login", True),
            ("app", "login", False),
            ("app", "certificate", True),
            ("app", "certificate", False),
            ("developer", "refresh", True),
            ("developer", "refresh", False),
        ],
    )
    async def test_refresh_stops_when_the_entry_was_unloaded(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
        mode: str,
        stage: str,
        succeeds: bool,
        method: str,
        how: str,
    ) -> None:
        """Unload during an await: no exception, no update, no prompt."""
        coordinator, entry, api = self._coordinator(hass, mode, standard_config_entry)
        client = coordinator._mqtt_client
        assert isinstance(client, MagicMock)

        def unload() -> None:
            if how == "client_gone":
                coordinator._mqtt_client = None
            else:
                coordinator._shutdown = True

        async def login() -> bool:
            if stage == "login":
                unload()
            return succeeds if stage == "login" else True

        async def certificate() -> dict[str, str] | None:
            if stage == "certificate":
                unload()
            return _REFRESHED_CREDS if succeeds else None

        async def refresh() -> dict[str, str] | None:
            unload()
            return _REFRESHED_CREDS if succeeds else None

        if mode == "app":
            api.login = login
            api.get_mqtt_credentials = certificate
        else:
            api.refresh_credentials = refresh

        with (
            patch(_APP_PATH, return_value=api),
            patch.object(entry, "async_start_reauth") as mock_reauth,
        ):
            await getattr(coordinator, method)()

        mock_reauth.assert_not_called()
        client.update_credentials.assert_not_called()
        assert coordinator.event_log == []


# ===========================================================================
# Malformed protobuf frames through _parse_message
# ===========================================================================


class TestMalformedProtoMessages:
    """Garbage or truncated binary frames must return None without raising."""

    _GARBAGE = [
        b"",
        b"\x80",
        b"\x0a\x80",
        b"\x0a\x05\x08",
        b"\x0a\x02\x2d\x00",
        b"\x08" + b"\xff" * 11,
    ]

    async def test_powerocean_get_reply_garbage(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        topic = "/app/user123/SN001/thing/property/get_reply"
        for payload in self._GARBAGE:
            assert coordinator._parse_message(topic, payload) is None

    async def test_device_property_garbage_per_device_type(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        standard_config_entry.add_to_hass(hass)
        for device in (
            MOCK_POWEROCEAN_DEVICE,
            MOCK_DELTA_DEVICE,
            MOCK_DELTA3_DEVICE,
            MOCK_SMARTPLUG_DEVICE,
            MOCK_STREAM_DEVICE,
        ):
            coordinator = EcoFlowDeviceCoordinator(hass, standard_config_entry, device)
            topic = f"/app/device/property/{device['sn']}"
            for payload in self._GARBAGE:
                assert coordinator._parse_message(topic, payload) is None


# ===========================================================================
# Raw Frame Capture (diagnostics)
# ===========================================================================


class TestRawFrameCapture:
    """A device variant can only be diagnosed against the bytes it sends."""

    def _frame(self, sn: str, filler: int = 0) -> bytes:
        """Build a protobuf-shaped frame that carries the serial in ASCII."""
        return b"\x0a" + bytes([len(sn)]) + sn.encode() + b"\x00" * filler

    async def test_enhanced_frame_is_captured(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """An Enhanced Mode protobuf frame lands in the ring buffer."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        payload = self._frame(coordinator.device_sn)

        coordinator._on_mqtt_message(
            f"/app/device/property/{coordinator.device_sn}", payload
        )

        frames = coordinator.raw_frames
        assert len(frames) == 1
        assert frames[0]["size"] == len(payload)
        assert frames[0]["topic"] == "property"
        assert frames[0]["parsed_keys"] == 0

    async def test_serial_is_masked_in_captured_frame(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """The serial never reaches the diagnostics buffer, byte count is kept."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        sn = coordinator.device_sn

        coordinator._on_mqtt_message(f"/app/device/property/{sn}", self._frame(sn))

        captured = bytes.fromhex(coordinator.raw_frames[0]["hex"])
        assert sn.encode() not in captured
        assert b"X" * len(sn) in captured

    async def test_frame_is_truncated(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """An oversized frame cannot bloat a diagnostics download."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        payload = self._frame(coordinator.device_sn, filler=RAW_FRAME_MAX_BYTES * 2)

        coordinator._on_mqtt_message(
            f"/app/device/property/{coordinator.device_sn}", payload
        )

        frame = coordinator.raw_frames[0]
        assert len(bytes.fromhex(frame["hex"])) == RAW_FRAME_MAX_BYTES
        assert frame["size"] == len(payload)
        # And the entry says so. The mismatch between `size` and the stored
        # hex always carried the same information, and three STREAM AC 5000
        # downloads were analysed without anyone reading it that way.
        assert frame["truncated"] is True

    async def test_a_bundled_frame_is_kept_whole(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """A frame carrying the full state must survive the capture.

        A STREAM AC 5000 answers a get with one frame of about 1440 B in six
        messages. Under a flat 512 B cap the download held its first third,
        and the fields in the missing part were then read as fields the
        device does not send.
        """
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        payload = _build_bundled_frame(
            1440, (32, 50), (254, 39), (254, 40), (53, 77), (50, 2), (32, 2)
        )

        coordinator._on_mqtt_message(
            f"/app/device/property/{coordinator.device_sn}", payload
        )

        frame = coordinator.raw_frames[0]
        assert frame["size"] == 1440
        assert len(bytes.fromhex(frame["hex"])) == 1440
        assert "truncated" not in frame
        assert len(frame["cmds"]) == 6

    async def test_buffer_is_bounded_per_message_type(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """One message type can never claim more than its own budget."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        topic = f"/app/device/property/{coordinator.device_sn}"
        sent = RAW_FRAME_LOG_PER_KEY_MAX + 20
        clock = itertools.count(1_000_000.0, 3.0)

        with patch(
            "custom_components.ecoflow_energy.ecoflow.frame_capture.time.time",
            side_effect=lambda: next(clock),
        ):
            for _ in range(sent):
                coordinator._on_mqtt_message(topic, self._frame(coordinator.device_sn))

        frames = coordinator.raw_frames
        assert len(frames) == RAW_FRAME_LOG_PER_KEY_MAX
        # The start of the capture survives the thinning; a ring would have
        # dropped it long before the last frame arrived.
        assert frames[0]["ts"] == 1_000_000.0
        # And so does the end, which is the half a reporter looks at after
        # doing something on the device.
        assert frames[-1]["ts"] == 1_000_000.0 + (sent - 1) * 3.0
        sampling = coordinator.raw_frame_sampling
        assert sampling["frames_seen"] == sent
        assert sampling["frames_kept"] == len(frames)

    async def test_a_powerocean_message_set_fits_the_key_budget(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """The key budget has to hold what a device actually produces.

        Buckets are claimed in arrival order and never evicted, so a budget
        that merely matches the number of message types is spent by the
        frequent pushes within seconds and the rare reports - the ones
        bucketing exists to keep - are dropped at the key gate minutes
        later, which is the same failure a shared ring had in a different
        place.

        The message set replayed here is measured, not assumed: a ten
        minute listen-only recording of a PowerOcean (HJ31, 2026-08-01)
        delivered twelve distinct types on `property`, where the decoded
        command table would have suggested seven. On top of that come the
        get-all reply on its own topic class, an unmapped command and an
        accessory report.
        """
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        push = f"/app/device/property/{coordinator.device_sn}"
        get_reply = f"/app/user/{coordinator.device_sn}/thing/property/get_reply"
        # The twelve types the recording actually delivered, in descending
        # frequency - the frequent ones claim their buckets first.
        observed = [
            (53, 14),
            (96, 8),
            (96, 1),
            (241, 5),
            (96, 7),
            (96, 33),
            (96, 34),
            (96, 13),
            (96, 3),
            (209, 51),
            (224, 38),
            (241, 36),
        ]
        traffic = (
            [(get_reply, 96, 1), (get_reply, 96, 33)]
            + [(push, func, cmd) for func, cmd in observed] * 3
            + [(push, 96, 250)]  # a command with no parser yet
            + [(push, 96, 251)]  # an attached accessory's own report
        )
        cmds = iter(traffic)

        def headers(_payload: bytes) -> list[dict[str, int]]:
            _topic, func, cmd = next(cmds)
            return [{"cmd_func": func, "cmd_id": cmd}]

        with patch(
            "custom_components.ecoflow_energy.coordinator.mqtt_ingest."
            "decode_cmd_headers",
            side_effect=headers,
        ):
            for topic, _func, _cmd in traffic:
                coordinator._on_mqtt_message(topic, self._frame(coordinator.device_sn))

        sampling = coordinator.raw_frame_sampling
        assert sampling["frames_dropped_key_budget"] == 0
        assert sampling["keys_tracked"] == 16
        assert sampling["keys_tracked"] < sampling["keys_max"]
        # The two that arrive last are exactly the ones a tight budget loses.
        assert "property:proto/96.250" in sampling["per_key"]
        assert "property:proto/96.251" in sampling["per_key"]

    async def test_frames_beyond_the_key_budget_are_counted_not_hidden(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """A saturated capture must be visible as such in the download.

        Once every bucket is claimed there is nothing left for a new
        message type, and silently dropping it would make a saturated
        capture indistinguishable from a complete one.
        """
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        topic = f"/app/device/property/{coordinator.device_sn}"
        overflow = 3
        sent = RAW_FRAME_LOG_KEYS_MAX + overflow
        cmd_ids = iter(range(sent))

        def headers(_payload: bytes) -> list[dict[str, int]]:
            return [{"cmd_func": 96, "cmd_id": next(cmd_ids)}]

        with patch(
            "custom_components.ecoflow_energy.coordinator.mqtt_ingest."
            "decode_cmd_headers",
            side_effect=headers,
        ):
            for _ in range(sent):
                coordinator._on_mqtt_message(topic, self._frame(coordinator.device_sn))

        sampling = coordinator.raw_frame_sampling
        assert sampling["keys_tracked"] == RAW_FRAME_LOG_KEYS_MAX
        assert sampling["frames_dropped_key_budget"] == overflow
        # Everything that arrived is still accounted for, kept or not.
        assert sampling["frames_seen"] == sent
        assert sampling["frames_kept"] == RAW_FRAME_LOG_KEYS_MAX

    async def test_a_rare_command_survives_the_live_telemetry(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """The reason this buffer is bucketed at all.

        A PowerOcean pushes its live telemetry every few seconds while a
        command such as the EMS report arrives minutes apart. In a single
        ring the rare one is gone long before anybody downloads
        diagnostics, which is why it could not be observed on real
        hardware even though the device was sending it.
        """
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        topic = f"/app/device/property/{coordinator.device_sn}"
        telemetry = [{"cmd_func": 254, "cmd_id": 21}]
        rare = [{"cmd_func": 254, "cmd_id": 17}]
        counter = itertools.count()
        clock = itertools.count(1_000_000.0, 3.0)

        def headers(_payload: bytes) -> list[dict[str, int]]:
            # One rare command per 100 telemetry pushes.
            return rare if next(counter) % 100 == 0 else telemetry

        with (
            patch(
                "custom_components.ecoflow_energy.coordinator.mqtt_ingest."
                "decode_cmd_headers",
                side_effect=headers,
            ),
            patch(
                "custom_components.ecoflow_energy.ecoflow.frame_capture.time.time",
                side_effect=lambda: next(clock),
            ),
        ):
            for _ in range(500):
                coordinator._on_mqtt_message(topic, self._frame(coordinator.device_sn))

        kept = [frame["cmds"][0] for frame in coordinator.raw_frames]
        assert {"cmd_func": 254, "cmd_id": 17} in kept
        assert {"cmd_func": 254, "cmd_id": 21} in kept

    async def test_standard_mode_is_not_captured(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Standard Mode has an HTTP quota path, so no frames are stored."""
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_POWEROCEAN_DEVICE
        )

        coordinator._on_mqtt_message(
            f"/app/device/property/{coordinator.device_sn}",
            self._frame(coordinator.device_sn),
        )

        assert coordinator.raw_frames == []

    async def test_a_json_push_is_captured(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """A device that speaks JSON must not record an empty capture.

        This test used to assert the opposite, on the reasoning that a JSON
        push exposes its keys already. That holds only for the keys the
        parser knows: those reach the reading list, and the ones it does
        not know reach nothing at all. A Delta 2 Max owner switched the
        capture on for 24 hours to answer whether his expansion battery
        reports over this channel, and got a download with no frames in it,
        because his device speaks JSON and this guard dropped every one
        (#287). The probe path for unsupported devices had been keeping
        them all along.
        """
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )

        coordinator._on_mqtt_message(
            f"/app/device/property/{coordinator.device_sn}",
            b'{"params": {"bpSoc": 50}}',
        )

        frames = coordinator.raw_frames
        assert len(frames) == 1
        assert frames[0]["format"] == "json"
        assert bytes.fromhex(frames[0]["hex"]) == b'{"params": {"bpSoc": 50}}'

    async def test_a_json_full_state_answer_is_not_cut_to_a_push_budget(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """The frame a capture is opened for is the whole-state answer.

        A Delta 2 Max answers with 9488 bytes. The first version of the JSON
        capture gave it the single-message budget and kept 1024 of them, so
        the reporter's second recording carried 11 percent of the frame and
        the expansion battery keys start past the cut (#287).
        """
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        body = (
            b'{"operateType":"latestQuotas","data":{"quotaMap":{"k":"'
            + b"x" * 9000
            + b'"}}}'
        )

        coordinator._on_mqtt_message(
            f"/app/user123/{coordinator.device_sn}/thing/property/get_reply", body
        )

        frame = coordinator.raw_frames[0]
        assert frame["size"] == len(body)
        assert "truncated" not in frame
        assert len(bytes.fromhex(frame["hex"])) == len(body)

    async def test_a_json_push_still_gets_the_small_budget(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Only the whole-state answer earns the larger budget.

        An incremental push arrives thousands of times an hour and must not
        claim a budget it cannot demonstrate it needs.
        """
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        body = b'{"params":{"k":"' + b"x" * 9000 + b'"}}'

        coordinator._on_mqtt_message(
            f"/app/device/property/{coordinator.device_sn}", body
        )

        frame = coordinator.raw_frames[0]
        assert frame["truncated"] is True
        assert len(bytes.fromhex(frame["hex"])) == 1024

    async def test_json_and_proto_do_not_share_a_bucket(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Both formats are kept, and neither crowds the other out."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        topic = f"/app/device/property/{coordinator.device_sn}"

        coordinator._on_mqtt_message(topic, b'{"cmdFunc": 32, "cmdId": 2}')
        for _ in range(50):
            coordinator._on_mqtt_message(topic, b"\x0a\x04test")

        formats = {frame.get("format") for frame in coordinator.raw_frames}
        assert formats == {"json", "proto"}


class TestRawFrameCaptureDepth:
    """What the volunteer opt-in buys on a device that has a parser.

    The buffer runs on every Enhanced Mode device either way. The option only
    decides how many frames per message type it keeps, which is the axis the
    field work on the ES2x family needed: those parsers were built from eight
    to ten frames of one message type, where the always-on depth keeps three.
    """

    NOW = 1_800_000_000.0

    def _entry(self, **capture: float | bool) -> MockConfigEntry:
        return MockConfigEntry(
            domain=DOMAIN,
            title="EcoFlow Energy",
            data={
                CONF_AUTH_METHOD: AUTH_METHOD_APP,
                CONF_MODE: MODE_ENHANCED,
                CONF_EMAIL: "test@example.com",
                CONF_PASSWORD: "test_password",
                CONF_USER_ID: "user123",
                CONF_DEVICES: [MOCK_POWEROCEAN_DEVICE],
                **capture,
            },
            unique_id="test@example.com",
        )

    def _per_key_max(self, hass: HomeAssistant, entry: MockConfigEntry) -> int:
        entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(hass, entry, MOCK_POWEROCEAN_DEVICE)
        return coordinator.raw_frame_capture()[1]["per_key_max"]

    async def test_an_open_window_deepens_the_buffer(self, hass: HomeAssistant) -> None:
        """The flag has to reach the buffer, not just the options screen."""
        entry = self._entry(raw_capture=True, raw_capture_until=self.NOW + 3600)

        with patch(
            "custom_components.ecoflow_energy.const.time.time",
            return_value=self.NOW,
        ):
            assert self._per_key_max(hass, entry) == RAW_FRAME_PER_KEY_MAX

    async def test_without_the_flag_the_buffer_stays_shallow(
        self, hass: HomeAssistant
    ) -> None:
        """Nobody pays for a deeper download without asking for it."""
        with patch(
            "custom_components.ecoflow_energy.const.time.time",
            return_value=self.NOW,
        ):
            assert self._per_key_max(hass, self._entry()) == (RAW_FRAME_LOG_PER_KEY_MAX)

    async def test_an_expired_window_does_not_deepen_the_buffer(
        self, hass: HomeAssistant
    ) -> None:
        """The deadline is what counts, not the boolean beside it.

        A flag left set past its deadline must not keep a deeper buffer alive:
        the window is what bounds the memory and the download size, so an
        expired one has to read as off here too.
        """
        entry = self._entry(raw_capture=True, raw_capture_until=self.NOW - 1)

        with patch(
            "custom_components.ecoflow_energy.const.time.time",
            return_value=self.NOW,
        ):
            assert self._per_key_max(hass, entry) == RAW_FRAME_LOG_PER_KEY_MAX

    async def test_the_deeper_buffer_actually_keeps_more_frames(
        self, hass: HomeAssistant
    ) -> None:
        """The depth is not decoration - the extra frames reach the download.

        A supported device's frames come through the coordinator, so this is
        the same path a diagnostics download reads. Ten frames of one message
        type arrive; the shallow buffer keeps three of them and the deep one
        keeps all ten.

        The frames are stamped a second apart, which is what makes this a
        test of the depth rather than of the thinning policy. Pushed in a
        tight loop they all carry the same millisecond, land in one sampling
        slot, and the shallow buffer legitimately keeps two - the first frame
        and the newest. That is the buffer working as designed and says
        nothing about the option under test.
        """
        payload = b"\x0a\x10" + b"SN".ljust(16, b"0")
        counts = {}
        for entry, label in (
            (self._entry(), "shallow"),
            (
                self._entry(raw_capture=True, raw_capture_until=self.NOW + 3600),
                "deep",
            ),
        ):
            entry.add_to_hass(hass)
            coordinator = EcoFlowDeviceCoordinator(hass, entry, MOCK_POWEROCEAN_DEVICE)
            topic = f"/app/device/property/{coordinator.device_sn}"
            with (
                patch(
                    "custom_components.ecoflow_energy.const.time.time",
                    return_value=self.NOW,
                ),
                patch(
                    "custom_components.ecoflow_energy.ecoflow.frame_capture.time.time",
                    side_effect=itertools.count(self.NOW, 1.0),
                ),
            ):
                for _ in range(RAW_FRAME_PER_KEY_MAX):
                    coordinator._on_mqtt_message(topic, payload)
            counts[label] = len(coordinator.raw_frames)

        assert counts == {
            "shallow": RAW_FRAME_LOG_PER_KEY_MAX,
            "deep": RAW_FRAME_PER_KEY_MAX,
        }


# ===========================================================================
# Stream Standard-Mode Quota Routing (#139)
# ===========================================================================


class TestStreamQuotaRouting:
    """Standard mode used to drop raw camelCase keys into the data store."""

    def _coordinator(self, hass, standard_config_entry):
        standard_config_entry.add_to_hass(hass)
        return EcoFlowDeviceCoordinator(hass, standard_config_entry, MOCK_STREAM_DEVICE)

    async def test_quota_topic_is_mapped(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """A /quota push produces sensor keys, not raw quota keys."""
        import json as json_mod

        coordinator = self._coordinator(hass, standard_config_entry)
        payload = json_mod.dumps(
            {
                "params": {
                    "powGetPv": 518,
                    "powGetPv2": 301,
                    "powGetPvSum": 819,
                    "powGetBpCms": -220,
                    "bmsFaultState": 0,
                }
            }
        ).encode()

        result = coordinator._parse_message("/open/cert/SN001/quota", payload)

        assert result["pv1_w"] == 518.0
        assert result["pv2_w"] == 301.0
        assert result["solar_w"] == 819.0
        assert result["batt_discharge_power_w"] == 220.0
        assert not any(key.startswith("powGet") for key in result)
        assert "bmsFaultState" not in result

    async def test_quota_push_records_dropped_key_names(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """A dropped push key is named for diagnostics, never stored (#702)."""
        import json as json_mod

        coordinator = self._coordinator(hass, standard_config_entry)
        payload = json_mod.dumps(
            {"params": {"powGetPvSum": 819, "cycles": 12, "amp": 0}}
        ).encode()

        with posts_from_this_thread(coordinator.hass) as mock_csf:
            coordinator._on_mqtt_message("/open/cert/SN001/quota", payload)
        posted = mock_csf.call_args[0][1]
        coordinator._apply_data(posted)

        assert coordinator._device_data["solar_w"] == 819.0
        assert "cycles" not in coordinator._device_data
        assert coordinator.stream_push_unmapped_keys == ["amp"]

    async def test_partial_quota_push_preserves_existing_readings(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        coordinator = self._coordinator(hass, standard_config_entry)
        # Hand-built from real STREAM Max (BK41) readings.
        previous = {
            "batt_temp_c": 25,
            "batt_voltage_v": 19.519,
            "batt_remain_cap_mah": 12847,
            "batt_full_cap_mah": 100000,
            "batt_max_cell_vol_mv": 3255,
            "feed_grid_power_limit_w": 1200,
        }
        coordinator._device_data.update(previous)

        parsed = coordinator._parse_message(
            "/open/cert/SN001/quota", b'{"params": {"num": 0, "powGetPvSum": 819}}'
        )
        assert parsed is not None
        coordinator._apply_data(parsed)

        assert coordinator._device_data["solar_w"] == 819.0
        assert {key: coordinator._device_data[key] for key in previous} == previous

    async def test_quota_push_applies_pack_voltage(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        coordinator = self._coordinator(hass, standard_config_entry)

        parsed = coordinator._parse_message(
            "/open/cert/SN001/quota", b'{"params": {"num": 0, "vol": 19519}}'
        )
        assert parsed is not None
        coordinator._apply_data(parsed)

        assert coordinator._device_data["batt_voltage_v"] == 19.519

    # Pack 0 readings and the feed-in limit, as both JSON routes carry them.
    # designCap differs from fullCap so a swap fails; the real values are equal.
    _PROTO_SHARED_QUOTA = (
        '"num": 0, "temp": 25, "vol": 19519, "remainCap": 12847, '
        '"fullCap": 100000, "maxCellVol": 3255, '
        '"maxCellTemp": 29, "minCellTemp": 25, "minCellVol": 3252, '
        '"designCap": 100500, '
        '"feedGridModePowLimit": 1200, "powGetPvSum": 819'
    )
    _PROTO_SHARED_READINGS = {
        "batt_temp_c": 25.0,
        "batt_voltage_v": 19.519,
        "batt_remain_cap_mah": 12847,
        "batt_full_cap_mah": 100000,
        "batt_max_cell_vol_mv": 3255,
        "batt_max_cell_temp_c": 29.0,
        "batt_min_cell_temp_c": 25.0,
        "batt_min_cell_vol_mv": 3252,
        "batt_design_cap_mah": 100500,
        "feed_grid_power_limit_w": 1200.0,
    }

    @pytest.mark.parametrize(
        ("topic", "payload"),
        [
            (
                "/app/U1/SN001/thing/property/get_reply",
                '{"data": {"quotaMap": {' + _PROTO_SHARED_QUOTA + "}}}",
            ),
            ("/open/cert/SN001/quota", '{"params": {' + _PROTO_SHARED_QUOTA + "}}"),
        ],
        ids=["get_reply", "quota"],
    )
    @pytest.mark.parametrize(
        ("entry_fixture", "expect_readings"),
        [("standard_config_entry", True), ("enhanced_config_entry", False)],
        ids=["standard", "enhanced"],
    )
    async def test_json_pack_and_feed_in_readings_are_standard_mode_only(
        self,
        hass: HomeAssistant,
        request: pytest.FixtureRequest,
        topic: str,
        payload: str,
        entry_fixture: str,
        expect_readings: bool,
    ) -> None:
        """Enhanced Mode reads these from protobuf, never from JSON (#702)."""
        coordinator = self._coordinator(hass, request.getfixturevalue(entry_fixture))

        parsed = coordinator._parse_message(topic, payload.encode())

        assert parsed is not None
        coordinator._apply_data(parsed)
        data = coordinator._device_data
        assert data["solar_w"] == 819.0
        shared = {key: data[key] for key in self._PROTO_SHARED_READINGS if key in data}
        assert shared == (self._PROTO_SHARED_READINGS if expect_readings else {})

    async def test_enhanced_quota_push_records_nothing(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """The collector is a Standard Mode tool only (#702)."""
        import json as json_mod

        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_STREAM_DEVICE
        )
        payload = json_mod.dumps({"params": {"temp": 23}}).encode()

        coordinator._parse_message("/open/cert/SN001/quota", payload)

        assert coordinator.stream_push_unmapped_keys == []
        assert coordinator.stream_push_peek["by_num"] == {}

    async def test_full_collector_skips_the_key_scan(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Once 128 names are held, a push costs no further scan (#702)."""
        import json as json_mod

        coordinator = self._coordinator(hass, standard_config_entry)
        coordinator._note_stream_push_unmapped_keys(
            [f"key{chr(97 + i // 26)}{chr(97 + i % 26)}" for i in range(128)], []
        )
        payload = json_mod.dumps({"params": {"temp": 23}}).encode()

        with patch(
            "custom_components.ecoflow_energy.coordinator.mqtt_ingest."
            "unmapped_stream_quota_keys"
        ) as scan:
            coordinator._parse_message("/open/cert/SN001/quota", payload)

        scan.assert_not_called()

    async def test_a_full_names_list_does_not_stop_the_value_peek(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """The names cap leaves the value peek running (#702).

        Synthetic push with key names from the reporter's BK41 list.
        """
        import json as json_mod

        coordinator = self._coordinator(hass, standard_config_entry)
        coordinator._note_stream_push_unmapped_keys(
            [f"key{chr(97 + i // 26)}{chr(97 + i % 26)}" for i in range(128)], []
        )
        payload = json_mod.dumps(
            {"params": {"num": 0, "soh": 100, "temp": 23, "bmsSn": "HJ31TESTDUMMY01"}}
        ).encode()

        coordinator._parse_message("/open/cert/SN001/quota", payload)

        bucket = coordinator.stream_push_peek["by_num"]["0"]
        assert bucket["pushes"] == 1
        assert bucket["with_soh"] == 1
        assert set(bucket["keys"]) == {"num", "temp"}
        assert "temp" not in coordinator._device_data

    async def test_two_num_values_keep_their_own_min_and_max(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """A second pack index never mixes into the first one's range (#702)."""
        coordinator = self._coordinator(hass, standard_config_entry)

        coordinator._note_stream_push_peek({"temp": 20, "vol": 51000}, True, 0)
        coordinator._note_stream_push_peek({"temp": 30}, False, 1)
        coordinator._note_stream_push_peek({"temp": 22, "vol": 51200}, True, 0)
        coordinator._note_stream_push_peek({"gridConnectionSta": "on"}, False, 0)

        by_num = coordinator.stream_push_peek["by_num"]
        assert by_num["0"]["keys"]["temp"] == {
            "count": 2,
            "last": 22,
            "min": 20,
            "max": 22,
        }
        assert by_num["0"]["keys"]["vol"]["min"] == 51000
        assert by_num["0"]["keys"]["gridConnectionSta"] == {"count": 1, "last": "on"}
        assert by_num["0"]["pushes"] == 3
        assert by_num["0"]["with_soh"] == 2
        assert by_num["1"]["keys"]["temp"] == {
            "count": 1,
            "last": 30,
            "min": 30,
            "max": 30,
        }

    async def test_nan_and_bool_values_leave_min_and_max_alone(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Only a finite number moves the range; a flag is shown as is (#702)."""
        coordinator = self._coordinator(hass, standard_config_entry)

        coordinator._note_stream_push_peek({"temp": float("nan")}, False, 0)
        coordinator._note_stream_push_peek({"temp": 20}, False, 0)
        coordinator._note_stream_push_peek({"temp": 22}, False, 0)
        coordinator._note_stream_push_peek({"vol": True}, False, 0)

        keys = coordinator.stream_push_peek["by_num"]["0"]["keys"]
        assert keys["temp"]["min"] == 20
        assert keys["temp"]["max"] == 22
        assert keys["vol"] == {"count": 1, "last": True}

    async def test_a_ninth_num_value_is_only_counted(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """At most eight pack indexes are kept, the rest is counted (#702)."""
        coordinator = self._coordinator(hass, standard_config_entry)

        for num in range(8):
            coordinator._note_stream_push_peek({"temp": num}, False, num)
        coordinator._note_stream_push_peek({"temp": 99}, False, 8)
        coordinator._note_stream_push_peek({"temp": 98}, False, 3)

        peek = coordinator.stream_push_peek
        assert sorted(peek["by_num"]) == [str(num) for num in range(8)]
        assert peek["num_overflow"] == 1
        assert peek["by_num"]["3"]["keys"]["temp"]["last"] == 98

    async def test_dropped_key_names_are_capped_and_counted(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """128 names at most, distinct; the rest is counted as withheld (#702)."""
        coordinator = self._coordinator(hass, standard_config_entry)

        coordinator._note_stream_push_unmapped_keys(["temp", "vol"], [])
        coordinator._note_stream_push_unmapped_keys(["temp"], ["HJ31TESTDUMMY01"])
        coordinator._note_stream_push_unmapped_keys([], ["HJ31TESTDUMMY01"])
        assert coordinator.stream_push_unmapped_keys == ["temp", "vol"]
        assert coordinator.stream_push_withheld_count == 1

        names = [f"key{chr(97 + i // 26)}{chr(97 + i % 26)}" for i in range(200)]
        coordinator._note_stream_push_unmapped_keys(names, [])
        held = coordinator.stream_push_unmapped_keys
        assert len(held) == 128
        assert "temp" in held
        assert names[125] in held
        assert names[126] not in held
        assert coordinator.stream_push_withheld_count == 1 + 74
        assert coordinator.stream_push_unmapped_keys_full is True

    async def test_a_key_is_counted_once_when_it_moves_between_the_sets(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """A key withheld in one push and shown in a later one counts once (#702)."""
        coordinator = self._coordinator(hass, standard_config_entry)

        coordinator._note_stream_push_unmapped_keys([], ["temp"])
        assert coordinator.stream_push_withheld_count == 1
        coordinator._note_stream_push_unmapped_keys(["temp"], [])
        assert coordinator.stream_push_unmapped_keys == ["temp"]
        assert coordinator.stream_push_withheld_count == 0
        coordinator._note_stream_push_unmapped_keys([], ["temp"])
        assert coordinator.stream_push_withheld_count == 0

    async def test_enhanced_protobuf_path_is_untouched(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Binary frames still go to the protobuf parser, not the quota map."""
        coordinator = self._coordinator(hass, standard_config_entry)

        with patch(
            "custom_components.ecoflow_energy.coordinator.mqtt_ingest."
            "parse_stream_proto_message",
            return_value={"soc_pct": 55},
        ) as mock_proto:
            result = coordinator._parse_message(
                f"/app/device/property/{MOCK_STREAM_DEVICE['sn']}",
                b"\x0a\x02\xff\xff",
            )

        mock_proto.assert_called_once()
        assert result == {"soc_pct": 55}

    async def test_unmapped_payload_yields_no_data(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """A payload with only unknown keys must not write an empty snapshot."""
        import json as json_mod

        coordinator = self._coordinator(hass, standard_config_entry)
        payload = json_mod.dumps({"params": {"packSn": "BK11TEST00000001"}}).encode()

        assert coordinator._parse_message("/open/cert/SN001/quota", payload) is None

    async def test_per_string_pv_energy_is_integrated(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
    ) -> None:
        """Each PV string has an Energy Dashboard counter behind it."""
        for power_key, energy_key in (
            ("pv1_w", "pv1_energy_kwh"),
            ("pv2_w", "pv2_energy_kwh"),
            ("pv3_w", "pv3_energy_kwh"),
            ("pv4_w", "pv4_energy_kwh"),
        ):
            assert STREAM_POWER_TO_ENERGY[power_key] == energy_key


class TestStreamSocLatch:
    """The battery SoC latches onto the system figure once one was reported.

    A Stream reports its own BMS state of charge and, on a parallel-cabled
    pair, the system figure. The parsers offer the unit figure on a private
    key when a message carries no system figure; only the coordinator can
    tell a single unit (never a system figure, the stand-in is the sensor)
    from a pair (the stand-in must not pull the sensor back), because only
    it sees the messages accumulate (#323).
    """

    BK_DEVICE: dict[str, Any] = {
        "sn": "BK61TESTUNITAAAA",
        "name": "STREAM Ultra X",
        "product_name": "STREAM Ultra X",
        "device_type": "stream",
        "online": 1,
    }

    def _coordinator(self, hass, entry):
        entry.add_to_hass(hass)
        return EcoFlowDeviceCoordinator(hass, entry, self.BK_DEVICE)

    async def _http_update(self, coordinator, raw):
        coordinator._http_client = MagicMock()
        coordinator._http_client.get_quota_all = AsyncMock(return_value=raw)
        coordinator._http_client.last_error_code = None
        return await coordinator._async_update_data()

    async def test_http_only_unit_soc_feeds_public_state(
        self, hass: HomeAssistant, standard_config_entry: MockConfigEntry
    ) -> None:
        coordinator = self._coordinator(hass, standard_config_entry)

        data = await self._http_update(coordinator, {"soc": 40})

        assert data["soc_pct"] == 40
        assert data["unit_soc_pct"] == 40
        assert "_soc_pct_fallback" not in data

    async def test_http_system_soc_latches_before_later_mqtt_unit_frame(
        self, hass: HomeAssistant, standard_config_entry: MockConfigEntry
    ) -> None:
        coordinator = self._coordinator(hass, standard_config_entry)
        await self._http_update(coordinator, {"cmsBattSoc": 55, "soc": 40})

        coordinator._apply_data({"unit_soc_pct": 41, "_soc_pct_fallback": 41})

        assert coordinator.data["soc_pct"] == 55
        assert coordinator.data["unit_soc_pct"] == 41
        assert "_soc_pct_fallback" not in coordinator.data

    async def test_mqtt_fallback_then_http_system_then_mqtt_fallback(
        self, hass: HomeAssistant, standard_config_entry: MockConfigEntry
    ) -> None:
        coordinator = self._coordinator(hass, standard_config_entry)
        coordinator._apply_data({"unit_soc_pct": 40, "_soc_pct_fallback": 40})
        await self._http_update(coordinator, {"cmsBattSoc": 55, "soc": 40})
        coordinator._apply_data({"unit_soc_pct": 41, "_soc_pct_fallback": 41})

        assert coordinator.data["soc_pct"] == 55
        assert "_soc_pct_fallback" not in coordinator.data

    async def test_a_bms_only_frame_cannot_overwrite_the_system_figure(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """The reporter's flap, in two messages: system 55, then BMS 40."""
        coordinator = self._coordinator(hass, enhanced_config_entry)
        coordinator._apply_data({"soc_pct": 55, "unit_soc_pct": 40})
        coordinator._apply_data({"unit_soc_pct": 40, "_soc_pct_fallback": 40})
        assert coordinator.data["soc_pct"] == 55
        assert coordinator.data["unit_soc_pct"] == 40

    async def test_the_precise_bms_frame_cannot_overwrite_it_either(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        coordinator = self._coordinator(hass, enhanced_config_entry)
        coordinator._apply_data({"soc_pct": 55})
        coordinator._apply_data({"soc_precise_pct": 40.2, "_soc_pct_fallback": 40})
        assert coordinator.data["soc_pct"] == 55
        assert coordinator.data["soc_precise_pct"] == 40.2

    async def test_a_single_unit_keeps_its_sensor_from_the_stand_in(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """No system figure ever arrives: the unit figure is the sensor, and
        it follows every update."""
        coordinator = self._coordinator(hass, enhanced_config_entry)
        coordinator._apply_data({"unit_soc_pct": 40, "_soc_pct_fallback": 40})
        assert coordinator.data["soc_pct"] == 40
        coordinator._apply_data({"unit_soc_pct": 41, "_soc_pct_fallback": 41})
        assert coordinator.data["soc_pct"] == 41

    async def test_the_system_figure_takes_over_from_the_stand_in(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """Stand-in first, system figure later: the sensor moves to the
        system figure and stays there."""
        coordinator = self._coordinator(hass, enhanced_config_entry)
        coordinator._apply_data({"unit_soc_pct": 40, "_soc_pct_fallback": 40})
        coordinator._apply_data({"soc_pct": 55, "unit_soc_pct": 40})
        coordinator._apply_data({"unit_soc_pct": 40, "_soc_pct_fallback": 40})
        assert coordinator.data["soc_pct"] == 55

    async def test_the_private_key_never_reaches_the_state(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        coordinator = self._coordinator(hass, enhanced_config_entry)
        coordinator._apply_data({"unit_soc_pct": 40, "_soc_pct_fallback": 40})
        assert "_soc_pct_fallback" not in coordinator.data
        coordinator._apply_data({"soc_pct": 55})
        coordinator._apply_data({"_soc_pct_fallback": 40})
        assert "_soc_pct_fallback" not in coordinator.data

    async def test_a_zero_system_figure_does_not_latch(
        self, hass: HomeAssistant, standard_config_entry: MockConfigEntry
    ) -> None:
        """A zero must not claim the sensor for good.

        The first HTTP poll of a Stream carries the system figure, so a zero
        there used to latch before any push arrived, and from then on the
        unit's own reading was offered and dropped on every frame. Nothing
        could pull the sensor back.
        """
        coordinator = self._coordinator(hass, standard_config_entry)

        await self._http_update(coordinator, {"cmsBattSoc": 0})
        coordinator._apply_data({"unit_soc_pct": 94, "_soc_pct_fallback": 94})

        assert coordinator.data["soc_pct"] == 94
        assert coordinator.data["unit_soc_pct"] == 94

    async def test_a_paired_unit_that_reports_no_system_figure(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """The #336 shape: both figures in one frame, the system one zero.

        Taken from the two-unit diagnostics on #323, where the Stream AC Pro
        sent field 262 present and zero on all twelve frames that carried it
        while its own BMS moved from 24% to 92%. A mean over the members
        cannot read zero while one member is above it, so the unit's own
        reading wins and the sensor keeps following it.
        """
        coordinator = self._coordinator(hass, enhanced_config_entry)

        coordinator._apply_data({"soc_pct": 0, "unit_soc_pct": 24})
        assert coordinator.data["soc_pct"] == 24

        coordinator._apply_data({"soc_pct": 0, "unit_soc_pct": 92})
        assert coordinator.data["soc_pct"] == 92

    async def test_a_group_follower_frame_shows_its_own_charge_and_no_system_power(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """A follower of a three-unit group, end to end through the parser (#486).

        Values of the 14:11:28 frame of the unit the reporter calls 1724 in
        the first #486 diagnostics download. Before, its Home, Solar and
        Grid Power read 0 W from the zeros of a system block it does not
        compute. A 0 W left over from before the fix (restored or held) is
        cleared to unknown, the battery level follows its own BMS, and the
        AC grid connection power is its own 791 W.
        """
        from custom_components.ecoflow_energy.ecoflow.parsers.stream_proto import (
            parse_stream_proto_message,
        )
        from custom_components.ecoflow_energy.ecoflow.proto_encoding import (
            encode_field_bytes,
            encode_field_varint,
            encode_varint,
        )

        inner = bytearray()
        for number, value in {
            262: 0.0, 242: 99.0, 515: 0.0, 516: 0.0, 517: 0.0, 518: 0.0,
            616: 791.0, 992: 0.0, 1003: 0.0, 1004: 0.0, 1210: 44.7,
        }.items():  # fmt: skip
            inner.extend(encode_varint((number << 3) | 5) + struct.pack("<f", value))
        header = (
            encode_field_bytes(1, bytes(inner))
            + encode_field_varint(8, 254)
            + encode_field_varint(9, 21)
        )
        parsed = parse_stream_proto_message(encode_field_bytes(1, header))
        assert parsed is not None

        coordinator = self._coordinator(hass, enhanced_config_entry)
        coordinator._apply_data(
            {
                "home_w": 0.0,
                "solar_w": 0.0,
                "grid_w": 0.0,
                "sys_grid_connection_power_w": 0.0,
                "home_from_batt_w": 0.0,
                "home_from_grid_w": 0.0,
            }
        )
        coordinator._apply_data(parsed)

        data = coordinator.data
        assert data["soc_pct"] == 99
        for key in (
            "home_w",
            "solar_w",
            "grid_w",
            "sys_grid_connection_power_w",
            "home_from_batt_w",
            "home_from_grid_w",
        ):
            assert data[key] is None, key
        assert data["ac_grid_connection_power_w"] == pytest.approx(791.0)

    async def test_a_lone_zero_yields_to_the_unit_figure_already_known(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """The contradicting reading may have arrived in an earlier frame.

        `254/21` is incremental, so a frame can carry the system figure while
        the unit figure it contradicts came before it. Reading only the
        message at hand would drop the sensor to zero until the next frame
        carrying both. Unobserved in the #323 capture, which had two frames
        with 242 alone and none with 262 alone, but the container permits it.
        """
        coordinator = self._coordinator(hass, enhanced_config_entry)

        coordinator._apply_data({"unit_soc_pct": 70, "_soc_pct_fallback": 70})
        assert coordinator.data["soc_pct"] == 70

        coordinator._apply_data({"soc_pct": 0})

        assert coordinator.data["soc_pct"] == 70

    async def test_an_empty_battery_keeps_its_zero_from_state_too(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """The state lookup must not resurrect a value an empty pack lost.

        With both readings at zero nothing contradicts the system figure, so
        the sensor reads zero, which is the truth for an empty battery.
        """
        coordinator = self._coordinator(hass, enhanced_config_entry)

        coordinator._apply_data({"unit_soc_pct": 0, "_soc_pct_fallback": 0})
        coordinator._apply_data({"soc_pct": 0})

        assert coordinator.data["soc_pct"] == 0

    async def test_a_real_system_figure_still_wins_after_a_zero(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """Yielding to the unit figure must not cost the system figure.

        A pair whose figure genuinely arrives has to keep latching, or #323
        comes back.
        """
        coordinator = self._coordinator(hass, enhanced_config_entry)

        coordinator._apply_data({"soc_pct": 0, "unit_soc_pct": 40})
        coordinator._apply_data({"soc_pct": 55, "unit_soc_pct": 40})
        coordinator._apply_data({"unit_soc_pct": 41, "_soc_pct_fallback": 41})

        assert coordinator.data["soc_pct"] == 55

    async def test_an_empty_linked_battery_still_reads_zero(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """Nothing contradicts the zero when the unit reads zero too."""
        coordinator = self._coordinator(hass, enhanced_config_entry)

        coordinator._apply_data({"soc_pct": 0, "unit_soc_pct": 0})

        assert coordinator.data["soc_pct"] == 0

    async def test_a_zero_unit_figure_still_reaches_the_sensor(
        self, hass: HomeAssistant, standard_config_entry: MockConfigEntry
    ) -> None:
        """An empty battery on a unit that reports no system figure.

        The stand-in has to survive a value of zero, or a genuinely empty
        single unit would lose its battery sensor entirely.
        """
        coordinator = self._coordinator(hass, standard_config_entry)

        data = await self._http_update(coordinator, {"soc": 0})

        assert data["soc_pct"] == 0
        assert data["unit_soc_pct"] == 0


class TestLinkedUnitPower:
    """Per-unit battery power is claimed by serial, never by position."""

    ES22_DEVICE: dict[str, Any] = {
        "sn": "ES22TESTUNITAAAA",
        "name": "STREAM AC 5000",
        "product_name": "STREAM AC 5000",
        "device_type": "stream_ac5000",
        "online": 1,
    }

    def _coordinator(self, hass, entry):
        entry.add_to_hass(hass)
        return EcoFlowDeviceCoordinator(hass, entry, self.ES22_DEVICE)

    async def test_own_entry_becomes_the_sensor_value(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        coordinator = self._coordinator(hass, enhanced_config_entry)
        parsed = {
            "_unit_batt_w_by_sn": {"ES22TESTUNITAAAA": 689.0, "ES22TESTUNITBBBB": 0.0},
        }
        coordinator._apply_data(parsed)
        assert coordinator.data["unit_batt_w"] == 689.0
        # The neighbour's entry (BBBB) is a foreign one on this own-connection
        # frame, so it is handed over (PLAN-145); with no sibling registered
        # in `hass.data` it is counted unrouted rather than delivered.
        assert coordinator._unit_power_stats == {
            "units_listed": 2,
            "own_unit_matched": True,
            "units_handed_over": 1,
            "units_unrouted": 1,
        }

    async def test_a_foreign_entry_is_never_published(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """The neighbour's reading must not land on this device's page."""
        coordinator = self._coordinator(hass, enhanced_config_entry)
        coordinator._apply_data({"_unit_batt_w_by_sn": {"ES22TESTUNITBBBB": 689.0}})
        assert "unit_batt_w" not in coordinator.data
        # The foreign entry is handed over (PLAN-145); with no sibling
        # registered in `hass.data` it is counted unrouted, never applied.
        assert coordinator._unit_power_stats == {
            "units_listed": 1,
            "own_unit_matched": False,
            "units_handed_over": 1,
            "units_unrouted": 1,
        }

    async def test_the_private_key_never_reaches_the_state(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        coordinator = self._coordinator(hass, enhanced_config_entry)
        coordinator._apply_data({"_unit_batt_w_by_sn": {"ES22TESTUNITAAAA": 12.0}})
        assert "_unit_batt_w_by_sn" not in coordinator.data

    async def test_a_frame_without_the_block_leaves_the_value_standing(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """The container is incremental, so an absent block means unchanged."""
        coordinator = self._coordinator(hass, enhanced_config_entry)
        coordinator._apply_data({"_unit_batt_w_by_sn": {"ES22TESTUNITAAAA": 689.0}})
        coordinator._apply_data({"soc_pct": 76})
        assert coordinator.data["unit_batt_w"] == 689.0

    async def test_the_split_follows_the_sign(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """Positive is charge: a swapped split would fail the first half."""
        coordinator = self._coordinator(hass, enhanced_config_entry)
        coordinator._apply_data({"_unit_batt_w_by_sn": {"ES22TESTUNITAAAA": 426.0}})
        assert coordinator.data["unit_batt_charge_power_w"] == 426.0
        assert coordinator.data["unit_batt_discharge_power_w"] == 0.0
        coordinator._apply_data({"_unit_batt_w_by_sn": {"ES22TESTUNITAAAA": -7.0}})
        assert coordinator.data["unit_batt_charge_power_w"] == 0.0
        assert coordinator.data["unit_batt_discharge_power_w"] == 7.0

    async def test_an_unproven_entry_keeps_the_last_reading(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """No sign in this message: hold, never guess, never zero."""
        coordinator = self._coordinator(hass, enhanced_config_entry)
        coordinator._apply_data({"_unit_batt_w_by_sn": {"ES22TESTUNITAAAA": -300.0}})
        coordinator._apply_data({"_unit_batt_w_by_sn": {"ES22TESTUNITAAAA": None}})
        assert coordinator.data["unit_batt_w"] == -300.0
        assert coordinator.data["unit_batt_charge_power_w"] == 0.0
        assert coordinator.data["unit_batt_discharge_power_w"] == 300.0
        # The serial was listed, so this is not a serial mismatch.
        assert coordinator._unit_power_stats["own_unit_matched"] is True

    async def test_an_unproven_entry_marks_the_unit_unsigned(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """Listed without a sign sets the flag, a signed entry clears it (#568)."""
        coordinator = self._coordinator(hass, enhanced_config_entry)
        own, other = "ES22TESTUNITAAAA", "ES22TESTUNITBBBB"
        coordinator._apply_data({"_unit_batt_w_by_sn": {own: None}})
        assert coordinator._unit_batt_unsigned is True
        coordinator._apply_data({"_unit_batt_w_by_sn": {own: -300.0}})
        assert coordinator._unit_batt_unsigned is False
        # A block that does not list this unit says nothing about its sign.
        coordinator._apply_data({"_unit_batt_w_by_sn": {other: None}})
        assert coordinator._unit_batt_unsigned is False

    async def test_a_handed_over_block_leaves_the_flag_alone(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """Only this unit's own connection decides whether it is unsigned."""
        coordinator = self._coordinator(hass, enhanced_config_entry)
        coordinator._apply_data(
            {"_unit_batt_w_by_sn": {"ES22TESTUNITAAAA": None}},
            own_connection=False,
        )
        assert coordinator._unit_batt_unsigned is False

    def _polled(
        self, hass: HomeAssistant, coordinator: EcoFlowDeviceCoordinator, now: float
    ) -> tuple[MagicMock, MagicMock]:
        mock_mqtt = MagicMock()
        mock_mqtt.is_connected.return_value = True
        coordinator._mqtt_client = mock_mqtt
        with (
            patch(
                "custom_components.ecoflow_energy.coordinator.time.monotonic",
                return_value=now,
            ),
            patch.object(hass, "async_add_executor_job") as mock_exec,
        ):
            coordinator._send_quotas_poll()
        assert coordinator._quotas_unsub is not None
        coordinator._quotas_unsub.cancel()
        coordinator._quotas_unsub = None
        return mock_mqtt, mock_exec

    async def test_an_unsigned_unit_asks_for_the_full_state(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """The get_reply carries the sign the pushes lack (#568)."""
        coordinator = self._coordinator(hass, enhanced_config_entry)
        coordinator._unit_batt_unsigned = True
        mqtt, mock_exec = self._polled(hass, coordinator, 1000.0)
        mock_exec.assert_has_calls(
            [call(mqtt.send_latest_quotas), call(mqtt.send_get_all)],
            any_order=False,
        )
        assert coordinator._last_unit_batt_get_all_ts == 1000.0

    async def test_the_full_state_request_is_throttled(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """At most one get-all per interval, however long the unit stays unsigned."""
        coordinator = self._coordinator(hass, enhanced_config_entry)
        coordinator._unit_batt_unsigned = True
        coordinator._last_unit_batt_get_all_ts = 1000.0
        mqtt, mock_exec = self._polled(
            hass, coordinator, 1000.0 + STREAM_AC5000_UNSIGNED_GET_ALL_S - 1.0
        )
        mock_exec.assert_called_once_with(mqtt.send_latest_quotas)
        mqtt, mock_exec = self._polled(
            hass, coordinator, 1000.0 + STREAM_AC5000_UNSIGNED_GET_ALL_S
        )
        mock_exec.assert_has_calls(
            [call(mqtt.send_latest_quotas), call(mqtt.send_get_all)],
            any_order=False,
        )

    async def test_a_signed_unit_asks_for_nothing_more(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """No unsigned reading, no extra traffic."""
        coordinator = self._coordinator(hass, enhanced_config_entry)
        mqtt, mock_exec = self._polled(hass, coordinator, 1000.0)
        mock_exec.assert_called_once_with(mqtt.send_latest_quotas)

    async def test_an_unproven_entry_is_not_handed_to_a_sibling(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """A second AC 5000 keeps its last reading, as its own frames would."""
        coordinator = self._coordinator(hass, enhanced_config_entry)
        sibling = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, {**self.ES22_DEVICE, "sn": "ES22TESTUNITBBBB"}
        )
        hass.data.setdefault(DOMAIN, {})[enhanced_config_entry.entry_id] = {
            coordinator.device_sn: coordinator,
            sibling.device_sn: sibling,
        }
        own, other = coordinator.device_sn, sibling.device_sn
        coordinator._apply_data({"_unit_batt_w_by_sn": {own: 0.0, other: -300.0}})
        coordinator._apply_data({"_unit_batt_w_by_sn": {own: 0.0, other: None}})
        assert sibling.data["unit_batt_w"] == -300.0
        assert coordinator._unit_power_stats["units_handed_over"] == 1

    async def test_a_linked_stream_never_gets_a_battery_or_pv_entry(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """A linked Stream reads its battery power and its PV strings itself.

        A second reading for the same pack would let the Energy Dashboard
        count it twice, and a second writer for a PV string alternates it
        (#549). Neither block is handed to a Stream.
        """
        coordinator = self._coordinator(hass, enhanced_config_entry)
        stream = EcoFlowDeviceCoordinator(
            hass,
            enhanced_config_entry,
            {**MOCK_STREAM_DEVICE, "sn": "BK11TESTUNITBBBB"},
        )
        hass.data.setdefault(DOMAIN, {})[enhanced_config_entry.entry_id] = {
            coordinator.device_sn: coordinator,
            stream.device_sn: stream,
        }
        coordinator._apply_data(
            {
                "_unit_batt_w_by_sn": {
                    "ES22TESTUNITAAAA": 0.0,
                    "BK11TESTUNITBBBB": -17.5,
                },
                "_unit_pv_by_sn": {"BK11TESTUNITBBBB": {"pv1_w": 120.0}},
            }
        )
        assert "unit_batt_w" not in (stream.data or {})
        assert "pv1_w" not in (stream.data or {})
        assert "units_handed_over" not in coordinator._unit_power_stats
        assert "pv_units_handed_over" not in coordinator._unit_power_stats
        assert coordinator._unit_power_stats["units_kept_from_stream"] == 1
        assert coordinator._unit_power_stats["pv_units_kept_from_stream"] == 1

    async def test_a_linked_stream_keeps_its_own_pv_strings_and_grid_connection(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """The AC 5000's entry for a linked Stream never overwrites its own.

        The Stream reports PV 1 Power and AC Grid Connection Power from its
        own frames; the AC 5000's group message carries the same readings,
        rounded and a push behind. Handing them over would make the two take
        turns at the push cadence (#549). The AC 5000 keeps its own `.7`.
        Mutation this catches: dropping the `_linked_unit_is_stream` check on
        the PV hand-over (the Stream would read 187.0 and 153.0).
        """
        coordinator = self._coordinator(hass, enhanced_config_entry)
        stream = EcoFlowDeviceCoordinator(
            hass,
            enhanced_config_entry,
            {**MOCK_STREAM_DEVICE, "sn": "BK11TESTUNITBBBB"},
        )
        hass.data.setdefault(DOMAIN, {})[enhanced_config_entry.entry_id] = {
            coordinator.device_sn: coordinator,
            stream.device_sn: stream,
        }
        stream._apply_data({"pv1_w": 186.4, "ac_grid_connection_power_w": 152.6})
        coordinator._apply_data(
            {
                "_unit_pv_by_sn": {
                    "ES22TESTUNITAAAA": {"ac_grid_connection_power_w": -352.0},
                    "BK11TESTUNITBBBB": {
                        "pv1_w": 187.0,
                        "ac_grid_connection_power_w": 153.0,
                    },
                },
            }
        )
        assert coordinator.data["ac_grid_connection_power_w"] == -352.0
        assert stream.data["pv1_w"] == 186.4
        assert stream.data["ac_grid_connection_power_w"] == 152.6
        assert "pv_units_handed_over" not in coordinator._unit_power_stats

    async def test_a_second_ac5000_keeps_the_handed_ac_grid_connection_power(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """Its own entry may reach it only over its sibling's connection."""
        coordinator = self._coordinator(hass, enhanced_config_entry)
        sibling = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, {**self.ES22_DEVICE, "sn": "ES22TESTUNITBBBB"}
        )
        hass.data.setdefault(DOMAIN, {})[enhanced_config_entry.entry_id] = {
            coordinator.device_sn: coordinator,
            sibling.device_sn: sibling,
        }
        coordinator._apply_data(
            {
                "_unit_pv_by_sn": {
                    "ES22TESTUNITAAAA": {"ac_grid_connection_power_w": -352.0},
                    "ES22TESTUNITBBBB": {
                        "pv1_w": 187.0,
                        "ac_grid_connection_power_w": 153.0,
                    },
                },
            }
        )
        assert coordinator.data["ac_grid_connection_power_w"] == -352.0
        assert sibling.data["pv1_w"] == 187.0
        assert sibling.data["ac_grid_connection_power_w"] == 153.0

    # --- the PV block, the same rule (#401) ---

    OWN_STRINGS = {
        "pv_total_w": 1480.3,
        "pv1_w": 232.5,
        "pv2_w": 475.7,
        "pv3_w": 482.1,
        "pv4_w": 290.0,
    }
    NEIGHBOUR_STRINGS = {
        "pv_total_w": 1366.0,
        "pv1_w": 337.0,
        "pv2_w": 129.0,
        "pv3_w": 233.0,
        "pv4_w": 666.0,
    }

    async def test_own_strings_become_the_sensor_values(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """The master's frame lists both units; only its own strings land."""
        coordinator = self._coordinator(hass, enhanced_config_entry)
        coordinator._apply_data(
            {
                "_unit_pv_by_sn": {
                    "ES22TESTUNITAAAA": dict(self.OWN_STRINGS),
                    "ES22TESTUNITBBBB": dict(self.NEIGHBOUR_STRINGS),
                }
            }
        )
        for key, value in self.OWN_STRINGS.items():
            assert coordinator.data[key] == value, key
        assert "_unit_pv_by_sn" not in coordinator.data
        # The neighbour's string set is a foreign entry, handed over
        # (PLAN-145) and counted unrouted with no sibling registered.
        assert coordinator._unit_power_stats == {
            "pv_units_listed": 2,
            "own_pv_matched": True,
            "pv_units_handed_over": 1,
            "pv_units_unrouted": 1,
        }

    async def test_a_neighbour_string_set_is_never_published(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """Exactly the #401 shape: the last entry is the other unit's."""
        coordinator = self._coordinator(hass, enhanced_config_entry)
        coordinator._apply_data(
            {"_unit_pv_by_sn": {"ES22TESTUNITBBBB": dict(self.NEIGHBOUR_STRINGS)}}
        )
        for key in self.NEIGHBOUR_STRINGS:
            assert key not in coordinator.data, key
        # Handed over (PLAN-145) and counted unrouted, no sibling registered.
        assert coordinator._unit_power_stats == {
            "pv_units_listed": 1,
            "own_pv_matched": False,
            "pv_units_handed_over": 1,
            "pv_units_unrouted": 1,
        }

    async def test_a_block_with_no_own_entry_is_logged_once(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """On a single unit this is the one failure that looks like no PV."""
        coordinator = self._coordinator(hass, enhanced_config_entry)
        foreign = {"_unit_pv_by_sn": {"ES22TESTUNITBBBB": dict(self.NEIGHBOUR_STRINGS)}}
        with caplog.at_level(logging.WARNING):
            coordinator._apply_data(dict(foreign))
            coordinator._apply_data(dict(foreign))
        hits = [r for r in caplog.records if "PV string block" in r.getMessage()]
        assert len(hits) == 1
        assert "ES22..." in hits[0].getMessage()
        assert "ES22TESTUNITBBBB" not in hits[0].getMessage()

    async def test_an_own_entry_is_not_logged(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        coordinator = self._coordinator(hass, enhanced_config_entry)
        with caplog.at_level(logging.WARNING):
            coordinator._apply_data(
                {"_unit_pv_by_sn": {"ES22TESTUNITAAAA": dict(self.OWN_STRINGS)}}
            )
        assert not [r for r in caplog.records if "PV string block" in r.getMessage()]

    async def test_both_blocks_in_one_frame_keep_both_counters(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        coordinator = self._coordinator(hass, enhanced_config_entry)
        coordinator._apply_data(
            {
                "_unit_batt_w_by_sn": {
                    "ES22TESTUNITAAAA": 2400.0,
                    "ES22TESTUNITBBBB": 0.0,
                },
                "_unit_pv_by_sn": {
                    "ES22TESTUNITAAAA": dict(self.OWN_STRINGS),
                    "ES22TESTUNITBBBB": dict(self.NEIGHBOUR_STRINGS),
                },
            }
        )
        assert coordinator.data["unit_batt_w"] == 2400.0
        assert coordinator.data["pv4_w"] == 290.0
        # Both blocks carry a foreign (BBBB) entry, each handed over and
        # counted unrouted with no sibling registered (PLAN-145).
        assert coordinator._unit_power_stats == {
            "units_listed": 2,
            "own_unit_matched": True,
            "units_handed_over": 1,
            "units_unrouted": 1,
            "pv_units_listed": 2,
            "own_pv_matched": True,
            "pv_units_handed_over": 1,
            "pv_units_unrouted": 1,
        }

    async def test_a_frame_with_one_block_keeps_the_other_counter(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """The reporter's 08:23:10 frame carries `f50` without `f54`."""
        coordinator = self._coordinator(hass, enhanced_config_entry)
        coordinator._apply_data(
            {
                "_unit_batt_w_by_sn": {
                    "ES22TESTUNITAAAA": 2400.0,
                    "ES22TESTUNITBBBB": 0.0,
                }
            }
        )
        coordinator._apply_data(
            {"_unit_pv_by_sn": {"ES22TESTUNITAAAA": dict(self.OWN_STRINGS)}}
        )
        # The first call's foreign BBBB entry was handed over and counted
        # unrouted (PLAN-145); the second call carries only the own entry.
        assert coordinator._unit_power_stats == {
            "units_listed": 2,
            "own_unit_matched": True,
            "units_handed_over": 1,
            "units_unrouted": 1,
            "pv_units_listed": 1,
            "own_pv_matched": True,
        }

    async def test_the_real_pair_frames_are_claimed_by_serial(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """The reporter's frames through parser and coordinator, as each unit.

        The claim is by serial, not by connection: unit A (the connection
        owner) lifts entry A out of the master frame, and unit B, handed the
        same frame, lifts entry B and never A's. At runtime B is only ever
        handed its own frames, which carry the block empty and publish
        nothing - routing the master frame to B is the separate step named
        on #401, and this test says what B would do with it. Handing B the
        whole master dict lands every other key of that frame on B too;
        only the per-unit blocks are asserted here.
        """
        import json
        from pathlib import Path

        from custom_components.ecoflow_energy.ecoflow.parsers.stream_ac5000_proto import (  # noqa: E501
            parse_stream_ac5000_message,
        )

        fixture = json.loads(
            (
                Path(__file__).parent.parent
                / "fixtures"
                / "stream_ac5000"
                / "es21_pair_pv_masked.json"
            ).read_text(encoding="utf-8")
        )
        master = next(f for f in fixture["frames"] if f["connection"] == "unit_a")
        slave = next(f for f in fixture["frames"] if f["connection"] == "unit_b")
        master_parsed = parse_stream_ac5000_message(bytes.fromhex(master["hex"]))
        slave_parsed = parse_stream_ac5000_message(bytes.fromhex(slave["hex"]))
        assert master_parsed is not None and slave_parsed is not None
        pv_keys = ("pv_total_w", "pv1_w", "pv2_w", "pv3_w", "pv4_w")

        enhanced_config_entry.add_to_hass(hass)
        unit_a = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, {**self.ES22_DEVICE, "sn": fixture["unit_a"]}
        )
        unit_b = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, {**self.ES22_DEVICE, "sn": fixture["unit_b"]}
        )

        unit_a._apply_data(dict(master_parsed))
        assert [unit_a.data[f"pv{n}_w"] for n in (1, 2, 3, 4)] == pytest.approx(
            [232.5, 475.7, 482.1, 290.0], abs=0.05
        )
        assert unit_a.data["unit_batt_w"] == 2400.0

        unit_b._apply_data(dict(slave_parsed))
        for key in pv_keys:
            assert key not in unit_b.data, key
        assert unit_b._unit_power_stats is None

        unit_b._apply_data(dict(master_parsed))
        assert [unit_b.data[f"pv{n}_w"] for n in (1, 2, 3, 4)] == [
            337.0,
            129.0,
            233.0,
            666.0,
        ]
        assert unit_b.data["unit_batt_w"] == 0.0
        # Both blocks carry unit_a's entry as foreign here, handed over and
        # counted unrouted since no sibling is registered in `hass.data`
        # (PLAN-145). B was handed A's whole frame as if it were its own, so
        # the identity pair reads A's precise state of charge against B's
        # entry: 48.2 against 48 on this frame, where both units sit at 48.
        stats_b = unit_b._unit_power_stats
        assert stats_b is not None
        assert stats_b.pop("own_pv_entry_soc_pct") == 48.0
        assert stats_b.pop("own_soc_precise_pct") == 48.2
        assert stats_b == {
            "units_listed": 2,
            "own_unit_matched": True,
            "units_handed_over": 1,
            "units_unrouted": 1,
            "pv_units_listed": 2,
            "own_pv_matched": True,
            "pv_units_handed_over": 1,
            "pv_units_unrouted": 1,
        }


def _pair_fixture() -> dict[str, Any]:
    import json
    from pathlib import Path

    return json.loads(
        (
            Path(__file__).parent.parent
            / "fixtures"
            / "stream_ac5000"
            / "es21_pair_pv_both_connections_masked.json"
        ).read_text(encoding="utf-8")
    )


def _pair_frame(fixture: dict[str, Any], index: int) -> dict[str, Any]:
    from custom_components.ecoflow_energy.ecoflow.parsers.stream_ac5000_proto import (
        parse_stream_ac5000_message,
    )

    parsed = parse_stream_ac5000_message(bytes.fromhex(fixture["frames"][index]["hex"]))
    assert parsed is not None, index
    return dict(parsed)


class TestLinkedUnitHandOver:
    """A per-unit entry reaches the coordinator whose serial it carries (#401).

    The block with both units' entries travels on one connection, and which
    one is not fixed: on 2026-09-12 it was 0166's, on 2026-09-13 the daylight
    block sat on the other connection and 0166 froze at 0 W for seven hours
    on beta.6. The fixture is that third download, both connections, serials
    by position (entry 1 the connection owner, entry 2 the neighbour).
    """

    ES21_DEVICE: dict[str, Any] = {
        "name": "STREAM 5000",
        "product_name": "STREAM 5000",
        "device_type": "stream_ac5000",
        "online": 1,
    }
    PV = ("pv1_w", "pv2_w", "pv3_w", "pv4_w")
    A_LAST = [96.0, 92.0, 97.0, 32.0]
    B_LAST = [99.99, 74.17, 84.52, 54.25]

    def _pair(self, hass, entry, *, register=("a", "b")):
        fixture = _pair_fixture()
        entry.add_to_hass(hass)
        unit_a = EcoFlowDeviceCoordinator(
            hass, entry, {**self.ES21_DEVICE, "sn": fixture["unit_a"]}
        )
        unit_b = EcoFlowDeviceCoordinator(
            hass, entry, {**self.ES21_DEVICE, "sn": fixture["unit_b"]}
        )
        table = {}
        if "a" in register:
            table[unit_a.device_sn] = unit_a
        if "b" in register:
            table[unit_b.device_sn] = unit_b
        hass.data.setdefault(DOMAIN, {})[entry.entry_id] = table
        return fixture, unit_a, unit_b

    def _pv(self, coordinator) -> list[float]:
        return [coordinator.data[key] for key in self.PV]

    async def test_a_linked_unit_is_found_by_serial_or_not_at_all(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        fixture, unit_a, unit_b = self._pair(hass, enhanced_config_entry)
        assert unit_b._linked_unit_coordinator(unit_a.device_sn) is unit_a
        assert unit_b._linked_unit_coordinator("ES21NOSUCHUNIT00") is None
        hass.data[DOMAIN].pop(enhanced_config_entry.entry_id)
        unit_b._apply_data(_pair_frame(fixture, 19))
        assert self._pv(unit_b) == pytest.approx(self.B_LAST, abs=0.05)
        assert unit_b._unit_power_stats["pv_units_unrouted"] == 1
        assert unit_a.data is None

    async def test_a_handed_over_entry_reaches_the_sibling_without_marking_it_available(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        fixture, unit_a, unit_b = self._pair(hass, enhanced_config_entry)
        last_mqtt_ts = unit_a._last_mqtt_ts
        unit_a._device_available = False
        unit_a._consecutive_http_failures = 3
        # Past the first 60 s of uptime, where no mqtt_data event is logged
        with patch(
            "custom_components.ecoflow_energy.coordinator.time.monotonic",
            return_value=10_000.0,
        ):
            unit_b._apply_data(_pair_frame(fixture, 19))
        assert self._pv(unit_a) == self.A_LAST
        assert unit_a.data["pv_total_w"] == 319.0
        assert unit_a._device_available is False
        assert unit_a._last_mqtt_ts == last_mqtt_ts
        assert unit_a._consecutive_http_failures == 3
        assert [e for e in unit_a.event_log if e["type"] == "mqtt_data"] == []
        for coordinator in (unit_a, unit_b):
            assert "_unit_pv_by_sn" not in coordinator.data
            assert "_unit_batt_w_by_sn" not in coordinator.data
            assert "_unit_pv_entry_soc_pct" not in coordinator.data
        assert unit_b._unit_power_stats["pv_units_handed_over"] == 1
        assert unit_a._unit_power_stats["pv_units_received"] == 1
        # The receiver's own-connection counters describe only its own
        # connection, which has not carried a block yet.
        assert "pv_units_listed" not in unit_a._unit_power_stats

    async def test_the_own_connection_wins_for_sixty_seconds(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        fixture, unit_a, unit_b = self._pair(hass, enhanced_config_entry)
        clock = {"now": 1000.0}
        with patch(
            "custom_components.ecoflow_energy.coordinator.state_apply.time.monotonic",
            side_effect=lambda: clock["now"],
        ):
            # Frame 19 fed as if unit_a's own connection carried it: the
            # claim is by serial, so unit_a lifts its own entry from it.
            own = _pair_frame(fixture, 19)
            unit_a._apply_data(dict(own))
            assert self._pv(unit_a) == self.A_LAST
            clock["now"] += 1.0
            unit_b._apply_data(_pair_frame(fixture, 17))
            assert self._pv(unit_a) == self.A_LAST
            assert unit_a._unit_power_stats["pv_units_held"] == 1
            assert "pv_units_received" not in unit_a._unit_power_stats
            clock["now"] += 60.0
            unit_b._apply_data(_pair_frame(fixture, 17))
            assert self._pv(unit_a) == [72.0, 71.0, 74.0, 32.0]
            assert unit_a.data["pv_total_w"] == 239.0
            assert unit_a._unit_power_stats["pv_units_received"] == 1
            clock["now"] += 1.0
            unit_a._apply_data(dict(own))
            assert self._pv(unit_a) == self.A_LAST

    async def test_an_entry_for_an_unknown_serial_is_counted_and_dropped_quietly(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        fixture, unit_a, unit_b = self._pair(
            hass, enhanced_config_entry, register=("b",)
        )
        caplog.set_level(logging.WARNING)
        unit_b._apply_data(_pair_frame(fixture, 18))
        assert self._pv(unit_b) == pytest.approx([77.85, 55.06, 65.19, 43.09], abs=0.05)
        assert unit_b.data["unit_batt_w"] == 0.0
        assert unit_b._unit_power_stats["pv_units_unrouted"] == 1
        assert unit_b._unit_power_stats["units_unrouted"] == 1
        assert unit_a.data is None
        assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []

    async def test_the_whole_capture_on_the_connections_it_arrived_on(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """The report, replayed: on beta.6 unit_a ended this run at five zeros."""
        fixture, unit_a, unit_b = self._pair(hass, enhanced_config_entry)
        units = {"unit_a": unit_a, "unit_b": unit_b}
        clock = {"now": 0.0}
        with patch(
            "custom_components.ecoflow_energy.coordinator.state_apply.time.monotonic",
            side_effect=lambda: clock["now"],
        ):
            for index, frame in enumerate(fixture["frames"]):
                clock["now"] = float(frame["ts"])
                units[frame["connection"]]._apply_data(_pair_frame(fixture, index))
        assert self._pv(unit_a) == self.A_LAST
        assert unit_a.data["pv_total_w"] == 319.0
        assert unit_a.data["unit_batt_w"] == 414.0
        assert self._pv(unit_b) == pytest.approx(self.B_LAST, abs=0.05)
        assert unit_b.data["pv_total_w"] == pytest.approx(312.93, abs=0.05)
        assert unit_b.data["unit_batt_w"] == 0.0
        # The identity pair, recorded only from an own frame that carries
        # both. On unit_b (frames 7-18, daylight) the entry stamped with its
        # serial carries its own state of charge, 50 against 50.0 at 07:36:42.
        # On unit_a the only such frame is the 00:25:17 restart, where the
        # entry labelled unit_a reads 70 against 69.28 and the other entry 69:
        # the one frame on file where the position rule of this fixture and
        # the state of charge disagree, and the reason the pair is exported.
        stats_b = unit_b._unit_power_stats
        assert stats_b is not None
        assert stats_b.pop("own_pv_entry_soc_pct") == 50.0
        assert stats_b.pop("own_soc_precise_pct") == 50.0
        stats_a = unit_a._unit_power_stats
        assert stats_a is not None
        assert stats_a.pop("own_pv_entry_soc_pct") == 70.0
        assert stats_a.pop("own_soc_precise_pct") == 69.28
        # Frames 5 and 6 carry unit_a's battery entry with neither its `f50`
        # sign nor a system flow, so nothing in the message signs it: it is
        # not handed over, and unit_a keeps its last reading.
        assert unit_a._unit_power_stats == {
            "units_listed": 2,
            "own_unit_matched": True,
            "units_handed_over": 2,
            "units_received": 14,
            "pv_units_listed": 2,
            "own_pv_matched": True,
            "pv_units_handed_over": 2,
            "pv_units_received": 14,
        }
        assert unit_b._unit_power_stats == {
            "units_listed": 2,
            "own_unit_matched": True,
            "units_handed_over": 14,
            "units_received": 2,
            "pv_units_listed": 2,
            "own_pv_matched": True,
            "pv_units_handed_over": 14,
            "pv_units_received": 2,
        }
        # No handed frame stamped either connection: each unit's liveness
        # clock is that of its own last frame (unit_a frame 2, unit_b 20).
        assert unit_a._last_mqtt_ts == float(fixture["frames"][2]["ts"])
        assert unit_b._last_mqtt_ts == float(fixture["frames"][20]["ts"])

    async def test_the_hold_follows_the_block_not_the_connection(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """An alive connection without the block holds nothing back.

        The failing unit pushed a frame every two seconds all night without
        `f50`; a hold anchored on the connection's last message would have
        kept the relayed block out for good.
        """
        fixture, unit_a, unit_b = self._pair(hass, enhanced_config_entry)
        clock = {"now": 1000.0}
        with patch(
            "custom_components.ecoflow_energy.coordinator.state_apply.time.monotonic",
            side_effect=lambda: clock["now"],
        ):
            unit_a._apply_data({"batt_soc_pct": 49.0})
            assert unit_a._last_mqtt_ts == clock["now"]
            clock["now"] += 1.0
            unit_b._apply_data(_pair_frame(fixture, 19))
            assert self._pv(unit_a) == self.A_LAST
            assert unit_a._unit_power_stats["pv_units_received"] == 1
            assert "pv_units_held" not in unit_a._unit_power_stats

    async def test_a_sibling_that_raises_does_not_cost_the_sender_its_frame(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The sibling's whole apply path runs inside the sender's frame.

        Whether a raising listener propagates out of `async_set_updated_data`
        depends on the Home Assistant release (it does on 2026.9, not on the
        release CI pins), so the raise is put on the sibling's entry point
        itself and the guard is what is under test.
        """
        fixture, unit_a, unit_b = self._pair(hass, enhanced_config_entry)

        def _boom(parsed: dict[str, Any]) -> None:
            raise RuntimeError("listener broke")

        unit_a.apply_linked_unit_entry = _boom  # type: ignore[method-assign]
        caplog.set_level(logging.ERROR)
        unit_b._apply_data(_pair_frame(fixture, 19))
        assert self._pv(unit_b) == pytest.approx(self.B_LAST, abs=0.05)
        assert unit_b._unit_power_stats["pv_units_handoff_failed"] == 1
        assert "handing a per-unit entry" in caplog.text

    async def test_a_handed_over_entry_notifies_listeners_and_updates_the_snapshot(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        fixture, unit_a, unit_b = self._pair(hass, enhanced_config_entry)
        listener = MagicMock()
        unit_a.async_add_listener(listener)
        clock = {"now": 1000.0}
        with patch(
            "custom_components.ecoflow_energy.coordinator.state_apply.time.monotonic",
            side_effect=lambda: clock["now"],
        ):
            unit_b._apply_data(_pair_frame(fixture, 19))
            assert listener.call_count == 1
            snapshot = unit_a.snapshot
            assert snapshot.source == "mqtt"
            assert snapshot.key_count == len(unit_a.data)
            for key in ("pv_total_w", *self.PV):
                assert key in snapshot.data, key
            captured_at = snapshot.captured_at
            # Held: unit_a's own connection delivers the block, then within
            # the hold unit_b hands the same block over. Frame 19 carries
            # `f50` alone, so the whole hand-over is held; frame 17 would
            # also carry `f54`, which unit_a's own connection has not
            # delivered and which therefore applies (the hold is per block).
            clock["now"] += 1.0
            unit_a._apply_data(_pair_frame(fixture, 19))
            assert listener.call_count == 2
            clock["now"] += 1.0
            unit_b._apply_data(_pair_frame(fixture, 19))
            assert listener.call_count == 2
            assert unit_a._unit_power_stats["pv_units_held"] == 1
            assert unit_a.snapshot.captured_at == clock["now"] - 1.0
            assert unit_a.snapshot.captured_at != captured_at


class TestAppWriteCapture:
    """Frames the vendor app writes, recorded as evidence and never parsed.

    The capture exists because the integration cannot otherwise learn what a
    device accepts: both ES21 recordings on file carry read traffic only, and
    no `254/38` at all, because the set topic was never subscribed. Watching a
    real app write is the only way to see the envelope without guessing.
    """

    def _frame(self, sn: str) -> bytes:
        return b"\x0a" + bytes([len(sn)]) + sn.encode()

    def _write_topic(self, coordinator) -> str:
        return f"/app/user123/{coordinator.device_sn}/thing/property/set"

    async def test_a_write_is_captured(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )

        coordinator._on_mqtt_message(
            self._write_topic(coordinator), self._frame(coordinator.device_sn)
        )

        frames = coordinator.raw_frames
        assert len(frames) == 1
        assert frames[0]["topic"] == "set"

    async def test_a_write_never_reaches_the_parser(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """The point of the whole feature, and the one way it could do harm.

        A value somebody asked the device for is not a value the device
        reported. If a write reached the parser, a request would be published
        as a reading and an entity would show a setting the device may have
        refused.
        """
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        before = dict(coordinator._device_data)

        with patch.object(
            coordinator, "_parse_message", side_effect=AssertionError("parsed")
        ):
            coordinator._on_mqtt_message(
                self._write_topic(coordinator), self._frame(coordinator.device_sn)
            )

        assert coordinator._device_data == before

    async def test_a_set_reply_is_kept_apart_from_the_write(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """`set_reply` is the device answering, and is evidence of its own.

        It is recorded, because the reply to a write is the half that says
        whether the device took it, and the vendor app's replies arrive on
        the same shared channel. It gets its own class rather than the
        write's: conflating a request with its answer would make a capture
        unreadable in exactly the case it exists for.
        """
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )

        coordinator._on_mqtt_message(
            f"/app/user123/{coordinator.device_sn}/thing/property/set_reply",
            self._frame(coordinator.device_sn),
        )

        frames = coordinator.raw_frames
        assert len(frames) == 1
        assert frames[0]["topic"] == "set_reply"

    async def test_an_open_channel_reply_lands_in_the_same_bucket(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """Standard Mode answers on `/open/`, and it is the same evidence.

        The two channels differ in who is asked, not in what comes back, and
        a reply filed among the telemetry is the crowding the class exists
        to prevent.
        """
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )

        coordinator._on_mqtt_message(
            f"/open/acct/{coordinator.device_sn}/thing/property/set_reply",
            self._frame(coordinator.device_sn),
        )

        assert [frame["topic"] for frame in coordinator.raw_frames] == ["set_reply"]

    async def test_a_set_reply_never_reaches_the_parser(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """Recording a reply must not turn an echo into a reading."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        before = dict(coordinator._device_data)

        with patch.object(
            coordinator, "_parse_message", side_effect=AssertionError("parsed")
        ):
            coordinator._on_mqtt_message(
                f"/app/user123/{coordinator.device_sn}/thing/property/set_reply",
                self._frame(coordinator.device_sn),
            )

        assert coordinator._device_data == before

    async def test_a_write_keeps_its_own_bucket(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        """Telemetry outnumbers writes by orders of magnitude on a live unit.

        The write has to survive a run of reports carrying the same message
        type, or the capture would reliably lose the one frame it was opened
        for.
        """
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        payload = self._frame(coordinator.device_sn)

        coordinator._on_mqtt_message(self._write_topic(coordinator), payload)
        for _ in range(200):
            coordinator._on_mqtt_message(
                f"/app/device/property/{coordinator.device_sn}", payload
            )

        assert any(f["topic"] == "set" for f in coordinator.raw_frames)


class TestDeveloperApiHost:
    """The host stored at setup reaches every runtime client (#890, #8)."""

    @pytest.mark.parametrize(
        ("stored", "expected"),
        [
            (None, "https://api-e.ecoflow.com"),
            ("https://api-a.ecoflow.com", "https://api-a.ecoflow.com"),
            ("https://evil.example", "https://api-e.ecoflow.com"),
        ],
    )
    async def test_setup_passes_the_stored_host(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
        mock_mqtt_client,
        stored: str | None,
        expected: str,
    ) -> None:
        from custom_components.ecoflow_energy.const import CONF_IOT_API_BASE

        data = dict(standard_config_entry.data)
        if stored is not None:
            data[CONF_IOT_API_BASE] = stored
        entry = MockConfigEntry(
            domain=standard_config_entry.domain,
            title=standard_config_entry.title,
            data=data,
            unique_id=standard_config_entry.unique_id,
        )
        entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(hass, entry, MOCK_DELTA_DEVICE)
        with (
            patch(
                "custom_components.ecoflow_energy.coordinator.setup.IoTApiClient",
            ) as api_cls,
            patch(
                "custom_components.ecoflow_energy.coordinator.setup.EcoFlowHTTPQuota",
            ) as http_cls,
        ):
            api_cls.return_value.get_mqtt_credentials = AsyncMock(
                return_value={
                    "certificateAccount": "acc",
                    "certificatePassword": "pw",
                }
            )
            http_cls.return_value.get_quota_all = AsyncMock(return_value={})
            await coordinator.async_setup()

        assert api_cls.call_args.kwargs["base_url"] == expected
        assert http_cls.call_args.kwargs["base_url"] == expected

        await coordinator.async_shutdown()


class TestStandardModeAvailabilityLogging:
    """Standard Mode emits single-transition INFO logs on HTTP outage and recovery."""

    async def test_http_outage_and_http_recovery_log_once_at_info(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        coordinator._http_client = MagicMock()
        coordinator._http_client.get_quota_all = AsyncMock(return_value=None)
        coordinator._http_client.last_error_code = "network"
        coordinator._last_mqtt_ts = 0.0

        with caplog.at_level(logging.INFO):
            # Failures 1 and 2: still available, zero INFO availability logs.
            await coordinator._async_update_data()
            await coordinator._async_update_data()
            assert coordinator.device_available is True
            assert [
                r
                for r in caplog.records
                if r.levelno == logging.INFO and "unavailable" in r.getMessage()
            ] == []

            # Failure 3: transitions True -> False, logs exactly once with device_tag.
            await coordinator._async_update_data()
            assert coordinator.device_available is False
            # Failure 4 and 5: already unavailable, must not log again.
            await coordinator._async_update_data()
            await coordinator._async_update_data()

            unavail_logs = [
                r
                for r in caplog.records
                if r.levelno == logging.INFO and "unavailable" in r.getMessage()
            ]
            assert len(unavail_logs) == 1
            assert coordinator.device_tag in unavail_logs[0].getMessage()
            assert coordinator.device_sn not in unavail_logs[0].getMessage()

            # HTTP recovery: transitions False -> True, logs exactly once.
            coordinator._http_client.get_quota_all = AsyncMock(
                return_value={"pd.soc": 80}
            )
            await coordinator._async_update_data()
            assert coordinator.device_available is True
            # Second healthy poll must not log recovery again.
            await coordinator._async_update_data()

            recov_logs = [
                r
                for r in caplog.records
                if r.levelno == logging.INFO and "available again" in r.getMessage()
            ]
            assert len(recov_logs) == 1
            assert coordinator.device_tag in recov_logs[0].getMessage()
            assert coordinator.device_sn not in recov_logs[0].getMessage()

    async def test_http_outage_then_mqtt_recovery_logs_once_no_double_log(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        standard_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, standard_config_entry, MOCK_DELTA_DEVICE
        )
        coordinator._http_client = MagicMock()
        coordinator._http_client.get_quota_all = AsyncMock(return_value=None)
        coordinator._http_client.last_error_code = "network"
        coordinator._last_mqtt_ts = 0.0

        with caplog.at_level(logging.INFO):
            for _ in range(3):
                await coordinator._async_update_data()
            assert coordinator.device_available is False

            # MQTT push recovers availability in Standard Mode.
            coordinator._apply_data({"soc_pct": 85}, own_connection=True)
            assert coordinator.device_available is True

            # Subsequent healthy HTTP poll must not emit a duplicate recovery log.
            coordinator._http_client.get_quota_all = AsyncMock(
                return_value={"pd.soc": 85}
            )
            await coordinator._async_update_data()

            recov_logs = [
                r
                for r in caplog.records
                if r.levelno == logging.INFO and "available again" in r.getMessage()
            ]
            assert len(recov_logs) == 1
            assert "MQTT data received" in recov_logs[0].getMessage()
            assert coordinator.device_tag in recov_logs[0].getMessage()
            assert coordinator.device_sn not in recov_logs[0].getMessage()

    async def test_http_outage_and_recovery_never_leak_serial_tail_from_device_name(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Empty product_name adds serial tail; logs must use device_tag only."""
        standard_config_entry.add_to_hass(hass)
        bk11_dev = {
            "sn": "BK11TEST00009876",
            "device_type": "stream_ultra",
            "product_name": "",
        }
        coordinator = EcoFlowDeviceCoordinator(hass, standard_config_entry, bk11_dev)
        assert "9876" in coordinator.device_name
        coordinator._http_client = MagicMock()
        coordinator._http_client.get_quota_all = AsyncMock(return_value={})
        coordinator._http_client.last_error_code = None
        coordinator._last_mqtt_ts = 0.0

        with caplog.at_level(logging.INFO):
            for _ in range(3):
                await coordinator._async_update_data()
            coordinator._http_client.get_quota_all = AsyncMock(return_value={"soc": 80})
            await coordinator._async_update_data()

        messages = [
            r.getMessage()
            for r in caplog.records
            if r.levelno == logging.INFO
            and ("unavailable" in r.getMessage() or "available again" in r.getMessage())
        ]
        assert len(messages) == 2
        assert "no usable quota data" in messages[0]
        for msg in messages:
            assert coordinator.device_tag in msg
            assert "9876" not in msg
            assert coordinator.device_sn not in msg

    async def test_enhanced_mode_mqtt_recovery_does_not_emit_http_recovery_log(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        coordinator._http_client = None
        coordinator._device_available = False

        with caplog.at_level(logging.INFO):
            coordinator._apply_data({"soc_pct": 60}, own_connection=True)

        assert coordinator.device_available is True
        assert [
            r
            for r in caplog.records
            if r.levelno == logging.INFO and "MQTT data received" in r.getMessage()
        ] == []


class TestSetupCloudNotReachableTranslated:
    """setup.py:86 and :106 raise translated ConfigEntryNotReady with device_tag."""

    async def test_app_login_unreachable_raises_translated_not_ready(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        from homeassistant.exceptions import ConfigEntryNotReady

        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        fake_api = MagicMock()
        fake_api.login = AsyncMock(return_value=False)
        fake_api.unreachable = True

        with (
            patch(
                "custom_components.ecoflow_energy.ecoflow.app_api.AppApiClient",
                return_value=fake_api,
            ),
            pytest.raises(ConfigEntryNotReady) as excinfo,
        ):
            await coordinator._setup_app_auth(MagicMock())

        assert excinfo.value.translation_key == "cloud_not_reachable"
        assert excinfo.value.translation_placeholders == {
            "device": coordinator.device_tag
        }
        assert coordinator.device_sn not in str(excinfo.value.translation_placeholders)

    async def test_app_mqtt_creds_unreachable_raises_translated_not_ready(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        from homeassistant.exceptions import ConfigEntryNotReady

        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        fake_api = MagicMock()
        fake_api.login = AsyncMock(return_value=True)
        fake_api.user_id = "user-1"
        fake_api.get_mqtt_credentials = AsyncMock(return_value=None)
        fake_api.unreachable = True

        with (
            patch(
                "custom_components.ecoflow_energy.ecoflow.app_api.AppApiClient",
                return_value=fake_api,
            ),
            pytest.raises(ConfigEntryNotReady) as excinfo,
        ):
            await coordinator._setup_app_auth(MagicMock())

        assert excinfo.value.translation_key == "cloud_not_reachable"
        assert excinfo.value.translation_placeholders == {
            "device": coordinator.device_tag
        }


class TestServiceValidationErrorBoundary:
    """Validation refusals raise ServiceValidationError; runtime errors do not."""

    def test_entity_raise_set_rejected_vs_failed(self) -> None:
        from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

        from custom_components.ecoflow_energy.entity import (
            raise_set_device_refused,
            raise_set_failed,
            raise_set_rejected,
        )

        with pytest.raises(ServiceValidationError) as rejected:
            raise_set_rejected("number.test_entity", "must be below max")
        assert rejected.value.translation_key == "set_value_rejected"

        with pytest.raises(HomeAssistantError) as refused:
            raise_set_device_refused("number.test_entity", "device refused write")
        assert not isinstance(refused.value, ServiceValidationError)
        assert refused.value.translation_key == "set_value_rejected"

        with pytest.raises(HomeAssistantError) as failed:
            raise_set_failed("number.test_entity")
        assert not isinstance(failed.value, ServiceValidationError)
        assert failed.value.translation_key == "set_command_failed"

    async def test_set_commands_validation_vs_runtime_boundary(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

        enhanced_config_entry.add_to_hass(hass)
        wallbox_dev = {
            "sn": "C376TEST00000001",
            "device_type": "powerpulse2",
            "product_name": "PowerPulse 2",
        }
        coordinator = EcoFlowDeviceCoordinator(hass, enhanced_config_entry, wallbox_dev)

        with pytest.raises(ServiceValidationError) as exc1:
            await coordinator.async_set_powerpulse_max_current(99)
        assert exc1.value.translation_key == "powerpulse_max_current_range"

        with pytest.raises(ServiceValidationError) as exc2:
            await coordinator.async_set_powerpulse_charge_current(99)
        assert exc2.value.translation_key == "powerpulse_charge_current_range"

        with pytest.raises(ServiceValidationError) as exc3:
            await coordinator.async_set_powerpulse_charge_mode("bogus")
        assert exc3.value.translation_key == "powerpulse_charge_mode_unknown"

        with pytest.raises(ServiceValidationError) as exc4:
            await coordinator.async_set_powerpulse_charge_mode("smart")
        assert exc4.value.translation_key == "powerpulse_charge_mode_smart_in_app"

        with pytest.raises(ServiceValidationError) as exc5:
            await coordinator.async_set_powerpulse_solar_min_current(99)
        assert exc5.value.translation_key == "powerpulse_solar_min_current_range"

        with pytest.raises(ServiceValidationError) as exc6:
            await coordinator.async_set_powerpulse_custom_current(99)
        assert exc6.value.translation_key == "powerpulse_custom_current_range"

        with pytest.raises(ServiceValidationError) as exc7:
            await coordinator.async_set_powerpulse_phase_setting("bogus")
        assert exc7.value.translation_key == "powerpulse_phase_setting_unknown"

        with pytest.raises(ServiceValidationError) as exc8:
            await coordinator.async_set_powerpulse_display(
                "ev_screen_brightness_pct", 13
            )
        assert exc8.value.translation_key == "powerpulse_display_brightness_invalid"

        # Runtime failure (shutdown) must remain plain HomeAssistantError.
        coordinator._shutdown = True
        with pytest.raises(HomeAssistantError) as runtime_exc:
            await coordinator.async_set_powerpulse_max_current(16)
        assert not isinstance(runtime_exc.value, ServiceValidationError)
        assert runtime_exc.value.translation_key == "powerpulse_action_not_delivered"

        # PowerGlow target temperature range -> ServiceValidationError.
        po_coord = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        po_coord._device_data["heating_rod_sn"] = "DAEBTEST00000001"
        po_coord._mqtt_client = MagicMock()
        po_coord._mqtt_client.is_connected.return_value = True
        with pytest.raises(ServiceValidationError) as exc9:
            await po_coord.async_set_powerglow_value("target_temp", 200)
        assert exc9.value.translation_key == "powerglow_target_temp_range"
