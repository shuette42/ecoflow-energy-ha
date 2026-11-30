"""Stream SoC limits routed to the main unit of a linked group (#753).

A Stream Ultra (BK11) or Ultra X (BK61) takes the limits as a system value:
the write goes to the group's main unit, found fresh in the writer's own
config entry by the shared group id (field 984) and the role (field 990). The
Stream AC Pro (BK31) keeps writing to itself, byte for byte as before. No
entity reaches the routed path yet: both rows keep `soc_limits=False`.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import HomeAssistant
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
    stream_number_allowed,
    stream_number_controls,
)
from custom_components.ecoflow_energy.coordinator import EcoFlowDeviceCoordinator
from custom_components.ecoflow_energy.coordinator.set_commands import (
    DeviceValueNotReported,
    StreamMainUnitUnavailable,
)
from custom_components.ecoflow_energy.ecoflow import energy_stream
from custom_components.ecoflow_energy.ecoflow.proto.decoder import (
    decode_header_message,
)

BK11 = "BK11TEST00000001"
BK61 = "BK61TEST00000001"
BK61_B = "BK61TEST00000002"
BK31 = "BK31TEST00000001"
GROUP = 7
LIMITS = {"max_charge_soc_pct": 95, "min_discharge_soc_pct": 20}


def _device(sn: str) -> dict[str, Any]:
    return {
        "sn": sn,
        "name": sn,
        "product_name": "Stream",
        "device_type": DEVICE_TYPE_STREAM,
        "online": 1,
    }


def _entry(hass: HomeAssistant, serials: list[str], mode: str) -> MockConfigEntry:
    data: dict[str, Any] = {
        CONF_MODE: mode,
        CONF_DEVICES: [_device(sn) for sn in serials],
    }
    if mode == MODE_ENHANCED:
        data[CONF_AUTH_METHOD] = AUTH_METHOD_APP
    else:
        data.update(access_key="test_access", secret_key="test_secret")
    entry = MockConfigEntry(domain=DOMAIN, data=data, unique_id=f"soc_{mode}")
    entry.add_to_hass(hass)
    return entry


def _group(
    hass: HomeAssistant,
    units: dict[str, dict[str, Any]],
    mode: str = MODE_ENHANCED,
) -> dict[str, EcoFlowDeviceCoordinator]:
    """One entry holding one coordinator per serial, with the given data."""
    entry = _entry(hass, list(units), mode)
    table: dict[str, EcoFlowDeviceCoordinator] = {}
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = table
    for sn, values in units.items():
        coordinator = EcoFlowDeviceCoordinator(hass, entry, _device(sn))
        coordinator._note_linked_limits(values)
        coordinator._device_data = dict(values)
        coordinator.async_set_updated_data(dict(values))
        coordinator.async_send_proto_set_command = AsyncMock(return_value=True)  # type: ignore[method-assign]
        table[sn] = coordinator
    return table


def _unit(role: str | None, group: int | None = GROUP, **extra: Any) -> dict[str, Any]:
    values: dict[str, Any] = dict(LIMITS)
    if role is not None:
        values["linked_system_role"] = role
    if group is not None:
        values["linked_group_id"] = group
    values.update(extra)
    return values


def _sent(coordinator: EcoFlowDeviceCoordinator) -> AsyncMock:
    assert isinstance(coordinator.async_send_proto_set_command, AsyncMock)
    return coordinator.async_send_proto_set_command


def _pdata_fields(payload: bytes) -> dict[int, int]:
    """Field number -> value of the varint-only ConfigWrite pdata."""
    headers, _ = decode_header_message(payload)
    pdata = bytes.fromhex(headers[0]["pdata"])
    fields: dict[int, int] = {}
    pos = 0

    def varint() -> int:
        nonlocal pos
        result = shift = 0
        while True:
            byte = pdata[pos]
            pos += 1
            result |= (byte & 0x7F) << shift
            shift += 7
            if not byte & 0x80:
                return result

    while pos < len(pdata):
        key = varint()
        assert key & 7 == 0
        fields[key >> 3] = varint()
    return fields


def _nothing_sent(units: dict[str, EcoFlowDeviceCoordinator]) -> None:
    for coordinator in units.values():
        _sent(coordinator).assert_not_called()


async def test_a_secondary_writes_through_the_main(hass: HomeAssistant) -> None:
    units = _group(hass, {BK61: _unit("secondary"), BK11: _unit("main")})

    assert await units[BK61].async_set_stream_soc_limits(charge=90)

    _sent(units[BK61]).assert_not_called()
    send = _sent(units[BK11])
    send.assert_awaited_once()
    payload = send.call_args.args[0]
    assert send.call_args.kwargs["label"] == "stream_soc_limits_main"
    assert BK11.encode() in payload
    assert BK61.encode() not in payload
    fields = _pdata_fields(payload)
    assert set(fields) == {6, 33, 34}
    assert (fields[33], fields[34]) == (90, 20)
    assert units[BK11].data["max_charge_soc_pct"] == 90
    assert units[BK61].data["max_charge_soc_pct"] == 95


async def test_the_untouched_limit_comes_from_the_main(hass: HomeAssistant) -> None:
    units = _group(
        hass,
        {
            BK61: _unit("secondary", max_charge_soc_pct=80, min_discharge_soc_pct=5),
            BK11: _unit("main"),
        },
    )

    assert await units[BK61].async_set_stream_soc_limits(discharge=15)

    fields = _pdata_fields(_sent(units[BK11]).call_args.args[0])
    assert (fields[33], fields[34]) == (95, 15)


async def test_a_main_writes_to_itself_without_a_deadlock(hass: HomeAssistant) -> None:
    units = _group(hass, {BK11: _unit("main"), BK61: _unit("secondary")})

    assert await asyncio.wait_for(
        units[BK11].async_set_stream_soc_limits(discharge=15), 1
    )

    _sent(units[BK61]).assert_not_called()
    fields = _pdata_fields(_sent(units[BK11]).call_args.args[0])
    assert (fields[33], fields[34]) == (95, 15)


@pytest.mark.parametrize(
    "members",
    [
        pytest.param({BK11: _unit("secondary")}, id="no_main"),
        pytest.param({BK11: _unit("main"), BK61_B: _unit("main")}, id="two_mains"),
        pytest.param({BK11: _unit("main", group=GROUP + 1)}, id="main_of_other_group"),
        pytest.param({BK31: _unit("main")}, id="main_is_ac_pro"),
    ],
)
async def test_without_one_eligible_main_nothing_is_sent(
    hass: HomeAssistant, members: dict[str, dict[str, Any]]
) -> None:
    units = _group(hass, {BK61: _unit("secondary"), **members})

    with pytest.raises(StreamMainUnitUnavailable):
        await units[BK61].async_set_stream_soc_limits(charge=90)

    _nothing_sent(units)


@pytest.mark.parametrize(
    "writer",
    [
        pytest.param(_unit(None), id="role_unreported"),
        pytest.param(_unit("secondary", group=None), id="group_unreported"),
        pytest.param(_unit("secondary", group=0), id="group_zero"),
        pytest.param(_unit("secondary", group=True), id="group_bool"),
    ],
)
async def test_an_unreported_writer_identity_is_not_ready(
    hass: HomeAssistant, writer: dict[str, Any]
) -> None:
    units = _group(hass, {BK61: writer, BK11: _unit("main")})

    with pytest.raises(DeviceValueNotReported):
        await units[BK61].async_set_stream_soc_limits(charge=90)

    _nothing_sent(units)


async def test_an_unreported_limit_on_the_main_is_not_ready(
    hass: HomeAssistant,
) -> None:
    main = _unit("main")
    del main["min_discharge_soc_pct"]
    units = _group(hass, {BK61: _unit("secondary"), BK11: main})

    with pytest.raises(DeviceValueNotReported):
        await units[BK61].async_set_stream_soc_limits(charge=90)

    _nothing_sent(units)


async def test_a_main_whose_connection_ended_is_no_target(hass: HomeAssistant) -> None:
    units = _group(hass, {BK61: _unit("secondary"), BK11: _unit("main")})

    assert units[BK11]._drop_connection_bound_values()

    assert units[BK11].data["linked_system_role"] is None
    assert units[BK11].data["linked_group_id"] is None
    with pytest.raises(StreamMainUnitUnavailable):
        await units[BK61].async_set_stream_soc_limits(charge=90)
    _nothing_sent(units)


def _report(coordinator: EcoFlowDeviceCoordinator, **values: Any) -> None:
    """Merge one report the way the frame path does: freshness, then store."""
    coordinator._note_linked_limits(values)
    coordinator._device_data.update(values)
    coordinator.data.update(values)


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(
            lambda units: _report(units[BK61], linked_group_id=GROUP + 1),
            id="writer_moved",
        ),
        pytest.param(
            lambda units: _report(units[BK61_B], **_unit("main")),
            id="second_main",
        ),
        pytest.param(
            lambda units: setattr(units[BK11], "_shutdown", True),
            id="main_shutting_down",
        ),
        pytest.param(
            lambda units: units[BK11]._drop_connection_bound_values(),
            id="main_connection_ended",
        ),
    ],
)
async def test_a_group_that_changes_during_the_lock_wait_is_refused(
    hass: HomeAssistant, change: Any
) -> None:
    """The target is resolved before the lock; it is checked again inside."""
    units = _group(
        hass,
        {BK61: _unit("secondary"), BK11: _unit("main"), BK61_B: _unit("secondary")},
    )
    lock = units[BK11]._device_config_lock
    await lock.acquire()
    write = asyncio.ensure_future(units[BK61].async_set_stream_soc_limits(charge=90))
    await asyncio.sleep(0)
    change(units)
    lock.release()

    with pytest.raises(StreamMainUnitUnavailable):
        await asyncio.wait_for(write, 1)
    _nothing_sent(units)


async def test_a_companion_limit_from_before_the_group_change_is_not_used(
    hass: HomeAssistant,
) -> None:
    """A main that joined this group keeps its old limits until it reports anew."""
    units = _group(
        hass, {BK61: _unit("secondary"), BK11: _unit("main", group=GROUP + 1)}
    )
    _report(units[BK11], linked_group_id=GROUP, linked_system_role="main")

    with pytest.raises(DeviceValueNotReported):
        await units[BK61].async_set_stream_soc_limits(charge=90)
    _nothing_sent(units)

    _report(units[BK11], min_discharge_soc_pct=30)
    assert await units[BK61].async_set_stream_soc_limits(charge=90)
    fields = _pdata_fields(_sent(units[BK11]).call_args.args[0])
    assert (fields[33], fields[34]) == (90, 30)


async def test_a_companion_limit_from_an_ended_connection_is_not_used(
    hass: HomeAssistant,
) -> None:
    units = _group(hass, {BK61: _unit("secondary"), BK11: _unit("main")})
    units[BK11]._drop_connection_bound_values()
    _report(units[BK11], linked_group_id=GROUP, linked_system_role="main")

    with pytest.raises(DeviceValueNotReported):
        await units[BK61].async_set_stream_soc_limits(discharge=15)
    _nothing_sent(units)


async def test_standard_mode_routes_nothing(hass: HomeAssistant) -> None:
    units = _group(
        hass, {BK61: _unit("secondary"), BK11: _unit("main")}, mode=MODE_STANDARD
    )

    assert not await units[BK61].async_set_stream_soc_limits(charge=90)

    _nothing_sent(units)


async def test_an_ac_pro_keeps_writing_to_itself(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A BK31 in a group with a Stream Ultra main still sends its own frame,
    the same bytes the BK31 builder gives for the same values."""
    monkeypatch.setattr(energy_stream.time, "time", lambda: 1_723_456_789)
    units = _group(
        hass,
        {
            BK31: _unit("secondary", backup_reserve_pct=23),
            BK11: _unit("main"),
        },
    )

    assert await units[BK31].async_set_stream_soc_limits(charge=90)

    _sent(units[BK11]).assert_not_called()
    send = _sent(units[BK31])
    assert send.call_args.kwargs["label"] == "stream_soc_limits"
    assert send.call_args.args[0] == energy_stream.build_stream_soc_limits_payload(
        90, 20, 23, BK31, timestamp=1_723_456_789
    )


def test_no_entity_reaches_the_routed_write_yet() -> None:
    for serial in (BK11, BK61):
        row = stream_number_controls(serial)
        assert row is not None
        assert row.soc_target == "main"
        assert not row.soc_limits
        for key in ("stream_charge_limit", "stream_discharge_limit"):
            assert not stream_number_allowed(serial, key)
    bk31 = stream_number_controls(BK31)
    assert bk31 is not None
    assert bk31.soc_target == "self"


def test_a_missing_main_is_reported_as_a_rejected_value() -> None:
    """The number maps every ValueError to `raise_set_rejected`."""
    assert issubclass(StreamMainUnitUnavailable, ValueError)
