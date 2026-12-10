"""Standard Mode connects its MQTT push later when the first attempt failed.

After a power cut Home Assistant can start before the internet connection is
back. The Standard Mode poll then has no credentials to dial with, or the first
dial fails, and the network loop never starts. Nothing used to try again until
a reload. The question the recovery asks is "was the network loop ever
started", not "never connected": right after setup a healthy client has not
confirmed a connection yet and looks the same as a dead one.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ecoflow_energy.const import HTTP_FALLBACK_INTERVAL_S
from custom_components.ecoflow_energy.coordinator import EcoFlowDeviceCoordinator

from .conftest import MOCK_DELTA_DEVICE, MOCK_MQTT_CREDENTIALS

_DATA = {"pd.soc": 75, "pd.wattsInSum": 200}


@pytest.fixture
async def coordinator(
    hass: HomeAssistant,
    standard_config_entry: MockConfigEntry,
    mock_iot_api: Any,
    mock_mqtt_client: Any,
    mock_http_client: Any,
) -> AsyncIterator[EcoFlowDeviceCoordinator]:
    """A Standard Mode coordinator whose first MQTT attempt did not start."""
    standard_config_entry.add_to_hass(hass)
    mock_iot_api.get_mqtt_credentials = AsyncMock(return_value=None)
    mock_http_client.last_error_code = None
    mock_mqtt_client.try_reconnect.return_value = True
    coord = EcoFlowDeviceCoordinator(hass, standard_config_entry, MOCK_DELTA_DEVICE)
    await coord.async_setup()
    yield coord
    await coord.async_shutdown()


async def test_mqtt_starts_after_the_network_was_down_at_start(
    coordinator: EcoFlowDeviceCoordinator,
    mock_iot_api: Any,
    mock_mqtt_client: Any,
) -> None:
    """No credentials at start: the client is built and dialled by a later poll."""
    assert coordinator._mqtt_client is None
    assert coordinator._mqtt_loop_started is False

    mock_iot_api.get_mqtt_credentials = AsyncMock(return_value=MOCK_MQTT_CREDENTIALS)
    await coordinator._async_update_data()

    assert coordinator._mqtt_client is not None
    mock_mqtt_client.try_reconnect.assert_called_once()
    assert coordinator._mqtt_loop_started is True
    assert coordinator._credential_obtained_ts > 0


async def test_a_failed_first_dial_is_dialled_again(
    hass: HomeAssistant,
    standard_config_entry: MockConfigEntry,
    mock_iot_api: Any,
    mock_mqtt_client: Any,
    mock_http_client: Any,
) -> None:
    """The client exists but its first connect failed: the next poll dials it."""
    standard_config_entry.add_to_hass(hass)
    mock_http_client.last_error_code = None
    mock_mqtt_client.connect.return_value = False
    mock_mqtt_client.is_connected.return_value = False
    mock_mqtt_client.try_reconnect.return_value = True
    coord = EcoFlowDeviceCoordinator(hass, standard_config_entry, MOCK_DELTA_DEVICE)
    await coord.async_setup()
    try:
        assert coord._mqtt_client is not None
        assert coord._mqtt_loop_started is False
        mock_mqtt_client.start_loop.assert_not_called()

        await coord._async_update_data()

        mock_mqtt_client.try_reconnect.assert_called_once()
        assert coord._mqtt_loop_started is True
        # Started: the next poll leaves the client to its own reconnect logic.
        await coord._async_update_data()
        mock_mqtt_client.try_reconnect.assert_called_once()
    finally:
        await coord.async_shutdown()


@pytest.mark.parametrize(
    ("raw", "error_code", "recovers"),
    [
        (_DATA, None, True),
        ({}, None, True),
        (None, "1006", True),
        (None, "network", False),
        (None, "rate_limited", False),
        (None, "8519", False),
    ],
    ids=["data", "empty-answer", "error-1006", "network", "rate-limited", "api-8519"],
)
async def test_which_poll_answers_start_the_recovery(
    coordinator: EcoFlowDeviceCoordinator,
    mock_http_client: Any,
    raw: dict[str, Any] | None,
    error_code: str | None,
    recovers: bool,
) -> None:
    """EcoFlow answered (data, empty or 1006): try. No answer or a limit: do not."""
    mock_http_client.get_quota_all = AsyncMock(return_value=raw)
    mock_http_client.last_error_code = error_code

    with patch.object(coordinator, "_recover_standard_mqtt", AsyncMock()) as recover:
        await coordinator._async_update_data()

    assert recover.await_count == (1 if recovers else 0)


async def test_a_started_client_is_left_alone_and_the_poll_stays_at_30_s(
    hass: HomeAssistant,
    standard_config_entry: MockConfigEntry,
    mock_iot_api: Any,
    mock_mqtt_client: Any,
    mock_http_client: Any,
) -> None:
    """Loop started but not yet connected: no redial, no push-only mode."""
    standard_config_entry.add_to_hass(hass)
    mock_http_client.last_error_code = None
    mock_mqtt_client.connect.return_value = True
    mock_mqtt_client.is_connected.return_value = False
    mock_mqtt_client.last_connect_time = 0
    with patch.object(
        EcoFlowDeviceCoordinator, "_schedule_stale_check"
    ) as schedule_stale_check:
        coord = EcoFlowDeviceCoordinator(hass, standard_config_entry, MOCK_DELTA_DEVICE)
        await coord.async_setup()
    try:
        assert coord._mqtt_loop_started is True

        for _ in range(4):
            await coord._async_update_data()

        mock_mqtt_client.try_reconnect.assert_not_called()
        mock_mqtt_client.force_reconnect.assert_not_called()
        assert coord.update_interval == timedelta(seconds=HTTP_FALLBACK_INTERVAL_S)
        # The Enhanced health check would set update_interval to None as soon
        # as one push frame is fresh.
        schedule_stale_check.assert_not_called()
    finally:
        await coord.async_shutdown()


async def test_shutdown_during_the_credential_request_builds_no_client(
    coordinator: EcoFlowDeviceCoordinator,
    mock_iot_api: Any,
    mock_mqtt_client: Any,
) -> None:
    """An unload while the credentials are asked for must not start a client."""
    gate = asyncio.Event()

    async def slow_credentials() -> dict[str, Any]:
        await gate.wait()
        return MOCK_MQTT_CREDENTIALS

    mock_iot_api.get_mqtt_credentials = slow_credentials
    task = asyncio.ensure_future(coordinator._recover_standard_mqtt())
    await asyncio.sleep(0)
    await coordinator.async_shutdown()
    gate.set()
    await task

    assert coordinator._mqtt_client is None
    mock_mqtt_client.try_reconnect.assert_not_called()
