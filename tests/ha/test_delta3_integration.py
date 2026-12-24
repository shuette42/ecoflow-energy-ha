"""End-to-end integration test for the Delta 3 Max Plus (Standard mode).

Sets up a full Home Assistant config entry for a Delta 3 device, feeds a
realistic HTTP quota response through the coordinator, and asserts that the
expected entities exist with the expected states, that the device reports as
available, and that the setup produces no WARNING/ERROR log records for the
integration.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ecoflow_energy.const import (
    AUTH_METHOD_APP,
    AUTH_METHOD_DEVELOPER,
    CONF_ACCESS_KEY,
    CONF_AUTH_METHOD,
    CONF_DEVICES,
    CONF_EMAIL,
    CONF_MODE,
    CONF_PASSWORD,
    CONF_SECRET_KEY,
    CONF_USER_ID,
    DELTA3_SENSORS,
    DOMAIN,
    MODE_ENHANCED,
    MODE_STANDARD,
)
from custom_components.ecoflow_energy.coordinator import EcoFlowDeviceCoordinator
from custom_components.ecoflow_energy.coordinator.mqtt_ingest import _APPLY_NOTES
from custom_components.ecoflow_energy.ecoflow.cloud_mqtt import EcoFlowMQTTClient
from custom_components.ecoflow_energy.ecoflow.parsers.delta3_proto import (
    DELTA3_BARE_TIMES_KEY,
)
from custom_components.ecoflow_energy.ecoflow.proto.ecocharge_pb2 import (
    Delta3CmsHeartbeat,
    Delta3DisplayProperty,
)
from custom_components.ecoflow_energy.sensor import (
    EcoFlowSensor,
)
from custom_components.ecoflow_energy.sensor import (
    async_setup_entry as sensor_setup,
)

from .conftest import MOCK_DELTA3_DEVICE, MOCK_MQTT_CREDENTIALS

# Realistic GET /quota/all response for a Delta 3 Max Plus. Values are
# plausible for a unit charging from AC while feeding a 12V load.
DELTA3_QUOTA_FIXTURE: dict = {
    "cmsBattSoc": 82.0,
    "bmsBattSoc": 81.4,
    "cmsChgRemTime": 96,
    "cmsDsgRemTime": 4200,
    "powInSumW": 640.3,
    "powOutSumW": 48.7,
    "powGetAcIn": 638.0,
    "powGetPv": 0.0,
    "powGetPv2": 0.0,
    "powGet12v": 47.6,
    "powGetTypec1": 0.0,
    "powGetTypec2": 0.0,
    "powGetTypec3": 0.0,
    "powGetQcusb1": 0.0,
    "powGetQcusb2": 0.0,
    "cmsMaxChgSoc": 100,
    "cmsMinDsgSoc": 5,
    "backupReverseSoc": 20,
    "xboostEn": 1,
    "enBeep": 0,
    "energyBackupEn": 1,
    "bypassOutDisable": 0,
    # Charging (2) with AC not flowing out (4), 12V flowing (0).
    "cmsChgDsgState": 2,
    "flowInfoAcOut": 4,
    "flowInfoAc2Out": 4,
    "flowInfo12v": 14,
    "powGetAcOutList": {"powGetAcOutItem": [0, 0, 0]},
}


def _delta3_config_entry(device: dict | None = None) -> MockConfigEntry:
    """Standard-mode config entry carrying a single Delta 3 device."""
    return MockConfigEntry(
        domain=DOMAIN,
        title="EcoFlow Energy",
        data={
            CONF_ACCESS_KEY: "test_ak",
            CONF_SECRET_KEY: "test_sk",
            CONF_MODE: MODE_STANDARD,
            CONF_DEVICES: [device or MOCK_DELTA3_DEVICE],
        },
        unique_id="test_ak",
    )


# A RIVER 3 on the same Delta 3 path. Fictional serial.
MOCK_RIVER3_DEVICE: dict = {
    **MOCK_DELTA3_DEVICE,
    "sn": "R655TEST0000ABCD",
    "name": "RIVER 3",
    "product_name": "RIVER 3",
}


class TestDelta3EndToEnd:
    async def test_delta3_entities_populated_from_quota(
        self,
        hass: HomeAssistant,
        mock_mqtt_client,
        caplog,
    ) -> None:
        """Full setup of a Delta 3 device yields populated, available entities."""
        caplog.set_level(logging.WARNING, logger="custom_components.ecoflow_energy")

        entry = _delta3_config_entry()
        entry.add_to_hass(hass)

        with (
            patch(
                "custom_components.ecoflow_energy.coordinator.setup.IoTApiClient",
            ) as iot_cls,
            patch(
                "custom_components.ecoflow_energy.coordinator.setup.EcoFlowHTTPQuota",
            ) as http_cls,
        ):
            iot = iot_cls.return_value
            iot.get_mqtt_credentials = AsyncMock(return_value=MOCK_MQTT_CREDENTIALS)
            iot.get_device_list = AsyncMock(return_value=[MOCK_DELTA3_DEVICE])
            iot.refresh_credentials = AsyncMock(return_value=MOCK_MQTT_CREDENTIALS)

            http = http_cls.return_value
            http.get_quota_all = AsyncMock(return_value=dict(DELTA3_QUOTA_FIXTURE))
            http.last_error_code = None

            result = await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()

        assert result is True

        coordinators = hass.data[DOMAIN][entry.entry_id]
        sn = MOCK_DELTA3_DEVICE["sn"]
        assert sn in coordinators
        coordinator = coordinators[sn]
        assert coordinator.device_available is True

        registry = er.async_get(hass)

        def state_for(platform: str, key: str) -> str:
            entity_id = registry.async_get_entity_id(platform, DOMAIN, f"{sn}_{key}")
            assert entity_id is not None, f"missing entity {platform} {key}"
            state = hass.states.get(entity_id)
            assert state is not None, f"no state for {entity_id}"
            return state.state

        # SoC sensor: 82.0 -> clean int 82.
        assert state_for("sensor", "cms_batt_soc") == "82"

        # Power sensor: input total 640.3 -> 640.
        assert state_for("sensor", "pow_in_sum_w") == "640"

        # 12V power sensor: 47.6 -> 48.
        assert state_for("sensor", "dc_12v_out_w") == "48"

        # Charge/discharge enum: raw 2 -> translated option key "charging".
        assert state_for("sensor", "chg_dsg_state") == "charging"

        # Output states surface as switches, not read-only sensors: the same
        # field drives the switch state, so 12V active (value != 4) is "on" and
        # AC output inactive (value 4) is "off".
        assert state_for("switch", "dc_12v_out_switch") == "on"
        assert state_for("switch", "ac_out_switch") == "off"
        # A model that keeps the switch gets no read-only twin of it.
        assert (
            registry.async_get_entity_id("binary_sensor", DOMAIN, f"{sn}_ac_out_flow")
            is None
        )

        # Controls exist with the vendor-documented ranges.
        assert state_for("number", "max_charge_soc") is not None

        # None of the spot-checked entities should be unavailable.
        for platform, key in (
            ("sensor", "cms_batt_soc"),
            ("sensor", "pow_in_sum_w"),
            ("sensor", "chg_dsg_state"),
            ("switch", "dc_12v_out_switch"),
        ):
            assert state_for(platform, key) not in ("unavailable", "unknown")

        # Zero-noise logging: no WARNING/ERROR from the integration during setup.
        integration_problems = [
            r
            for r in caplog.records
            if r.name.startswith("custom_components.ecoflow_energy")
            and r.levelno >= logging.WARNING
        ]
        assert not integration_problems, (
            f"unexpected WARNING/ERROR logs: "
            f"{[r.getMessage() for r in integration_problems]}"
        )


class TestRiver3ReadOnlyEntities:
    async def test_ac_output_is_a_binary_sensor_not_a_switch(
        self,
        hass: HomeAssistant,
        mock_mqtt_client,
    ) -> None:
        """A RIVER 3 shows its AC output state without a switch to change it (#296).

        A D3M1 under the same setup keeps the switch and gets no binary twin,
        which test_delta3_entities_populated_from_quota covers from its side.
        """
        entry = _delta3_config_entry(MOCK_RIVER3_DEVICE)
        entry.add_to_hass(hass)
        quota = dict(DELTA3_QUOTA_FIXTURE, flowInfoAcOut=0, powGetTypec1=-19.94)

        with (
            patch(
                "custom_components.ecoflow_energy.coordinator.setup.IoTApiClient",
            ) as iot_cls,
            patch(
                "custom_components.ecoflow_energy.coordinator.setup.EcoFlowHTTPQuota",
            ) as http_cls,
        ):
            iot = iot_cls.return_value
            iot.get_mqtt_credentials = AsyncMock(return_value=MOCK_MQTT_CREDENTIALS)
            iot.get_device_list = AsyncMock(return_value=[MOCK_RIVER3_DEVICE])
            iot.refresh_credentials = AsyncMock(return_value=MOCK_MQTT_CREDENTIALS)
            http = http_cls.return_value
            http.get_quota_all = AsyncMock(return_value=quota)
            http.last_error_code = None

            assert await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()

        sn = MOCK_RIVER3_DEVICE["sn"]
        registry = er.async_get(hass)
        binary_id = registry.async_get_entity_id(
            "binary_sensor", DOMAIN, f"{sn}_ac_out_flow"
        )
        assert binary_id is not None
        binary_state = hass.states.get(binary_id)
        assert binary_state is not None
        assert binary_state.state == "off"
        assert (
            registry.async_get_entity_id("switch", DOMAIN, f"{sn}_ac_out_switch")
            is None
        )
        typec_id = registry.async_get_entity_id("sensor", DOMAIN, f"{sn}_typec1_w")
        assert typec_id is not None
        typec_state = hass.states.get(typec_id)
        assert typec_state is not None
        assert typec_state.state == "20"


class TestDelta3UltraChargingSpeed:
    """The AC charging speed pair and its full-read clock on a D511 (#791)."""

    @staticmethod
    def _coordinator(hass: HomeAssistant, sn: str):
        device = {**MOCK_DELTA3_DEVICE, "sn": sn}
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
        return EcoFlowDeviceCoordinator(hass, entry, device), entry

    async def test_entities_show_the_recorded_full_read(
        self, hass: HomeAssistant
    ) -> None:
        sn = "D511TEST00000001"
        coordinator, entry = self._coordinator(hass, sn)
        hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {sn: coordinator}
        created: list = []
        await sensor_setup(
            hass, entry, lambda new, update_before_add=False: created.extend(new)
        )
        by_key = {e._definition.key: e for e in created if hasattr(e, "_definition")}
        switch = by_key["ac_charge_speed_switch"]
        power = by_key["ac_charge_adjust_power_w"]
        assert switch.options == ["fast", "adjust"]
        assert "ac_charge_power_limit_w" not in by_key
        # Nothing is restored: both are unknown until a full read arrives.
        coordinator.data = {}
        assert (switch.native_value, power.native_value) == (None, None)

        fixture = (
            Path(__file__).resolve().parents[1]
            / "fixtures"
            / "delta3"
            / "d511_frames_issue791_speed.json"
        )
        topic = f"/app/user123/{sn}/thing/property/get_reply"
        seen = []
        for frame in json.loads(fixture.read_text())["frames"]:
            if frame["topic"] != "get_reply":
                continue
            coordinator.data = coordinator._parse_message(
                topic, bytes.fromhex(frame["hex"])
            )
            seen.append(
                (
                    switch.native_value,
                    power.native_value,
                    by_key["chg_remain_time_min"].native_value,
                )
            )

        assert seen == [
            ("fast", 200, 13),
            ("adjust", 200, None),
            ("adjust", 500, 153),
        ]

    def _poll_at(
        self,
        hass: HomeAssistant,
        sn: str,
        clock: list[float],
        other_read_at: float = 0.0,
    ) -> list[bool]:
        """Run the quotas poll at each time; True where a full read went out."""
        coordinator, _ = self._coordinator(hass, sn)
        mqtt = MagicMock()
        mqtt.is_connected.return_value = True
        mqtt.last_get_all_at = 0.0
        coordinator._mqtt_client = mqtt
        asked = []
        for now in clock:
            if other_read_at and now >= other_read_at:
                mqtt.last_get_all_at = other_read_at
            with (
                patch(
                    "custom_components.ecoflow_energy.coordinator.time.monotonic",
                    return_value=now,
                ),
                patch.object(hass, "async_add_executor_job") as mock_exec,
            ):
                coordinator._send_quotas_poll()
            assert call(mqtt.send_latest_quotas) in mock_exec.call_args_list
            asked.append(call(mqtt.send_get_all) in mock_exec.call_args_list)
            coordinator._quotas_unsub.cancel()
            coordinator._quotas_unsub = None
        return asked

    _CLOCK = [1000.0, 1030.0, 1299.0, 1300.0, 1330.0, 1599.0, 1600.0]

    @pytest.mark.parametrize("sn", ["D511TEST00000001", "d511test00000001"])
    async def test_ultra_plus_renews_the_full_read(
        self, hass: HomeAssistant, sn: str
    ) -> None:
        """The connect request covers the first poll, then one per 300 s."""
        assert self._poll_at(hass, sn, self._CLOCK) == [
            False,
            False,
            False,
            True,
            False,
            False,
            True,
        ]

    @pytest.mark.parametrize("sn", ["D3M1TEST00000001", "P351TEST00000001"])
    async def test_other_delta3_units_never_ask_from_the_poll(
        self, hass: HomeAssistant, sn: str
    ) -> None:
        assert not any(self._poll_at(hass, sn, self._CLOCK))

    async def test_a_full_read_from_another_path_moves_the_deadline(
        self, hass: HomeAssistant
    ) -> None:
        """A reconnect read at 1299 s puts the next own one at 1599 s."""
        asked = self._poll_at(
            hass, "D511TEST00000001", self._CLOCK, other_read_at=1299.0
        )

        assert asked == [False, False, False, False, False, True, False]

    async def test_every_sent_full_read_is_stamped(self) -> None:
        client = EcoFlowMQTTClient(
            certificate_account="acc",
            certificate_password="pw",
            device_sn="D511TEST00000001",
            message_handler=lambda topic, payload: None,
            user_id="user123",
            wss_mode=True,
            enhanced_mode=True,
        )
        assert client.last_get_all_at == 0.0
        with patch.object(client, "is_connected", return_value=True):
            with patch.object(client, "publish", return_value=False):
                client.send_get_all()
            assert client.last_get_all_at == 0.0
            with (
                patch.object(client, "publish", return_value=True),
                patch(
                    "custom_components.ecoflow_energy.ecoflow.cloud_mqtt."
                    "time.monotonic",
                    return_value=1234.0,
                ),
            ):
                client.send_get_all()
        assert client.last_get_all_at == 1234.0


_LIVE_KEYS = (
    "ac_charge_speed_switch",
    "ac_charge_adjust_power_w",
    "chg_remain_time_min",
    "dsg_remain_time_min",
)


class TestDelta3UltraLiveReadings:
    """Position, Adjust power, charge and discharge time follow reports (#791)."""

    D511 = "D511TEST00000001"
    OTHER = "D3M1TEST00000001"

    @staticmethod
    def _coordinator(hass: HomeAssistant, sn: str) -> EcoFlowDeviceCoordinator:
        coordinator, _ = TestDelta3UltraChargingSpeed._coordinator(hass, sn)
        return coordinator

    @staticmethod
    def _apply(coordinator: EcoFlowDeviceCoordinator, *headers: dict) -> tuple:
        """Send one message with these status headers through the real route."""
        payload = b"".join(
            TestDelta3EnhancedModeRouting._frame(
                254, 21, Delta3DisplayProperty(**fields).SerializeToString()
            )
            for fields in headers
        )
        sn = coordinator.device_sn
        topic = (
            f"/app/user123/{sn}/thing/property/get_reply"
            if len(headers) > 1
            else f"/app/device/property/{sn}"
        )
        parsed = coordinator._parse_message(topic, payload)
        assert parsed
        coordinator._apply_data(parsed)
        return tuple(coordinator.data.get(key) for key in _LIVE_KEYS)

    @pytest.fixture
    async def ultra(self, hass: HomeAssistant):
        coordinator = self._coordinator(hass, self.D511)
        yield coordinator
        await coordinator.async_shutdown()

    async def test_position_and_power_change_together(self, ultra) -> None:
        both = {"fast_charge_switch": 1, "ac_in_chg_pow_max": 500}

        assert self._apply(ultra, both)[:2] == ("adjust", 500)
        assert self._apply(ultra, {"fast_charge_switch": 0})[:2] == ("fast", None)
        assert self._apply(ultra, both)[:2] == ("adjust", 500)
        unknown = {"fast_charge_switch": 7, "ac_in_chg_pow_max": 500}
        assert self._apply(ultra, unknown)[:2] == (None, None)

    async def test_the_pair_comes_from_one_header(self, ultra) -> None:
        pair = self._apply(
            ultra,
            {"fast_charge_switch": 0},
            {"fast_charge_switch": 1, "ac_in_chg_pow_max": 500},
        )[:2]

        assert pair == ("fast", None)

    @pytest.mark.parametrize("state", [0, 1])
    async def test_leaving_charge_without_minutes_clears_the_time(
        self, ultra, state: int
    ) -> None:
        charging = {"cms_chg_dsg_state": 2, "cms_chg_rem_time": 153}

        assert self._apply(ultra, charging)[2] == 153
        # Still charging, or no state at all: the estimate stays.
        assert self._apply(ultra, {"cms_chg_dsg_state": 2})[2] == 153
        assert self._apply(ultra, {"cms_batt_soc": 50.0})[2] == 153
        assert self._apply(ultra, {"cms_chg_dsg_state": state})[2] is None

    async def test_other_delta3_units_keep_the_charge_time(
        self, hass: HomeAssistant
    ) -> None:
        coordinator = self._coordinator(hass, self.OTHER)
        self._apply(coordinator, {"cms_chg_dsg_state": 2, "cms_chg_rem_time": 153})

        assert self._apply(coordinator, {"cms_chg_dsg_state": 0})[2] == 153
        coordinator._drop_connection_bound_on_disconnect()
        assert coordinator.data["chg_remain_time_min"] == 153
        await coordinator.async_shutdown()

    async def test_a_disconnect_leaves_nothing_until_a_fresh_report(
        self, ultra
    ) -> None:
        full = {
            "fast_charge_switch": 1,
            "ac_in_chg_pow_max": 500,
            "cms_chg_dsg_state": 2,
            "cms_chg_rem_time": 153,
        }
        self._apply(ultra, full)

        ultra._drop_connection_bound_on_disconnect()

        assert tuple(ultra.data[key] for key in _LIVE_KEYS) == (None,) * 4
        assert self._apply(ultra, {"cms_batt_soc": 50.0}) == (None,) * 4
        assert self._apply(ultra, full) == ("adjust", 500, 153, None)

    async def test_a_disconnect_drops_the_discharge_time(self, ultra) -> None:
        discharging = {"cms_chg_dsg_state": 1, "cms_dsg_rem_time": 855}

        assert self._apply(ultra, discharging)[3] == 855
        ultra._drop_connection_bound_on_disconnect()

        assert ultra.data["dsg_remain_time_min"] is None
        assert self._apply(ultra, {"cms_batt_soc": 50.0})[3] is None
        assert self._apply(ultra, discharging)[3] == 855

    async def test_other_delta3_units_keep_the_discharge_time(
        self, hass: HomeAssistant
    ) -> None:
        coordinator = self._coordinator(hass, self.OTHER)
        self._apply(coordinator, {"cms_chg_dsg_state": 1, "cms_dsg_rem_time": 855})

        coordinator._drop_connection_bound_on_disconnect()

        assert coordinator.data["dsg_remain_time_min"] == 855
        await coordinator.async_shutdown()

    @staticmethod
    def _replay(coordinator: EcoFlowDeviceCoordinator, name: str, *clocks: str) -> None:
        """Feed the recorded frames at these UTC clock times through the route."""
        import json
        from pathlib import Path

        path = Path(__file__).resolve().parents[1] / "fixtures" / "delta3" / name
        frames = {f["ts_iso"][11:19]: f for f in json.loads(path.read_text())["frames"]}
        sn = coordinator.device_sn
        topics = {
            "property": f"/app/device/property/{sn}",
            "get_reply": f"/app/user123/{sn}/thing/property/get_reply",
        }
        for clock in clocks:
            frame = frames[clock]
            parsed = coordinator._parse_message(
                topics[frame["topic"]], bytes.fromhex(frame["hex"])
            )
            assert parsed
            coordinator._apply_data(parsed)

    async def test_full_read_while_charging_clears_the_discharge_time(
        self, ultra
    ) -> None:
        """Recorded: a push with 855 min, then a full read while charging.

        The full read drops the discharge time and the parser has nothing to
        clear it with, so without the coordinator the 14 h 15 min would stand
        next to "charging". The two frames come from two recordings.
        """
        fixture = "d511_frames_issue791_usb.json"

        self._replay(ultra, fixture, "10:56:41")
        assert ultra.data["dsg_remain_time_min"] == 855

        self._replay(ultra, fixture, "08:21:23")
        assert ultra.data["chg_dsg_state"] == "charging"
        assert ultra.data["dsg_remain_time_min"] is None

    async def test_other_delta3_units_keep_the_discharge_time_when_charging(
        self, hass: HomeAssistant
    ) -> None:
        coordinator = self._coordinator(hass, self.OTHER)
        fixture = "d511_frames_issue791_usb.json"
        self._replay(coordinator, fixture, "10:56:41", "08:21:23")

        assert coordinator.data["chg_dsg_state"] == "charging"
        assert coordinator.data["dsg_remain_time_min"] == 855
        await coordinator.async_shutdown()

    @pytest.mark.parametrize(
        ("sn", "key", "stored", "shown"),
        [
            (D511, "ac_charge_speed_switch", "adjust", None),
            (D511, "ac_charge_adjust_power_w", 500, None),
            (D511, "chg_remain_time_min", 153, None),
            (OTHER, "chg_remain_time_min", 153, 153),
            (D511, "dsg_remain_time_min", 855, None),
            (OTHER, "dsg_remain_time_min", 855, 855),
        ],
    )
    async def test_restart_restores_only_other_units(
        self, hass: HomeAssistant, sn: str, key: str, stored, shown
    ) -> None:
        coordinator = self._coordinator(hass, sn)
        definition = next(d for d in DELTA3_SENSORS if d.key == key)
        entity = EcoFlowSensor(coordinator, definition)
        last = AsyncMock(return_value=SimpleNamespace(native_value=stored))
        with (
            patch.object(entity, "async_get_last_sensor_data", last),
            patch.object(coordinator, "async_add_listener"),
        ):
            await entity.async_added_to_hass()

        assert entity.native_value == shown


class TestDelta3EnhancedModeRouting:
    """The coordinator must route Delta 3 protobuf frames to the parser.

    Enhanced Mode delivers the device state as protobuf on the app topic.
    Before this path existed the frames were decoded but dropped, so the
    device stayed empty in Home Assistant.
    """

    def _coordinator(self, hass: HomeAssistant):
        from custom_components.ecoflow_energy.const import (
            AUTH_METHOD_APP,
            CONF_EMAIL,
            CONF_PASSWORD,
            CONF_USER_ID,
            MODE_ENHANCED,
        )
        from custom_components.ecoflow_energy.coordinator import (
            EcoFlowDeviceCoordinator,
        )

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
        return EcoFlowDeviceCoordinator(hass, entry, MOCK_DELTA3_DEVICE)

    @staticmethod
    def _frame(cmd_func: int, cmd_id: int, inner: bytes) -> bytes:
        from custom_components.ecoflow_energy.ecoflow.proto_encoding import (
            encode_field_bytes,
            encode_field_varint,
        )

        header = bytearray()
        header.extend(encode_field_bytes(1, inner))
        header.extend(encode_field_varint(8, cmd_func))
        header.extend(encode_field_varint(9, cmd_id))
        return encode_field_bytes(1, bytes(header))

    async def test_status_frame_is_parsed(self, hass: HomeAssistant) -> None:
        from custom_components.ecoflow_energy.ecoflow.proto.ecocharge_pb2 import (
            Delta3DisplayProperty,
        )

        coordinator = self._coordinator(hass)

        msg = Delta3DisplayProperty()
        msg.pow_in_sum_w = 640.0
        msg.pow_get_ac_in = 638.0
        msg.cms_batt_soc = 82.0
        msg.cms_chg_dsg_state = 2
        msg.cms_chg_rem_time = 96
        inner = msg.SerializeToString()

        topic = f"/app/device/property/{MOCK_DELTA3_DEVICE['sn']}"
        result = coordinator._parse_message(topic, self._frame(254, 21, inner))

        assert result is not None
        assert result["pow_in_sum_w"] == 640
        assert result["ac_in_w"] == 638
        assert result["cms_batt_soc"] == 82
        assert result["chg_dsg_state"] == "charging"
        assert result["chg_remain_time_min"] == 96

    async def test_d511_recording_fills_every_ultra_sensor(
        self, hass: HomeAssistant
    ) -> None:
        """Replay the DELTA 3 Ultra Plus frames (#791) on their recorded topics.

        Every sensor the D511 gets must fill through the production route, or
        it would sit at unknown. The two energy sensors integrate a power key,
        so that key must fill instead.
        """
        import json
        from pathlib import Path

        from custom_components.ecoflow_energy.const import (
            DELTA3_POWER_TO_ENERGY,
            DELTA3_ULTRA_SENSOR_KEYS,
        )

        fixtures = Path(__file__).resolve().parents[1] / "fixtures" / "delta3"
        frames = [
            frame
            for name in (
                "d511_frames_issue791.json",
                "d511_frames_issue791_speed.json",
                "d511_frames_issue791_usb.json",
            )
            for frame in json.loads((fixtures / name).read_text())["frames"]
        ]
        # A D511 coordinator, so the replay runs through the D511 routing too.
        coordinator = TestDelta3UltraLiveReadings._coordinator(
            hass, TestDelta3UltraLiveReadings.D511
        )
        sn = coordinator.device_sn
        topics = {
            "property": f"/app/device/property/{sn}",
            "get_reply": f"/app/user123/{sn}/thing/property/get_reply",
        }
        filled: set[str] = set()
        try:
            for frame in frames:
                result = coordinator._parse_message(
                    topics[frame["topic"]], bytes.fromhex(frame["hex"])
                )
                filled |= {k for k, v in (result or {}).items() if v is not None}
        finally:
            await coordinator.async_shutdown()

        energy_source = {e: p for p, e in DELTA3_POWER_TO_ENERGY.items()}
        needed = {energy_source.get(k, k) for k in DELTA3_ULTRA_SENSOR_KEYS}
        assert {f["topic"] for f in frames} == set(topics)
        assert sorted(needed - filled) == []

    def _bundle(self) -> bytes:
        from custom_components.ecoflow_energy.ecoflow.proto.ecocharge_pb2 import (
            Delta3BmsHeartbeat,
            Delta3CmsHeartbeat,
            Delta3DisplayProperty,
        )

        display = Delta3DisplayProperty()
        display.cms_batt_soc = 85.0
        display.cms_max_chg_soc = 90
        display.pow_get_ac_in = 201.0
        cms = Delta3CmsHeartbeat()
        cms.v1p0.lcd_show_soc = 51
        bms = Delta3BmsHeartbeat(num=0, temp=30, accu_chg_energy=18_572)
        return (
            self._frame(254, 21, display.SerializeToString())
            + self._frame(32, 2, cms.SerializeToString())
            + self._frame(32, 50, bms.SerializeToString())
        )

    async def test_bundle_fills_the_store_and_keeps_the_pushed_soc(
        self, hass: HomeAssistant
    ) -> None:
        """A full-read answer (#791) fills every header, the SoC stays with the push."""
        coordinator = self._coordinator(hass)
        sn = MOCK_DELTA3_DEVICE["sn"]
        coordinator._apply_data({"cms_batt_soc": 42})

        parsed = coordinator._parse_message(
            f"/app/user123/{sn}/thing/property/get_reply", self._bundle()
        )
        assert parsed is not None
        coordinator._apply_data(parsed)

        assert coordinator.data["max_charge_soc_pct"] == 90
        assert coordinator.data["bms_accu_chg_energy_kwh"] == 18.572
        assert coordinator.data["cms_batt_soc"] == 42

    async def test_standard_mode_keeps_the_single_header_route(
        self, hass: HomeAssistant
    ) -> None:
        coordinator = self._coordinator(hass)
        coordinator._enhanced_mode = False
        sn = MOCK_DELTA3_DEVICE["sn"]
        bundle = self._bundle()

        parsed = coordinator._parse_message(
            f"/app/user123/{sn}/thing/property/get_reply", bundle
        )

        assert parsed == coordinator._parse_proto_device_data(bundle)
        assert "bms_accu_chg_energy_kwh" not in (parsed or {})

    async def test_battery_heartbeat_is_parsed(self, hass: HomeAssistant) -> None:
        from custom_components.ecoflow_energy.ecoflow.proto.ecocharge_pb2 import (
            Delta3CmsHeartbeat,
        )

        coordinator = self._coordinator(hass)

        msg = Delta3CmsHeartbeat()
        msg.v1p0.f32_lcd_show_soc = 82.4
        msg.v1p0.max_charge_soc = 95
        msg.v1p0.min_dsg_soc = 10
        inner = msg.SerializeToString()

        topic = f"/app/device/property/{MOCK_DELTA3_DEVICE['sn']}"
        result = coordinator._parse_message(topic, self._frame(32, 2, inner))

        assert result is not None
        assert result["cms_batt_soc"] == 82
        # The SoC limits in this frame are not forwarded: their meaning was
        # only ever observed at the default 100/0, where a differing
        # semantic would be invisible. The status frame carries both.
        assert "max_charge_soc_pct" not in result
        assert "min_discharge_soc_pct" not in result


class TestOtherDeviceClassesAreNotMisrouted:
    """A (cmd_func, cmd_id) pair is not unique across device classes.

    The Stream AC Pro uses the very same (254, 21) main status frame as the
    Delta 3 generation, and also emits (32, 2). Routing must happen by device
    type, otherwise a Stream device silently loses its whole telemetry to the
    Delta 3 parser.
    """

    @staticmethod
    def _stream_coordinator(hass: HomeAssistant):
        from custom_components.ecoflow_energy.const import (
            AUTH_METHOD_APP,
            CONF_EMAIL,
            CONF_PASSWORD,
            CONF_USER_ID,
            MODE_ENHANCED,
        )
        from custom_components.ecoflow_energy.coordinator import (
            EcoFlowDeviceCoordinator,
        )

        from .conftest import MOCK_STREAM_DEVICE

        entry = MockConfigEntry(
            domain=DOMAIN,
            title="EcoFlow Energy",
            data={
                CONF_AUTH_METHOD: AUTH_METHOD_APP,
                CONF_MODE: MODE_ENHANCED,
                CONF_EMAIL: "test@example.com",
                CONF_PASSWORD: "test_password",
                CONF_USER_ID: "user123",
                CONF_DEVICES: [MOCK_STREAM_DEVICE],
            },
            unique_id="test@example.com",
        )
        entry.add_to_hass(hass)
        return EcoFlowDeviceCoordinator(hass, entry, MOCK_STREAM_DEVICE)

    @staticmethod
    def _fixed32(field_number: int, value: float) -> bytes:
        import struct

        from custom_components.ecoflow_energy.ecoflow.proto_encoding import (
            encode_varint,
        )

        return encode_varint((field_number << 3) | 5) + struct.pack("<f", value)

    def _stream_status_frame(self) -> bytes:
        """A real Stream AC Pro (254, 21) frame, same shape as the parser test."""
        from custom_components.ecoflow_energy.ecoflow.proto_encoding import (
            encode_field_varint,
        )

        inner = bytearray()
        inner.extend(encode_field_varint(242, 21))
        inner.extend(encode_field_varint(270, 95))
        inner.extend(encode_field_varint(271, 15))
        inner.extend(self._fixed32(515, 1351.0))
        inner.extend(self._fixed32(516, 309.5))
        inner.extend(self._fixed32(518, 1043.4))
        return TestDelta3EnhancedModeRouting._frame(254, 21, bytes(inner))

    async def test_stream_status_frame_still_reaches_the_stream_parser(
        self, hass: HomeAssistant
    ) -> None:
        from .conftest import MOCK_STREAM_DEVICE

        coordinator = self._stream_coordinator(hass)
        topic = f"/app/device/property/{MOCK_STREAM_DEVICE['sn']}"

        result = coordinator._parse_message(topic, self._stream_status_frame())

        assert result is not None
        assert result["grid_w"] == 1351.0
        assert result["unit_soc_pct"] == 21
        assert result["max_charge_soc_pct"] == 95
        # Delta 3 keys must never appear on a Stream device.
        assert "cms_batt_soc" not in result
        assert "pow_in_sum_w" not in result

    async def test_stream_battery_frame_is_not_parsed_as_delta3(
        self, hass: HomeAssistant
    ) -> None:
        """(32, 2) on a Stream device must not write foreign SoC values."""
        from custom_components.ecoflow_energy.ecoflow.proto.ecocharge_pb2 import (
            Delta3CmsHeartbeat,
        )

        from .conftest import MOCK_STREAM_DEVICE

        coordinator = self._stream_coordinator(hass)
        topic = f"/app/device/property/{MOCK_STREAM_DEVICE['sn']}"

        msg = Delta3CmsHeartbeat()
        msg.v1p0.f32_lcd_show_soc = 42.0
        frame = TestDelta3EnhancedModeRouting._frame(32, 2, msg.SerializeToString())

        result = coordinator._parse_message(topic, frame)

        assert result is None or "cms_batt_soc" not in result


class TestDelta3ControlRouting:
    """Controls must work on both channels.

    Developer keys write over the official HTTP endpoint. App logins have no
    HTTP endpoint and write the same setting as a binary frame on the app
    channel instead.
    """

    @staticmethod
    def _app_coordinator(hass: HomeAssistant):
        from custom_components.ecoflow_energy.const import (
            AUTH_METHOD_APP,
            CONF_EMAIL,
            CONF_PASSWORD,
            CONF_USER_ID,
            MODE_ENHANCED,
        )
        from custom_components.ecoflow_energy.coordinator import (
            EcoFlowDeviceCoordinator,
        )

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

    @staticmethod
    def _developer_coordinator(hass: HomeAssistant):
        from custom_components.ecoflow_energy.const import AUTH_METHOD_DEVELOPER
        from custom_components.ecoflow_energy.coordinator import (
            EcoFlowDeviceCoordinator,
        )

        entry = MockConfigEntry(
            domain=DOMAIN,
            title="EcoFlow Energy",
            data={
                CONF_AUTH_METHOD: AUTH_METHOD_DEVELOPER,
                CONF_MODE: MODE_STANDARD,
                CONF_ACCESS_KEY: "test_ak",
                CONF_SECRET_KEY: "test_sk",
                CONF_DEVICES: [MOCK_DELTA3_DEVICE],
            },
            unique_id="test_ak",
        )
        entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(hass, entry, MOCK_DELTA3_DEVICE)
        coordinator._auth_method = AUTH_METHOD_DEVELOPER
        return coordinator

    async def test_app_login_writes_on_the_device_channel(
        self, hass: HomeAssistant, caplog
    ) -> None:
        from unittest.mock import MagicMock

        from custom_components.ecoflow_energy.ecoflow.delta3_commands import (
            build_switch_command,
        )
        from custom_components.ecoflow_energy.ecoflow.proto.decoder import (
            decode_header_message,
        )

        coordinator = self._app_coordinator(hass)
        mqtt = MagicMock()
        mqtt.is_connected.return_value = True
        mqtt.send_proto_set.return_value = True
        coordinator._mqtt_client = mqtt
        coordinator._http_client = None

        with caplog.at_level(logging.WARNING):
            ok = await coordinator.async_send_delta3_set(
                build_switch_command("beeper_switch", True)
            )

        assert ok is True
        mqtt.send_proto_set.assert_called_once()
        frame = mqtt.send_proto_set.call_args[0][0]
        headers, _ = decode_header_message(frame)
        assert headers[0]["pdata"] == "4801"
        assert headers[0]["device_sn"] == MOCK_DELTA3_DEVICE["sn"]
        assert "Standard mode" not in caplog.text
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]

    async def test_developer_keys_still_write_over_http(
        self, hass: HomeAssistant
    ) -> None:
        coordinator = self._developer_coordinator(hass)
        http = AsyncMock()
        http.set_quota.return_value = {"code": "0"}
        coordinator._http_client = http
        coordinator._mqtt_client = None

        with patch.object(coordinator, "async_request_refresh", AsyncMock()):
            ok = await coordinator.async_send_delta3_set(
                {"cmdId": 17, "params": {"cfgBeepEn": True}}
            )

        assert ok is True
        http.set_quota.assert_awaited_once()

    async def test_no_channel_reports_the_real_reason(
        self, hass: HomeAssistant, caplog
    ) -> None:
        """The old message blamed Standard mode, which is no longer the cause."""
        coordinator = self._app_coordinator(hass)
        mqtt_down = None
        coordinator._mqtt_client = mqtt_down
        coordinator._http_client = None

        with caplog.at_level(logging.WARNING):
            ok = await coordinator.async_send_delta3_set(
                {"cmdId": 17, "params": {"cfgBeepEn": True}}
            )

        assert ok is False
        assert "Standard mode" not in caplog.text
        assert "connection is down" in caplog.text

    async def test_rejected_setting_is_reported(
        self, hass: HomeAssistant, caplog
    ) -> None:
        from custom_components.ecoflow_energy.ecoflow.proto_encoding import (
            encode_field_bytes,
            encode_field_varint,
        )

        def ack_frame(action_id: int, config_ok: int) -> bytes:
            pdata = encode_field_varint(1, action_id) + encode_field_varint(
                2, config_ok
            )
            header = bytearray()
            header.extend(encode_field_bytes(1, pdata))
            header.extend(encode_field_varint(8, 254))
            header.extend(encode_field_varint(9, 18))
            header.extend(encode_field_varint(12, 1))
            return encode_field_bytes(1, bytes(header))

        coordinator = self._app_coordinator(hass)
        topic = f"/app/user123/{MOCK_DELTA3_DEVICE['sn']}/thing/property/set_reply"

        with caplog.at_level(logging.WARNING):
            coordinator._on_mqtt_message(topic, ack_frame(9, 1))
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]

        with caplog.at_level(logging.WARNING):
            coordinator._on_mqtt_message(topic, ack_frame(102, 0))
        warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert len(warnings) == 1
        assert "rejected a setting" in warnings[0].getMessage()


# Allowlisted Delta 3 variants with the USB output switch (#685, #791).
# Fictional serials, real frames from tests/fixtures/delta3/.
MOCK_P231_DEVICE: dict = {**MOCK_DELTA3_DEVICE, "sn": "P231TESTDUMMY001"}
MOCK_P351_DEVICE: dict = {**MOCK_DELTA3_DEVICE, "sn": "P351TESTDUMMY001"}


class TestDelta3UsbSwitch:
    async def test_read_back_follows_the_recorded_frames(
        self, hass: HomeAssistant
    ) -> None:
        """Real status frames through the MQTT ingest drive usb_out_flow."""
        import json
        from pathlib import Path

        from custom_components.ecoflow_energy.const import (
            AUTH_METHOD_APP,
            CONF_EMAIL,
            CONF_PASSWORD,
            CONF_USER_ID,
            MODE_ENHANCED,
        )
        from custom_components.ecoflow_energy.coordinator import (
            EcoFlowDeviceCoordinator,
        )

        entry = MockConfigEntry(
            domain=DOMAIN,
            title="EcoFlow Energy",
            data={
                CONF_AUTH_METHOD: AUTH_METHOD_APP,
                CONF_MODE: MODE_ENHANCED,
                CONF_EMAIL: "test@example.com",
                CONF_PASSWORD: "test_password",
                CONF_USER_ID: "user123",
                CONF_DEVICES: [MOCK_P231_DEVICE],
            },
            unique_id="test@example.com",
        )
        entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(hass, entry, MOCK_P231_DEVICE)
        fixture = (
            Path(__file__).parent.parent
            / "fixtures"
            / "delta3"
            / "p231_usb_toggle_685.json"
        )
        frames = {
            (f["recording"], f["frame_index"]): bytes.fromhex(f["hex"])
            for f in json.loads(fixture.read_text())["frames"]
        }
        topic = f"/app/device/property/{MOCK_P231_DEVICE['sn']}"

        # 7.11.: on at the start (14), on after the app write (15), off after
        # a panel press (5, the value the {0, 4} rule would read as on).
        for key, expected in (
            (("2026-11-07", 9), 1),
            (("2026-11-07", 22), 0),
            (("2026-11-07", 19), 1),
            (("2026-11-08", 0), 0),
        ):
            coordinator._on_mqtt_message(topic, frames[key])
            await hass.async_block_till_done()
            assert coordinator.data["usb_out_flow"] == expected, key

    async def test_p351_read_back_follows_the_recorded_frames(
        self, hass: HomeAssistant
    ) -> None:
        """Real P351 status frames through the MQTT ingest drive usb_out_flow."""
        from custom_components.ecoflow_energy.const import (
            AUTH_METHOD_APP,
            CONF_EMAIL,
            CONF_PASSWORD,
            CONF_USER_ID,
            MODE_ENHANCED,
        )
        from custom_components.ecoflow_energy.coordinator import (
            EcoFlowDeviceCoordinator,
        )

        entry = MockConfigEntry(
            domain=DOMAIN,
            title="EcoFlow Energy",
            data={
                CONF_AUTH_METHOD: AUTH_METHOD_APP,
                CONF_MODE: MODE_ENHANCED,
                CONF_EMAIL: "test@example.com",
                CONF_PASSWORD: "test_password",
                CONF_USER_ID: "user123",
                CONF_DEVICES: [MOCK_P351_DEVICE],
            },
            unique_id="test@example.com",
        )
        entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(hass, entry, MOCK_P351_DEVICE)
        fixture = (
            Path(__file__).parent.parent
            / "fixtures"
            / "delta3"
            / "p351_usb_toggle_791.json"
        )
        frames = {
            (f["recording"], f["frame_index"]): bytes.fromhex(f["hex"])
            for f in json.loads(fixture.read_text())["frames"]
        }
        topic = f"/app/device/property/{MOCK_P351_DEVICE['sn']}"

        assert not (coordinator.data and "usb_out_flow" in coordinator.data)
        for key in (("usbtest", 38), ("usbtest", 40)):
            coordinator._on_mqtt_message(topic, frames[key])
            await hass.async_block_till_done()
            assert coordinator.data["usb_out_flow"] == 1, key

    @pytest.mark.parametrize("device", [MOCK_P231_DEVICE, MOCK_P351_DEVICE])
    async def test_standard_mode_gets_no_usb_switch(
        self, hass: HomeAssistant, mock_mqtt_client, device: dict
    ) -> None:
        """Enhanced only, and the existing switches keep their unique ids."""
        entry = _delta3_config_entry(device)
        entry.add_to_hass(hass)
        with (
            patch(
                "custom_components.ecoflow_energy.coordinator.setup.IoTApiClient",
            ) as iot_cls,
            patch(
                "custom_components.ecoflow_energy.coordinator.setup.EcoFlowHTTPQuota",
            ) as http_cls,
        ):
            iot = iot_cls.return_value
            iot.get_mqtt_credentials = AsyncMock(return_value=MOCK_MQTT_CREDENTIALS)
            iot.get_device_list = AsyncMock(return_value=[device])
            iot.refresh_credentials = AsyncMock(return_value=MOCK_MQTT_CREDENTIALS)
            http = http_cls.return_value
            http.get_quota_all = AsyncMock(return_value=dict(DELTA3_QUOTA_FIXTURE))
            http.last_error_code = None
            assert await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()

        sn = device["sn"]
        registry = er.async_get(hass)
        assert (
            registry.async_get_entity_id("switch", DOMAIN, f"{sn}_usb_out_switch")
            is None
        )
        for key in ("ac_out_switch", "ac2_out_switch", "dc_12v_out_switch"):
            assert registry.async_get_entity_id("switch", DOMAIN, f"{sn}_{key}"), key


_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "delta3"


def _recorded(name: str) -> list[dict]:
    return json.loads((_FIXTURES / name).read_text())["frames"]


class TestDelta3BareRemainingTimes:
    """A time pushed without a state follows the last reported direction (#791).

    The unit sends only what changed, so a missing state means "unchanged".
    """

    R655 = "R655TEST00000001"
    P351 = "P351TEST00000001"
    D511 = "D511TEST00000001"

    @staticmethod
    def _coordinator(hass: HomeAssistant, sn: str) -> EcoFlowDeviceCoordinator:
        coordinator, _ = TestDelta3UltraChargingSpeed._coordinator(hass, sn)
        return coordinator

    @staticmethod
    def _replay(coordinator: EcoFlowDeviceCoordinator, frame: dict) -> None:
        """Send one recorded frame through the production route."""
        sn = coordinator.device_sn
        topic = (
            f"/app/user123/{sn}/thing/property/get_reply"
            if frame["topic"] == "get_reply"
            else f"/app/device/property/{sn}"
        )
        parsed = coordinator._parse_message(topic, bytes.fromhex(frame["hex"]))
        assert parsed
        coordinator._apply_data(parsed)

    @staticmethod
    def _times(coordinator: EcoFlowDeviceCoordinator) -> tuple:
        return (
            coordinator.data.get("chg_remain_time_min"),
            coordinator.data.get("dsg_remain_time_min"),
        )

    @pytest.fixture
    async def r655(self, hass: HomeAssistant):
        coordinator = self._coordinator(hass, self.R655)
        yield coordinator
        await coordinator.async_shutdown()

    @pytest.fixture
    async def d511(self, hass: HomeAssistant):
        coordinator = self._coordinator(hass, self.D511)
        yield coordinator
        await coordinator.async_shutdown()

    async def test_time_only_push_follows_the_reported_direction(self, r655) -> None:
        """RIVER 3, charging: 10 min with the state, then 1 min without it."""
        frames = _recorded("r655_frames_issue296_ac_usb.json")

        self._replay(r655, frames[40])
        assert self._times(r655)[0] == 10
        self._replay(r655, frames[43])
        assert self._times(r655)[0] == 1

    async def test_first_estimate_is_shown_and_then_corrected(self, d511) -> None:
        """D511: 3237 min arrives with its state, the next push says 37.

        Both frames are real, the order is put together from two recordings:
        the 08:20:46 push of 2026-12-09 and the 17:03:27 push of 2026-11-30.
        """
        usb = _recorded("d511_frames_issue791_usb.json")
        earlier = _recorded("d511_frames_issue791.json")

        self._replay(d511, usb[6])
        assert self._times(d511)[0] == 3237
        self._replay(d511, earlier[7])
        assert self._times(d511)[0] == 37

    async def test_discharge_time_follows_time_only_pushes(self, hass) -> None:
        """DELTA 3 Plus, discharging: 1073 min with the state, 1097 min without."""
        coordinator = self._coordinator(hass, self.P351)
        try:
            frames = _recorded("p351_frames_issue791_times.json")
            self._replay(coordinator, frames[0])
            assert self._times(coordinator)[1] == 1073
            self._replay(coordinator, frames[1])
            assert self._times(coordinator)[1] == 1097
        finally:
            await coordinator.async_shutdown()

    async def test_time_only_push_without_a_direction_is_dropped(self, r655) -> None:
        frames = _recorded("r655_frames_issue296_ac_usb.json")

        self._replay(r655, frames[43])
        assert self._times(r655) == (None, None)

    async def test_time_only_push_after_a_disconnect_is_dropped(self, d511) -> None:
        """The direction belongs to one connection: a new one starts without it."""
        usb = _recorded("d511_frames_issue791_usb.json")
        earlier = _recorded("d511_frames_issue791.json")

        self._replay(d511, usb[6])
        assert self._times(d511)[0] == 3237
        d511._drop_connection_bound_values()
        self._replay(d511, earlier[7])
        assert self._times(d511) == (None, None)

    async def test_time_of_the_other_direction_is_not_shown(self, r655) -> None:
        """RIVER 3 discharging: a bare 539 is the charge time and stays unknown."""
        frames = _recorded("r655_frames_issue296_ac_usb.json")

        self._replay(r655, frames[37])
        assert r655.data["chg_dsg_state"] == "discharging"
        assert self._times(r655)[0] is None
        self._replay(r655, frames[39])
        assert self._times(r655)[0] is None

    async def test_full_read_without_a_state_does_not_take_the_time(self, r655) -> None:
        """Only the pushed status frame carries the note, not the full read.

        The full read below is built, not recorded: the status frame of an
        answer, with a charge time and no state, and a battery heartbeat.
        """
        frames = _recorded("r655_frames_issue296_ac_usb.json")
        self._replay(r655, frames[40])
        sn = r655.device_sn
        cms = Delta3CmsHeartbeat()
        cms.v1p0.lcd_show_soc = 51
        payload = TestDelta3EnhancedModeRouting._frame(
            254, 21, Delta3DisplayProperty(cms_chg_rem_time=5).SerializeToString()
        ) + TestDelta3EnhancedModeRouting._frame(32, 2, cms.SerializeToString())

        parsed = r655._parse_message(
            f"/app/user123/{sn}/thing/property/get_reply", payload
        )
        assert not parsed or DELTA3_BARE_TIMES_KEY not in parsed
        if parsed:
            r655._apply_data(parsed)
        assert self._times(r655)[0] == 10

    async def test_note_never_reaches_the_store_or_a_captured_frame(self, r655) -> None:
        frames = _recorded("r655_frames_issue296_ac_usb.json")
        self._replay(r655, frames[40])
        sn = r655.device_sn
        parsed = r655._parse_message(
            f"/app/device/property/{sn}", bytes.fromhex(frames[43]["hex"])
        )
        assert parsed
        assert DELTA3_BARE_TIMES_KEY in parsed
        assert DELTA3_BARE_TIMES_KEY in _APPLY_NOTES

        r655._apply_data(parsed)
        assert DELTA3_BARE_TIMES_KEY not in r655.data
        assert DELTA3_BARE_TIMES_KEY not in r655._device_data

    async def test_later_steps_never_see_the_note(self, d511) -> None:
        """The note is resolved before the D511 clearing and the later steps."""
        usb = _recorded("d511_frames_issue791_usb.json")
        earlier = _recorded("d511_frames_issue791.json")
        self._replay(d511, usb[6])
        seen: list[dict] = []
        original = d511._resolve_schedule_armed

        def spy(parsed: dict) -> None:
            seen.append(dict(parsed))
            original(parsed)

        with patch.object(d511, "_resolve_schedule_armed", side_effect=spy):
            self._replay(d511, earlier[7])

        assert len(seen) == 1
        assert DELTA3_BARE_TIMES_KEY not in seen[0]
        assert seen[0]["chg_remain_time_min"] == 37

    @staticmethod
    def _standard_coordinator(hass: HomeAssistant, sn: str) -> EcoFlowDeviceCoordinator:
        """A real Standard Mode coordinator: developer keys, TCP, no direction."""
        device = {**MOCK_DELTA3_DEVICE, "sn": sn}
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="EcoFlow Energy",
            data={
                CONF_AUTH_METHOD: AUTH_METHOD_DEVELOPER,
                CONF_MODE: MODE_STANDARD,
                CONF_ACCESS_KEY: "test_ak",
                CONF_SECRET_KEY: "test_sk",
                CONF_DEVICES: [device],
            },
            unique_id="test_ak",
        )
        entry.add_to_hass(hass)
        return EcoFlowDeviceCoordinator(hass, entry, device)

    async def test_standard_mode_binary_push_without_state_is_unchanged(
        self, hass: HomeAssistant
    ) -> None:
        """A Standard Mode client also gets the binary push, and takes no note."""
        coordinator = self._standard_coordinator(hass, self.R655)
        try:
            assert coordinator.enhanced_mode is False
            frames = _recorded("r655_frames_issue296_ac_usb.json")
            sn = coordinator.device_sn
            topic = f"/app/device/property/{sn}"

            first = coordinator._parse_message(topic, bytes.fromhex(frames[40]["hex"]))
            assert first
            coordinator._apply_data(first)
            assert self._times(coordinator)[0] == 10

            bare = coordinator._parse_message(topic, bytes.fromhex(frames[43]["hex"]))
            assert not bare or DELTA3_BARE_TIMES_KEY not in bare
            if bare:
                coordinator._apply_data(bare)
            assert self._times(coordinator)[0] == 10
        finally:
            await coordinator.async_shutdown()

    async def test_standard_mode_json_push_without_state_is_unchanged(
        self, hass: HomeAssistant
    ) -> None:
        """The JSON `/quota` push has no direction: a time without a state stays out."""
        coordinator = self._standard_coordinator(hass, self.R655)
        try:
            topic = f"/open/test_ak/{coordinator.device_sn}/quota"

            def push(params: dict) -> dict | None:
                return coordinator._parse_message(
                    topic, json.dumps({"cmdId": 1, "param": params}).encode()
                )

            first = push({"cmsChgDsgState": 2, "cmsChgRemTime": 10})
            assert first
            coordinator._apply_data(first)
            assert self._times(coordinator)[0] == 10

            bare = push({"cmsChgRemTime": 1})
            assert not bare or DELTA3_BARE_TIMES_KEY not in bare
            if bare:
                coordinator._apply_data(bare)
            assert self._times(coordinator)[0] == 10
        finally:
            await coordinator.async_shutdown()

    async def test_unknown_state_ends_the_direction(self, r655) -> None:
        """A reported state the parser does not know is not "unchanged"."""
        frames = _recorded("r655_frames_issue296_ac_usb.json")
        self._replay(r655, frames[40])
        assert r655._delta3_direction == "charging"
        assert self._times(r655)[0] == 10

        unknown = TestDelta3EnhancedModeRouting._frame(
            254,
            21,
            Delta3DisplayProperty(
                cms_chg_dsg_state=7, cms_chg_rem_time=539
            ).SerializeToString(),
        )
        parsed = r655._parse_message(f"/app/device/property/{r655.device_sn}", unknown)
        assert parsed
        assert "chg_dsg_state" not in parsed
        r655._apply_data(parsed)
        assert r655._delta3_direction is None
        shown = self._times(r655)[0]

        self._replay(r655, frames[43])
        assert self._times(r655)[0] == shown
        assert self._times(r655)[0] != 1

    async def test_time_only_push_while_available_calls_no_listener(self, r655) -> None:
        """No direction, device available: no listener call, last-seen renewed.

        The frame is built, not recorded: a status push of one charge time and
        nothing else, which is what leaves no key to apply once the time is
        held back.
        """
        calls: list[int] = []
        r655.async_add_listener(lambda: calls.append(1))
        r655._last_mqtt_ts = 0.0
        assert r655.device_available

        self._apply_time_only(r655)

        assert calls == []
        assert r655._last_mqtt_ts > 0.0
        assert r655.device_available
        assert "chg_remain_time_min" not in r655._device_data

    async def test_first_time_only_push_after_unavailable_tells_listeners(
        self, r655
    ) -> None:
        """The frame that brings the device back must reach the entities."""
        calls: list[int] = []
        r655.async_add_listener(lambda: calls.append(1))
        r655._device_available = False

        self._apply_time_only(r655)

        assert r655.device_available
        assert calls == [1]

    @classmethod
    def _apply_time_only(cls, coordinator: EcoFlowDeviceCoordinator) -> None:
        """Push a built status frame with a charge time and nothing else."""
        payload = TestDelta3EnhancedModeRouting._frame(
            254, 21, Delta3DisplayProperty(cms_chg_rem_time=5).SerializeToString()
        )
        parsed = coordinator._parse_message(
            f"/app/device/property/{coordinator.device_sn}", payload
        )
        assert parsed == {DELTA3_BARE_TIMES_KEY: {"cmsChgRemTime": 5}}
        coordinator._apply_data(parsed)
