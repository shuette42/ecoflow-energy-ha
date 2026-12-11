"""Stream Ultra (BK11) Work Mode select in Home Assistant (#738).

A system setting of a linked Stream system: the select is created once the
unit reports `main` and then kept; on any other or an unknown role it reads
unavailable and the write is refused through the shared role check. The
options are the states the unit reports (`work_mode`), the read-only sensor
stays.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    MockEntityPlatform,
)

from custom_components.ecoflow_energy.const import (
    AUTH_METHOD_APP,
    CONF_ACCESS_KEY,
    CONF_AUTH_METHOD,
    CONF_DEVICES,
    CONF_MODE,
    CONF_SECRET_KEY,
    DEVICE_TYPE_STREAM,
    DOMAIN,
    MODE_ENHANCED,
    MODE_STANDARD,
)
from custom_components.ecoflow_energy.coordinator import EcoFlowDeviceCoordinator
from custom_components.ecoflow_energy.ecoflow.proto.decoder import (
    decode_header_message,
)
from custom_components.ecoflow_energy.ecoflow.proto_encoding import (
    encode_field_bytes,
    encode_field_varint,
)
from custom_components.ecoflow_energy.select import EcoFlowSelect
from custom_components.ecoflow_energy.select import (
    async_setup_entry as select_setup,
)

ROLE = "linked_system_role"


def _device(prefix: str = "BK11") -> dict[str, Any]:
    return {
        "sn": f"{prefix}TEST00000001",
        "name": f"Stream {prefix}",
        "product_name": "Stream",
        "device_type": DEVICE_TYPE_STREAM,
        "online": 1,
    }


def _entry(device: dict[str, Any], mode: str = MODE_ENHANCED) -> MockConfigEntry:
    data: dict[str, Any] = {CONF_MODE: mode, CONF_DEVICES: [device]}
    if mode == MODE_ENHANCED:
        data[CONF_AUTH_METHOD] = AUTH_METHOD_APP
    else:
        data.update({CONF_ACCESS_KEY: "test_ak", CONF_SECRET_KEY: "test_sk"})
    return MockConfigEntry(domain=DOMAIN, data=data, unique_id="test_738_mode")


def _apply(coordinator: EcoFlowDeviceCoordinator, values: dict[str, Any]) -> None:
    coordinator._device_data = {**coordinator._device_data, **values}
    coordinator.async_set_updated_data(dict(coordinator._device_data))


async def _platform(
    hass: HomeAssistant,
    role: str | None = "main",
    prefix: str = "BK11",
    mode: str = MODE_ENHANCED,
    registered: bool = False,
) -> tuple[EcoFlowDeviceCoordinator, list[Any]]:
    device = _device(prefix)
    entry = _entry(device, mode)
    entry.add_to_hass(hass)
    if registered:
        er.async_get(hass).async_get_or_create(
            "select", DOMAIN, f"{device['sn']}_work_mode", config_entry=entry
        )
    coordinator = EcoFlowDeviceCoordinator(hass, entry, device)
    _apply(coordinator, {"work_mode": "self_powered", ROLE: role})
    coordinator.async_send_proto_set_command = AsyncMock(return_value=True)
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {device["sn"]: coordinator}
    platform = MockEntityPlatform(hass, domain="select", platform_name=DOMAIN)
    platform.config_entry = entry
    created: list[Any] = []

    def _add(new_entities: Any, update_before_add: bool = False) -> None:
        batch = list(new_entities)
        created.extend(batch)
        hass.async_create_task(platform.async_add_entities(batch))

    await select_setup(hass, entry, _add)
    await hass.async_block_till_done()
    return coordinator, created


def _mode(created: list[Any]) -> EcoFlowSelect | None:
    found = [
        e
        for e in created
        if isinstance(e, EcoFlowSelect) and e._definition.key == "work_mode"
    ]
    return found[0] if found else None


def _sent_pdata(coordinator: EcoFlowDeviceCoordinator) -> bytes:
    mock = coordinator.async_send_proto_set_command
    assert isinstance(mock, AsyncMock)
    header = decode_header_message(mock.call_args.args[0])[0][0]
    assert (header["cmd_func"], header["cmd_id"]) == (254, 17)
    return bytes.fromhex(header["pdata"])


class TestCreation:
    async def test_the_main_unit_gets_the_select(self, hass: HomeAssistant) -> None:
        coordinator, created = await _platform(hass)
        select = _mode(created)
        assert select is not None
        assert select.unique_id == f"{coordinator.device_sn}_work_mode"
        assert select.options == ["self_powered", "custom", "ai_mode"]
        assert select.current_option == "self_powered"
        assert select.available is True

    @pytest.mark.parametrize("role", ["secondary", None])
    async def test_no_select_before_the_unit_reports_main(
        self, hass: HomeAssistant, role: str | None
    ) -> None:
        coordinator, created = await _platform(hass, role=role)
        assert _mode(created) is None
        _apply(coordinator, {ROLE: "main"})
        await hass.async_block_till_done()
        assert _mode(created) is not None

    async def test_a_registered_select_comes_back_unavailable(
        self, hass: HomeAssistant
    ) -> None:
        _coordinator, created = await _platform(hass, role=None, registered=True)
        select = _mode(created)
        assert select is not None
        assert select.available is False

    async def test_another_role_keeps_it_unavailable(self, hass: HomeAssistant) -> None:
        coordinator, created = await _platform(hass)
        select = _mode(created)
        assert select is not None
        _apply(coordinator, {ROLE: "secondary"})
        await hass.async_block_till_done()
        assert select.available is False
        assert er.async_get(hass).async_get(select.entity_id) is not None

    @pytest.mark.parametrize("prefix", ["BK31", "BK61", "BK12", "BK01"])
    async def test_other_stream_models_get_none(
        self, hass: HomeAssistant, prefix: str
    ) -> None:
        _coordinator, created = await _platform(hass, prefix=prefix)
        assert _mode(created) is None

    async def test_standard_mode_gets_none(self, hass: HomeAssistant) -> None:
        _coordinator, created = await _platform(hass, mode=MODE_STANDARD)
        assert _mode(created) is None


class TestWrite:
    @pytest.mark.parametrize(
        ("option", "subfield"), [("self_powered", 1), ("custom", 2), ("ai_mode", 4)]
    )
    async def test_each_option_sends_its_subfield(
        self, hass: HomeAssistant, option: str, subfield: int
    ) -> None:
        coordinator, created = await _platform(hass)
        select = _mode(created)
        assert select is not None
        await select.async_select_option(option)
        pdata = _sent_pdata(coordinator)
        assert pdata.endswith(encode_field_bytes(106, encode_field_varint(subfield, 1)))
        assert pdata[0] == 6 << 3  # field 6, the timestamp, comes first
        assert select.current_option == option

    @pytest.mark.parametrize("role", ["secondary", None])
    async def test_a_unit_that_is_not_main_refuses(
        self, hass: HomeAssistant, role: str | None
    ) -> None:
        coordinator, created = await _platform(hass)
        select = _mode(created)
        assert select is not None
        _apply(coordinator, {ROLE: role})
        with pytest.raises(HomeAssistantError) as err:
            await select.async_select_option("custom")
        assert err.value.translation_key == "set_command_not_main_unit"
        mock = coordinator.async_send_proto_set_command
        assert isinstance(mock, AsyncMock)
        mock.assert_not_called()
        assert coordinator.data["work_mode"] == "self_powered"

    async def test_a_role_lost_while_waiting_for_the_lock_refuses(
        self, hass: HomeAssistant
    ) -> None:
        coordinator, created = await _platform(hass)
        select = _mode(created)
        assert select is not None
        await coordinator._device_config_lock.acquire()
        try:
            task = asyncio.ensure_future(select.async_select_option("custom"))
            await asyncio.sleep(0)
            _apply(coordinator, {ROLE: "secondary"})
        finally:
            coordinator._device_config_lock.release()
        with pytest.raises(HomeAssistantError) as err:
            await task
        assert err.value.translation_key == "set_command_not_main_unit"

    async def test_a_failed_send_is_set_command_failed(
        self, hass: HomeAssistant
    ) -> None:
        coordinator, created = await _platform(hass)
        coordinator.async_send_proto_set_command = AsyncMock(return_value=False)
        select = _mode(created)
        assert select is not None
        with pytest.raises(HomeAssistantError) as err:
            await select.async_select_option("custom")
        assert err.value.translation_key == "set_command_failed"
        assert select.current_option == "self_powered"
