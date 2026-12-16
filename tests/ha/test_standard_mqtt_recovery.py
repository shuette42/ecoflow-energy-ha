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
    hass: HomeAssistant,
    coordinator: EcoFlowDeviceCoordinator,
    mock_iot_api: Any,
    mock_mqtt_client: Any,
) -> None:
    """No credentials at start: the client is built and dialled by a later poll."""
    assert coordinator._mqtt_client is None
    assert coordinator._mqtt_loop_started is False

    mock_iot_api.get_mqtt_credentials = AsyncMock(return_value=MOCK_MQTT_CREDENTIALS)
    await coordinator._async_update_data()
    await hass.async_block_till_done()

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
        await hass.async_block_till_done()

        mock_mqtt_client.try_reconnect.assert_called_once()
        assert coord._mqtt_loop_started is True
        # Started: the next poll leaves the client to its own reconnect logic.
        await coord._async_update_data()
        await hass.async_block_till_done()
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
    hass: HomeAssistant,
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
        await hass.async_block_till_done()

    assert recover.await_count == (1 if recovers else 0)


@pytest.mark.parametrize(
    ("connected", "recoveries"), [(True, 0), (False, 1)], ids=["connected", "down"]
)
async def test_a_poll_after_a_health_check_reconnect_starts_no_recovery(
    hass: HomeAssistant,
    coordinator: EcoFlowDeviceCoordinator,
    mock_mqtt_client: Any,
    mock_http_client: Any,
    connected: bool,
    recoveries: int,
) -> None:
    """The health check dials through `try_reconnect` and leaves the flag false.

    A poll then finds a connected client: it counts as started. A client that
    is still down gets its recovery task as before.
    """
    mock_mqtt_client.is_connected.return_value = connected
    coordinator._mqtt_client = mock_mqtt_client
    assert coordinator._mqtt_loop_started is False
    mock_http_client.get_quota_all = AsyncMock(return_value=_DATA)

    with patch.object(coordinator, "_recover_standard_mqtt", AsyncMock()) as recover:
        await coordinator._async_update_data()
        await hass.async_block_till_done()

    assert recover.await_count == recoveries
    assert coordinator._mqtt_loop_started is connected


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
        await hass.async_block_till_done()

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


async def test_the_poll_does_not_wait_for_the_late_connection(
    hass: HomeAssistant,
    coordinator: EcoFlowDeviceCoordinator,
    mock_iot_api: Any,
    mock_http_client: Any,
) -> None:
    """A good poll returns its data while the credential request still waits."""
    gate = asyncio.Event()

    async def slow_credentials() -> dict[str, Any]:
        await gate.wait()
        return MOCK_MQTT_CREDENTIALS

    mock_iot_api.get_mqtt_credentials = slow_credentials
    mock_http_client.get_quota_all = AsyncMock(return_value=_DATA)

    async with asyncio.timeout(2):
        data = await coordinator._async_update_data()

    assert data
    assert coordinator._mqtt_loop_started is False
    # Let the recovery finish so no task outlives the test.
    gate.set()
    await hass.async_block_till_done()
    assert coordinator._mqtt_loop_started is True


async def test_only_one_late_connection_runs_at_a_time(
    hass: HomeAssistant,
    coordinator: EcoFlowDeviceCoordinator,
    mock_iot_api: Any,
    mock_http_client: Any,
) -> None:
    """A second poll during a running recovery does not start another one."""
    gate = asyncio.Event()
    calls: list[int] = []

    async def slow_credentials() -> dict[str, Any]:
        calls.append(1)
        await gate.wait()
        return MOCK_MQTT_CREDENTIALS

    mock_iot_api.get_mqtt_credentials = slow_credentials
    mock_http_client.get_quota_all = AsyncMock(return_value=_DATA)

    async with asyncio.timeout(2):
        await coordinator._async_update_data()
        await asyncio.sleep(0)
        await coordinator._async_update_data()
        await asyncio.sleep(0)

    assert calls == [1]
    gate.set()
    await hass.async_block_till_done()
    assert coordinator._mqtt_loop_started is True


async def test_unload_during_the_poll_request_applies_nothing(
    coordinator: EcoFlowDeviceCoordinator,
    mock_iot_api: Any,
    mock_http_client: Any,
) -> None:
    """Poll data that arrives after the unload is dropped and no recovery starts."""
    gate = asyncio.Event()

    async def slow_quota() -> dict[str, Any]:
        await gate.wait()
        return {"pd.soc": 12}

    mock_http_client.get_quota_all = slow_quota
    mock_iot_api.get_mqtt_credentials = AsyncMock(return_value=MOCK_MQTT_CREDENTIALS)
    before = dict(coordinator._device_data)

    task = asyncio.ensure_future(coordinator._async_update_data())
    await asyncio.sleep(0)
    await coordinator.async_shutdown()
    gate.set()
    await task

    assert coordinator._device_data == before
    mock_iot_api.get_mqtt_credentials.assert_not_awaited()


async def test_unload_during_the_dial_stops_the_client(
    hass: HomeAssistant,
    coordinator: EcoFlowDeviceCoordinator,
    mock_iot_api: Any,
    mock_mqtt_client: Any,
    mock_http_client: Any,
) -> None:
    """An unload while the dial runs: the client is stopped once the dial returns."""
    mock_iot_api.get_mqtt_credentials = AsyncMock(return_value=MOCK_MQTT_CREDENTIALS)
    mock_http_client.get_quota_all = AsyncMock(return_value=_DATA)
    release = asyncio.Event()
    order: list[str] = []
    real = hass.async_add_executor_job

    # The dial waits on the event loop: a blocked executor thread would hold
    # the energy flush and the shutdown behind it.
    async def slow_dial() -> bool:
        await release.wait()
        order.append("dialled")
        return True

    def executor(func: Any, *args: Any) -> Any:
        if func is mock_mqtt_client.try_reconnect:
            return slow_dial()
        return real(func, *args)

    mock_mqtt_client.disconnect.side_effect = lambda: order.append("disconnect")
    with patch.object(hass, "async_add_executor_job", executor):
        async with asyncio.timeout(5):
            await coordinator._async_update_data()
            await asyncio.sleep(0)
            await coordinator.async_shutdown()
        release.set()
        await hass.async_block_till_done()

    assert order == ["disconnect", "dialled", "disconnect"]
    assert coordinator._mqtt_loop_started is False
