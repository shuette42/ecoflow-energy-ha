"""The two-limit write of a Stream Ultra / Ultra X main unit, coordinator side (#753).

A system setting is written by the unit that reports itself as main, to itself.
The role is judged inside the unit's own write lock, the limit the caller did
not touch goes back as reported, and the Backup Reserve is never in the frame.
The BK31 (Stream AC Pro) keeps its role-blind three-field write.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ecoflow_energy.const import STREAM_NUMBERS
from custom_components.ecoflow_energy.coordinator import EcoFlowDeviceCoordinator
from custom_components.ecoflow_energy.coordinator.set_commands import (
    DeviceValueNotReported,
    StreamNotMainUnit,
)
from custom_components.ecoflow_energy.ecoflow.energy_stream import (
    build_stream_soc_limits_payload,
)
from custom_components.ecoflow_energy.ecoflow.proto.decoder import (
    decode_header_message,
)
from custom_components.ecoflow_energy.ecoflow.proto_encoding import encode_field_varint
from custom_components.ecoflow_energy.entity import stream_is_main
from custom_components.ecoflow_energy.number import EcoFlowNumber

from .conftest import MOCK_STREAM_DEVICE
from .test_stream_system_soc_limits_entities_753 import (
    CHARGE,
    DISCHARGE,
    _entity_id,
    _platform,
    _set_value,
    _state,
    admit_bk11_soc_limits,
)

REPORTED = {
    "max_charge_soc_pct": 95,
    "min_discharge_soc_pct": 20,
    "backup_reserve_pct": 23,
}


def _coordinator(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    prefix: str = "BK11",
    role: str | None = "main",
    data: dict[str, Any] | None = None,
) -> EcoFlowDeviceCoordinator:
    entry.add_to_hass(hass)
    device = {**MOCK_STREAM_DEVICE, "sn": f"{prefix}TEST00000001"}
    coordinator = EcoFlowDeviceCoordinator(hass, entry, device)
    values = dict(REPORTED if data is None else data)
    if role is not None:
        values["linked_system_role"] = role
    coordinator._device_data = dict(values)
    coordinator.async_set_updated_data(dict(values))
    coordinator.async_send_proto_set_command = AsyncMock(return_value=True)
    return coordinator


def _set_role(coordinator: EcoFlowDeviceCoordinator, role: str | None) -> None:
    values = dict(coordinator._device_data)
    values["linked_system_role"] = role
    coordinator._device_data = values
    coordinator.async_set_updated_data(dict(values))


def _sent(coordinator: EcoFlowDeviceCoordinator, call: int = -1) -> tuple[dict, bytes]:
    mock = coordinator.async_send_proto_set_command
    assert isinstance(mock, AsyncMock)
    payload = mock.call_args_list[call].args[0]
    headers, _ = decode_header_message(payload)
    return headers[0], bytes.fromhex(headers[0]["pdata"])


def _not_sent(coordinator: EcoFlowDeviceCoordinator) -> None:
    mock = coordinator.async_send_proto_set_command
    assert isinstance(mock, AsyncMock)
    mock.assert_not_called()


def _field_numbers(pdata: bytes) -> set[int]:
    numbers: set[int] = set()
    i = 0
    while i < len(pdata):
        key = shift = 0
        while True:
            byte = pdata[i]
            i += 1
            key |= (byte & 0x7F) << shift
            shift += 7
            if not byte & 0x80:
                break
        numbers.add(key >> 3)
        while pdata[i] & 0x80:
            i += 1
        i += 1
    return numbers


@pytest.mark.parametrize("prefix", ["BK11", "BK61"])
class TestMainUnitWrite:
    async def test_one_send_to_itself_with_the_untouched_limit_as_reported(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry, prefix: str
    ) -> None:
        coordinator = _coordinator(hass, enhanced_config_entry, prefix)

        assert await coordinator.async_set_stream_soc_limits(charge=90)

        mock = coordinator.async_send_proto_set_command
        assert isinstance(mock, AsyncMock)
        assert mock.call_count == 1
        _, pdata = _sent(coordinator)
        assert coordinator.device_sn.encode() in mock.call_args.args[0]
        assert _field_numbers(pdata) == {6, 33, 34}
        assert encode_field_varint(33, 90) in pdata
        assert encode_field_varint(34, 20) in pdata

    async def test_the_discharge_write_sends_the_reported_charge_back(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry, prefix: str
    ) -> None:
        coordinator = _coordinator(hass, enhanced_config_entry, prefix)

        assert await coordinator.async_set_stream_soc_limits(discharge=15)

        _, pdata = _sent(coordinator)
        assert encode_field_varint(33, 95) in pdata
        assert encode_field_varint(34, 15) in pdata
        assert 102 not in _field_numbers(pdata)

    @pytest.mark.parametrize("role", ["secondary", "not_leading", "unknown", None])
    async def test_any_other_role_refuses_and_sends_nothing(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
        prefix: str,
        role: str | None,
    ) -> None:
        coordinator = _coordinator(hass, enhanced_config_entry, prefix, role=role)
        before = dict(coordinator._device_data)

        with pytest.raises(StreamNotMainUnit):
            await coordinator.async_set_stream_soc_limits(charge=90)

        _not_sent(coordinator)
        assert coordinator._device_data == before

    async def test_a_report_without_any_role_key_refuses_too(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry, prefix: str
    ) -> None:
        coordinator = _coordinator(hass, enhanced_config_entry, prefix, role=None)
        assert "linked_system_role" not in coordinator._device_data

        with pytest.raises(StreamNotMainUnit):
            await coordinator.async_set_stream_soc_limits(discharge=15)

        _not_sent(coordinator)

    async def test_a_role_that_changes_while_the_call_waits_for_the_lock_refuses(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry, prefix: str
    ) -> None:
        """The role is judged under the lock, not when the call arrives."""
        coordinator = _coordinator(hass, enhanced_config_entry, prefix)

        async with coordinator._device_config_lock:
            task = asyncio.create_task(
                coordinator.async_set_stream_soc_limits(charge=90)
            )
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert not task.done()
            _set_role(coordinator, "secondary")

        with pytest.raises(StreamNotMainUnit):
            await task
        _not_sent(coordinator)

    @pytest.mark.parametrize("charge_first", [True, False])
    async def test_two_writes_in_a_row_keep_the_first_change(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
        prefix: str,
        charge_first: bool,
    ) -> None:
        """No report arrives in between, so the second frame can only carry
        the first change if the first write seeded it, in either order."""
        coordinator = _coordinator(hass, enhanced_config_entry, prefix)

        if charge_first:
            assert await coordinator.async_set_stream_soc_limits(charge=90)
            assert await coordinator.async_set_stream_soc_limits(discharge=15)
        else:
            assert await coordinator.async_set_stream_soc_limits(discharge=15)
            assert await coordinator.async_set_stream_soc_limits(charge=90)

        _, pdata = _sent(coordinator, 1)
        assert encode_field_varint(33, 90) in pdata
        assert encode_field_varint(34, 15) in pdata
        assert coordinator._device_data["backup_reserve_pct"] == 23

    async def test_a_failed_send_seeds_nothing(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry, prefix: str
    ) -> None:
        coordinator = _coordinator(hass, enhanced_config_entry, prefix)
        coordinator.async_send_proto_set_command = AsyncMock(return_value=False)

        assert await coordinator.async_set_stream_soc_limits(charge=90) is False

        assert coordinator._device_data["max_charge_soc_pct"] == 95
        assert coordinator.data["max_charge_soc_pct"] == 95

    @pytest.mark.parametrize("missing", ["max_charge_soc_pct", "min_discharge_soc_pct"])
    async def test_a_limit_the_unit_has_not_reported_is_not_guessed(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
        prefix: str,
        missing: str,
    ) -> None:
        data = {k: v for k, v in REPORTED.items() if k != missing}
        coordinator = _coordinator(hass, enhanced_config_entry, prefix, data=data)

        with pytest.raises(DeviceValueNotReported):
            await coordinator.async_set_stream_soc_limits(charge=90)

        _not_sent(coordinator)

    @pytest.mark.parametrize(
        "kwargs",
        [{"charge": 49}, {"charge": 101}, {"discharge": 31}, {"discharge": -1}],
    )
    async def test_the_changed_value_is_held_to_the_bounds(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
        prefix: str,
        kwargs: dict[str, int],
    ) -> None:
        coordinator = _coordinator(hass, enhanced_config_entry, prefix)

        with pytest.raises(ValueError):
            await coordinator.async_set_stream_soc_limits(**kwargs)

        _not_sent(coordinator)

    @pytest.mark.parametrize(
        ("kwargs", "charge", "discharge"),
        [
            ({"charge": 50}, 50, 20),
            ({"discharge": 30}, 95, 30),
            ({"discharge": 0}, 95, 0),
        ],
    )
    async def test_the_bounds_themselves_are_allowed(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
        prefix: str,
        kwargs: dict[str, int],
        charge: int,
        discharge: int,
    ) -> None:
        coordinator = _coordinator(hass, enhanced_config_entry, prefix)

        assert await coordinator.async_set_stream_soc_limits(**kwargs)

        _, pdata = _sent(coordinator)
        assert encode_field_varint(33, charge) in pdata
        assert encode_field_varint(34, discharge) in pdata

    async def test_a_reported_companion_outside_the_bounds_goes_back_unchanged(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry, prefix: str
    ) -> None:
        """40 is above the 30 a Min Discharge write may ask for, but the unit
        reports it, so a charge write sends it back and does not clamp it."""
        data = {**REPORTED, "min_discharge_soc_pct": 40}
        coordinator = _coordinator(hass, enhanced_config_entry, prefix, data=data)

        assert await coordinator.async_set_stream_soc_limits(charge=90)

        _, pdata = _sent(coordinator)
        assert encode_field_varint(34, 40) in pdata
        assert encode_field_varint(33, 90) in pdata

    async def test_a_standard_mode_unit_refuses(
        self,
        hass: HomeAssistant,
        standard_config_entry: MockConfigEntry,
        prefix: str,
    ) -> None:
        coordinator = _coordinator(hass, standard_config_entry, prefix)

        with pytest.raises(StreamNotMainUnit):
            await coordinator.async_set_stream_soc_limits(charge=90)

        _not_sent(coordinator)


class TestStreamIsMain:
    @pytest.mark.parametrize(
        ("data", "expected"),
        [
            ({"linked_system_role": "main"}, True),
            ({"linked_system_role": "secondary"}, False),
            ({"linked_system_role": "not_leading"}, False),
            ({"linked_system_role": None}, False),
            ({"linked_system_role": "something_new"}, False),
            ({}, False),
            (None, False),
        ],
    )
    def test_only_the_reported_role_main_counts(
        self, data: dict | None, expected: bool
    ) -> None:
        assert stream_is_main(SimpleNamespace(data=data)) is expected


class TestEntityMapping:
    @staticmethod
    def _entity(coordinator: EcoFlowDeviceCoordinator, key: str) -> EcoFlowNumber:
        definition = next(item for item in STREAM_NUMBERS if item.key == key)
        entity = EcoFlowNumber(coordinator, definition)
        entity.async_write_ha_state = MagicMock()  # type: ignore[misc]
        return entity

    async def test_a_non_main_unit_raises_the_not_main_exception(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        coordinator = _coordinator(hass, enhanced_config_entry, role="secondary")
        entity = self._entity(coordinator, "stream_charge_limit")

        with pytest.raises(HomeAssistantError) as err:
            await entity.async_set_native_value(90)

        assert err.value.translation_key == "set_command_not_main_unit"
        _not_sent(coordinator)

    async def test_a_failed_send_is_set_command_failed(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        coordinator = _coordinator(hass, enhanced_config_entry)
        coordinator.async_send_proto_set_command = AsyncMock(return_value=False)
        entity = self._entity(coordinator, "stream_charge_limit")

        with pytest.raises(HomeAssistantError) as err:
            await entity.async_set_native_value(90)

        assert err.value.translation_key == "set_command_failed"

    async def test_an_unreported_limit_is_set_command_not_ready(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        data = {"max_charge_soc_pct": 95}
        coordinator = _coordinator(hass, enhanced_config_entry, data=data)
        entity = self._entity(coordinator, "stream_charge_limit")

        with pytest.raises(HomeAssistantError) as err:
            await entity.async_set_native_value(90)

        assert err.value.translation_key == "set_command_not_ready"


class TestBk31IsUntouched:
    @pytest.mark.parametrize("role", ["main", "secondary", "not_leading", None])
    async def test_the_ac_pro_writes_the_three_field_frame_in_every_role(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
        role: str | None,
    ) -> None:
        coordinator = _coordinator(hass, enhanced_config_entry, "BK31", role=role)

        with patch(
            "custom_components.ecoflow_energy.ecoflow.energy_stream.time"
        ) as clock:
            clock.time.return_value = 1_723_456_789
            assert await coordinator.async_set_stream_soc_limits(charge=90)
            expected = build_stream_soc_limits_payload(
                90, 20, 23, coordinator.device_sn
            )

        mock = coordinator.async_send_proto_set_command
        assert isinstance(mock, AsyncMock)
        assert mock.call_args.args[0] == expected
        assert 102 in _field_numbers(_sent(coordinator)[1])


@pytest.fixture
def _custom(enable_custom_integrations: Any) -> None:
    return


@pytest.mark.usefixtures("_custom")
class TestWholeNumbers:
    """A new control refuses a fraction, a shipped one keeps its rounding and
    shows what it sent (#753)."""

    @pytest.fixture(autouse=True)
    def _bk11_row_admits_the_soc_limits(self, monkeypatch: pytest.MonkeyPatch) -> None:
        admit_bk11_soc_limits(monkeypatch)

    @pytest.mark.parametrize("prefix", ["BK11", "BK61"])
    @pytest.mark.parametrize(("key", "value"), [(CHARGE, 90.5), (DISCHARGE, 15.5)])
    async def test_a_fraction_is_refused_and_nothing_is_sent(
        self, hass: HomeAssistant, prefix: str, key: str, value: float
    ) -> None:
        (unit,) = (await _platform(hass, [(prefix, "main")])).values()

        with pytest.raises(HomeAssistantError) as err:
            await _set_value(hass, _entity_id(hass, unit.device_sn, key), value)

        assert err.value.translation_key == "set_value_rejected"
        _not_sent(unit)

    async def test_the_ac_pro_stores_a_fraction_as_sent(
        self, hass: HomeAssistant
    ) -> None:
        (unit,) = (await _platform(hass, [("BK31", "main")])).values()
        unit.set_device_value("backup_reserve_pct", 23)
        unit.data["backup_reserve_pct"] = 23
        charge = _entity_id(hass, unit.device_sn, CHARGE)

        await _set_value(hass, charge, 90.9)

        assert _state(hass, charge) == "90"
        assert encode_field_varint(33, 90) in _sent(unit)[1]
        # A fraction left in the store would make this write read the charge
        # limit as not reported yet.
        await _set_value(hass, _entity_id(hass, unit.device_sn, DISCHARGE), 15)
        assert unit.async_send_proto_set_command.call_count == 2
