"""The Linked System Role sensor of a Stream (#753, #776).

It is created on the first report of the role, including the report of the
value 0, and only in Enhanced Mode.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ecoflow_energy.const import (
    AUTH_METHOD_APP,
    CONF_AUTH_METHOD,
    CONF_DEVICES,
    CONF_MODE,
    DEVICE_TYPE_STREAM,
    DOMAIN,
    MODE_ENHANCED,
    MODE_STANDARD,
    STREAM_SENSORS,
    filter_defs_for_serial,
)
from custom_components.ecoflow_energy.coordinator import EcoFlowDeviceCoordinator
from custom_components.ecoflow_energy.sensor import async_setup_entry as sensor_setup

from .conftest import add_entities_collector

KEY = "linked_system_role"


async def _setup(
    hass: HomeAssistant, mode: str = MODE_ENHANCED
) -> tuple[EcoFlowDeviceCoordinator, list[Any]]:
    device = {
        "sn": "BK31TEST00000001",
        "name": "Stream AC Pro",
        "product_name": "Stream AC Pro",
        "device_type": DEVICE_TYPE_STREAM,
        "online": 1,
    }
    data: dict[str, Any] = {CONF_MODE: mode, CONF_DEVICES: [device]}
    if mode == MODE_ENHANCED:
        data[CONF_AUTH_METHOD] = AUTH_METHOD_APP
    else:
        data.update(access_key="test_access", secret_key="test_secret")
    entry = MockConfigEntry(domain=DOMAIN, data=data, unique_id="test_linked_role")
    entry.add_to_hass(hass)
    coordinator = EcoFlowDeviceCoordinator(hass, entry, device)
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {device["sn"]: coordinator}
    created: list[Any] = []
    await sensor_setup(hass, entry, add_entities_collector(created))
    return coordinator, created


def _roles(entities: list[Any]) -> list[Any]:
    return [
        entity
        for entity in entities
        if getattr(getattr(entity, "_definition", None), "key", None) == KEY
    ]


async def _report(
    hass: HomeAssistant, coordinator: EcoFlowDeviceCoordinator, role: str | None
) -> None:
    coordinator.set_device_value(KEY, role)
    coordinator.async_set_updated_data(dict(coordinator.device_data))
    await hass.async_block_till_done()


@pytest.mark.parametrize("role", ["main", "secondary", "not_leading"])
async def test_the_sensor_appears_on_the_first_report(
    hass: HomeAssistant, role: str
) -> None:
    coordinator, created = await _setup(hass)
    assert not _roles(created)

    await _report(hass, coordinator, role)

    (sensor,) = _roles(created)
    assert sensor.native_value == role
    assert sensor.options == ["main", "secondary", "not_leading"]
    assert sensor.entity_category is EntityCategory.DIAGNOSTIC
    assert sensor.state_class is None


async def test_standard_mode_has_no_role_sensor(hass: HomeAssistant) -> None:
    coordinator, created = await _setup(hass, MODE_STANDARD)

    await _report(hass, coordinator, "main")

    assert not _roles(created)
    # Standard Mode polls: cancel the refresh timer the update scheduled.
    await coordinator.async_shutdown()


async def test_standard_mode_creates_the_battery_cycles_sensor(
    hass: HomeAssistant,
) -> None:
    coordinator, created = await _setup(hass, MODE_STANDARD)

    assert any(entity.unique_id == "BK31TEST00000001_bms_cycles" for entity in created)
    await coordinator.async_shutdown()


def test_the_stream_micro_does_not_get_it() -> None:
    micro = filter_defs_for_serial(STREAM_SENSORS, "BK01TEST00000001")

    assert KEY not in {definition.key for definition in micro}


def _check_stale(
    coordinator: EcoFlowDeviceCoordinator, *, age_s: float, connected: bool
) -> None:
    """One health check with the given data age and broker state."""
    client = MagicMock()
    client.is_connected.return_value = connected
    client.reconnect_attempts = 0
    coordinator._mqtt_client = client
    now = 200_000.0
    with patch(
        "custom_components.ecoflow_energy.coordinator.time.monotonic",
        return_value=now,
    ):
        coordinator._last_mqtt_ts = now - age_s
        coordinator._check_stale()
    assert coordinator._stale_check_unsub is not None
    coordinator._stale_check_unsub.cancel()


@pytest.mark.parametrize(
    ("age_s", "connected"),
    [(100_000.0, True), (0.0, False)],
    ids=["hard_unavailable", "broker_disconnected"],
)
async def test_a_lost_connection_clears_the_role_until_the_next_report(
    hass: HomeAssistant, age_s: float, connected: bool
) -> None:
    coordinator, created = await _setup(hass)
    await _report(hass, coordinator, "main")
    (sensor,) = _roles(created)
    published: list[str | None] = []
    coordinator.async_add_listener(lambda: published.append(sensor.native_value))

    _check_stale(coordinator, age_s=age_s, connected=connected)

    assert coordinator.device_data[KEY] is None
    assert sensor.native_value is None
    assert published[-1] is None
    await _report(hass, coordinator, "main")
    assert sensor.native_value == "main"


async def test_a_healthy_connection_keeps_the_role(hass: HomeAssistant) -> None:
    coordinator, created = await _setup(hass)
    await _report(hass, coordinator, "main")

    _check_stale(coordinator, age_s=0.0, connected=True)

    assert _roles(created)[0].native_value == "main"


async def test_a_never_reported_role_is_not_created(hass: HomeAssistant) -> None:
    coordinator, _ = await _setup(hass)

    _check_stale(coordinator, age_s=100_000.0, connected=False)

    assert KEY not in coordinator.device_data


async def test_standard_mode_has_no_role_reset(hass: HomeAssistant) -> None:
    coordinator, _ = await _setup(hass, MODE_STANDARD)
    coordinator._http_client = MagicMock()
    coordinator.set_device_value(KEY, "main")

    _check_stale(coordinator, age_s=100_000.0, connected=False)

    assert coordinator.device_data[KEY] == "main"
    await coordinator.async_shutdown()


async def test_a_broker_disconnect_clears_the_role_before_the_next_check(
    hass: HomeAssistant,
) -> None:
    """A reconnect between two health checks must not keep the old role."""
    coordinator, created = await _setup(hass)
    await _report(hass, coordinator, "main")
    (sensor,) = _roles(created)

    coordinator._on_mqtt_status("disconnected", 7, "Disconnected (rc=7)")
    await hass.async_block_till_done()

    assert coordinator.device_data[KEY] is None
    assert sensor.native_value is None
    await _report(hass, coordinator, "main")
    assert sensor.native_value == "main"


async def test_a_disconnect_after_the_loop_closed_raises_nothing(
    hass: HomeAssistant,
) -> None:
    """The paho thread outlives the event loop at shutdown.

    A closed loop is not posted to at all, and the race where it closes
    between the check and the post is swallowed instead of reaching paho.
    """
    coordinator, _created = await _setup(hass)
    real_hass = coordinator.hass
    fake = MagicMock()
    fake.loop.call_soon_threadsafe.side_effect = RuntimeError("Event loop is closed")
    coordinator.hass = fake
    try:
        fake.loop.is_closed.return_value = True
        coordinator._on_mqtt_status("disconnected", 7, "Disconnected (rc=7)")
        fake.loop.call_soon_threadsafe.assert_not_called()

        fake.loop.is_closed.return_value = False
        coordinator._on_mqtt_status("disconnected", 7, "Disconnected (rc=7)")
        assert fake.loop.call_soon_threadsafe.call_count == 1
    finally:
        coordinator.hass = real_hass


async def test_a_connect_status_keeps_the_role(hass: HomeAssistant) -> None:
    coordinator, created = await _setup(hass)
    await _report(hass, coordinator, "main")

    coordinator._on_mqtt_status("connected", 0, "Connected")
    await hass.async_block_till_done()

    assert _roles(created)[0].native_value == "main"
