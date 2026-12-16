"""Backup Reserve number of a single, unlinked Stream Ultra X (BK61), entity side.

The number is offered to a lone unit only: the unit reports itself as main on
this connection and the config entry holds no other Stream-family device (no BK
battery unit, no Stream Micro, no STREAM AC 5000). A Smart Meter does not
count. A linked master also reports main, so the role alone cannot tell the two
apart; the entry's composition does (`stream_reserve_single_unit`).

Entry shapes follow three owner recordings, reduced to what the gate reads:
an entry of one Smart Meter plus one Ultra X reporting main (the single unit),
a system with an Ultra X master next to other Streams, and an Ultra X
reporting secondary beside a STREAM AC 5000 and a Stream Micro.
"""

from __future__ import annotations

import dataclasses
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ecoflow_energy import _async_remove_retired_platform_entities
from custom_components.ecoflow_energy.const import (
    AUTH_METHOD_APP,
    CONF_ACCESS_KEY,
    CONF_AUTH_METHOD,
    CONF_DEVICES,
    CONF_MODE,
    CONF_SECRET_KEY,
    DEVICE_TYPE_SMART_METER,
    DEVICE_TYPE_STREAM,
    DEVICE_TYPE_STREAM_AC5000,
    DOMAIN,
    MODE_ENHANCED,
    MODE_STANDARD,
    STREAM_BACKUP_RESERVE_MARGIN,
    STREAM_NUMBER_CONTROLS,
    STREAM_NUMBERS,
)
from custom_components.ecoflow_energy.coordinator import (
    EcoFlowDeviceCoordinator,
    StreamReserveNotSingleUnit,
)
from custom_components.ecoflow_energy.ecoflow.proto.decoder import (
    decode_header_message,
)
from custom_components.ecoflow_energy.entity import stream_reserve_single_unit
from custom_components.ecoflow_energy.number import EcoFlowNumber, _get_number_defs
from custom_components.ecoflow_energy.number import async_setup_entry as number_setup

from .conftest import add_entities_collector

ROLE = "linked_system_role"
RESERVE = "backup_reserve"
STREAM = DEVICE_TYPE_STREAM
AC5000 = DEVICE_TYPE_STREAM_AC5000
METER = DEVICE_TYPE_SMART_METER

# (serial prefix, device type, reported role or None for "not reported yet")
Unit = tuple[str, str, str | None]

SINGLE = [("BK21", METER, None), ("BK61", STREAM, "main")]


@pytest.fixture(autouse=True)
def _bk61_row_admits_the_reserve(monkeypatch: pytest.MonkeyPatch) -> None:
    """Admit the Backup Reserve on the BK61 row, as the table did in the betas.

    The shipped row withholds the number until a write is confirmed on a unit,
    so this module keeps testing the single-unit mechanism through the one-word
    return: `reserve_floor_offset` set again. The shipped state is tested in
    `test_stream_ultra_x_reserve_withdrawn.py`, without this fixture.
    """
    monkeypatch.setitem(
        STREAM_NUMBER_CONTROLS,
        "BK61",
        dataclasses.replace(
            STREAM_NUMBER_CONTROLS["BK61"],
            reserve_floor_offset=STREAM_BACKUP_RESERVE_MARGIN,
        ),
    )


def _serial(prefix: str, index: int) -> str:
    return f"{prefix}TEST0000000{index}"


def _entry(devices: list[dict[str, Any]], mode: str = MODE_ENHANCED) -> MockConfigEntry:
    data: dict[str, Any] = {CONF_MODE: mode, CONF_DEVICES: devices}
    if mode == MODE_ENHANCED:
        data[CONF_AUTH_METHOD] = AUTH_METHOD_APP
    else:
        data.update({CONF_ACCESS_KEY: "test_ak", CONF_SECRET_KEY: "test_sk"})
    return MockConfigEntry(domain=DOMAIN, data=data, unique_id="test_ultra_x_reserve")


def _unit(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    device: dict[str, Any],
    role: str | None,
    reported: dict[str, Any],
) -> EcoFlowDeviceCoordinator:
    coordinator = EcoFlowDeviceCoordinator(hass, entry, device)
    values = dict(reported)
    if role is not None:
        values[ROLE] = role
    coordinator._device_data = dict(values)
    coordinator.async_set_updated_data(dict(values))
    return coordinator


async def _setup(
    hass: HomeAssistant,
    units: list[Unit],
    mode: str = MODE_ENHANCED,
    registered: tuple[str, ...] = (),
    reported: dict[str, Any] | None = None,
) -> tuple[MockConfigEntry, list[EcoFlowDeviceCoordinator], list[Any]]:
    """Set the number platform up for `units`, nothing else."""
    devices = [
        {
            "sn": _serial(prefix, i + 1),
            "name": f"Unit {i + 1}",
            "product_name": "",
            "device_type": device_type,
            "online": 1,
        }
        for i, (prefix, device_type, _) in enumerate(units)
    ]
    entry = _entry(devices, mode)
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    for unique_id in registered:
        registry.async_get_or_create("number", DOMAIN, unique_id, config_entry=entry)
    coordinators = [
        _unit(hass, entry, device, role, reported or {})
        for device, (_, _, role) in zip(devices, units, strict=True)
    ]
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
        coordinator.device_sn: coordinator for coordinator in coordinators
    }
    created: list[Any] = []
    await number_setup(hass, entry, add_entities_collector(created))
    return entry, coordinators, created


def _reserves(created: list[Any]) -> list[EcoFlowNumber]:
    return [
        entity
        for entity in created
        if getattr(getattr(entity, "_definition", None), "key", None) == RESERVE
    ]


async def _report(
    hass: HomeAssistant, coordinator: EcoFlowDeviceCoordinator, role: str | None
) -> None:
    coordinator.set_device_value(ROLE, role)
    coordinator.async_set_updated_data(dict(coordinator.device_data))
    await hass.async_block_till_done()


class TestAdmission:
    async def test_single_unit_reporting_main_gets_the_number(
        self, hass: HomeAssistant
    ) -> None:
        _, coordinators, created = await _setup(hass, SINGLE)

        (entity,) = _reserves(created)
        assert entity.unique_id == f"{_serial('BK61', 2)}_{RESERVE}"
        assert entity.available is True
        assert stream_reserve_single_unit(coordinators[1]) is True

    async def test_linked_master_with_other_streams_gets_none(
        self, hass: HomeAssistant
    ) -> None:
        """An Ultra X reporting main next to a BK11, an AC Pro and a second Ultra X."""
        units: list[Unit] = [
            ("BK11", STREAM, "secondary"),
            ("BK31", STREAM, "secondary"),
            ("BK61", STREAM, "main"),
            ("BK61", STREAM, "secondary"),
        ]
        _, coordinators, created = await _setup(hass, units)

        assert [e.unique_id for e in _reserves(created)] == [
            f"{_serial('BK31', 2)}_{RESERVE}"
        ]
        assert stream_reserve_single_unit(coordinators[2]) is False

    async def test_ultra_x_beside_a_stream_5000_and_a_micro_gets_none(
        self, hass: HomeAssistant
    ) -> None:
        units: list[Unit] = [
            ("BK61", STREAM, "secondary"),
            ("ES21", AC5000, None),
            ("BK02", STREAM, None),
        ]
        _, _, created = await _setup(hass, units)

        assert not [e for e in _reserves(created) if "BK61" in (e.unique_id or "")]

    async def test_main_role_does_not_override_the_entry_rule(
        self, hass: HomeAssistant
    ) -> None:
        units: list[Unit] = [
            ("BK61", STREAM, "main"),
            ("ES21", AC5000, None),
            ("BK02", STREAM, None),
        ]
        _, _, created = await _setup(hass, units)

        assert not [e for e in _reserves(created) if "BK61" in (e.unique_id or "")]

    async def test_a_second_stream_alone_blocks_a_main_unit(
        self, hass: HomeAssistant
    ) -> None:
        _, _, created = await _setup(
            hass, [("BK61", STREAM, "main"), ("BK02", STREAM, None)]
        )

        assert not [e for e in _reserves(created) if "BK61" in (e.unique_id or "")]

    @pytest.mark.parametrize("role", ["secondary", "slave", "unknown"])
    async def test_a_single_unit_not_reporting_main_gets_none(
        self, hass: HomeAssistant, role: str
    ) -> None:
        """Clause one is observable: the entry is single, the role is not main."""
        _, _, created = await _setup(
            hass, [("BK21", METER, None), ("BK61", STREAM, role)]
        )

        assert _reserves(created) == []

    async def test_a_non_stream_device_does_not_count(
        self, hass: HomeAssistant
    ) -> None:
        units: list[Unit] = [("BK21", METER, None), ("BK61", STREAM, "main")]
        _, coordinators, _ = await _setup(hass, units)

        assert stream_reserve_single_unit(coordinators[1]) is True

    async def test_standard_mode_ultra_x_gets_none(self, hass: HomeAssistant) -> None:
        _, _, created = await _setup(hass, SINGLE, mode=MODE_STANDARD)

        assert _reserves(created) == []

    def test_the_admission_table_offers_it_in_enhanced_mode_only(self) -> None:
        """The table itself withholds it in Standard Mode, not only the setup filter."""
        serial = _serial("BK61", 1)
        enhanced = {d.key for d in _get_number_defs(STREAM, serial, enhanced_mode=True)}
        standard = {
            d.key for d in _get_number_defs(STREAM, serial, enhanced_mode=False)
        }

        assert RESERVE in enhanced
        assert RESERVE not in standard

    @pytest.mark.parametrize("prefix", ["BK11", "BK41", "BK51"])
    async def test_other_ultra_models_get_none_even_when_single(
        self, hass: HomeAssistant, prefix: str
    ) -> None:
        _, _, created = await _setup(hass, [(prefix, STREAM, "main")])

        assert _reserves(created) == []


class TestPending:
    async def test_no_role_yet_waits_then_creates_on_main(
        self, hass: HomeAssistant
    ) -> None:
        _, coordinators, created = await _setup(
            hass, [("BK21", METER, None), ("BK61", STREAM, None)]
        )
        assert _reserves(created) == []

        await _report(hass, coordinators[1], "main")

        (entity,) = _reserves(created)
        assert entity.unique_id == f"{_serial('BK61', 2)}_{RESERVE}"

    async def test_a_role_other_than_main_keeps_waiting(
        self, hass: HomeAssistant
    ) -> None:
        _, coordinators, created = await _setup(hass, [("BK61", STREAM, None)])

        await _report(hass, coordinators[0], "secondary")
        assert _reserves(created) == []

        await _report(hass, coordinators[0], "main")
        assert len(_reserves(created)) == 1


class TestAvailabilityAfterCreation:
    async def test_a_role_drop_makes_it_unavailable_and_main_brings_it_back(
        self, hass: HomeAssistant
    ) -> None:
        _, coordinators, created = await _setup(hass, SINGLE)
        (entity,) = _reserves(created)
        assert entity.available is True

        await _report(hass, coordinators[1], "secondary")
        assert entity.available is False

        await _report(hass, coordinators[1], "main")
        assert entity.available is True

    async def test_a_registered_number_survives_a_second_stream(
        self, hass: HomeAssistant
    ) -> None:
        """Registered earlier, a second Stream now sits in the entry: unavailable."""
        known = f"{_serial('BK61', 1)}_{RESERVE}"
        _, _, created = await _setup(
            hass,
            [("BK61", STREAM, "main"), ("BK02", STREAM, None)],
            registered=(known,),
        )

        (entity,) = [e for e in _reserves(created) if "BK61" in (e.unique_id or "")]
        assert entity.unique_id == known
        assert entity.available is False

    async def test_a_registered_number_waits_unavailable_for_the_role(
        self, hass: HomeAssistant
    ) -> None:
        known = f"{_serial('BK61', 1)}_{RESERVE}"
        _, _, created = await _setup(
            hass, [("BK61", STREAM, None)], registered=(known,)
        )

        (entity,) = _reserves(created)
        assert entity.available is False


class TestFloor:
    async def test_min_discharge_ten_puts_the_floor_at_thirteen(
        self, hass: HomeAssistant
    ) -> None:
        _, _, created = await _setup(
            hass, SINGLE, reported={"min_discharge_soc_pct": 10}
        )

        (entity,) = _reserves(created)
        assert entity.native_min_value == 13

    async def test_unreported_discharge_limit_keeps_the_declared_minimum(
        self, hass: HomeAssistant
    ) -> None:
        _, _, created = await _setup(hass, SINGLE)

        (entity,) = _reserves(created)
        declared = next(d for d in STREAM_NUMBERS if d.key == RESERVE)
        assert entity.native_min_value == declared.min_value


class TestWrite:
    async def test_the_write_is_the_ac_pro_frame_to_the_own_serial(
        self, hass: HomeAssistant
    ) -> None:
        _, coordinators, created = await _setup(hass, SINGLE)
        (entity,) = _reserves(created)
        entity.async_write_ha_state = MagicMock()  # type: ignore[misc]
        coordinator = coordinators[1]
        coordinator.async_send_proto_set_command = AsyncMock(return_value=True)

        await entity.async_set_native_value(40.0)

        payload = coordinator.async_send_proto_set_command.call_args[0][0]
        headers, _ = decode_header_message(payload)
        header = headers[0]
        assert (int(header["cmd_func"]), int(header["cmd_id"])) == (254, 17)
        assert b"\xb0\x06\x28" in bytes.fromhex(header["pdata"])  # field 102 = 40
        assert coordinator.device_sn.encode("ascii") in payload


def _joins(hass: HomeAssistant, entry: MockConfigEntry, prefix: str, device_type: str):
    """Register one more device of the entry after the number was created."""
    device = {
        "sn": _serial(prefix, 9),
        "name": "Late unit",
        "product_name": "",
        "device_type": device_type,
        "online": 1,
    }
    late = EcoFlowDeviceCoordinator(hass, entry, device)
    hass.data[DOMAIN][entry.entry_id][late.device_sn] = late
    return late


def _armed(entity: EcoFlowNumber, coordinator: EcoFlowDeviceCoordinator) -> AsyncMock:
    """Stub the one send point and the state write; return the send mock."""
    entity.async_write_ha_state = MagicMock()  # type: ignore[misc]
    send = AsyncMock(return_value=True)
    coordinator.async_send_proto_set_command = send  # type: ignore[method-assign]
    return send


class TestWriteIsJudgedAgain:
    """An unavailable number can still receive a service call: nothing is sent."""

    async def test_a_second_stream_after_creation_refuses_the_write(
        self, hass: HomeAssistant
    ) -> None:
        entry, coordinators, created = await _setup(hass, SINGLE)
        (entity,) = _reserves(created)
        send = _armed(entity, coordinators[1])
        write_state = MagicMock()
        entity.async_write_ha_state = write_state  # type: ignore[misc]
        _joins(hass, entry, "BK02", STREAM)

        with pytest.raises(HomeAssistantError) as err:
            await entity.async_set_native_value(40.0)

        assert err.value.translation_key == "set_command_not_single_unit"
        send.assert_not_awaited()
        write_state.assert_not_called()

    async def test_a_role_drop_after_creation_refuses_the_write(
        self, hass: HomeAssistant
    ) -> None:
        _, coordinators, created = await _setup(hass, SINGLE)
        (entity,) = _reserves(created)
        send = _armed(entity, coordinators[1])
        await _report(hass, coordinators[1], "secondary")
        assert entity.available is False

        with pytest.raises(HomeAssistantError) as err:
            await entity.async_set_native_value(40.0)

        assert err.value.translation_key == "set_command_not_single_unit"
        send.assert_not_awaited()

    async def test_the_coordinator_refuses_before_it_builds_a_frame(
        self, hass: HomeAssistant
    ) -> None:
        entry, coordinators, _ = await _setup(hass, SINGLE)
        send = _armed(MagicMock(), coordinators[1])
        _joins(hass, entry, "BK02", STREAM)

        with pytest.raises(StreamReserveNotSingleUnit):
            await coordinators[1].async_set_stream_backup_reserve(40)

        send.assert_not_awaited()
        assert "backup_reserve_pct" not in coordinators[1].device_data

    async def test_a_stream_in_another_entry_refuses_the_write(
        self, hass: HomeAssistant
    ) -> None:
        """Partners loaded as a second entry of the same Home Assistant count."""
        entry, coordinators, _ = await _setup(hass, SINGLE)
        send = _armed(MagicMock(), coordinators[1])
        other_entry = MockConfigEntry(domain=DOMAIN, entry_id="other_entry", data={})
        late = EcoFlowDeviceCoordinator(
            hass,
            other_entry,
            {
                "sn": _serial("BK31", 9),
                "name": "Partner",
                "product_name": "",
                "device_type": STREAM,
                "online": 1,
            },
        )
        hass.data[DOMAIN]["other_entry"] = {late.device_sn: late}

        with pytest.raises(StreamReserveNotSingleUnit):
            await coordinators[1].async_set_stream_backup_reserve(40)

        send.assert_not_awaited()

    async def test_a_lone_unit_sends_exactly_one_frame_to_its_own_serial(
        self, hass: HomeAssistant
    ) -> None:
        entry, coordinators, created = await _setup(hass, SINGLE)
        (entity,) = _reserves(created)
        send = _armed(entity, coordinators[1])
        # A Smart Meter joining does not make it a system.
        _joins(hass, entry, "BK21", METER)

        await entity.async_set_native_value(40.0)

        send.assert_awaited_once()
        assert send.await_args is not None
        payload = send.await_args.args[0]
        headers, _ = decode_header_message(payload)
        assert (int(headers[0]["cmd_func"]), int(headers[0]["cmd_id"])) == (254, 17)
        assert b"\xb0\x06\x28" in bytes.fromhex(headers[0]["pdata"])
        assert coordinators[1].device_sn.encode("ascii") in payload

    async def test_the_ac_pro_write_takes_no_such_check(
        self, hass: HomeAssistant
    ) -> None:
        """Control: a BK31 reserve is a per-unit setting, role and company are moot."""
        units: list[Unit] = [("BK31", STREAM, "secondary"), ("BK02", STREAM, None)]
        _, coordinators, created = await _setup(hass, units)
        (entity,) = [e for e in _reserves(created) if "BK31" in (e.unique_id or "")]
        send = _armed(entity, coordinators[0])
        assert stream_reserve_single_unit(coordinators[0]) is False

        await entity.async_set_native_value(40.0)

        send.assert_awaited_once()


class TestRetirement:
    @pytest.mark.parametrize(
        ("prefix", "removed"),
        [("BK11", True), ("BK41", True), ("BK51", True), ("BK61", False)],
    )
    async def test_load_time_retirement_spares_only_the_ultra_x_row(
        self, hass: HomeAssistant, prefix: str, removed: bool
    ) -> None:
        entry = _entry([])
        entry.add_to_hass(hass)
        entity_id = (
            er.async_get(hass)
            .async_get_or_create(
                "number", DOMAIN, f"{prefix}TEST00000001_{RESERVE}", config_entry=entry
            )
            .entity_id
        )

        _async_remove_retired_platform_entities(hass, entry)

        assert (entity_id not in er.async_get(hass).entities) is removed
