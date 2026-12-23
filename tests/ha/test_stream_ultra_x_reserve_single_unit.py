"""Backup Reserve number of a Stream Ultra X (BK61), single or linked BK-only.

The number is offered while the unit reports itself as main on this
connection and no config entry of this Home Assistant holds a STREAM 5000 or
STREAM AC 5000 (`stream_reserve_bk_main`). Other BK units, a Stream Micro and a
Smart Meter are allowed: in a linked BK-only system the app writes the reserve
to the main unit alone and the reporting linked units follow (#865). Beside a STREAM
5000 the same write fell back to 3 % with the reserve off (#561).

Entry shapes follow owner recordings, reduced to what the gate reads: one
Smart Meter plus one Ultra X reporting main (the single unit), the #865
five-unit system (two Ultra X, an Ultra, an AC Pro and a Micro), and an Ultra
X beside a STREAM 5000.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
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
    STREAM_NUMBERS,
)
from custom_components.ecoflow_energy.coordinator import (
    EcoFlowDeviceCoordinator,
    StreamNotMainUnit,
    StreamReserveBlockedByStream5000,
)
from custom_components.ecoflow_energy.ecoflow.energy_stream import (
    build_stream_backup_reserve_payload,
)
from custom_components.ecoflow_energy.ecoflow.parsers.stream_proto import (
    parse_stream_proto_message,
)
from custom_components.ecoflow_energy.ecoflow.proto.decoder import (
    decode_header_message,
)
from custom_components.ecoflow_energy.entity import stream_reserve_bk_main
from custom_components.ecoflow_energy.number import EcoFlowNumber, _get_number_defs
from custom_components.ecoflow_energy.number import async_setup_entry as number_setup

from .conftest import add_entities_collector

ROLE = "linked_system_role"
RESERVE = "backup_reserve"
STREAM = DEVICE_TYPE_STREAM
AC5000 = DEVICE_TYPE_STREAM_AC5000
METER = DEVICE_TYPE_SMART_METER
BLOCKED = "set_command_reserve_blocked_by_stream5000"
NOT_MAIN = "set_command_not_main_unit"

FIXTURE = (
    Path(__file__).parent.parent
    / "fixtures"
    / "stream"
    / "bk61_linked_backup_reserve_865.json"
)

# (serial prefix, device type, reported role or None for "not reported yet")
Unit = tuple[str, str, str | None]

SINGLE = [("BK21", METER, None), ("BK61", STREAM, "main")]

# The #865 system: index 1 is the Ultra X main, index 3 the second Ultra X.
LINKED: list[Unit] = [
    ("BK01", STREAM, None),
    ("BK61", STREAM, "main"),
    ("BK11", STREAM, "secondary"),
    ("BK61", STREAM, "secondary"),
    ("BK31", STREAM, "not_leading"),
]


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


def _reserve_of(created: list[Any], serial: str) -> list[EcoFlowNumber]:
    return [e for e in _reserves(created) if e.unique_id == f"{serial}_{RESERVE}"]


async def _report(
    hass: HomeAssistant, coordinator: EcoFlowDeviceCoordinator, role: str | None
) -> None:
    coordinator.set_device_value(ROLE, role)
    coordinator.async_set_updated_data(dict(coordinator.device_data))
    await hass.async_block_till_done()


def _device(prefix: str, device_type: str, index: int = 9) -> dict[str, Any]:
    return {
        "sn": _serial(prefix, index),
        "name": "Late unit",
        "product_name": "",
        "device_type": device_type,
        "online": 1,
    }


def _joins(hass: HomeAssistant, entry: MockConfigEntry, prefix: str, device_type: str):
    """Register one more device of the entry after the number was created."""
    late = EcoFlowDeviceCoordinator(hass, entry, _device(prefix, device_type))
    hass.data[DOMAIN][entry.entry_id][late.device_sn] = late
    return late


def _joins_other_entry(hass: HomeAssistant, prefix: str, device_type: str):
    """Load a device as a second config entry of the same Home Assistant."""
    other_entry = MockConfigEntry(domain=DOMAIN, entry_id="other_entry", data={})
    late = EcoFlowDeviceCoordinator(hass, other_entry, _device(prefix, device_type))
    hass.data[DOMAIN]["other_entry"] = {late.device_sn: late}
    return late


def _armed(entity: Any, coordinator: EcoFlowDeviceCoordinator) -> AsyncMock:
    """Stub the one send point and the state write; return the send mock."""
    entity.async_write_ha_state = MagicMock()
    send = AsyncMock(return_value=True)
    coordinator.async_send_proto_set_command = send  # type: ignore[method-assign]
    return send


def _assert_reserve_frame(send: AsyncMock, serial: str, field_102: bytes) -> None:
    send.assert_awaited_once()
    assert send.await_args is not None
    payload = send.await_args.args[0]
    headers, _ = decode_header_message(payload)
    assert (int(headers[0]["cmd_func"]), int(headers[0]["cmd_id"])) == (254, 17)
    assert field_102 in bytes.fromhex(headers[0]["pdata"])
    assert serial.encode("ascii") in payload


def _fixture_frames() -> dict[str, bytes]:
    frames = json.loads(FIXTURE.read_text())["frames"]
    return {f["label"]: bytes.fromhex(f["hex"]) for f in frames}


class TestPredicate:
    """Each clause of `stream_reserve_bk_main` fails on its own."""

    async def test_single_unit_reporting_main_passes(self, hass: HomeAssistant) -> None:
        _, coordinators, _ = await _setup(hass, SINGLE)

        assert stream_reserve_bk_main(coordinators[1]) is True

    async def test_linked_bk_only_main_passes(self, hass: HomeAssistant) -> None:
        _, coordinators, _ = await _setup(hass, LINKED)

        assert stream_reserve_bk_main(coordinators[1]) is True

    async def test_clause_one_a_unit_not_reporting_main_fails(
        self, hass: HomeAssistant
    ) -> None:
        _, coordinators, _ = await _setup(hass, LINKED)

        assert stream_reserve_bk_main(coordinators[3]) is False

    @pytest.mark.parametrize("prefix", ["ES21", "ES22"])
    async def test_clause_two_a_stream_5000_fails_a_main_unit(
        self, hass: HomeAssistant, prefix: str
    ) -> None:
        _, coordinators, _ = await _setup(
            hass, [("BK61", STREAM, "main"), (prefix, AC5000, None)]
        )

        assert stream_reserve_bk_main(coordinators[0]) is False

    async def test_a_torn_down_entry_fails(self, hass: HomeAssistant) -> None:
        entry, coordinators, _ = await _setup(hass, SINGLE)
        del hass.data[DOMAIN][entry.entry_id]

        assert stream_reserve_bk_main(coordinators[1]) is False


class TestAdmission:
    async def test_single_unit_reporting_main_gets_the_number(
        self, hass: HomeAssistant
    ) -> None:
        _, _, created = await _setup(hass, SINGLE)

        (entity,) = _reserves(created)
        assert entity.unique_id == f"{_serial('BK61', 2)}_{RESERVE}"
        assert entity.available is True

    async def test_the_865_system_gives_the_ultra_x_main_and_the_ac_pro_one_each(
        self, hass: HomeAssistant
    ) -> None:
        """The second Ultra X waits, the Ultra and the Micro get none."""
        _, _, created = await _setup(hass, LINKED)

        assert {e.unique_id for e in _reserves(created)} == {
            f"{_serial('BK61', 2)}_{RESERVE}",
            f"{_serial('BK31', 5)}_{RESERVE}",
        }
        (main,) = _reserve_of(created, _serial("BK61", 2))
        assert main.available is True

    @pytest.mark.parametrize("role", ["secondary", "main"])
    @pytest.mark.parametrize("prefix", ["ES21", "ES22"])
    async def test_ultra_x_beside_a_stream_5000_gets_none(
        self, hass: HomeAssistant, prefix: str, role: str
    ) -> None:
        units: list[Unit] = [
            ("BK61", STREAM, role),
            (prefix, AC5000, None),
            ("BK02", STREAM, None),
        ]
        _, _, created = await _setup(hass, units)

        assert _reserve_of(created, _serial("BK61", 1)) == []

    async def test_a_stream_5000_in_a_second_entry_withholds_it(
        self, hass: HomeAssistant
    ) -> None:
        hass.data.setdefault(DOMAIN, {})
        _joins_other_entry(hass, "ES21", AC5000)

        _, _, created = await _setup(hass, SINGLE)

        assert _reserves(created) == []

    @pytest.mark.parametrize("role", ["secondary", "slave", "unknown"])
    async def test_a_single_unit_not_reporting_main_gets_none(
        self, hass: HomeAssistant, role: str
    ) -> None:
        _, _, created = await _setup(
            hass, [("BK21", METER, None), ("BK61", STREAM, role)]
        )

        assert _reserves(created) == []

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
    async def test_other_ultra_models_get_none_even_when_main(
        self, hass: HomeAssistant, prefix: str
    ) -> None:
        _, _, created = await _setup(hass, [(prefix, STREAM, "main")])

        assert _reserves(created) == []

    async def test_the_ac_pro_beside_a_stream_5000_keeps_its_number(
        self, hass: HomeAssistant
    ) -> None:
        """Control: the BK31 reserve is a per-unit setting, untouched by the gate."""
        units: list[Unit] = [("BK31", STREAM, "secondary"), ("ES21", AC5000, None)]
        _, coordinators, created = await _setup(hass, units)
        (entity,) = _reserve_of(created, _serial("BK31", 1))
        send = _armed(entity, coordinators[0])

        await entity.async_set_native_value(40.0)

        _assert_reserve_frame(send, coordinators[0].device_sn, b"\xb0\x06\x28")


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


class TestRoleRotation:
    """Main moves BK61 #1 -> BK61 #2 -> BK11 -> BK61 #1 in the #865 system."""

    async def test_each_ultra_x_follows_the_main_role(
        self, hass: HomeAssistant
    ) -> None:
        _, coordinators, created = await _setup(hass, LINKED)
        first_sn, second_sn = _serial("BK61", 2), _serial("BK61", 4)
        first, ultra_x_2, ultra = coordinators[1], coordinators[3], coordinators[2]
        (first_entity,) = _reserve_of(created, first_sn)
        assert _reserve_of(created, second_sn) == []

        # BK61 #2 takes over: #1 stays registered but goes unavailable.
        await _report(hass, first, "secondary")
        await _report(hass, ultra_x_2, "main")
        assert first_entity.available is False
        (second_entity,) = _reserve_of(created, second_sn)
        assert second_entity.available is True

        send = _armed(second_entity, ultra_x_2)
        await second_entity.async_set_native_value(18.0)
        _assert_reserve_frame(send, second_sn, b"\xb0\x06\x12")

        # The Ultra (BK11) takes over: neither Ultra X is usable, BK11 gets none.
        await _report(hass, ultra_x_2, "secondary")
        await _report(hass, ultra, "main")
        assert first_entity.available is False
        assert second_entity.available is False
        assert _reserve_of(created, _serial("BK11", 3)) == []

        # BK61 #1 is main again: its own entity comes back, no duplicate.
        await _report(hass, ultra, "secondary")
        await _report(hass, first, "main")
        assert first_entity.available is True
        assert second_entity.available is False
        assert len(_reserve_of(created, first_sn)) == 1
        assert len(_reserve_of(created, second_sn)) == 1

    async def test_a_former_main_refuses_the_write_as_not_main(
        self, hass: HomeAssistant
    ) -> None:
        _, coordinators, created = await _setup(hass, LINKED)
        (entity,) = _reserve_of(created, _serial("BK61", 2))
        send = _armed(entity, coordinators[1])
        await _report(hass, coordinators[1], "secondary")
        await _report(hass, coordinators[3], "main")
        assert entity.available is False

        with pytest.raises(HomeAssistantError) as err:
            await entity.async_set_native_value(15.0)

        assert err.value.translation_key == NOT_MAIN
        send.assert_not_awaited()

    async def test_the_coordinator_raises_not_main_before_building_a_frame(
        self, hass: HomeAssistant
    ) -> None:
        _, coordinators, _ = await _setup(hass, LINKED)
        send = _armed(MagicMock(), coordinators[3])

        with pytest.raises(StreamNotMainUnit):
            await coordinators[3].async_set_stream_backup_reserve(15)

        send.assert_not_awaited()
        assert "backup_reserve_pct" not in coordinators[3].device_data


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

    async def test_a_registered_number_beside_a_stream_5000_is_unavailable(
        self, hass: HomeAssistant
    ) -> None:
        known = f"{_serial('BK61', 1)}_{RESERVE}"
        _, _, created = await _setup(
            hass,
            [("BK61", STREAM, "main"), ("ES22", AC5000, None)],
            registered=(known,),
        )

        (entity,) = _reserve_of(created, _serial("BK61", 1))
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


class TestCeiling:
    async def test_max_charge_eighty_puts_the_ceiling_at_eighty(
        self, hass: HomeAssistant
    ) -> None:
        _, _, created = await _setup(hass, SINGLE, reported={"max_charge_soc_pct": 80})

        (entity,) = _reserves(created)
        assert entity.native_max_value == 80

    async def test_unreported_charge_limit_keeps_the_declared_maximum(
        self, hass: HomeAssistant
    ) -> None:
        _, _, created = await _setup(hass, SINGLE)

        (entity,) = _reserves(created)
        declared = next(d for d in STREAM_NUMBERS if d.key == RESERVE)
        assert entity.native_max_value == declared.max_value


class TestWrite:
    async def test_single_unit_sends_one_frame_to_its_own_serial(
        self, hass: HomeAssistant
    ) -> None:
        entry, coordinators, created = await _setup(hass, SINGLE)
        (entity,) = _reserves(created)
        send = _armed(entity, coordinators[1])
        # A Smart Meter joining changes nothing.
        _joins(hass, entry, "BK21", METER)

        await entity.async_set_native_value(40.0)

        _assert_reserve_frame(send, coordinators[1].device_sn, b"\xb0\x06\x28")

    async def test_linked_main_sends_one_frame_to_its_own_serial(
        self, hass: HomeAssistant
    ) -> None:
        _, coordinators, created = await _setup(hass, LINKED)
        (entity,) = _reserve_of(created, _serial("BK61", 2))
        send = _armed(entity, coordinators[1])
        others = [c for i, c in enumerate(coordinators) if i != 1]
        other_sends: list[AsyncMock] = []
        for other in others:
            mock_send = AsyncMock(return_value=True)
            other.async_send_proto_set_command = mock_send  # type: ignore[method-assign]
            other_sends.append(mock_send)

        await entity.async_set_native_value(15.0)

        _assert_reserve_frame(send, coordinators[1].device_sn, b"\xb0\x06\x0f")
        for mock_send in other_sends:
            mock_send.assert_not_awaited()

    @pytest.mark.parametrize("prefix", ["BK02", "BK11", "BK31"])
    @pytest.mark.parametrize("second_entry", [False, True])
    async def test_a_late_bk_sibling_does_not_block(
        self, hass: HomeAssistant, prefix: str, second_entry: bool
    ) -> None:
        entry, coordinators, created = await _setup(hass, SINGLE)
        (entity,) = _reserves(created)
        send = _armed(entity, coordinators[1])
        if second_entry:
            _joins_other_entry(hass, prefix, STREAM)
        else:
            _joins(hass, entry, prefix, STREAM)

        assert entity.available is True
        await entity.async_set_native_value(40.0)

        _assert_reserve_frame(send, coordinators[1].device_sn, b"\xb0\x06\x28")


class TestStream5000IsJudgedAgain:
    """An unavailable number can still receive a service call: nothing is sent."""

    @pytest.mark.parametrize("prefix", ["ES21", "ES22"])
    @pytest.mark.parametrize("second_entry", [False, True])
    async def test_a_late_stream_5000_refuses_the_write(
        self, hass: HomeAssistant, prefix: str, second_entry: bool
    ) -> None:
        entry, coordinators, created = await _setup(hass, LINKED)
        (entity,) = _reserve_of(created, _serial("BK61", 2))
        send = _armed(entity, coordinators[1])
        write_state = MagicMock()
        entity.async_write_ha_state = write_state  # type: ignore[method-assign,misc]
        if second_entry:
            _joins_other_entry(hass, prefix, AC5000)
        else:
            _joins(hass, entry, prefix, AC5000)
        assert entity.available is False

        with pytest.raises(HomeAssistantError) as err:
            await entity.async_set_native_value(40.0)

        assert err.value.translation_key == BLOCKED
        send.assert_not_awaited()
        write_state.assert_not_called()

    @pytest.mark.parametrize("second_entry", [False, True])
    async def test_the_coordinator_refuses_before_it_builds_a_frame(
        self, hass: HomeAssistant, second_entry: bool
    ) -> None:
        entry, coordinators, _ = await _setup(hass, SINGLE)
        send = _armed(MagicMock(), coordinators[1])
        if second_entry:
            _joins_other_entry(hass, "ES21", AC5000)
        else:
            _joins(hass, entry, "ES21", AC5000)

        with pytest.raises(StreamReserveBlockedByStream5000):
            await coordinators[1].async_set_stream_backup_reserve(40)

        send.assert_not_awaited()
        assert "backup_reserve_pct" not in coordinators[1].device_data

    async def test_a_torn_down_entry_refuses_the_write(
        self, hass: HomeAssistant
    ) -> None:
        entry, coordinators, _ = await _setup(hass, SINGLE)
        send = _armed(MagicMock(), coordinators[1])
        del hass.data[DOMAIN][entry.entry_id]

        with pytest.raises(StreamReserveBlockedByStream5000):
            await coordinators[1].async_set_stream_backup_reserve(40)

        send.assert_not_awaited()


STREAM_5000_PRODUCTS = [("ES21", "STREAM 5000"), ("ES22", "STREAM AC 5000")]


def _configured_not_loaded(hass: HomeAssistant, prefix: str, product: str) -> None:
    """Add a second entry holding a 5000 that has published no table yet.

    The state of an entry in its first refresh, reloading, or waiting for a
    setup retry: persisted in the config entries, absent from `hass.data`.
    """
    MockConfigEntry(
        domain=DOMAIN,
        entry_id="configured_not_loaded",
        unique_id="configured_not_loaded",
        data={CONF_DEVICES: [{"sn": _serial(prefix, 8), "product_name": product}]},
    ).add_to_hass(hass)


class TestConfiguredButNotLoadedStream5000:
    """A 5000 in a persisted entry without a coordinator table still blocks."""

    @pytest.mark.parametrize(("prefix", "product"), STREAM_5000_PRODUCTS)
    async def test_the_predicate_fails(
        self, hass: HomeAssistant, prefix: str, product: str
    ) -> None:
        _, coordinators, _ = await _setup(hass, SINGLE)
        _configured_not_loaded(hass, prefix, product)

        assert "configured_not_loaded" not in hass.data[DOMAIN]
        assert stream_reserve_bk_main(coordinators[1]) is False

    @pytest.mark.parametrize(("prefix", "product"), STREAM_5000_PRODUCTS)
    async def test_the_number_is_withheld_at_setup(
        self, hass: HomeAssistant, prefix: str, product: str
    ) -> None:
        _configured_not_loaded(hass, prefix, product)

        _, _, created = await _setup(hass, SINGLE)

        assert _reserves(created) == []

    @pytest.mark.parametrize(("prefix", "product"), STREAM_5000_PRODUCTS)
    async def test_an_existing_number_is_unavailable_and_refuses_the_write(
        self, hass: HomeAssistant, prefix: str, product: str
    ) -> None:
        _, coordinators, created = await _setup(hass, SINGLE)
        (entity,) = _reserves(created)
        send = _armed(entity, coordinators[1])
        _configured_not_loaded(hass, prefix, product)

        assert entity.available is False
        with pytest.raises(HomeAssistantError) as err:
            await entity.async_set_native_value(40.0)

        assert err.value.translation_key == BLOCKED
        send.assert_not_awaited()

    @pytest.mark.parametrize(("prefix", "product"), STREAM_5000_PRODUCTS)
    async def test_the_coordinator_refuses_before_it_builds_a_frame(
        self, hass: HomeAssistant, prefix: str, product: str
    ) -> None:
        _, coordinators, _ = await _setup(hass, SINGLE)
        send = _armed(MagicMock(), coordinators[1])
        _configured_not_loaded(hass, prefix, product)

        with pytest.raises(StreamReserveBlockedByStream5000):
            await coordinators[1].async_set_stream_backup_reserve(40)

        send.assert_not_awaited()
        assert "backup_reserve_pct" not in coordinators[1].device_data

    async def test_a_configured_bk_unit_does_not_block(
        self, hass: HomeAssistant
    ) -> None:
        """Control: only a 5000 in the persisted entry blocks."""
        _, coordinators, _ = await _setup(hass, SINGLE)
        _configured_not_loaded(hass, "BK11", "STREAM Ultra")

        assert stream_reserve_bk_main(coordinators[1]) is True


class TestJudgedAgainUnderTheLock:
    """A write queued behind the device lock is judged on the state it finds."""

    async def test_a_shutdown_while_waiting_sends_nothing(
        self, hass: HomeAssistant
    ) -> None:
        _, coordinators, _ = await _setup(hass, SINGLE)
        main = coordinators[1]
        send = _armed(MagicMock(), main)

        async with main._device_config_lock:
            task = hass.async_create_task(main.async_set_stream_backup_reserve(40))
            await asyncio.sleep(0)
            main._shutdown = True

        assert await task is False
        send.assert_not_awaited()
        assert "backup_reserve_pct" not in main.device_data


class TestRecordedLinkedSystem:
    """The #865 recording: the app's writes and the linked units' read-backs."""

    def test_the_app_writes_carry_the_builders_field_102(self) -> None:
        frames = _fixture_frames()
        for value in (15, 18, 13):
            headers, _ = decode_header_message(frames[f"bk61_main_app_write_{value}"])
            assert (int(headers[0]["cmd_func"]), int(headers[0]["cmd_id"])) == (254, 17)
            built, _ = decode_header_message(
                build_stream_backup_reserve_payload(value, _serial("BK61", 1))
            )
            assert bytes.fromhex(built[0]["pdata"]) in bytes.fromhex(
                headers[0]["pdata"]
            )

    def test_field_461_reads_13_15_18_13_across_the_linked_units(self) -> None:
        frames = _fixture_frames()
        labels = [
            "bk31_property_reserve_13",
            "bk31_property_reserve_15",
            "bk61_main_property_reserve_18",
            "bk31_property_reserve_18",
            "bk11_property_reserve_13",
        ]
        values = [
            (parse_stream_proto_message(frames[label]) or {}).get("backup_reserve_pct")
            for label in labels
        ]

        assert values == [13, 15, 18, 18, 13]

    async def test_the_read_back_moves_the_main_units_number(
        self, hass: HomeAssistant
    ) -> None:
        frames = _fixture_frames()
        _, coordinators, created = await _setup(hass, LINKED)
        (entity,) = _reserve_of(created, _serial("BK61", 2))
        main = coordinators[1]

        seen = []
        for label in (
            "bk31_property_reserve_13",
            "bk31_property_reserve_15",
            "bk61_main_property_reserve_18",
            "bk11_property_reserve_13",
        ):
            parsed = parse_stream_proto_message(frames[label]) or {}
            main.set_device_value("backup_reserve_pct", parsed["backup_reserve_pct"])
            main.async_set_updated_data(dict(main.device_data))
            seen.append(entity.native_value)

        assert seen == [13, 15, 18, 13]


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
