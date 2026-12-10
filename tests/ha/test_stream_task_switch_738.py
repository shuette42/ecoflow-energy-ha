"""Stream Ultra (BK11) schedule task switches in Home Assistant (#738).

The task list of a linked Stream system is a system setting. A task's switch
is created once the unit reports `main` and then kept: on any other or an
unknown role it reads unavailable and the write is refused through the shared
role check. Only a task that leaves the list removes its switch (#804).

The report is a real BK11 status frame (14 Nov 2026): tasks 2 and 3 charge
weekly, task 1 discharges weekly, task 5 is a once discharge task that has run
out (no repeat), which the write refuses.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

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
from custom_components.ecoflow_energy.coordinator import (
    DeviceValueNotReported,
    EcoFlowDeviceCoordinator,
    StreamNotMainUnit,
)
from custom_components.ecoflow_energy.ecoflow.energy_stream import (
    build_stream_task_enabled_payload,
)
from custom_components.ecoflow_energy.ecoflow.parsers.stream_proto import (
    STREAM_TASK_ECHO_KEY,
    parse_stream_proto_message,
)
from custom_components.ecoflow_energy.ecoflow.proto.decoder import (
    decode_header_message,
)
from custom_components.ecoflow_energy.switch import EcoFlowStreamTaskSwitch
from custom_components.ecoflow_energy.switch import (
    async_setup_entry as switch_setup,
)

FIXTURE = (
    Path(__file__).parent.parent
    / "fixtures"
    / "stream_bk"
    / "stream_bk11_tasks_masked.json"
)
FRAMES = {f["role"]: f for f in json.loads(FIXTURE.read_text())["frames"]}
SWITCH_CLOCK = "custom_components.ecoflow_energy.switch.time.monotonic"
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
    return MockConfigEntry(domain=DOMAIN, data=data, unique_id="test_738_tasks")


def _report(role: str | None, frame: str = "get_reply_custom_mode") -> dict[str, Any]:
    parsed = parse_stream_proto_message(
        bytes.fromhex(FRAMES[frame]["hex"]), "BK11TEST00000001"
    )
    assert parsed is not None
    values = {key: parsed[key] for key in ("scheduled_tasks", STREAM_TASK_ECHO_KEY)}
    values[ROLE] = role
    return values


def _apply(coordinator: EcoFlowDeviceCoordinator, values: dict[str, Any]) -> None:
    coordinator._device_data = {**coordinator._device_data, **values}
    coordinator.async_set_updated_data(dict(coordinator._device_data))


async def _platform(
    hass: HomeAssistant,
    role: str | None = "main",
    prefix: str = "BK11",
    mode: str = MODE_ENHANCED,
    registered: tuple[tuple[int, str], ...] = (),
) -> tuple[EcoFlowDeviceCoordinator, list[Any], MockConfigEntry]:
    device = _device(prefix)
    entry = _entry(device, mode)
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    for slot, kind in registered:
        registry.async_get_or_create(
            "switch",
            DOMAIN,
            f"{device['sn']}_scheduled_task_{slot}_{kind}_enabled",
            config_entry=entry,
        )
    coordinator = EcoFlowDeviceCoordinator(hass, entry, device)
    _apply(coordinator, _report(role))
    coordinator.async_send_proto_set_command = AsyncMock(return_value=True)
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {device["sn"]: coordinator}
    platform = MockEntityPlatform(hass, domain="switch", platform_name=DOMAIN)
    platform.config_entry = entry
    created: list[Any] = []

    def _add(new_entities: Any, update_before_add: bool = False) -> None:
        batch = list(new_entities)
        created.extend(batch)
        hass.async_create_task(platform.async_add_entities(batch))

    await switch_setup(hass, entry, _add)
    await hass.async_block_till_done()
    return coordinator, created, entry


def _tasks(created: list[Any]) -> dict[tuple[int, str], EcoFlowStreamTaskSwitch]:
    return {
        (e._slot, e._kind): e for e in created if isinstance(e, EcoFlowStreamTaskSwitch)
    }


async def _role(
    hass: HomeAssistant, coordinator: EcoFlowDeviceCoordinator, role: str | None
) -> None:
    _apply(coordinator, {ROLE: role})
    await hass.async_block_till_done()


class TestCreation:
    async def test_the_main_unit_gets_one_switch_per_task(
        self, hass: HomeAssistant
    ) -> None:
        coordinator, created, _ = await _platform(hass)
        assert set(_tasks(created)) == {
            (1, "discharge"),
            (2, "charge"),
            (3, "charge"),
            (5, "discharge"),
        }
        switch = _tasks(created)[(2, "charge")]
        assert switch.unique_id == (
            f"{coordinator.device_sn}_scheduled_task_2_charge_enabled"
        )
        assert switch.available is True

    @pytest.mark.parametrize("role", ["secondary", None])
    async def test_no_switch_before_the_unit_reports_main(
        self, hass: HomeAssistant, role: str | None
    ) -> None:
        _coordinator, created, _ = await _platform(hass, role=role)
        assert _tasks(created) == {}

    async def test_the_switches_arrive_once_main_is_reported(
        self, hass: HomeAssistant
    ) -> None:
        coordinator, created, _ = await _platform(hass, role="secondary")
        await _role(hass, coordinator, "main")
        assert len(_tasks(created)) == 4

    async def test_a_registered_switch_comes_back_unavailable_before_the_role(
        self, hass: HomeAssistant
    ) -> None:
        _coordinator, created, _ = await _platform(
            hass, role=None, registered=((2, "charge"),)
        )
        assert set(_tasks(created)) == {(2, "charge")}
        assert _tasks(created)[(2, "charge")].available is False

    async def test_another_role_keeps_the_switch_unavailable(
        self, hass: HomeAssistant
    ) -> None:
        coordinator, created, entry = await _platform(hass)
        await _role(hass, coordinator, "secondary")
        switch = _tasks(created)[(2, "charge")]
        assert switch.available is False
        registry = er.async_get(hass)
        assert registry.async_get(switch.entity_id) is not None
        await _role(hass, coordinator, "main")
        assert switch.available is True

    async def test_only_a_task_leaving_the_list_removes_its_switch(
        self, hass: HomeAssistant
    ) -> None:
        coordinator, created, _ = await _platform(hass)
        await _role(hass, coordinator, "secondary")
        switch = _tasks(created)[(3, "charge")]
        report = _report("secondary")
        report["scheduled_tasks"] = [
            task for task in report["scheduled_tasks"] if task["slot"] != 3
        ]
        _apply(coordinator, report)
        await hass.async_block_till_done()
        assert er.async_get(hass).async_get(switch.entity_id) is None

    @pytest.mark.parametrize("prefix", ["BK31", "BK61", "BK12"])
    async def test_other_stream_models_get_none(
        self, hass: HomeAssistant, prefix: str
    ) -> None:
        _coordinator, created, _ = await _platform(hass, prefix=prefix)
        assert _tasks(created) == {}

    async def test_standard_mode_gets_none(self, hass: HomeAssistant) -> None:
        _coordinator, created, _ = await _platform(hass, mode=MODE_STANDARD)
        assert _tasks(created) == {}


class TestWrite:
    async def test_a_press_sends_the_reported_task_with_the_new_state(
        self, hass: HomeAssistant
    ) -> None:
        coordinator, created, _ = await _platform(hass)
        switch = _tasks(created)[(3, "charge")]
        assert switch.is_on is True
        with patch(
            "custom_components.ecoflow_energy.ecoflow.energy_stream.time.time",
            return_value=1794691767.5,
        ):
            await switch.async_turn_off()

        mock = coordinator.async_send_proto_set_command
        assert isinstance(mock, AsyncMock)
        payload = mock.call_args.args[0]
        echo = coordinator.data[STREAM_TASK_ECHO_KEY][3]
        expected = build_stream_task_enabled_payload(
            bytes.fromhex(echo),
            3,
            "charge",
            False,
            coordinator.device_sn,
            seq=0,
            timestamp=1794691767,
        )
        # Same pdata; the header differs only in the clock-made sequence.
        sent_header = decode_header_message(payload)[0][0]
        expected_header = decode_header_message(expected)[0][0]
        assert sent_header["pdata"] == expected_header["pdata"]
        assert sent_header["cmd_func"] == 254
        assert sent_header["cmd_id"] == 17
        assert mock.call_args.kwargs["label"] == "stream_charge_task_enabled"

    async def test_the_write_changes_nothing_in_the_shared_data(
        self, hass: HomeAssistant
    ) -> None:
        coordinator, created, _ = await _platform(hass)
        before = json.dumps(coordinator.data, sort_keys=True, default=str)
        await _tasks(created)[(3, "charge")].async_turn_off()
        assert json.dumps(coordinator.data, sort_keys=True, default=str) == before

    async def test_the_sent_state_holds_against_the_stale_report(
        self, hass: HomeAssistant
    ) -> None:
        coordinator, created, _ = await _platform(hass)
        switch = _tasks(created)[(3, "charge")]
        now = time.monotonic()
        with patch(SWITCH_CLOCK, return_value=now):
            await switch.async_turn_off()
            _apply(coordinator, _report("main"))
            await hass.async_block_till_done()
            assert switch.is_on is False
        with patch(SWITCH_CLOCK, return_value=now + 6):
            # Past the hold the unit's own report decides again.
            assert switch.is_on is True

    @pytest.mark.parametrize("role", ["secondary", None])
    async def test_a_unit_that_is_not_main_refuses_and_sends_nothing(
        self, hass: HomeAssistant, role: str | None
    ) -> None:
        coordinator, created, _ = await _platform(hass)
        switch = _tasks(created)[(3, "charge")]
        await _role(hass, coordinator, role)
        with pytest.raises(HomeAssistantError) as err:
            await switch.async_turn_off()
        assert err.value.translation_key == "set_command_not_main_unit"
        mock = coordinator.async_send_proto_set_command
        assert isinstance(mock, AsyncMock)
        mock.assert_not_called()

    async def test_a_role_lost_while_waiting_for_the_lock_refuses(
        self, hass: HomeAssistant
    ) -> None:
        coordinator, created, _ = await _platform(hass)
        switch = _tasks(created)[(3, "charge")]
        await coordinator._device_config_lock.acquire()
        try:
            task = asyncio.ensure_future(switch.async_turn_off())
            await asyncio.sleep(0)
            _apply(coordinator, {ROLE: "secondary"})
        finally:
            coordinator._device_config_lock.release()
        with pytest.raises(HomeAssistantError) as err:
            await task
        assert err.value.translation_key == "set_command_not_main_unit"

    async def test_a_run_out_task_is_refused(self, hass: HomeAssistant) -> None:
        coordinator, created, _ = await _platform(hass)
        with pytest.raises(HomeAssistantError) as err:
            await _tasks(created)[(5, "discharge")].async_turn_on()
        assert err.value.translation_key == "set_value_rejected"
        mock = coordinator.async_send_proto_set_command
        assert isinstance(mock, AsyncMock)
        mock.assert_not_called()

    async def test_a_failed_send_is_set_command_failed(
        self, hass: HomeAssistant
    ) -> None:
        coordinator, created, _ = await _platform(hass)
        coordinator.async_send_proto_set_command = AsyncMock(return_value=False)
        switch = _tasks(created)[(3, "charge")]
        with pytest.raises(HomeAssistantError) as err:
            await switch.async_turn_off()
        assert err.value.translation_key == "set_command_failed"
        assert switch.is_on is True

    async def test_a_task_gone_from_the_list_is_set_command_gone(
        self, hass: HomeAssistant
    ) -> None:
        coordinator, created, _ = await _platform(hass)
        switch = _tasks(created)[(3, "charge")]
        report = _report("main")
        coordinator._device_data["scheduled_tasks"] = [
            task for task in report["scheduled_tasks"] if task["slot"] != 3
        ]
        coordinator.data["scheduled_tasks"] = coordinator._device_data[
            "scheduled_tasks"
        ]
        with pytest.raises(HomeAssistantError) as err:
            await switch.async_turn_off()
        assert err.value.translation_key == "set_command_gone"


class TestCoordinatorRefusals:
    """The refusals of `async_set_stream_task_enabled` itself (#825 review)."""

    @staticmethod
    def _sent(coordinator: EcoFlowDeviceCoordinator) -> bool:
        mock = coordinator.async_send_proto_set_command
        assert isinstance(mock, AsyncMock)
        return mock.called

    async def test_a_slot_listed_twice_is_refused(self, hass: HomeAssistant) -> None:
        coordinator, _created, _ = await _platform(hass)
        tasks = list(coordinator.data["scheduled_tasks"])
        twin = next(t for t in tasks if t["slot"] == 3)
        tasks.append({**twin, "kind": "discharge"})
        coordinator.data["scheduled_tasks"] = tasks
        with pytest.raises(ValueError, match="listed more than once"):
            await coordinator.async_set_stream_task_enabled(3, "charge", False)
        assert not self._sent(coordinator)

    async def test_a_listed_slot_of_the_other_kind_is_not_reported(
        self, hass: HomeAssistant
    ) -> None:
        coordinator, _created, _ = await _platform(hass)
        with pytest.raises(DeviceValueNotReported):
            await coordinator.async_set_stream_task_enabled(3, "discharge", False)
        assert not self._sent(coordinator)

    async def test_a_slot_without_its_reported_entry_is_not_reported(
        self, hass: HomeAssistant
    ) -> None:
        coordinator, _created, _ = await _platform(hass)
        coordinator.data[STREAM_TASK_ECHO_KEY] = {
            slot: raw
            for slot, raw in coordinator.data[STREAM_TASK_ECHO_KEY].items()
            if slot != 3
        }
        with pytest.raises(DeviceValueNotReported):
            await coordinator.async_set_stream_task_enabled(3, "charge", False)
        assert not self._sent(coordinator)

    async def test_standard_mode_refuses_even_on_the_main_unit(
        self, hass: HomeAssistant
    ) -> None:
        coordinator, _created, _ = await _platform(hass)
        coordinator._enhanced_mode = False
        with pytest.raises(StreamNotMainUnit):
            await coordinator.async_set_stream_task_enabled(3, "charge", False)
        assert not self._sent(coordinator)
