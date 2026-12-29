"""HA tests for HR61 OCEAN Smart Electrical Panel 40 circuit switches (#814)."""

from __future__ import annotations

import asyncio
import time
from functools import partial
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.restore_state import RestoreEntity
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ecoflow_energy.binary_sensor import (
    async_setup_entry as binary_setup,
)
from custom_components.ecoflow_energy.const import (
    AUTH_METHOD_APP,
    CONF_AUTH_METHOD,
    CONF_DEVICES,
    CONF_EMAIL,
    CONF_MODE,
    CONF_PASSWORD,
    CONF_USER_ID,
    DEVICE_TYPE_SMART_PANEL_40,
    DOMAIN,
    MODE_ENHANCED,
)
from custom_components.ecoflow_energy.coordinator import EcoFlowDeviceCoordinator
from custom_components.ecoflow_energy.coordinator import (
    set_commands as set_commands_mod,
)
from custom_components.ecoflow_energy.ecoflow.parsers.smart_panel_40_proto import (
    PANEL_EXCLUDED_CIRCUITS_KEY,
)
from custom_components.ecoflow_energy.ecoflow.proto.decoder import decode_header_message
from custom_components.ecoflow_energy.ecoflow.proto_encoding import (
    encode_field_bytes,
    encode_field_varint,
    encode_varint,
)
from custom_components.ecoflow_energy.ecoflow.smart_panel_40_commands import (
    CMD_FUNC_PROPERTY,
    CMD_ID_CONFIG_WRITE,
    CMD_ID_CONFIG_WRITE_ACK,
    DEST_PANEL,
    SRC_APP,
)
from custom_components.ecoflow_energy.switch import (
    EcoFlowSmartPanelCircuitSwitch,
)
from custom_components.ecoflow_energy.switch import (
    async_setup_entry as switch_setup,
)

from .conftest import add_entities_collector

HR61_SN_1 = "HR61TEST00000001"
HR61_SN_2 = "HR61TEST00000002"
HR62_SN = "HR62TEST00000001"


def _device(sn: str, name: str = "Smart Panel 40") -> dict[str, Any]:
    return {
        "sn": sn,
        "name": name,
        "product_name": "",
        "device_type": DEVICE_TYPE_SMART_PANEL_40,
        "online": 1,
    }


def _entry(devices: list[dict[str, Any]]) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        title="EcoFlow Energy",
        data={
            CONF_AUTH_METHOD: AUTH_METHOD_APP,
            CONF_MODE: MODE_ENHANCED,
            CONF_EMAIL: "test@example.com",
            CONF_PASSWORD: "test_password",
            CONF_USER_ID: "user123",
            CONF_DEVICES: devices,
        },
        unique_id="test@example.com",
    )


def _mock_mqtt(connected: bool = True, send_ok: bool = True) -> MagicMock:
    client = MagicMock()
    client.is_connected.return_value = connected
    client.send_proto_set.return_value = send_ok
    client.send_get_all.return_value = True
    client.send_latest_quotas.return_value = True
    client.last_get_all_at = 0.0
    return client


def _load_ch_sta_field(circuit: int) -> int:
    return 793 + circuit if circuit <= 12 else 907 + circuit


def _load_ch_sta(
    circuit: int,
    *,
    load_sta: int | None = 1,
    name: str = "Load",
    link_mark: int | None = None,
    link_ch: int | None = None,
) -> bytes:
    body = bytearray()
    if load_sta is not None:
        body.extend(encode_field_varint(1, load_sta))
    if link_mark is not None or link_ch is not None:
        split = bytearray()
        if link_mark is not None:
            split.extend(encode_field_varint(1, link_mark))
        if link_ch is not None:
            split.extend(encode_field_varint(2, link_ch))
        body.extend(encode_field_bytes(2, bytes(split)))
    if name:
        body.extend(encode_field_bytes(5, name.encode("utf-8")))
    return encode_field_bytes(_load_ch_sta_field(circuit), bytes(body))


def _access_dev(field_num: int, dev_type: int, channels: tuple[int, ...]) -> bytes:
    body = bytearray()
    if dev_type:
        body.extend(encode_field_varint(1, dev_type))
    if channels:
        packed = b"".join(encode_varint(ch) for ch in channels)
        body.extend(encode_field_bytes(4, packed))
    return encode_field_bytes(field_num, bytes(body))


def _wrap_254_21(pdata: bytes) -> bytes:
    header = (
        encode_field_bytes(1, pdata)
        + encode_field_varint(8, CMD_FUNC_PROPERTY)
        + encode_field_varint(9, 21)
        + encode_field_varint(10, len(pdata))
    )
    return encode_field_bytes(1, header)


def _build_ack(seq: int, action_id: int, config_ok: int = 1) -> bytes:
    pdata = encode_field_varint(1, action_id) + encode_field_varint(2, config_ok)
    header = (
        encode_field_bytes(1, pdata)
        + encode_field_varint(2, DEST_PANEL)
        + encode_field_varint(3, SRC_APP)
        + encode_field_varint(8, CMD_FUNC_PROPERTY)
        + encode_field_varint(9, CMD_ID_CONFIG_WRITE_ACK)
        + encode_field_varint(10, len(pdata))
        + encode_field_varint(11, 1)
        + encode_field_varint(12, 1)
        + encode_field_varint(14, seq)
    )
    return encode_field_bytes(1, header)


def _feed_property(
    coordinator: EcoFlowDeviceCoordinator, pdata: bytes, *, full_state: bool
) -> None:
    sn = coordinator.device_sn
    topic = (
        f"/app/user123/{sn}/thing/property/get_reply"
        if full_state
        else f"/app/device/property/{sn}"
    )
    parsed = coordinator._parse_message(topic, _wrap_254_21(pdata))
    assert parsed is not None
    coordinator._apply_data(parsed)


def _feed_ack(
    coordinator: EcoFlowDeviceCoordinator, seq: int, action_id: int, config_ok: int = 1
) -> None:
    topic = f"/app/user123/{coordinator.device_sn}/thing/property/set_reply"
    coordinator._on_mqtt_message(topic, _build_ack(seq, action_id, config_ok))


def _sample_panel_full_pdata(*, include_ocean_pro: bool = True) -> bytes:
    """Build a realistic HR61 get_reply payload covering all 40 circuits."""
    special: dict[int, bytes] = {
        2: _load_ch_sta(2, load_sta=1, name="SPD"),
        5: _load_ch_sta(5, load_sta=1, name="Master Lighting"),
        6: _load_ch_sta(6, load_sta=0, name="Office"),
        # Packed multi-pole (>40): must be excluded.
        10: _load_ch_sta(10, load_sta=1, name="Three Pole", link_mark=1, link_ch=771),
        # Asymmetric half-link (12 points to 14, 14 has no link): both excluded.
        12: _load_ch_sta(12, load_sta=1, name="Half Link", link_mark=1, link_ch=14),
        14: _load_ch_sta(14, load_sta=1, name="Half Link"),
        30: _load_ch_sta(30, load_sta=1, name="Pool Pump", link_mark=1, link_ch=32),
        32: _load_ch_sta(32, load_sta=1, name="Pool Pump", link_mark=1, link_ch=30),
        37: _load_ch_sta(37, load_sta=1, name="OCEAN Pro", link_mark=1, link_ch=39),
        39: _load_ch_sta(39, load_sta=1, name="OCEAN Pro", link_mark=1, link_ch=37),
    }
    parts = [encode_field_varint(1223, 0b11111)]
    for ch in range(1, 41):
        parts.append(special.get(ch, _load_ch_sta(ch, load_sta=1, name=f"Circuit{ch}")))
    if include_ocean_pro:
        parts.append(_access_dev(807, dev_type=5, channels=(37, 39)))
        parts.append(_access_dev(808, dev_type=6, channels=(2,)))
    return b"".join(parts)


async def _setup_switches(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    coordinators: dict[str, EcoFlowDeviceCoordinator],
) -> list[EcoFlowSmartPanelCircuitSwitch]:
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinators
    entities: list[Any] = []
    await switch_setup(hass, entry, add_entities_collector(entities))
    return entities


def _by_circuit(
    entities: list[EcoFlowSmartPanelCircuitSwitch],
) -> dict[int, EcoFlowSmartPanelCircuitSwitch]:
    return {e._circuit: e for e in entities}


async def test_incremental_push_before_get_reply_creates_zero_switches(
    hass: HomeAssistant,
) -> None:
    dev = _device(HR61_SN_1)
    entry = _entry([dev])
    entry.add_to_hass(hass)
    coord = EcoFlowDeviceCoordinator(hass, entry, dev)
    switches = await _setup_switches(hass, entry, {HR61_SN_1: coord})

    # Incremental property push carrying ch 5 and ch 37/39 without get_reply.
    inc_pdata = (
        encode_field_varint(1223, 0b11111)
        + _load_ch_sta(5, load_sta=1, name="Master Lighting")
        + _load_ch_sta(37, load_sta=1, name="OCEAN Pro", link_mark=1, link_ch=39)
        + _load_ch_sta(39, load_sta=1, name="OCEAN Pro", link_mark=1, link_ch=37)
    )
    _feed_property(coord, inc_pdata, full_state=False)
    assert switches == []


async def test_get_reply_discovery_and_incremental_exclusion_latch(
    hass: HomeAssistant,
) -> None:
    dev = _device(HR61_SN_1)
    entry = _entry([dev])
    entry.add_to_hass(hass)
    coord = EcoFlowDeviceCoordinator(hass, entry, dev)
    switches = await _setup_switches(hass, entry, {HR61_SN_1: coord})

    _feed_property(
        coord, _sample_panel_full_pdata(include_ocean_pro=True), full_state=True
    )
    by_ch = _by_circuit(switches)

    # Controllable 1-pole (5, 6) and primary 2-pole (30) get switches;
    # excluded circuits never get switches.
    assert {5, 6, 30}.issubset(by_ch)
    assert 2 not in by_ch  # SPD equipment
    assert 32 not in by_ch  # secondary leg
    assert 37 not in by_ch and 39 not in by_ch  # OCEAN Pro equipment
    assert 10 not in by_ch  # >2-pole
    assert 12 not in by_ch and 14 not in by_ch  # asymmetric half-link

    sw5 = by_ch[5]
    sw30 = by_ch[30]
    assert not isinstance(sw5, RestoreEntity)
    assert sw5.device_class is None
    assert sw5.entity_category is None
    assert sw5.entity_registry_enabled_default is True
    assert sw5.icon is None
    assert sw5._attr_translation_key == "circuit_switch"
    assert sw5._attr_translation_placeholders == {"label": "5 Master Lighting"}
    assert sw5.extra_state_attributes == {"circuits": [5], "poles": 1}
    assert sw5.is_on is True
    assert sw5.available is True

    assert sw30._attr_translation_placeholders == {"label": "30 Pool Pump"}
    assert sw30.extra_state_attributes == {"circuits": [30, 32], "poles": 2}
    assert sw30.is_on is True

    # Incremental push omitting f1223 and f807 keeps [2, 37, 39] excluded.
    _feed_property(
        coord,
        _load_ch_sta(37, load_sta=1, name="OCEAN Pro", link_mark=1, link_ch=39),
        full_state=False,
    )
    assert {2, 32, 37, 39, 10, 12, 14}.isdisjoint(_by_circuit(switches))

    # Subsequent get_reply dropping f807/f808 updates exclusions cleanly.
    _feed_property(
        coord,
        _sample_panel_full_pdata(include_ocean_pro=False),
        full_state=True,
    )
    assert {2, 5, 6, 30, 37}.issubset(_by_circuit(switches))
    assert 39 not in _by_circuit(switches)  # secondary leg of 37/39 pair


async def test_partial_get_reply_without_module_mask_never_wipes_exclusions(
    hass: HomeAssistant,
) -> None:
    """Partial get_reply omitting f1223 must keep equipment circuits excluded."""
    dev = _device(HR61_SN_1)
    entry = _entry([dev])
    entry.add_to_hass(hass)
    coord = EcoFlowDeviceCoordinator(hass, entry, dev)
    switches = await _setup_switches(hass, entry, {HR61_SN_1: coord})

    _feed_property(
        coord, _sample_panel_full_pdata(include_ocean_pro=True), full_state=True
    )
    assert {2, 37, 39}.isdisjoint(_by_circuit(switches))

    # Partial get_reply without f1223 and without f807/f808, followed by an
    # incremental push carrying f1223=31 without equipment slots.
    _feed_property(
        coord,
        _load_ch_sta(37, load_sta=1, name="OCEAN Pro", link_mark=1, link_ch=39),
        full_state=True,
    )
    _feed_property(
        coord,
        encode_field_varint(1223, 0b11111)
        + _load_ch_sta(2, load_sta=1, name="SPD")
        + _load_ch_sta(37, load_sta=1, name="OCEAN Pro", link_mark=1, link_ch=39),
        full_state=False,
    )
    assert {2, 37, 39}.isdisjoint(_by_circuit(switches))
    assert coord.device_data[PANEL_EXCLUDED_CIRCUITS_KEY] == [2, 37, 39]


async def test_partial_access_dev_mask_only_reply_and_corrupt_invalidation(
    hass: HomeAssistant,
) -> None:
    """Cover startup partial reply, link preservation, and corrupt invalidation."""
    dev = _device(HR61_SN_1)
    entry = _entry([dev])
    entry.add_to_hass(hass)
    coord = EcoFlowDeviceCoordinator(hass, entry, dev)
    switches = await _setup_switches(hass, entry, {HR61_SN_1: coord})

    # 0a. At startup with an empty cache, a get_reply carrying only f1223=0
    # MUST NOT mark controllability fresh, and a subsequent incremental push
    # with f1223=31 + circuit 2 MUST NOT expose the SPD breaker.
    _feed_property(coord, encode_field_varint(1223, 0), full_state=True)
    assert switches == []
    assert coord._hr61_controllability_fresh is False
    _feed_property(
        coord,
        encode_field_varint(1223, 0b11111) + _load_ch_sta(2, load_sta=1, name="SPD"),
        full_state=False,
    )
    assert switches == []
    assert coord._hr61_controllability_fresh is False

    # 0b. At startup with an empty cache, a partial get_reply carrying f1223=31
    # and only circuit 2 (omitting remaining module circuits & f808) MUST NOT
    # mark the panel fresh or expose circuit 2.
    _feed_property(
        coord,
        encode_field_varint(1223, 0b11111) + _load_ch_sta(2, load_sta=1, name="SPD"),
        full_state=True,
    )
    assert switches == []
    assert coord._hr61_controllability_fresh is False

    # Now feed a complete 40-circuit snapshot.
    _feed_property(
        coord, _sample_panel_full_pdata(include_ocean_pro=True), full_state=True
    )
    assert {5, 6, 30}.issubset(_by_circuit(switches))
    assert {2, 37, 39}.isdisjoint(_by_circuit(switches))

    # 1. Incremental push with f807 carrying only dev_type=5 (no channels) must
    # NOT clear slot 1 exclusions [37, 39].
    _feed_property(
        coord,
        encode_field_bytes(807, encode_field_varint(1, 5)),
        full_state=False,
    )
    assert {2, 37, 39}.isdisjoint(_by_circuit(switches))
    assert coord.device_data[PANEL_EXCLUDED_CIRCUITS_KEY] == [2, 37, 39]

    # 2. Partial get_reply carrying f1223=31 with only ch 30/32 (no splitphase)
    # must NOT wipe exclusions OR clear cached pair links 30<->32.
    _feed_property(coord, encode_field_varint(1223, 0b11111), full_state=True)
    _feed_property(
        coord,
        encode_field_varint(1223, 0b11111)
        + _load_ch_sta(30, load_sta=1, name="Pool Pump")
        + _load_ch_sta(32, load_sta=1, name="Pool Pump"),
        full_state=True,
    )
    assert {2, 37, 39}.isdisjoint(_by_circuit(switches))
    assert coord.device_data[PANEL_EXCLUDED_CIRCUITS_KEY] == [2, 37, 39]
    assert coord.device_data["circuit_30_link"] == 32
    assert coord.device_data["circuit_32_link"] == 30
    assert _by_circuit(switches)[30].extra_state_attributes == {
        "circuits": [30, 32],
        "poles": 2,
    }

    # 3. Partial get_reply without f1223 omitting splitphase must NOT clear a
    # one-way half-link (ch 12 -> 14) to expose ch 12 as single-pole.
    _feed_property(
        coord,
        _load_ch_sta(12, load_sta=1, name="Half Link"),
        full_state=True,
    )
    assert 12 not in _by_circuit(switches)

    # 4. Corrupt AccessDevInfo (truncated varint OR fixed32 field 4) after a
    # valid snapshot invalidates controllability immediately AND applies f1223=0.
    corrupt_807 = encode_field_bytes(
        807, encode_field_varint(1, 5) + encode_field_bytes(4, b"\x80")
    )
    _feed_property(
        coord,
        encode_field_varint(1223, 0) + corrupt_807,
        full_state=False,
    )
    assert _by_circuit(switches)[5].available is False
    assert coord.device_data["_panel_module_mask"] == 0
    assert coord._hr61_controllability_fresh is False

    # A subsequent clean full snapshot restores availability cleanly.
    _feed_property(
        coord, _sample_panel_full_pdata(include_ocean_pro=True), full_state=True
    )
    assert _by_circuit(switches)[5].available is True
    assert {2, 37, 39}.isdisjoint(_by_circuit(switches))

    # Fixed32 wire type on field 4 of f807 inside a full 40-circuit get_reply
    # must invalidate controllability rather than clearing slot 1 to empty.
    bad_wt_807 = encode_field_bytes(
        807, encode_field_varint(1, 5) + b"\x25\x00\x00\x14\x42"
    )
    _feed_property(
        coord,
        _sample_panel_full_pdata(include_ocean_pro=False) + bad_wt_807,
        full_state=True,
    )
    assert _by_circuit(switches)[5].available is False
    assert 37 not in _by_circuit(switches)
    assert coord._hr61_controllability_fresh is False


async def test_uninstalled_module_excludes_circuits_and_hides_on_loss(
    hass: HomeAssistant,
) -> None:
    dev = _device(HR61_SN_1)
    entry = _entry([dev])
    entry.add_to_hass(hass)
    coord = EcoFlowDeviceCoordinator(hass, entry, dev)
    switches = await _setup_switches(hass, entry, {HR61_SN_1: coord})

    # Only module 0 (circuits 1..8) installed; all 8 module-0 circuits reported.
    pdata = (
        encode_field_varint(1223, 0b00001)
        + b"".join(
            _load_ch_sta(
                ch,
                load_sta=1,
                name="Master Lighting" if ch == 5 else f"Circuit{ch}",
            )
            for ch in range(1, 9)
        )
        + _load_ch_sta(30, load_sta=1, name="Pool Pump", link_mark=1, link_ch=32)
        + _load_ch_sta(32, load_sta=1, name="Pool Pump", link_mark=1, link_ch=30)
    )
    _feed_property(coord, pdata, full_state=True)
    by_ch = _by_circuit(switches)
    assert set(by_ch) == set(range(1, 9))
    assert 30 not in by_ch and 32 not in by_ch
    assert by_ch[5].available is True

    # If module 0 drops out, switch becomes unavailable (not deleted) and refuses write.
    coord._mqtt_client = _mock_mqtt()
    _feed_property(
        coord,
        encode_field_varint(1223, 0)
        + _load_ch_sta(5, load_sta=1, name="Master Lighting"),
        full_state=True,
    )
    assert by_ch[5].available is False
    with pytest.raises(HomeAssistantError) as exc_info:
        await coord.async_set_hr61_circuit(5, False)
    assert exc_info.value.translation_key == "smart_panel_40_circuit_not_controllable"


async def test_hr62_stays_read_only_with_backup_load_sta_fix(
    hass: HomeAssistant,
) -> None:
    dev = _device(HR62_SN, "OCEAN Smart Panel")
    entry = _entry([dev])
    entry.add_to_hass(hass)
    coord = EcoFlowDeviceCoordinator(hass, entry, dev)
    coord._mqtt_client = _mock_mqtt()

    switches = await _setup_switches(hass, entry, {HR62_SN: coord})
    binaries: list[Any] = []
    await binary_setup(hass, entry, add_entities_collector(binaries))

    # load_sta=2 (POWER_ON_BACK) reports True on binary sensor; zero switches created.
    pdata = encode_field_varint(1223, 0b00001) + b"".join(
        _load_ch_sta(
            ch,
            load_sta=2 if ch == 5 else 1,
            name="Backup Load" if ch == 5 else f"Circuit{ch}",
        )
        for ch in range(1, 9)
    )
    _feed_property(coord, pdata, full_state=True)
    assert switches == []
    ch5_bin = next(e for e in binaries if e._definition.key == "circuit_5_on")
    assert ch5_bin.is_on is True

    with pytest.raises(HomeAssistantError) as exc_info:
        await coord.async_set_hr61_circuit(5, False)
    assert exc_info.value.translation_key == "smart_panel_40_not_supported"


async def test_two_hr61_panels_in_one_entry_stay_isolated(hass: HomeAssistant) -> None:
    dev1 = _device(HR61_SN_1, "Panel 1")
    dev2 = _device(HR61_SN_2, "Panel 2")
    entry = _entry([dev1, dev2])
    entry.add_to_hass(hass)
    coord1 = EcoFlowDeviceCoordinator(hass, entry, dev1)
    coord2 = EcoFlowDeviceCoordinator(hass, entry, dev2)

    switches = await _setup_switches(
        hass, entry, {HR61_SN_1: coord1, HR61_SN_2: coord2}
    )

    _feed_property(
        coord1, _sample_panel_full_pdata(include_ocean_pro=True), full_state=True
    )
    _feed_property(
        coord2, _sample_panel_full_pdata(include_ocean_pro=False), full_state=True
    )

    p1 = {s._circuit for s in switches if s.coordinator is coord1}
    p2 = {s._circuit for s in switches if s.coordinator is coord2}
    assert {5, 6, 30}.issubset(p1)
    assert {2, 37, 39}.isdisjoint(p1)
    assert p2 - p1 == {2, 37}
    assert 39 not in p2


async def test_happy_path_single_pole_and_split_two_pole_write_with_backup_readback(
    hass: HomeAssistant,
) -> None:
    dev = _device(HR61_SN_1)
    entry = _entry([dev])
    entry.add_to_hass(hass)
    coord = EcoFlowDeviceCoordinator(hass, entry, dev)
    sent_payloads: list[bytes] = []

    def _capture_send(payload: bytes, wait: bool = True) -> bool:
        sent_payloads.append(payload)
        return True

    mqtt = _mock_mqtt()
    mqtt.send_proto_set.side_effect = _capture_send
    coord._mqtt_client = mqtt
    switches = await _setup_switches(hass, entry, {HR61_SN_1: coord})
    _feed_property(coord, _sample_panel_full_pdata(), full_state=True)
    by_ch = _by_circuit(switches)

    # 1. Single-pole ch 5 OFF: verify no optimistic flicker before panel confirms.
    task = hass.async_create_task(by_ch[5].async_turn_off())
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert len(sent_payloads) == 1
    assert by_ch[5].is_on is True  # still True until panel reports False!

    headers, _ = decode_header_message(sent_payloads[0])
    assert headers[0]["cmd_func"] == CMD_FUNC_PROPERTY
    assert headers[0]["cmd_id"] == CMD_ID_CONFIG_WRITE
    assert bytes.fromhex(headers[0]["pdata"]) == bytes.fromhex("ba18020802")
    seq_1 = headers[0]["seq"]

    # Wrong seq ack must be ignored.
    _feed_ack(coord, seq_1 + 999, 391, config_ok=1)
    await asyncio.sleep(0)
    assert not task.done()

    # Matching seq ack alone does not complete without 254/21 read-back.
    _feed_ack(coord, seq_1, 391, config_ok=1)
    await asyncio.sleep(0)
    assert not task.done()

    # Read-back settles the write.
    _feed_property(
        coord, _load_ch_sta(5, load_sta=0, name="Master Lighting"), full_state=False
    )
    await task
    assert by_ch[5].is_on is False

    # 2. Two-pole 30+32 OFF with split read-back across two pushes, then ON
    # via backup power (load_sta=2).
    task_2p = hass.async_create_task(by_ch[30].async_turn_off())
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert len(sent_payloads) == 2
    headers2, _ = decode_header_message(sent_payloads[1])
    assert bytes.fromhex(headers2[0]["pdata"]) == bytes.fromhex("821a020802921a020802")
    seq_2 = headers2[0]["seq"]

    _feed_ack(coord, seq_2, 418, config_ok=1)
    await asyncio.sleep(0)
    # First leg only -> still waiting AND switch reads unknown on leg disagreement.
    _feed_property(
        coord,
        _load_ch_sta(30, load_sta=0, name="Pool Pump", link_mark=1, link_ch=32),
        full_state=False,
    )
    await asyncio.sleep(0)
    assert not task_2p.done()
    assert by_ch[30].is_on is None  # leg disagreement -> unknown

    # Second leg confirms -> settles!
    _feed_property(
        coord,
        _load_ch_sta(32, load_sta=0, name="Pool Pump", link_mark=1, link_ch=30),
        full_state=False,
    )
    await task_2p
    assert by_ch[30].is_on is False

    # Turn back ON confirmed by backup power (load_sta=2).
    task_on = hass.async_create_task(by_ch[30].async_turn_on())
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    headers3, _ = decode_header_message(sent_payloads[2])
    assert bytes.fromhex(headers3[0]["pdata"]) == bytes.fromhex("821a020801921a020801")
    _feed_ack(coord, headers3[0]["seq"], 418, config_ok=1)
    _feed_property(
        coord,
        _load_ch_sta(30, load_sta=2, name="Pool Pump", link_mark=1, link_ch=32)
        + _load_ch_sta(32, load_sta=2, name="Pool Pump", link_mark=1, link_ch=30),
        full_state=False,
    )
    await task_on
    assert by_ch[30].is_on is True


async def test_write_failure_paths_offline_not_delivered_rejected_and_timeout(
    hass: HomeAssistant,
) -> None:
    dev = _device(HR61_SN_1)
    entry = _entry([dev])
    entry.add_to_hass(hass)
    coord = EcoFlowDeviceCoordinator(hass, entry, dev)
    switches = await _setup_switches(hass, entry, {HR61_SN_1: coord})
    _feed_property(coord, _sample_panel_full_pdata(), full_state=True)
    sw5 = _by_circuit(switches)[5]

    # Offline.
    coord._mqtt_client = _mock_mqtt(connected=False)
    with pytest.raises(HomeAssistantError) as exc_offline:
        await sw5.async_turn_off()
    assert exc_offline.value.translation_key == "smart_panel_40_offline"

    # Publish not delivered.
    coord._mqtt_client = _mock_mqtt(connected=True, send_ok=False)
    with pytest.raises(HomeAssistantError) as exc_deliv:
        await sw5.async_turn_off()
    assert exc_deliv.value.translation_key == "smart_panel_40_write_not_delivered"

    # Rejected by panel (254/18 config_ok=0) fails fast.
    sent: list[bytes] = []

    def _record_send(payload: bytes, wait: bool = True) -> bool:
        sent.append(payload)
        return True

    mqtt = _mock_mqtt(connected=True, send_ok=True)
    mqtt.send_proto_set.side_effect = _record_send
    coord._mqtt_client = mqtt
    rej_task = hass.async_create_task(sw5.async_turn_off())
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    seq = decode_header_message(sent[-1])[0][0]["seq"]
    _feed_ack(coord, seq, 391, config_ok=0)
    with pytest.raises(HomeAssistantError) as exc_rej:
        await rej_task
    assert exc_rej.value.translation_key == "smart_panel_40_write_rejected"
    assert sw5.is_on is True

    # Unrelated-field negative ack and missing-action_id positive ack are both
    # ignored; only an ack whose action_id is in written_fields settles the write.
    sent_ack: list[bytes] = []

    def _record_ack_send(payload: bytes, wait: bool = True) -> bool:
        sent_ack.append(payload)
        return True

    mqtt = _mock_mqtt(connected=True, send_ok=True)
    mqtt.send_proto_set.side_effect = _record_ack_send
    coord._mqtt_client = mqtt
    ack_task = hass.async_create_task(sw5.async_turn_off())
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    seq_ack = decode_header_message(sent_ack[-1])[0][0]["seq"]
    # Negative ack for unrelated field 416 must NOT reject circuit 5 (391).
    _feed_ack(coord, seq_ack, 416, config_ok=0)
    await asyncio.sleep(0)
    assert not ack_task.done()
    # Positive ack with no action_id (pdata only f2=1) must NOT confirm write.
    no_action_pdata = encode_field_varint(2, 1)
    no_action_hdr = (
        encode_field_bytes(1, no_action_pdata)
        + encode_field_varint(2, DEST_PANEL)
        + encode_field_varint(3, SRC_APP)
        + encode_field_varint(8, CMD_FUNC_PROPERTY)
        + encode_field_varint(9, CMD_ID_CONFIG_WRITE_ACK)
        + encode_field_varint(10, len(no_action_pdata))
        + encode_field_varint(11, 1)
        + encode_field_varint(12, 1)
        + encode_field_varint(14, seq_ack)
    )
    coord._on_mqtt_message(
        f"/app/user123/{coord.device_sn}/thing/property/set_reply",
        encode_field_bytes(1, no_action_hdr),
    )
    _feed_property(
        coord, _load_ch_sta(5, load_sta=0, name="Master Lighting"), full_state=False
    )
    await asyncio.sleep(0)
    assert not ack_task.done()
    # Matching field 391 positive ack now confirms cleanly.
    _feed_ack(coord, seq_ack, 391, config_ok=1)
    await ack_task
    assert sw5.is_on is False
    # Restore ch 5 ON for timeout check below.
    _feed_property(
        coord, _load_ch_sta(5, load_sta=1, name="Master Lighting"), full_state=False
    )

    # Timeout keeps panel state and raises smart_panel_40_write_not_confirmed.
    with (
        patch.object(set_commands_mod, "HR61_READBACK_FALLBACK_S", 0.02),
        patch.object(set_commands_mod, "HR61_CIRCUIT_WRITE_WINDOW_S", 0.05),
    ):
        with pytest.raises(HomeAssistantError) as exc_timeout:
            await sw5.async_turn_off()
        assert exc_timeout.value.translation_key == "smart_panel_40_write_not_confirmed"
    assert sw5.is_on is True
    assert mqtt.send_get_all.call_count >= 1


async def test_idempotent_write_recovers_via_readback_fallback_get_all(
    hass: HomeAssistant,
) -> None:
    dev = _device(HR61_SN_1)
    entry = _entry([dev])
    entry.add_to_hass(hass)
    coord = EcoFlowDeviceCoordinator(hass, entry, dev)
    sent: list[bytes] = []

    def _record_send(payload: bytes, wait: bool = True) -> bool:
        sent.append(payload)
        return True

    mqtt = _mock_mqtt()
    mqtt.send_proto_set.side_effect = _record_send

    def _on_get_all() -> bool:
        # Panel responds with full state confirming circuit 5 is already ON.
        hass.loop.call_soon_threadsafe(
            partial(
                _feed_property,
                coord,
                _sample_panel_full_pdata(),
                full_state=True,
            )
        )
        return True

    mqtt.send_get_all.side_effect = _on_get_all
    coord._mqtt_client = mqtt
    _feed_property(coord, _sample_panel_full_pdata(), full_state=True)

    with (
        patch.object(set_commands_mod, "HR61_READBACK_FALLBACK_S", 0.02),
        patch.object(set_commands_mod, "HR61_CIRCUIT_WRITE_WINDOW_S", 0.5),
    ):
        task = hass.async_create_task(coord.async_set_hr61_circuit(5, True))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        seq = decode_header_message(sent[0])[0][0]["seq"]
        _feed_ack(coord, seq, 391, config_ok=1)
        # No QoS-0 push arrives; +fallback triggers send_get_all() and confirms!
        await task
    assert mqtt.send_get_all.call_count == 1


async def test_concurrent_scene_writes_serialize_fifo_under_device_config_lock(
    hass: HomeAssistant,
) -> None:
    dev = _device(HR61_SN_1)
    entry = _entry([dev])
    entry.add_to_hass(hass)
    coord = EcoFlowDeviceCoordinator(hass, entry, dev)
    active_count = 0
    max_active = 0
    order: list[int] = []

    def _send(payload: bytes, wait: bool = True) -> bool:
        nonlocal active_count, max_active
        active_count += 1
        max_active = max(max_active, active_count)
        headers, _ = decode_header_message(payload)
        seq = headers[0]["seq"]
        pdata_hex = headers[0]["pdata"]
        if pdata_hex == "ba18020802":
            ch = 5
            ack_field = 391
            readback = _load_ch_sta(5, load_sta=0, name="Master Lighting")
        elif pdata_hex == "c218020801":
            ch = 6
            ack_field = 392
            readback = _load_ch_sta(6, load_sta=1, name="Office")
        else:
            ch = 30
            ack_field = 418
            readback = _load_ch_sta(
                30, load_sta=0, name="Pool Pump", link_mark=1, link_ch=32
            ) + _load_ch_sta(32, load_sta=0, name="Pool Pump", link_mark=1, link_ch=30)
        order.append(ch)

        def _finish() -> None:
            nonlocal active_count
            _feed_ack(coord, seq, ack_field, config_ok=1)
            _feed_property(coord, readback, full_state=False)
            active_count -= 1

        hass.loop.call_later(0.01, _finish)
        return True

    mqtt = _mock_mqtt()
    mqtt.send_proto_set.side_effect = _send
    coord._mqtt_client = mqtt
    _feed_property(coord, _sample_panel_full_pdata(), full_state=True)

    await asyncio.gather(
        coord.async_set_hr61_circuit(5, False),
        coord.async_set_hr61_circuit(6, True),
        coord.async_set_hr61_circuit(30, False),
    )
    assert max_active == 1
    assert order == [5, 6, 30]


async def test_disconnect_keeps_available_and_waits_for_fresh_full_state_before_write(
    hass: HomeAssistant,
) -> None:
    dev = _device(HR61_SN_1)
    entry = _entry([dev])
    entry.add_to_hass(hass)
    coord = EcoFlowDeviceCoordinator(hass, entry, dev)
    switches = await _setup_switches(hass, entry, {HR61_SN_1: coord})
    _feed_property(coord, _sample_panel_full_pdata(), full_state=True)
    sw5 = _by_circuit(switches)[5]
    assert sw5.available is True

    # Disconnect clears freshness without flapping entity availability.
    coord._drop_connection_bound_values()
    assert coord._hr61_controllability_fresh is False
    assert sw5.available is True

    # Write before post-reconnect get_reply requests get_all; timeout raises not_ready.
    mqtt = _mock_mqtt()
    coord._mqtt_client = mqtt
    with patch.object(set_commands_mod, "HR61_FRESH_STATE_TIMEOUT_S", 0.03):
        with pytest.raises(HomeAssistantError) as exc_nr:
            await sw5.async_turn_off()
        assert exc_nr.value.translation_key == "smart_panel_40_not_ready"
    assert mqtt.send_get_all.call_count == 1

    # When get_all answers, write proceeds cleanly.
    sent: list[bytes] = []

    def _answer_get_all() -> bool:
        hass.loop.call_soon_threadsafe(
            partial(
                _feed_property,
                coord,
                _sample_panel_full_pdata(),
                full_state=True,
            )
        )
        return True

    def _answer_set(payload: bytes, wait: bool = True) -> bool:
        sent.append(payload)
        seq = decode_header_message(payload)[0][0]["seq"]

        def _done() -> None:
            _feed_ack(coord, seq, 391, config_ok=1)
            _feed_property(
                coord,
                _load_ch_sta(5, load_sta=0, name="Master Lighting"),
                full_state=False,
            )

        hass.loop.call_soon_threadsafe(_done)
        return True

    mqtt.send_get_all.side_effect = _answer_get_all
    mqtt.send_proto_set.side_effect = _answer_set
    await sw5.async_turn_off()
    assert len(sent) == 1
    assert sw5.is_on is False


async def test_keepalive_retries_get_all_only_while_controllability_not_fresh(
    hass: HomeAssistant,
) -> None:
    dev = _device(HR61_SN_1)
    entry = _entry([dev])
    entry.add_to_hass(hass)
    coord = EcoFlowDeviceCoordinator(hass, entry, dev)
    mqtt = _mock_mqtt()
    mqtt.last_get_all_at = time.monotonic() - 60.0
    coord._mqtt_client = mqtt

    # Not fresh and last_get_all_at older than 30s -> sends get_all.
    coord._send_quotas_poll()
    await hass.async_block_till_done()
    assert mqtt.send_get_all.call_count == 1

    # Cancel scheduled timer from _send_quotas_poll.
    if coord._quotas_unsub is not None:
        coord._quotas_unsub.cancel()
        coord._quotas_unsub = None

    # Once full state arrives, keepalive sends zero get_all calls.
    _feed_property(coord, _sample_panel_full_pdata(), full_state=True)
    mqtt.send_get_all.reset_mock()
    mqtt.last_get_all_at = time.monotonic() - 120.0
    coord._send_quotas_poll()
    await hass.async_block_till_done()
    assert mqtt.send_get_all.call_count == 0
    if coord._quotas_unsub is not None:
        coord._quotas_unsub.cancel()
        coord._quotas_unsub = None


async def test_shutdown_cancels_in_flight_hr61_write(hass: HomeAssistant) -> None:
    dev = _device(HR61_SN_1)
    entry = _entry([dev])
    entry.add_to_hass(hass)
    coord = EcoFlowDeviceCoordinator(hass, entry, dev)
    coord._mqtt_client = _mock_mqtt()
    _feed_property(coord, _sample_panel_full_pdata(), full_state=True)

    task = hass.async_create_task(coord.async_set_hr61_circuit(5, False))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert coord._hr61_pending_write is not None

    await coord.async_shutdown()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert coord._hr61_pending_write is None
