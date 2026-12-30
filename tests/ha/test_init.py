"""Tests for EcoFlow Energy integration setup and unload."""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.ecoflow_energy.const import (
    AUTH_METHOD_APP,
    AUTH_METHOD_DEVELOPER,
    CONF_ACCESS_KEY,
    CONF_AUTH_METHOD,
    CONF_DEVICES,
    CONF_EMAIL,
    CONF_MODE,
    CONF_PASSWORD,
    CONF_RAW_CAPTURE,
    CONF_RAW_CAPTURE_UNTIL,
    CONF_SECRET_KEY,
    CONF_USER_ID,
    DATA_DEVICE_PROBES,
    DATA_SKIPPED_DEVICES,
    DEVICE_TYPE_DELTA3,
    DOMAIN,
    MODE_ENHANCED,
    MODE_STANDARD,
    RAW_CAPTURE_DURATION_S,
    RAW_FRAME_PER_KEY_MAX,
)
from custom_components.ecoflow_energy.coordinator import EcoFlowDeviceCoordinator
from custom_components.ecoflow_energy.ecoflow.const import device_log_tag

from .conftest import MOCK_POWEROCEAN_DEVICE

# Fixed wall-clock reference. Never compute a deadline from the real clock in
# a test: on a fresh CI container the arithmetic can land in the past.
FIXED_NOW = 1_800_000_000.0


# ===========================================================================
# async_setup_entry
# ===========================================================================


class TestSetupEntry:
    async def test_setup_creates_coordinators(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
        mock_iot_api,
        mock_mqtt_client,
        mock_http_client,
    ) -> None:
        """Setup creates one coordinator per device."""
        standard_config_entry.add_to_hass(hass)

        with patch(
            "custom_components.ecoflow_energy.coordinator.EcoFlowDeviceCoordinator.async_config_entry_first_refresh",
            new_callable=AsyncMock,
        ):
            result = await hass.config_entries.async_setup(
                standard_config_entry.entry_id
            )
            await hass.async_block_till_done()

        assert result is True
        assert DOMAIN in hass.data
        assert standard_config_entry.entry_id in hass.data[DOMAIN]
        coordinators = hass.data[DOMAIN][standard_config_entry.entry_id]
        assert len(coordinators) == 1
        assert "DAEBK5ZZ12340001" in coordinators

    async def test_setup_enhanced_mode(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
        mock_mqtt_client,
    ) -> None:
        """Enhanced mode setup creates coordinator with WSS mode.

        The enhanced_config_entry has email+password, so the auto-upgrade
        to app-auth triggers. We mock the app-auth login path.
        """
        enhanced_config_entry.add_to_hass(hass)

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
                "custom_components.ecoflow_energy.coordinator.EcoFlowDeviceCoordinator.async_config_entry_first_refresh",
                new_callable=AsyncMock,
            ),
        ):
            result = await hass.config_entries.async_setup(
                enhanced_config_entry.entry_id
            )
            await hass.async_block_till_done()

        assert result is True
        coordinators = hass.data[DOMAIN][enhanced_config_entry.entry_id]
        coordinator = list(coordinators.values())[0]
        assert coordinator.enhanced_mode is True

    async def test_setup_isolates_shared_stream_task_state_by_entry(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
    ) -> None:
        """Real coordinators in each entry share one lock and pending-write dict."""
        first_sn, second_sn, other_sn = (
            "ES21TEST00000001",
            "ES21TEST00000002",
            "ES21TEST00000003",
        )
        entry = enhanced_config_entry
        entry.add_to_hass(hass)
        hass.config_entries.async_update_entry(
            entry,
            data={
                **entry.data,
                CONF_DEVICES: [
                    {"sn": sn, "product_name": "STREAM AC 5000", "online": 1}
                    for sn in (first_sn, second_sn)
                ],
            },
        )
        other_entry = MockConfigEntry(
            domain=DOMAIN,
            title=entry.title,
            version=entry.version,
            unique_id="other@example.com",
            data={
                **entry.data,
                CONF_EMAIL: "other@example.com",
                CONF_USER_ID: "other-account",
                CONF_DEVICES: [
                    {"sn": other_sn, "product_name": "STREAM AC 5000", "online": 1}
                ],
            },
        )
        with (
            patch.object(
                EcoFlowDeviceCoordinator, "async_setup", new_callable=AsyncMock
            ),
            patch.object(
                EcoFlowDeviceCoordinator,
                "async_config_entry_first_refresh",
                new_callable=AsyncMock,
            ),
        ):
            assert await hass.config_entries.async_setup(entry.entry_id) is True
            other_entry.add_to_hass(hass)
            assert await hass.config_entries.async_setup(other_entry.entry_id) is True
            await hass.async_block_till_done()

        coordinators = hass.data[DOMAIN][entry.entry_id]
        assert set(coordinators) == {first_sn, second_sn}
        first, second = coordinators[first_sn], coordinators[second_sn]
        assert first is not second
        assert first._stream_task_lock is second._stream_task_lock
        assert first._stream_charge_writes is second._stream_charge_writes
        assert not first._stream_charge_writes
        other = hass.data[DOMAIN][other_entry.entry_id][other_sn]
        assert first._stream_task_lock is not other._stream_task_lock
        assert first._stream_charge_writes is not other._stream_charge_writes
        assert not other._stream_charge_writes


class TestSetupRetiresStreamReserveNumber:
    async def test_setup_removes_the_old_reserve_number_of_a_bk61(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
        mock_iot_api,
        mock_mqtt_client,
        mock_http_client,
    ) -> None:
        """Setting up an entry runs the registry cleanup (#561): the old
        Backup Reserve number of a Stream outside the write gate is gone, the
        gated models' numbers stay (the Ultra X one is judged at runtime)."""
        standard_config_entry.add_to_hass(hass)
        registry = er.async_get(hass)
        old = registry.async_get_or_create(
            "number",
            DOMAIN,
            "BK11TEST00000001_backup_reserve",
            config_entry=standard_config_entry,
        )
        kept = registry.async_get_or_create(
            "number",
            DOMAIN,
            "BK31TEST00000001_backup_reserve",
            config_entry=standard_config_entry,
        )
        kept_ultra_x = registry.async_get_or_create(
            "number",
            DOMAIN,
            "BK61TEST00000001_backup_reserve",
            config_entry=standard_config_entry,
        )

        with patch(
            "custom_components.ecoflow_energy.coordinator.EcoFlowDeviceCoordinator.async_config_entry_first_refresh",
            new_callable=AsyncMock,
        ):
            assert await hass.config_entries.async_setup(standard_config_entry.entry_id)
            await hass.async_block_till_done()

        assert registry.async_get(old.entity_id) is None
        assert registry.async_get(kept.entity_id) is not None
        assert registry.async_get(kept_ultra_x.entity_id) is not None


class TestPartialSetupCleanup:
    async def test_failing_second_device_shuts_down_first_coordinator(
        self,
        hass: HomeAssistant,
        mock_iot_api,
        mock_mqtt_client,
        mock_http_client,
    ) -> None:
        """A failed first refresh must shut down already-created coordinators.

        Without this guarantee, each ConfigEntryNotReady retry would leak a
        live MQTT client per previously set-up device. HA core provides it:
        the coordinator registers async_shutdown as an entry on_unload
        callback, and those callbacks run when setup fails. This test pins
        that behavior so an HA change or a coordinator refactor that breaks
        it is caught here.
        """
        from homeassistant.exceptions import ConfigEntryNotReady

        second_device = {
            "sn": "DAEBK5ZZ12340002",
            "name": "Delta 2 Max B",
            "product_name": "Delta 2 Max",
            "device_type": "delta",
            "online": 1,
        }
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="EcoFlow Energy",
            data={
                CONF_ACCESS_KEY: "test_access_key",
                CONF_SECRET_KEY: "test_secret_key",
                CONF_MODE: MODE_STANDARD,
                CONF_DEVICES: [
                    {
                        "sn": "DAEBK5ZZ12340001",
                        "name": "Delta 2 Max A",
                        "product_name": "Delta 2 Max",
                        "device_type": "delta",
                        "online": 1,
                    },
                    second_device,
                ],
            },
            unique_id="test_access_key",
        )
        entry.add_to_hass(hass)

        refresh_calls = 0

        async def _refresh(self) -> None:
            nonlocal refresh_calls
            refresh_calls += 1
            if refresh_calls == 2:
                raise ConfigEntryNotReady("second device refresh failed")

        shutdown_mock = AsyncMock()

        with (
            patch(
                "custom_components.ecoflow_energy.coordinator.EcoFlowDeviceCoordinator.async_config_entry_first_refresh",
                autospec=True,
            ) as mock_refresh,
            patch(
                "custom_components.ecoflow_energy.coordinator.EcoFlowDeviceCoordinator.async_shutdown",
                shutdown_mock,
            ),
        ):
            mock_refresh.side_effect = _refresh
            result = await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()

        assert result is False  # setup retried later by HA
        # One shutdown per created coordinator: the first (already live)
        # one and the failing one. No coordinator survives a failed setup.
        assert shutdown_mock.await_count == 2


# ===========================================================================
# async_unload_entry
# ===========================================================================


class TestUnloadEntry:
    async def test_unload_cleans_up(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
        mock_iot_api,
        mock_mqtt_client,
        mock_http_client,
    ) -> None:
        """Unload shuts down coordinators and removes from hass.data."""
        standard_config_entry.add_to_hass(hass)

        with patch(
            "custom_components.ecoflow_energy.coordinator.EcoFlowDeviceCoordinator.async_config_entry_first_refresh",
            new_callable=AsyncMock,
        ):
            await hass.config_entries.async_setup(standard_config_entry.entry_id)
            await hass.async_block_till_done()

        assert standard_config_entry.entry_id in hass.data[DOMAIN]

        result = await hass.config_entries.async_unload(standard_config_entry.entry_id)
        await hass.async_block_till_done()

        assert result is True
        # After unload, entry_id should be removed from hass.data[DOMAIN]
        assert standard_config_entry.entry_id not in hass.data.get(DOMAIN, {})


class TestShutdownStopsConnections:
    async def test_home_assistant_stop_shuts_down_coordinators(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
        mock_iot_api,
        mock_mqtt_client,
        mock_http_client,
    ) -> None:
        """Stopping Home Assistant disconnects MQTT before the loop closes.

        Home Assistant does not unload config entries when it stops, so
        nothing here used to run: the paho threads kept delivering into a
        loop that was already gone, and each message that landed in that
        window put a warning in the user's log. A reload never showed it,
        because a reload does unload the entry - which is why the burst only
        ever appeared on a restart.
        """
        standard_config_entry.add_to_hass(hass)

        with patch(
            "custom_components.ecoflow_energy.coordinator.EcoFlowDeviceCoordinator.async_config_entry_first_refresh",
            new_callable=AsyncMock,
        ):
            await hass.config_entries.async_setup(standard_config_entry.entry_id)
            await hass.async_block_till_done()

        coordinators = hass.data[DOMAIN][standard_config_entry.entry_id]
        assert coordinators, "setup produced no coordinator to shut down"

        with patch(
            "custom_components.ecoflow_energy.coordinator.EcoFlowDeviceCoordinator.async_shutdown",
            new_callable=AsyncMock,
        ) as mock_shutdown:
            hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
            await hass.async_block_till_done()

        assert mock_shutdown.await_count == len(coordinators)

    async def test_home_assistant_stop_stops_probes(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
        mock_iot_api,
        mock_mqtt_client,
        mock_http_client,
    ) -> None:
        """Stopping Home Assistant closes listen-only probe sessions too.

        Probes hold their own WSS connections and paho threads, on the same
        footing as the coordinators: nothing unloads the entry on stop, so
        without the stop listener their threads would also outlive the loop.
        The coordinator test above would pass even if the listener ignored
        the probe list - this one fails then.
        """
        standard_config_entry.add_to_hass(hass)

        with patch(
            "custom_components.ecoflow_energy.coordinator.EcoFlowDeviceCoordinator.async_config_entry_first_refresh",
            new_callable=AsyncMock,
        ):
            await hass.config_entries.async_setup(standard_config_entry.entry_id)
            await hass.async_block_till_done()

        probe = MagicMock()
        probe.async_stop = AsyncMock()
        hass.data.setdefault(DATA_DEVICE_PROBES, {})[standard_config_entry.entry_id] = [
            probe
        ]

        with patch(
            "custom_components.ecoflow_energy.coordinator.EcoFlowDeviceCoordinator.async_shutdown",
            new_callable=AsyncMock,
        ):
            hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
            await hass.async_block_till_done()

        probe.async_stop.assert_awaited_once()


# ===========================================================================
# Config entry migration
# ===========================================================================


class TestMigration:
    async def test_v1_to_v3_adds_auth_method(self, hass: HomeAssistant) -> None:
        """Migration from v1 to v3 adds auth_method=developer."""
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="EcoFlow Energy",
            data={
                CONF_ACCESS_KEY: "old_ak",
                CONF_SECRET_KEY: "old_sk",
                CONF_MODE: MODE_STANDARD,
                CONF_DEVICES: [],
            },
            unique_id="old_ak",
            version=1,
        )
        entry.add_to_hass(hass)

        from custom_components.ecoflow_energy import async_migrate_entry

        result = await async_migrate_entry(hass, entry)
        assert result is True
        assert entry.data[CONF_AUTH_METHOD] == AUTH_METHOD_DEVELOPER
        assert entry.version == 3

    async def test_v2_to_v3_adds_auth_method(self, hass: HomeAssistant) -> None:
        """Migration from v2 to v3 adds auth_method if missing."""
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="EcoFlow Energy",
            data={
                CONF_ACCESS_KEY: "ak",
                CONF_SECRET_KEY: "sk",
                CONF_MODE: MODE_STANDARD,
                CONF_DEVICES: [],
            },
            unique_id="ak",
            version=2,
        )
        entry.add_to_hass(hass)

        from custom_components.ecoflow_energy import async_migrate_entry

        result = await async_migrate_entry(hass, entry)
        assert result is True
        assert entry.data[CONF_AUTH_METHOD] == AUTH_METHOD_DEVELOPER
        assert entry.version == 3

    async def test_v3_no_migration(self, hass: HomeAssistant) -> None:
        """V3 entries are not migrated."""
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="EcoFlow Energy",
            data={
                CONF_AUTH_METHOD: AUTH_METHOD_DEVELOPER,
                CONF_ACCESS_KEY: "ak",
                CONF_SECRET_KEY: "sk",
                CONF_MODE: MODE_STANDARD,
                CONF_DEVICES: [],
            },
            unique_id="ak",
            version=3,
        )
        entry.add_to_hass(hass)

        from custom_components.ecoflow_energy import async_migrate_entry

        result = await async_migrate_entry(hass, entry)
        assert result is True
        assert entry.data[CONF_AUTH_METHOD] == AUTH_METHOD_DEVELOPER


# ===========================================================================
# App-auth setup
# ===========================================================================


class TestUnsupportedDeviceSkip:
    async def test_app_auth_powerstream_is_skipped_without_probe_in_mixed_entry(
        self,
        hass: HomeAssistant,
        mock_mqtt_client,
        mock_enhanced_auth,
    ) -> None:
        """An old mixed entry keeps working without opening an HW51 session."""
        powerstream = {
            "sn": "HW51TEST00000001",
            "name": "PowerStream",
            "product_name": "PowerStream",
            "device_type": "powerstream",
            "online": 1,
        }
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="EcoFlow Energy",
            data={
                CONF_AUTH_METHOD: AUTH_METHOD_APP,
                CONF_MODE: MODE_ENHANCED,
                CONF_EMAIL: "test@example.com",
                CONF_PASSWORD: "test_password",
                CONF_USER_ID: "uid",
                CONF_DEVICES: [MOCK_POWEROCEAN_DEVICE, powerstream],
                CONF_RAW_CAPTURE: True,
                CONF_RAW_CAPTURE_UNTIL: 9_000_000_000.0,
            },
            unique_id="test@example.com",
        )
        entry.add_to_hass(hass)

        with (
            patch(
                "custom_components.ecoflow_energy.coordinator."
                "EcoFlowDeviceCoordinator.async_config_entry_first_refresh",
                new_callable=AsyncMock,
            ),
            patch(
                "custom_components.ecoflow_energy.async_start_probes",
                new_callable=AsyncMock,
            ) as start_probes,
        ):
            assert await hass.config_entries.async_setup(entry.entry_id) is True
            await hass.async_block_till_done()

        coordinators = hass.data[DOMAIN][entry.entry_id]
        assert set(coordinators) == {MOCK_POWEROCEAN_DEVICE["sn"]}
        start_probes.assert_not_awaited()
        skipped = hass.data[DATA_SKIPPED_DEVICES][entry.entry_id]
        assert skipped == [
            {
                "sn_prefix": "HW51",
                "device_tag": device_log_tag("HW51TEST00000001"),
                "sn": "HW51TEST00000001",
                "product_name": "PowerStream",
                "reason": "PowerStream requires Standard Mode",
                "probe_eligible": False,
            }
        ]

    async def test_app_auth_delta_pro_is_skipped_but_keeps_the_probe(
        self,
        hass: HomeAssistant,
        mock_mqtt_client,
        mock_enhanced_auth,
        caplog,
    ) -> None:
        """A DELTA Pro has no app-channel parser, but its app channel is
        unproven rather than absent: the opt-in raw capture still probes it,
        which is how app-channel support would be learned (#889)."""
        delta_pro = {
            "sn": "DCABTEST00000001",
            "name": "",
            "product_name": "",
            "device_type": "unknown",
            "online": 1,
        }
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="EcoFlow Energy",
            data={
                CONF_AUTH_METHOD: AUTH_METHOD_APP,
                CONF_MODE: MODE_ENHANCED,
                CONF_EMAIL: "test@example.com",
                CONF_PASSWORD: "test_password",
                CONF_USER_ID: "uid",
                CONF_DEVICES: [MOCK_POWEROCEAN_DEVICE, delta_pro],
                CONF_RAW_CAPTURE: True,
                CONF_RAW_CAPTURE_UNTIL: 9_000_000_000.0,
            },
            unique_id="test@example.com",
        )
        entry.add_to_hass(hass)

        with (
            patch(
                "custom_components.ecoflow_energy.coordinator."
                "EcoFlowDeviceCoordinator.async_config_entry_first_refresh",
                new_callable=AsyncMock,
            ),
            patch(
                "custom_components.ecoflow_energy.async_start_probes",
                new_callable=AsyncMock,
                return_value=[],
            ) as start_probes,
        ):
            assert await hass.config_entries.async_setup(entry.entry_id) is True
            await hass.async_block_till_done()

        coordinators = hass.data[DOMAIN][entry.entry_id]
        assert set(coordinators) == {MOCK_POWEROCEAN_DEVICE["sn"]}
        skipped = hass.data[DATA_SKIPPED_DEVICES][entry.entry_id]
        assert skipped == [
            {
                "sn_prefix": "DCAB",
                "device_tag": device_log_tag("DCABTEST00000001"),
                "sn": "DCABTEST00000001",
                "product_name": "DELTA Pro",
                "reason": "DELTA Pro requires Standard Mode",
                "probe_eligible": True,
            }
        ]
        start_probes.assert_awaited_once()
        await_args = start_probes.await_args
        assert await_args is not None
        assert await_args.args[1] == [
            {"sn": "DCABTEST00000001", "product_name": "DELTA Pro"}
        ]
        warnings = [
            record.getMessage()
            for record in caplog.records
            if record.levelname == "WARNING" and "DELTA Pro" in record.getMessage()
        ]
        assert warnings == [
            f"Skipping DELTA Pro {device_log_tag('DCABTEST00000001')}: "
            "this device requires Standard Mode"
        ]

    @pytest.mark.parametrize(
        ("sn", "device_type", "label"),
        [
            ("BK21TEST00000001", "smart_meter", "Smart Meter"),
            ("ES81TEST00000001", "unknown", "Smart Meter"),
            ("ES22TEST00000001", "stream_ac5000", "STREAM AC 5000"),
            ("HD31TEST00000001", "smart_home_panel_2", "Smart Home Panel 2"),
        ],
        ids=[
            "smart_meter",
            "smart_meter_dual",
            "stream_ac5000",
            "smart_home_panel_2",
        ],
    )
    async def test_developer_keys_enhanced_only_device_is_skipped_without_probe(
        self,
        hass: HomeAssistant,
        mock_mqtt_client,
        caplog,
        sn: str,
        device_type: str,
        label: str,
    ) -> None:
        """The mirror of the PowerStream case, with the modes swapped.

        The device reports on the app channel and nowhere else, so a
        developer-key entry would create entities that can never fill. It is
        skipped with one warning and no probe. One case per kind of member of
        ENHANCED_ONLY_DEVICE_TYPES: the meter, the STREAM 5000 pair and a
        later addition, so a type missing from the set fails its own case.
        """
        smart_meter = {
            "sn": sn,
            "name": label,
            "product_name": label,
            "device_type": device_type,
            "online": 1,
        }
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="EcoFlow Energy",
            data={
                CONF_AUTH_METHOD: AUTH_METHOD_DEVELOPER,
                CONF_ACCESS_KEY: "test_ak",
                CONF_SECRET_KEY: "test_sk",
                CONF_MODE: MODE_STANDARD,
                CONF_DEVICES: [smart_meter],
            },
            unique_id="test_ak",
        )
        entry.add_to_hass(hass)

        import logging

        caplog.set_level(logging.WARNING)

        with (
            patch(
                "custom_components.ecoflow_energy.coordinator."
                "EcoFlowDeviceCoordinator.async_config_entry_first_refresh",
                new_callable=AsyncMock,
            ),
            patch(
                "custom_components.ecoflow_energy.async_start_probes",
                new_callable=AsyncMock,
            ) as start_probes,
        ):
            assert await hass.config_entries.async_setup(entry.entry_id) is True
            await hass.async_block_till_done()

        assert hass.data[DOMAIN][entry.entry_id] == {}
        start_probes.assert_not_awaited()
        assert hass.data[DATA_SKIPPED_DEVICES][entry.entry_id] == [
            {
                "sn_prefix": sn[:4],
                "device_tag": device_log_tag(sn),
                "sn": sn,
                "product_name": label,
                "reason": f"{label} requires Enhanced Mode",
                "probe_eligible": False,
            }
        ]
        warnings = [
            r.getMessage()
            for r in caplog.records
            if r.levelno == logging.WARNING and label in r.getMessage()
        ]
        assert len(warnings) == 1
        assert "requires Enhanced Mode" in warnings[0]

    async def test_app_auth_smart_meter_is_not_skipped(
        self,
        hass: HomeAssistant,
        mock_mqtt_client,
        mock_enhanced_auth,
    ) -> None:
        """Negative control: the same serial on Enhanced Mode gets a coordinator.

        Without it the test above would still pass if the skip fired on
        every entry, which would take the meter away from the only mode it
        works in.
        """
        smart_meter = {
            "sn": "BK21TEST00000001",
            "name": "Smart Meter",
            "product_name": "Smart Meter",
            "device_type": "smart_meter",
            "online": 1,
        }
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="EcoFlow Energy",
            data={
                CONF_AUTH_METHOD: AUTH_METHOD_APP,
                CONF_MODE: MODE_ENHANCED,
                CONF_EMAIL: "test@example.com",
                CONF_PASSWORD: "test_password",
                CONF_USER_ID: "uid",
                CONF_DEVICES: [smart_meter],
            },
            unique_id="test@example.com",
        )
        entry.add_to_hass(hass)

        with patch(
            "custom_components.ecoflow_energy.coordinator."
            "EcoFlowDeviceCoordinator.async_config_entry_first_refresh",
            new_callable=AsyncMock,
        ):
            assert await hass.config_entries.async_setup(entry.entry_id) is True
            await hass.async_block_till_done()

        assert set(hass.data[DOMAIN][entry.entry_id]) == {"BK21TEST00000001"}
        assert hass.data[DATA_SKIPPED_DEVICES][entry.entry_id] == []

    async def test_unsupported_device_skipped(
        self,
        hass: HomeAssistant,
        mock_mqtt_client,
    ) -> None:
        """Devices with unknown device_type are skipped during setup."""
        unsupported_device = {
            "sn": "XY99ZZ1234500001",
            "name": "PowerGlow",
            "product_name": "PowerGlow",
            "device_type": "unknown",
            "online": 1,
        }
        supported_device = MOCK_POWEROCEAN_DEVICE

        entry = MockConfigEntry(
            domain=DOMAIN,
            title="EcoFlow Energy",
            data={
                CONF_AUTH_METHOD: AUTH_METHOD_APP,
                CONF_MODE: MODE_ENHANCED,
                CONF_EMAIL: "test@example.com",
                CONF_PASSWORD: "test_password",
                CONF_USER_ID: "uid",
                CONF_DEVICES: [supported_device, unsupported_device],
            },
            unique_id="test@example.com",
        )
        entry.add_to_hass(hass)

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
                "custom_components.ecoflow_energy.coordinator.EcoFlowDeviceCoordinator.async_config_entry_first_refresh",
                new_callable=AsyncMock,
            ),
        ):
            result = await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()

        assert result is True
        coordinators = hass.data[DOMAIN][entry.entry_id]
        # Only the supported device should have a coordinator
        assert len(coordinators) == 1
        assert supported_device["sn"] in coordinators
        assert unsupported_device["sn"] not in coordinators

    async def test_all_unsupported_devices_results_in_empty_setup(
        self,
        hass: HomeAssistant,
        mock_mqtt_client,
    ) -> None:
        """If all devices are unsupported, setup succeeds with no coordinators."""
        unsupported_device = {
            "sn": "XY99ZZ1234500001",
            "name": "PowerPulse",
            "product_name": "PowerPulse",
            "device_type": "unknown",
            "online": 1,
        }

        entry = MockConfigEntry(
            domain=DOMAIN,
            title="EcoFlow Energy",
            data={
                CONF_AUTH_METHOD: AUTH_METHOD_APP,
                CONF_MODE: MODE_ENHANCED,
                CONF_EMAIL: "test@example.com",
                CONF_PASSWORD: "test_password",
                CONF_USER_ID: "uid",
                CONF_DEVICES: [unsupported_device],
            },
            unique_id="test@example.com",
        )
        entry.add_to_hass(hass)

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
                "custom_components.ecoflow_energy.coordinator.EcoFlowDeviceCoordinator.async_config_entry_first_refresh",
                new_callable=AsyncMock,
            ),
        ):
            result = await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()

        assert result is True
        coordinators = hass.data[DOMAIN][entry.entry_id]
        assert len(coordinators) == 0

    async def test_device_without_device_type_skipped(
        self,
        hass: HomeAssistant,
        mock_mqtt_client,
    ) -> None:
        """Devices missing the device_type field are skipped."""
        no_type_device = {
            "sn": "AB12CD3456780001",
            "name": "Mystery Device",
            "product_name": "Mystery Device",
            "online": 1,
        }

        entry = MockConfigEntry(
            domain=DOMAIN,
            title="EcoFlow Energy",
            data={
                CONF_AUTH_METHOD: AUTH_METHOD_APP,
                CONF_MODE: MODE_ENHANCED,
                CONF_EMAIL: "test@example.com",
                CONF_PASSWORD: "test_password",
                CONF_USER_ID: "uid",
                CONF_DEVICES: [no_type_device],
            },
            unique_id="test@example.com",
        )
        entry.add_to_hass(hass)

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
                "custom_components.ecoflow_energy.coordinator.EcoFlowDeviceCoordinator.async_config_entry_first_refresh",
                new_callable=AsyncMock,
            ),
        ):
            result = await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()

        assert result is True
        coordinators = hass.data[DOMAIN][entry.entry_id]
        assert len(coordinators) == 0

    async def test_unsupported_device_warns_once_and_lists_skipped(
        self,
        hass: HomeAssistant,
        mock_mqtt_client,
        caplog,
    ) -> None:
        """Unsupported device: setup succeeds, one WARNING, tracked as skipped."""
        unsupported_device = {
            "sn": "ZZ01TEST00000001",
            "name": "Unmapped Device",
            "product_name": "Unmapped Device",
            "device_type": "unknown",
            "online": 1,
        }

        entry = MockConfigEntry(
            domain=DOMAIN,
            title="EcoFlow Energy",
            data={
                CONF_AUTH_METHOD: AUTH_METHOD_APP,
                CONF_MODE: MODE_ENHANCED,
                CONF_EMAIL: "test@example.com",
                CONF_PASSWORD: "test_password",
                CONF_USER_ID: "uid",
                CONF_DEVICES: [unsupported_device],
            },
            unique_id="test@example.com",
        )
        entry.add_to_hass(hass)

        mock_app_api = MagicMock()
        mock_app_api.login = AsyncMock(return_value=True)
        mock_app_api.user_id = "uid"
        mock_app_api.get_mqtt_credentials = AsyncMock(
            return_value={
                "userName": "app-user",
                "password": "app-pass",
            }
        )

        import logging

        caplog.set_level(logging.WARNING)

        with (
            patch(
                "custom_components.ecoflow_energy.ecoflow.app_api.AppApiClient",
                return_value=mock_app_api,
            ),
            patch(
                "custom_components.ecoflow_energy.coordinator.EcoFlowDeviceCoordinator.async_config_entry_first_refresh",
                new_callable=AsyncMock,
            ),
        ):
            result = await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()

        assert result is True
        # Exactly one WARNING for the skipped device
        warnings = [
            r
            for r in caplog.records
            if r.levelno == logging.WARNING and "Skipping unsupported" in r.message
        ]
        assert len(warnings) == 1
        # SN prefix only (privacy) - full serial must not leak
        assert "ZZ01" in warnings[0].getMessage()
        assert "ZZ01TEST00000001" not in warnings[0].getMessage()

        # Tracked under the top-level skipped-devices namespace
        skipped = hass.data[DATA_SKIPPED_DEVICES][entry.entry_id]
        assert len(skipped) == 1
        assert skipped[0]["sn_prefix"] == "ZZ01"
        assert skipped[0]["product_name"] == "Unmapped Device"

    async def test_unsupported_device_hint_matches_account_signin(
        self,
        hass: HomeAssistant,
        mock_mqtt_client,
        caplog,
    ) -> None:
        """Account sign-in: the hint points at the capture switch, which exists
        there."""
        unsupported_device = {
            "sn": "ZZ01TEST00000001",
            "name": "Unmapped Device",
            "product_name": "Unmapped Device",
            "device_type": "unknown",
            "online": 1,
        }

        entry = MockConfigEntry(
            domain=DOMAIN,
            title="EcoFlow Energy",
            data={
                CONF_AUTH_METHOD: AUTH_METHOD_APP,
                CONF_MODE: MODE_ENHANCED,
                CONF_EMAIL: "test@example.com",
                CONF_PASSWORD: "test_password",
                CONF_USER_ID: "uid",
                CONF_DEVICES: [unsupported_device],
            },
            unique_id="test@example.com",
        )
        entry.add_to_hass(hass)

        mock_app_api = MagicMock()
        mock_app_api.login = AsyncMock(return_value=True)
        mock_app_api.user_id = "uid"
        mock_app_api.get_mqtt_credentials = AsyncMock(
            return_value={
                "userName": "app-user",
                "password": "app-pass",
            }
        )

        import logging

        caplog.set_level(logging.WARNING)

        with (
            patch(
                "custom_components.ecoflow_energy.ecoflow.app_api.AppApiClient",
                return_value=mock_app_api,
            ),
            patch(
                "custom_components.ecoflow_energy.coordinator.EcoFlowDeviceCoordinator.async_config_entry_first_refresh",
                new_callable=AsyncMock,
            ),
        ):
            await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()

        message = next(
            r.getMessage()
            for r in caplog.records
            if r.levelno == logging.WARNING and "Skipping unsupported" in r.message
        )
        assert "switch on the raw data capture" in message

    async def test_unsupported_device_hint_omits_switch_with_developer_keys(
        self,
        hass: HomeAssistant,
        mock_mqtt_client,
        caplog,
    ) -> None:
        """Developer keys: no capture switch is rendered, so the hint must not name one.

        The options flow renders the capture checkbox for account sign-in
        only. A hint that tells a developer-key user to switch it on sends
        them looking for a control their config flow never shows, which is
        what #188 reported. The diagnostics download already carries the raw
        HTTP quota of an unparsed device in this mode, so there is nothing to
        turn on.
        """
        unsupported_device = {
            "sn": "ZZ01TEST00000001",
            "name": "Unmapped Device",
            "product_name": "Unmapped Device",
            "device_type": "unknown",
            "online": 1,
        }

        entry = MockConfigEntry(
            domain=DOMAIN,
            title="EcoFlow Energy",
            data={
                CONF_AUTH_METHOD: AUTH_METHOD_DEVELOPER,
                CONF_ACCESS_KEY: "test_ak",
                CONF_SECRET_KEY: "test_sk",
                CONF_MODE: MODE_STANDARD,
                CONF_DEVICES: [unsupported_device],
            },
            unique_id="test_ak",
        )
        entry.add_to_hass(hass)

        import logging

        caplog.set_level(logging.WARNING)

        with patch(
            "custom_components.ecoflow_energy.coordinator.EcoFlowDeviceCoordinator.async_config_entry_first_refresh",
            new_callable=AsyncMock,
        ):
            await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()

        message = next(
            r.getMessage()
            for r in caplog.records
            if r.levelno == logging.WARNING and "Skipping unsupported" in r.message
        )
        assert "switch on the raw data capture" not in message
        assert "nothing needs to be switched on first" in message
        # The route that does work in this mode is still named.
        assert "diagnostics download" in message

    async def test_unsupported_device_hint_keys_on_auth_not_mode(
        self,
        hass: HomeAssistant,
        mock_mqtt_client,
        caplog,
    ) -> None:
        """Enhanced Mode on developer keys still gets the developer hint.

        Mode and auth method are separate: an Enhanced entry without email
        and password keeps AUTH_METHOD_DEVELOPER, and the options flow keys
        the capture checkbox on the auth method alone. Branching the hint on
        the mode instead would pass every test where the two line up and
        re-create #188 for exactly this entry.
        """
        unsupported_device = {
            "sn": "ZZ01TEST00000001",
            "name": "Unmapped Device",
            "product_name": "Unmapped Device",
            "device_type": "unknown",
            "online": 1,
        }

        entry = MockConfigEntry(
            domain=DOMAIN,
            title="EcoFlow Energy",
            data={
                CONF_AUTH_METHOD: AUTH_METHOD_DEVELOPER,
                CONF_ACCESS_KEY: "test_ak",
                CONF_SECRET_KEY: "test_sk",
                # Enhanced without credentials for the app path: the
                # auto-upgrade in async_setup_entry needs email AND password,
                # so this entry stays on developer keys.
                CONF_MODE: MODE_ENHANCED,
                CONF_DEVICES: [unsupported_device],
            },
            unique_id="test_ak",
        )
        entry.add_to_hass(hass)

        import logging

        caplog.set_level(logging.WARNING)

        with patch(
            "custom_components.ecoflow_energy.coordinator.EcoFlowDeviceCoordinator.async_config_entry_first_refresh",
            new_callable=AsyncMock,
        ):
            await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()

        message = next(
            r.getMessage()
            for r in caplog.records
            if r.levelno == logging.WARNING and "Skipping unsupported" in r.message
        )
        assert entry.data[CONF_AUTH_METHOD] == AUTH_METHOD_DEVELOPER
        assert "switch on the raw data capture" not in message

    async def test_skipped_devices_cleared_on_unload(
        self,
        hass: HomeAssistant,
        mock_mqtt_client,
    ) -> None:
        """Unload removes the entry from the skipped-devices namespace."""
        unsupported_device = {
            "sn": "ZZ01TEST00000001",
            "name": "Unmapped Device",
            "product_name": "Unmapped Device",
            "device_type": "unknown",
            "online": 1,
        }

        entry = MockConfigEntry(
            domain=DOMAIN,
            title="EcoFlow Energy",
            data={
                CONF_AUTH_METHOD: AUTH_METHOD_APP,
                CONF_MODE: MODE_ENHANCED,
                CONF_EMAIL: "test@example.com",
                CONF_PASSWORD: "test_password",
                CONF_USER_ID: "uid",
                CONF_DEVICES: [unsupported_device],
            },
            unique_id="test@example.com",
        )
        entry.add_to_hass(hass)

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
                "custom_components.ecoflow_energy.coordinator.EcoFlowDeviceCoordinator.async_config_entry_first_refresh",
                new_callable=AsyncMock,
            ),
        ):
            await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()
            assert entry.entry_id in hass.data[DATA_SKIPPED_DEVICES]

            await hass.config_entries.async_unload(entry.entry_id)
            await hass.async_block_till_done()

        assert entry.entry_id not in hass.data.get(DATA_SKIPPED_DEVICES, {})


class TestDeltaThreeReclassification:
    async def test_stored_delta_reclassified_to_delta3(
        self,
        hass: HomeAssistant,
        mock_iot_api,
        mock_mqtt_client,
        mock_http_client,
    ) -> None:
        """A device stored as 'delta' but named 'DELTA 3 Max Plus' heals to delta3.

        This is what fixes existing #110-style installs: classification is
        re-run on setup and takes precedence over the stored device_type.
        """
        stale_device = {
            "sn": "D3M1TEST00000001",
            "name": "Delta 3 Max Plus",
            "product_name": "DELTA 3 Max Plus",
            "device_type": "delta",  # wrong type from an older install
            "online": 1,
        }

        entry = MockConfigEntry(
            domain=DOMAIN,
            title="EcoFlow Energy",
            data={
                CONF_ACCESS_KEY: "test_access_key",
                CONF_SECRET_KEY: "test_secret_key",
                CONF_MODE: MODE_STANDARD,
                CONF_DEVICES: [stale_device],
            },
            unique_id="test_access_key",
        )
        entry.add_to_hass(hass)

        with patch(
            "custom_components.ecoflow_energy.coordinator.EcoFlowDeviceCoordinator.async_config_entry_first_refresh",
            new_callable=AsyncMock,
        ):
            result = await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()

        assert result is True
        coordinators = hass.data[DOMAIN][entry.entry_id]
        assert "D3M1TEST00000001" in coordinators
        assert coordinators["D3M1TEST00000001"].device_type == DEVICE_TYPE_DELTA3

    async def test_null_product_name_does_not_crash_setup(
        self,
        hass: HomeAssistant,
        mock_iot_api,
        mock_mqtt_client,
        mock_http_client,
    ) -> None:
        """A stored device with product_name None sets up without crashing.

        Both device-list producers pass a JSON-null productName through, so
        re-classification on setup must tolerate None (SN prefix still
        classifies the device).
        """
        null_name_device = {
            "sn": "D3M1TEST00000001",
            "name": "Delta 3 Max Plus",
            "product_name": None,
            "device_type": "",
            "online": 1,
        }

        entry = MockConfigEntry(
            domain=DOMAIN,
            title="EcoFlow Energy",
            data={
                CONF_ACCESS_KEY: "test_access_key",
                CONF_SECRET_KEY: "test_secret_key",
                CONF_MODE: MODE_STANDARD,
                CONF_DEVICES: [null_name_device],
            },
            unique_id="test_access_key",
        )
        entry.add_to_hass(hass)

        with patch(
            "custom_components.ecoflow_energy.coordinator.EcoFlowDeviceCoordinator.async_config_entry_first_refresh",
            new_callable=AsyncMock,
        ):
            result = await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()

        assert result is True
        coordinators = hass.data[DOMAIN][entry.entry_id]
        assert "D3M1TEST00000001" in coordinators
        assert coordinators["D3M1TEST00000001"].device_type == DEVICE_TYPE_DELTA3


class TestAppAuthSetup:
    async def test_app_auth_setup_creates_coordinators(
        self,
        hass: HomeAssistant,
        app_auth_config_entry: MockConfigEntry,
        mock_mqtt_client,
    ) -> None:
        """App-auth setup creates coordinators without IoT API."""
        app_auth_config_entry.add_to_hass(hass)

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
                "custom_components.ecoflow_energy.coordinator.EcoFlowDeviceCoordinator.async_config_entry_first_refresh",
                new_callable=AsyncMock,
            ),
        ):
            result = await hass.config_entries.async_setup(
                app_auth_config_entry.entry_id
            )
            await hass.async_block_till_done()

        assert result is True
        assert app_auth_config_entry.entry_id in hass.data[DOMAIN]
        coordinators = hass.data[DOMAIN][app_auth_config_entry.entry_id]
        assert len(coordinators) == 1

    async def test_enhanced_entry_auto_upgrades_to_app_auth(
        self,
        hass: HomeAssistant,
        mock_mqtt_client,
    ) -> None:
        """Enhanced Mode entry with email+pw auto-upgrades to auth_type=app."""
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="EcoFlow Energy",
            data={
                CONF_AUTH_METHOD: AUTH_METHOD_DEVELOPER,
                CONF_ACCESS_KEY: "ak",
                CONF_SECRET_KEY: "sk",
                CONF_MODE: MODE_ENHANCED,
                CONF_EMAIL: "user@example.com",
                CONF_PASSWORD: "pass",
                CONF_USER_ID: "uid",
                CONF_DEVICES: [MOCK_POWEROCEAN_DEVICE],
            },
            unique_id="ak",
        )
        entry.add_to_hass(hass)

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
                "custom_components.ecoflow_energy.coordinator.EcoFlowDeviceCoordinator.async_config_entry_first_refresh",
                new_callable=AsyncMock,
            ),
        ):
            result = await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()

        assert result is True
        # Entry should have been auto-upgraded to app-auth
        assert entry.data[CONF_AUTH_METHOD] == AUTH_METHOD_APP

    async def test_standard_entry_not_auto_upgraded(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
        mock_iot_api,
        mock_mqtt_client,
        mock_http_client,
    ) -> None:
        """Standard Mode entries are NOT auto-upgraded to app-auth."""
        standard_config_entry.add_to_hass(hass)

        with patch(
            "custom_components.ecoflow_energy.coordinator.EcoFlowDeviceCoordinator.async_config_entry_first_refresh",
            new_callable=AsyncMock,
        ):
            await hass.config_entries.async_setup(standard_config_entry.entry_id)
            await hass.async_block_till_done()

        # Standard mode should stay as-is (no auth_type set means developer)
        assert standard_config_entry.data.get(CONF_AUTH_METHOD) != AUTH_METHOD_APP


class TestUnroutedDeviceProbeWiring:
    """A skipped device is the one case where raw capture is the only route."""

    UNSUPPORTED = {
        "sn": "ZZ01ZZ1234500001",
        "name": "Ocean 2",
        "product_name": "",
        "device_type": "unknown",
        "online": 1,
    }

    def _entry(
        self,
        hass: HomeAssistant,
        auth_method: str,
        *,
        raw_capture: bool | None = True,
        capture_until: float | None = None,
    ) -> MockConfigEntry:
        data: dict[str, Any] = {
            CONF_AUTH_METHOD: auth_method,
            CONF_MODE: MODE_ENHANCED,
            CONF_EMAIL: "test@example.com",
            CONF_PASSWORD: "test_password",
            CONF_USER_ID: "uid",
            CONF_DEVICES: [self.UNSUPPORTED],
        }
        if raw_capture is not None:
            data[CONF_RAW_CAPTURE] = raw_capture
            data[CONF_RAW_CAPTURE_UNTIL] = (
                capture_until
                if capture_until is not None
                else FIXED_NOW + RAW_CAPTURE_DURATION_S
            )
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="EcoFlow Energy",
            data=data,
            unique_id="test@example.com",
        )
        entry.add_to_hass(hass)
        return entry

    async def test_capture_is_off_unless_switched_on(
        self,
        hass: HomeAssistant,
        mock_mqtt_client,
    ) -> None:
        """Nobody gets an extra connection they did not ask for."""
        entry = self._entry(hass, AUTH_METHOD_APP, raw_capture=None)

        with patch(
            "custom_components.ecoflow_energy.async_start_probes",
            new_callable=AsyncMock,
        ) as mock_start:
            assert await hass.config_entries.async_setup(entry.entry_id) is True
            await hass.async_block_till_done()

        mock_start.assert_not_awaited()
        assert entry.entry_id not in hass.data.get(DATA_DEVICE_PROBES, {})

    async def test_upgrade_from_a_build_without_the_switch_starts_nothing(
        self,
        hass: HomeAssistant,
        mock_mqtt_client,
    ) -> None:
        """An entry created before the switch existed must come up with it off.

        Those installations never agreed to a capture - it simply ran. After
        the update the absent flag has to read as off, and it must not be
        written into the entry either: silently materialising it as False
        would be a config write nobody asked for, on every such installation.
        """
        entry = self._entry(hass, AUTH_METHOD_APP, raw_capture=None)
        assert CONF_RAW_CAPTURE not in entry.data

        with patch(
            "custom_components.ecoflow_energy.async_start_probes",
            new_callable=AsyncMock,
        ) as mock_start:
            assert await hass.config_entries.async_setup(entry.entry_id) is True
            await hass.async_block_till_done()

        mock_start.assert_not_awaited()
        assert CONF_RAW_CAPTURE not in entry.data
        assert CONF_RAW_CAPTURE_UNTIL not in entry.data

    async def test_a_running_capture_gets_a_watchdog(
        self,
        hass: HomeAssistant,
        mock_mqtt_client,
    ) -> None:
        """Without it the recording ends at the first dropped session.

        The capture runs for up to 24 hours and its client cannot rebuild a
        session on its own - the broker refuses a client id it has already
        seen. Nothing else drives a reconnect for a device that was skipped,
        so the timer is what makes a long capture worth switching on.
        """
        entry = self._entry(hass, AUTH_METHOD_APP)
        probe = MagicMock()
        probe.async_stop = AsyncMock()

        with (
            patch("custom_components.ecoflow_energy.time.time", return_value=FIXED_NOW),
            patch(
                "custom_components.ecoflow_energy.async_start_probes",
                new_callable=AsyncMock,
                return_value=[probe],
            ),
            patch(
                "custom_components.ecoflow_energy.async_start_probe_watchdog"
            ) as mock_watchdog,
        ):
            assert await hass.config_entries.async_setup(entry.entry_id) is True
            await hass.async_block_till_done()

        mock_watchdog.assert_called_once_with(hass, [probe])

        # And it has to go when the entry does, or an expired capture keeps
        # a timer alive for the rest of the Home Assistant process.
        unsub = mock_watchdog.return_value
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        unsub.assert_called_once()

    async def test_no_watchdog_without_probes(
        self,
        hass: HomeAssistant,
        mock_mqtt_client,
    ) -> None:
        """Nothing to keep alive means no timer."""
        entry = self._entry(hass, AUTH_METHOD_APP)

        with (
            patch("custom_components.ecoflow_energy.time.time", return_value=FIXED_NOW),
            patch(
                "custom_components.ecoflow_energy.async_start_probes",
                new_callable=AsyncMock,
                return_value=[],
            ),
            patch(
                "custom_components.ecoflow_energy.async_start_probe_watchdog"
            ) as mock_watchdog,
        ):
            assert await hass.config_entries.async_setup(entry.entry_id) is True
            await hass.async_block_till_done()

        mock_watchdog.assert_not_called()

    async def test_probes_from_a_previous_run_are_stopped_on_reload(
        self,
        hass: HomeAssistant,
        mock_mqtt_client,
    ) -> None:
        """A capture that was running before the update must not survive it.

        The update path is unload plus setup. Unload stops whatever was
        running, and the new setup declines to start anything, so an
        installation that had an unrequested capture ends up with none.
        """
        entry = self._entry(hass, AUTH_METHOD_APP)
        probe = MagicMock()
        probe.async_stop = AsyncMock()

        with (
            patch("custom_components.ecoflow_energy.time.time", return_value=FIXED_NOW),
            patch(
                "custom_components.ecoflow_energy.async_start_probes",
                new_callable=AsyncMock,
                return_value=[probe],
            ),
        ):
            assert await hass.config_entries.async_setup(entry.entry_id) is True
            await hass.async_block_till_done()

        # Now the switch is gone, as it is for anyone coming from the old build.
        new_data = dict(entry.data)
        new_data.pop(CONF_RAW_CAPTURE)
        new_data.pop(CONF_RAW_CAPTURE_UNTIL)
        hass.config_entries.async_update_entry(entry, data=new_data)
        await hass.async_block_till_done()

        probe.async_stop.assert_awaited()
        assert not hass.data.get(DATA_DEVICE_PROBES, {}).get(entry.entry_id)

    async def test_expired_window_does_not_start_and_switches_itself_off(
        self,
        hass: HomeAssistant,
        mock_mqtt_client,
    ) -> None:
        """The deadline is wall-clock, so a restart cannot renew it."""
        entry = self._entry(hass, AUTH_METHOD_APP, capture_until=FIXED_NOW - 1)

        with (
            patch("custom_components.ecoflow_energy.time.time", return_value=FIXED_NOW),
            patch(
                "custom_components.ecoflow_energy.async_start_probes",
                new_callable=AsyncMock,
            ) as mock_start,
        ):
            assert await hass.config_entries.async_setup(entry.entry_id) is True
            await hass.async_block_till_done()

        mock_start.assert_not_awaited()
        # Switched off, not merely ignored - otherwise the options screen
        # would keep claiming a capture is running.
        assert entry.data[CONF_RAW_CAPTURE] is False
        assert CONF_RAW_CAPTURE_UNTIL not in entry.data

    async def test_probe_started_and_stopped(
        self,
        hass: HomeAssistant,
        mock_mqtt_client,
    ) -> None:
        """Capture runs for the skipped device and is torn down on unload."""
        entry = self._entry(hass, AUTH_METHOD_APP)
        probe = MagicMock()
        probe.async_stop = AsyncMock()

        with (
            patch("custom_components.ecoflow_energy.time.time", return_value=FIXED_NOW),
            patch(
                "custom_components.ecoflow_energy.async_start_probes",
                new_callable=AsyncMock,
                return_value=[probe],
            ) as mock_start,
        ):
            assert await hass.config_entries.async_setup(entry.entry_id) is True
            await hass.async_block_till_done()

        mock_start.assert_awaited_once()
        assert hass.data[DATA_DEVICE_PROBES][entry.entry_id] == [probe]

        assert await hass.config_entries.async_unload(entry.entry_id) is True
        await hass.async_block_till_done()

        probe.async_stop.assert_awaited_once()
        assert entry.entry_id not in hass.data.get(DATA_DEVICE_PROBES, {})

    async def test_no_probe_in_standard_mode(
        self,
        hass: HomeAssistant,
        mock_mqtt_client,
        mock_http_client,
    ) -> None:
        """Standard mode has the raw quota route and needs no listener."""
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="EcoFlow Energy",
            data={
                CONF_AUTH_METHOD: AUTH_METHOD_DEVELOPER,
                CONF_MODE: MODE_STANDARD,
                CONF_ACCESS_KEY: "test_ak",
                CONF_SECRET_KEY: "test_sk",
                CONF_DEVICES: [self.UNSUPPORTED],
            },
            unique_id="test_ak",
        )
        entry.add_to_hass(hass)

        with patch(
            "custom_components.ecoflow_energy.async_start_probes",
            new_callable=AsyncMock,
        ) as mock_start:
            assert await hass.config_entries.async_setup(entry.entry_id) is True
            await hass.async_block_till_done()

        mock_start.assert_not_awaited()


class TestRawCaptureWithoutASkippedDevice:
    """The capture also serves an account whose devices are all supported.

    Those devices already have a coordinator on the same push stream, so the
    opt-in deepens that recording instead of opening a session. Everything
    here is about an entry with no skipped device at all, which used to leave
    the whole capture path unreached.
    """

    def _entry(self, hass: HomeAssistant, *, capture_until: float) -> MockConfigEntry:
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
                CONF_RAW_CAPTURE: True,
                CONF_RAW_CAPTURE_UNTIL: capture_until,
            },
            unique_id="test@example.com",
        )
        entry.add_to_hass(hass)
        return entry

    async def test_a_supported_device_never_gets_a_probe_session(
        self,
        hass: HomeAssistant,
        mock_mqtt_client,
        mock_enhanced_auth,
    ) -> None:
        """Deepening a buffer must never cost an extra connection.

        This is the promise the opt-in makes on a supported device: it keeps
        more of what the coordinator already receives. A probe would be a
        second session on the same stream, and the broker refuses a client id
        it has already seen, so it is not merely wasteful.
        """
        entry = self._entry(hass, capture_until=FIXED_NOW + RAW_CAPTURE_DURATION_S)

        with (
            patch(
                "custom_components.ecoflow_energy.coordinator."
                "EcoFlowDeviceCoordinator.async_config_entry_first_refresh",
                new_callable=AsyncMock,
            ),
            patch(
                "custom_components.ecoflow_energy.async_start_probes",
                new_callable=AsyncMock,
            ) as mock_start,
        ):
            assert await hass.config_entries.async_setup(entry.entry_id) is True
            await hass.async_block_till_done()

        assert hass.data[DATA_SKIPPED_DEVICES][entry.entry_id] == []
        mock_start.assert_not_awaited()
        assert not hass.data.get(DATA_DEVICE_PROBES, {}).get(entry.entry_id)

    async def test_a_probe_covers_only_the_device_with_no_parser(
        self,
        hass: HomeAssistant,
        mock_mqtt_client,
        mock_enhanced_auth,
    ) -> None:
        """The window being open is not what decides that a probe starts.

        This is the pair of the test above and the one that discriminates. An
        open window now reaches the whole capture path rather than only the
        probe block, so the two conditions have to stay separate: the depth
        follows the window, the probe follows the absence of a parser. Widen
        the probe to the window alone and a supported device gains a second
        session on a stream it is already reading, which the broker answers by
        dropping the first one.
        """
        unsupported = {
            "sn": "ZZ01ZZ1234500001",
            "name": "Ocean 2",
            "product_name": "",
            "device_type": "unknown",
            "online": 1,
        }
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="EcoFlow Energy",
            data={
                CONF_AUTH_METHOD: AUTH_METHOD_APP,
                CONF_MODE: MODE_ENHANCED,
                CONF_EMAIL: "test@example.com",
                CONF_PASSWORD: "test_password",
                CONF_USER_ID: "user123",
                CONF_DEVICES: [MOCK_POWEROCEAN_DEVICE, unsupported],
                CONF_RAW_CAPTURE: True,
                CONF_RAW_CAPTURE_UNTIL: FIXED_NOW + RAW_CAPTURE_DURATION_S,
            },
            unique_id="test@example.com",
        )
        entry.add_to_hass(hass)

        with (
            patch(
                "custom_components.ecoflow_energy.coordinator."
                "EcoFlowDeviceCoordinator.async_config_entry_first_refresh",
                new_callable=AsyncMock,
            ),
            patch(
                "custom_components.ecoflow_energy.const.time.time",
                return_value=FIXED_NOW,
            ),
            patch(
                "custom_components.ecoflow_energy.async_start_probes",
                new_callable=AsyncMock,
                return_value=[],
            ) as mock_start,
        ):
            assert await hass.config_entries.async_setup(entry.entry_id) is True
            await hass.async_block_till_done()

        mock_start.assert_awaited_once()
        assert mock_start.await_args is not None
        probed = [item["sn"] for item in mock_start.await_args.args[1]]
        assert probed == [unsupported["sn"]]

        # And the supported device took the other route: a coordinator on the
        # stream it already had, with its buffer deepened rather than a second
        # connection opened.
        coordinators = hass.data[DOMAIN][entry.entry_id]
        assert list(coordinators) == [MOCK_POWEROCEAN_DEVICE["sn"]]
        assert (
            coordinators[MOCK_POWEROCEAN_DEVICE["sn"]].raw_frame_capture()[1][
                "per_key_max"
            ]
            == RAW_FRAME_PER_KEY_MAX
        )

    async def test_the_window_still_ends_on_its_own(
        self,
        hass: HomeAssistant,
        mock_mqtt_client,
        mock_enhanced_auth,
    ) -> None:
        """Otherwise the flag stays on for good on such an account.

        The expiry used to be reached only inside the probe block, so an entry
        with nothing but supported devices never scheduled it: the checkbox
        went on reporting a capture that nothing was going to stop.
        """
        entry = self._entry(hass, capture_until=FIXED_NOW + 60)

        with (
            patch(
                "custom_components.ecoflow_energy.coordinator."
                "EcoFlowDeviceCoordinator.async_config_entry_first_refresh",
                new_callable=AsyncMock,
            ),
            # Freezes the clock for both readers at once, which is what this
            # target actually does: the integration imports the stdlib module
            # rather than the name, so patching it here replaces
            # ``time.time`` process-wide and the window predicate in
            # ``const`` sees the same value. Worth stating, because the string
            # reads as module-scoped and is not - a later narrowing to a
            # genuinely per-module patch would leave the predicate on the real
            # clock, and the deadlines in this class sit in the future against
            # it.
            patch(
                "custom_components.ecoflow_energy.time.time",
                return_value=FIXED_NOW,
            ),
        ):
            assert await hass.config_entries.async_setup(entry.entry_id) is True
            await hass.async_block_till_done()

        assert entry.data[CONF_RAW_CAPTURE] is True

        with patch(
            "custom_components.ecoflow_energy.coordinator."
            "EcoFlowDeviceCoordinator.async_config_entry_first_refresh",
            new_callable=AsyncMock,
        ):
            async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
            await hass.async_block_till_done()

        assert entry.data[CONF_RAW_CAPTURE] is False
        assert CONF_RAW_CAPTURE_UNTIL not in entry.data

    async def test_an_expired_window_is_switched_off_at_setup(
        self,
        hass: HomeAssistant,
        mock_mqtt_client,
        mock_enhanced_auth,
    ) -> None:
        """A restart past the deadline has to clear the flag here too.

        The check sat behind the "has a skipped device" condition, so on this
        entry it was never reached and a flag left set survived every restart.
        """
        entry = self._entry(hass, capture_until=FIXED_NOW - 1)

        with (
            patch(
                "custom_components.ecoflow_energy.coordinator."
                "EcoFlowDeviceCoordinator.async_config_entry_first_refresh",
                new_callable=AsyncMock,
            ),
            # Freezes ``time.time`` process-wide, as above: the target names a
            # module attribute on the stdlib module object, not a per-module
            # copy. Needed either way, because the deadline here is
            # ``FIXED_NOW - 1``, which is still in the future against the real
            # clock - unpatched, this test would read its expired window as
            # open and fail rather than pass vacuously.
            patch(
                "custom_components.ecoflow_energy.const.time.time",
                return_value=FIXED_NOW,
            ),
        ):
            assert await hass.config_entries.async_setup(entry.entry_id) is True
            await hass.async_block_till_done()

        assert entry.data[CONF_RAW_CAPTURE] is False
        assert CONF_RAW_CAPTURE_UNTIL not in entry.data


class TestQualityScalePlatforms:
    """Platforms declare PARALLEL_UPDATES = 0 and local setup errors translate."""

    def test_all_seven_platforms_declare_parallel_updates_zero(self) -> None:
        from custom_components.ecoflow_energy import (
            binary_sensor,
            button,
            climate,
            number,
            select,
            sensor,
            switch,
        )

        for mod in (
            sensor,
            binary_sensor,
            number,
            switch,
            select,
            button,
            climate,
        ):
            assert mod.PARALLEL_UPDATES == 0, f"{mod.__name__} missing PARALLEL_UPDATES"

    async def test_local_entry_with_wrong_device_count_is_translated_setup_error(
        self, hass: HomeAssistant
    ) -> None:
        from homeassistant.config_entries import ConfigEntryState

        from custom_components.ecoflow_energy.const import MODE_LOCAL

        entry = MockConfigEntry(
            domain=DOMAIN,
            title="EcoFlow Energy Local (HJ31)",
            data={CONF_MODE: MODE_LOCAL, CONF_DEVICES: []},
            unique_id="local_empty_test",
            version=3,
        )
        entry.add_to_hass(hass)

        assert not await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        assert entry.state is ConfigEntryState.SETUP_ERROR
        assert entry.error_reason_translation_key == "local_entry_needs_single_device"
