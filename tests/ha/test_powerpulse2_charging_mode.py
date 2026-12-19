"""The PowerPulse 2 charging-mode control (PLAN-147): coordinator and select.

The coordinator side calls `async_set_powerpulse_charge_mode` directly and
confirms on real heartbeat frames from the owner's mode capture (#7,
2026-09-13) while no settings report exists, and on the real settings
reports of the 2026-10-04 recordings once one does (PLAN-173). The platform
side sets the select up the way Home Assistant does and checks the route gate,
the availability rule and that a selection applies nothing on its own.
Wiring, device dicts and the small helpers are the ones
`test_powerpulse2_charge_action.py` built for the same two-coordinator setup
(a PowerOcean and a PowerPulse 2, `C376`, each with its own mocked MQTT
client).
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from custom_components.ecoflow_energy import const as ecoflow_const
from custom_components.ecoflow_energy.const import POWERPULSE2_CHARGE_MODE_OPTIONS
from custom_components.ecoflow_energy.coordinator import EcoFlowDeviceCoordinator
from custom_components.ecoflow_energy.coordinator.core import PendingDeviceWrite
from custom_components.ecoflow_energy.ecoflow.proto.decoder import (
    decode_header_message,
)
from custom_components.ecoflow_energy.ecoflow.proto_encoding import (
    encode_field_bytes,
    encode_field_varint,
)
from custom_components.ecoflow_energy.select import async_setup_entry as select_setup
from custom_components.ecoflow_energy.sensor import async_setup_entry as sensor_setup
from tests.ha.test_powerpulse2_charge_action import (
    POWEROCEAN_DEVICE,
    POWERPULSE2_SN,
    TOPIC,
    _apply_status,
    _mqtt,
    _set_descriptor,
    _wire_entry,
)
from tests.test_powerpulse_proto import _settings_frame_with_mode

from .conftest import add_entities_collector

_FIXTURE_PATH = (
    Path(__file__).resolve().parents[1]
    / "fixtures"
    / "powerpulse"
    / "c376_charging_mode_echo_20260913.json"
)


_STATE_APPLY = "custom_components.ecoflow_energy.coordinator.state_apply"

_POWERPULSE_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "powerpulse"
_SETTINGS_SOLAR = _POWERPULSE_FIXTURES / "c376_settings_480_afternoon_20261004.json"
_SETTINGS_CUSTOM = _POWERPULSE_FIXTURES / "c376_settings_481_482_20261004.json"
# One settings-only `241/44` frame each (no bundled heartbeat), by timestamp:
# the 480 recording at 09:33:16.603 reports the work mode Solar, the
# 481/482 recording at 07:18:12 reports Custom. Decoded through the
# production parser; the tests below do not re-derive them.
_SOLAR_REPORT_TS = "2026-10-04T09:33:16.603"
_CUSTOM_REPORT_TS = "2026-10-04T07:18:12"
# The 2026-08-24 run-data recording: its frame at 13:50:01 is a settings-only
# `241/44` report whose work mode is Smart.
_RUN_DATA_SYNC = _POWERPULSE_FIXTURES / "c376_run_data_sync_20260824.json"
_SMART_REPORT_TS = "2026-08-24T13:50:01"
# The 2026-09-14 standalone session: every frame on file is a heartbeat
# bundle, none carries a `241/44` settings report.
_STANDALONE_SESSION = (
    _POWERPULSE_FIXTURES / "c376_standalone_current_ctrl_20260914.json"
)


def _settings_frame(path: Path, ts_prefix: str) -> bytes:
    """One raw `241/44` settings report from a 2026-10-04 recording, by
    timestamp."""
    data = json.loads(path.read_text())
    matches = [f for f in data["frames"] if f["ts_iso"].startswith(ts_prefix)]
    assert len(matches) == 1, ts_prefix
    return bytes.fromhex(matches[0]["hex"])


def _fixture_frame(ts_prefix: str) -> bytes:
    """One raw `2/33` heartbeat from the owner's mode capture, by timestamp.

    `2026-09-13T22:49:14` decodes to `ev_charge_mode == "solar"` and
    `2026-09-13T22:50:12.810` to `"smart"` through the production parser -
    verified in `tests/test_powerpulse_proto.py`, not re-derived here.
    """
    data = json.loads(_FIXTURE_PATH.read_text())
    matches = [f for f in data["frames"] if f["ts_iso"].startswith(ts_prefix)]
    assert len(matches) == 1, ts_prefix
    return bytes.fromhex(matches[0]["hex"])


def _heartbeat_frame_with_mode(plug_status: int, work_mode: int) -> bytes:
    """A synthetic, unmasked `2/33` heartbeat carrying field 1 (status) and
    the linkage record (field 63) with sub-field 4 = work_mode - the shape
    every heartbeat on file carries."""
    linkage = (
        encode_field_varint(1, 1)
        + encode_field_varint(2, 1)
        + encode_field_bytes(3, b"X" * 16)
        + encode_field_varint(4, work_mode)
        + encode_field_varint(5, 1)
    )
    pdata = encode_field_varint(1, plug_status) + encode_field_bytes(63, linkage)
    header = (
        encode_field_bytes(1, pdata)
        + encode_field_varint(8, 2)
        + encode_field_varint(9, 33)
    )
    return encode_field_bytes(1, header)


def _apply_frame(wallbox: EcoFlowDeviceCoordinator, raw: bytes) -> dict[str, Any]:
    """Parse one raw frame through the wallbox's own ingest path and apply it,
    exactly the way a real MQTT message would arrive."""
    parsed = wallbox._parse_message(TOPIC, raw)
    assert parsed is not None
    wallbox._apply_data(parsed)
    return parsed


def _mode_entities(entities: list[Any]) -> list[Any]:
    """Setup's collected entities, filtered down to the wallbox's own select.

    A PowerOcean sibling in the same entry contributes its own work-mode
    select to the same collector.
    """
    return [e for e in entities if e.unique_id == f"{POWERPULSE2_SN}_ev_charge_mode"]


async def test_set_mode_publishes_once_and_confirms_on_a_real_heartbeat_when_no_settings_report_exists(  # noqa: E501
    hass: HomeAssistant,
) -> None:
    """Publishes EDevParamSet (241/102) once through the sibling, with the
    mode as the only nested field, and confirms on the owner's own heartbeat
    frame that carried mode 2 ten seconds after his Solar write.

    No settings report is applied anywhere in this test (asserted below), so
    the heartbeat owns `ev_charge_mode`: this is the fallback confirmation.

    Mutation probe: dropping the `isinstance(record.expected_value, str)`
    branch in `_resolve_pending_write` leaves this pending forever, because
    `abs("solar" - "solar")` never runs and nothing else resolves the future.
    """
    _entry_obj, oceans, wallbox = _wire_entry(hass, [POWEROCEAN_DEVICE])
    ocean = oceans[0]
    _set_descriptor(wallbox)
    _apply_frame(wallbox, _heartbeat_frame_with_mode(1, 3))  # custom before

    task = asyncio.create_task(wallbox.async_set_powerpulse_charge_mode("solar"))
    await asyncio.sleep(0.05)

    assert _mqtt(ocean).send_proto_set.call_count == 1
    assert _mqtt(wallbox).send_proto_set.call_count == 0
    published = _mqtt(ocean).send_proto_set.call_args.args[0]
    headers, _ = decode_header_message(published)
    header = headers[0]
    assert header["cmd_func"] == 241
    assert header["cmd_id"] == 102
    # field 4 of the pdata is EDevPileParamSet {2: 2}, two bytes, nothing else
    assert header["pdata"].endswith("22021002")

    _apply_frame(wallbox, _fixture_frame("2026-09-13T22:49:14"))
    # A guard, so a regression fails in seconds instead of waiting out the window.
    await asyncio.wait_for(task, 2)
    assert wallbox._settings_report is None
    assert wallbox._pending_write is None
    assert wallbox._device_data["ev_charge_mode"] == "solar"
    assert any(
        entry["type"] == "powerpulse_charge_mode" for entry in wallbox._event_log
    )


async def _write_custom_over_a_solar_report(
    hass: HomeAssistant,
) -> tuple[EcoFlowDeviceCoordinator, PendingDeviceWrite, asyncio.Task[None], Any]:
    """One PowerOcean, the wallbox reporting Solar on its settings report, and
    a write of Custom published and pending. Returns the wallbox, the pending
    record, the write task and the PowerOcean the write left through."""
    _entry_obj, oceans, wallbox = _wire_entry(hass, [POWEROCEAN_DEVICE])
    ocean = oceans[0]
    _set_descriptor(wallbox)
    _apply_frame(wallbox, _settings_frame(_SETTINGS_SOLAR, _SOLAR_REPORT_TS))
    assert wallbox._device_data["ev_charge_mode"] == "solar"

    task = asyncio.create_task(wallbox.async_set_powerpulse_charge_mode("custom"))
    await asyncio.sleep(0.05)
    record = wallbox._pending_write
    assert record is not None
    assert _mqtt(ocean).send_proto_set.call_count == 1
    return wallbox, record, task, ocean


async def test_set_mode_confirms_on_the_settings_report(
    hass: HomeAssistant,
) -> None:
    """The wallbox's settings report carries the new mode about a second after
    the write; the coordinator turns it into `ev_charge_mode` and the pending
    write confirms on it, with no heartbeat anywhere in the test.

    Mutation probe: deleting the `parsed["ev_charge_mode"] = settings_mode`
    line in `_resolve_wallbox_charge_mode` leaves the write pending.
    """
    wallbox, record, task, _ocean = await _write_custom_over_a_solar_report(hass)

    _apply_frame(wallbox, _settings_frame(_SETTINGS_CUSTOM, _CUSTOM_REPORT_TS))
    await asyncio.sleep(0.05)
    assert task.done()
    await task
    assert wallbox._pending_write is None
    assert wallbox._device_data["ev_charge_mode"] == "custom"
    assert any(
        entry["type"] == "powerpulse_charge_mode" and "custom" in entry["detail"]
        for entry in wallbox._event_log
    )


async def test_a_heartbeat_does_not_confirm_a_write_while_the_settings_report_is_fresh(  # noqa: E501
    hass: HomeAssistant,
) -> None:
    """A heartbeat that already carries the requested mode leaves the write
    pending and the store untouched while a settings report from the last ten
    seconds owns the key; the next settings report confirms it.

    Mutation probe: deleting the `del parsed["ev_charge_mode"]` line in
    `_resolve_wallbox_charge_mode` lets the heartbeat confirm the write.
    """
    wallbox, record, task, _ocean = await _write_custom_over_a_solar_report(hass)

    _apply_frame(wallbox, _heartbeat_frame_with_mode(1, 3))  # custom, heartbeat
    assert not record.future.done()
    assert wallbox._device_data["ev_charge_mode"] == "solar"

    _apply_frame(wallbox, _settings_frame(_SETTINGS_CUSTOM, _CUSTOM_REPORT_TS))
    await asyncio.sleep(0.05)
    assert task.done()
    await task
    assert wallbox._pending_write is None
    assert wallbox._device_data["ev_charge_mode"] == "custom"


async def test_a_disagreeing_heartbeat_cannot_move_the_mode_within_ten_seconds_and_can_after(  # noqa: E501
    hass: HomeAssistant,
) -> None:
    """The 2026-08-24 pattern: a heartbeat disagrees with a settings report
    seconds apart. Two seconds after the report it does not move the mode,
    eleven seconds after it does (`POWERPULSE2_SETTINGS_MAX_AGE_S` is 10 s).

    Mutation probes: an age test of `<= 0` lets the first heartbeat through;
    dropping the age test altogether keeps the second one out.
    """
    _entry_obj, _oceans, wallbox = _wire_entry(hass, [POWEROCEAN_DEVICE])
    clock = {"now": 5000.0}
    fake_time = SimpleNamespace(monotonic=lambda: clock["now"])
    with patch(f"{_STATE_APPLY}.time", fake_time):
        _apply_frame(wallbox, _settings_frame(_SETTINGS_CUSTOM, _CUSTOM_REPORT_TS))
        assert wallbox._device_data["ev_charge_mode"] == "custom"

        clock["now"] += 2
        _apply_frame(wallbox, _heartbeat_frame_with_mode(1, 2))  # solar
        assert wallbox._device_data["ev_charge_mode"] == "custom"

        clock["now"] += 9  # 11 s after the report
        _apply_frame(wallbox, _heartbeat_frame_with_mode(1, 2))
        assert wallbox._device_data["ev_charge_mode"] == "solar"


async def test_the_hold_is_exactly_the_settings_max_age(
    hass: HomeAssistant,
) -> None:
    """The hold ends at `POWERPULSE2_SETTINGS_MAX_AGE_S` and not before or
    after: a heartbeat exactly that old after the report is still held, one
    0.2 s later applies. The constant is pinned to 10.0 here as well, so a
    change of the bound shows up as a decision rather than as a side effect.

    Mutation probes: a bound of 5.0 lets the heartbeat at +10 s through; `<`
    in place of `<=` does the same, since the age equals the bound there.
    """
    max_age = ecoflow_const.POWERPULSE2_SETTINGS_MAX_AGE_S
    assert max_age == 10.0
    _entry_obj, _oceans, wallbox = _wire_entry(hass, [POWEROCEAN_DEVICE])
    clock = {"now": 5000.0}
    fake_time = SimpleNamespace(monotonic=lambda: clock["now"])
    with patch(f"{_STATE_APPLY}.time", fake_time):
        _apply_frame(wallbox, _settings_frame(_SETTINGS_CUSTOM, _CUSTOM_REPORT_TS))
        assert wallbox._device_data["ev_charge_mode"] == "custom"

        clock["now"] += max_age
        _apply_frame(wallbox, _heartbeat_frame_with_mode(1, 2))  # solar
        assert wallbox._device_data["ev_charge_mode"] == "custom"

        clock["now"] += 0.2
        _apply_frame(wallbox, _heartbeat_frame_with_mode(1, 2))
        assert wallbox._device_data["ev_charge_mode"] == "solar"


async def test_a_report_without_a_mode_does_not_hold_the_heartbeat(
    hass: HomeAssistant,
) -> None:
    """A settings report that carries the switch bits but no mapped mode is
    recorded, and it releases the key: the last report has no mode, so the
    next heartbeat applies at once, inside the ten seconds.

    Mutation probe: deleting the `isinstance(..., str)` clause on the
    recorded report's mode makes the mode-less report hold the key, and the
    solar heartbeat is dropped.
    """
    _entry_obj, _oceans, wallbox = _wire_entry(hass, [POWEROCEAN_DEVICE])

    _apply_frame(wallbox, _settings_frame(_SETTINGS_CUSTOM, _CUSTOM_REPORT_TS))
    assert wallbox._device_data["ev_charge_mode"] == "custom"

    _apply_frame(wallbox, _settings_frame_with_mode(18, 7))  # bits, unmapped mode
    assert wallbox._settings_report is not None
    assert "ev_settings_work_mode" not in wallbox._settings_report[1]

    _apply_frame(wallbox, _heartbeat_frame_with_mode(1, 2))  # solar, at once
    assert wallbox._device_data["ev_charge_mode"] == "solar"


async def test_the_heartbeat_owns_the_mode_before_the_first_settings_report(
    hass: HomeAssistant,
) -> None:
    """With no settings report yet the heartbeat fills `ev_charge_mode`; once
    the first report has arrived it owns the key and a heartbeat right after
    it, with another mode, does not move it.

    Mutation probe: letting the heartbeat branch fire while
    `_settings_report is None` drops the very first heartbeat.
    """
    _entry_obj, _oceans, wallbox = _wire_entry(hass, [POWEROCEAN_DEVICE])

    _apply_frame(wallbox, _fixture_frame("2026-09-13T22:49:14"))  # solar
    assert wallbox._settings_report is None
    assert wallbox._device_data["ev_charge_mode"] == "solar"

    _apply_frame(wallbox, _settings_frame(_SETTINGS_CUSTOM, _CUSTOM_REPORT_TS))
    assert wallbox._settings_report is not None
    assert wallbox._device_data["ev_charge_mode"] == "custom"

    _apply_frame(wallbox, _heartbeat_frame_with_mode(1, 2))  # solar, at once
    assert wallbox._device_data["ev_charge_mode"] == "custom"


async def test_without_a_powerocean_the_heartbeat_remains_the_only_source(
    hass: HomeAssistant,
) -> None:
    """An entry with no PowerOcean never receives a `241/44` settings report,
    so every heartbeat of the 2026-09-14 standalone session arrives while no
    settings report is recorded (the mode reads Custom after each one, which
    it does there throughout); the next heartbeat, with another mode, moves
    it at once.

    The loop over a constant mode cannot tell a heartbeat that was applied
    from one that was dropped after the first, so the final heartbeat is the
    assertion that carries the weight: it is a different mode, and it must
    show immediately.

    Mutation probe: holding the mode once any value is stored (deleting the
    heartbeat's key whenever `ev_charge_mode` is already in `_device_data`,
    instead of whenever a settings report exists) passes the whole loop and
    fails on the final `fast`.
    """
    _entry_obj, oceans, wallbox = _wire_entry(hass, [])
    assert oceans == []

    # The heartbeat frames are found by running the production parser over
    # every frame, in time order, not by position in the file.
    frames = sorted(
        json.loads(_STANDALONE_SESSION.read_text())["frames"],
        key=lambda f: datetime.fromisoformat(f["ts_iso"]),
    )
    heartbeats: list[bytes] = []
    for frame in frames:
        raw = bytes.fromhex(frame["hex"])
        parsed = wallbox._parse_message(TOPIC, raw)
        if parsed is None:  # a frame that carries nothing the parser reads
            continue
        assert "ev_settings_work_mode" not in parsed
        if "ev_charge_mode" in parsed:
            heartbeats.append(raw)
    # The session carries 18 heartbeats; a floor near that count keeps a
    # silently emptied selection from passing the loop below with nothing in it.
    assert len(heartbeats) == 18

    for raw in heartbeats:
        _apply_frame(wallbox, raw)
        assert wallbox._device_data["ev_charge_mode"] == "custom"
        assert wallbox._settings_report is None

    _apply_frame(wallbox, _heartbeat_frame_with_mode(1, 1))  # fast, at once
    assert wallbox._device_data["ev_charge_mode"] == "fast"
    assert wallbox._settings_report is None


async def test_a_heartbeat_with_the_old_mode_does_not_confirm(
    hass: HomeAssistant,
) -> None:
    """A heartbeat that still reports the old mode, and one without the
    linkage record at all, leave the write pending; the one with the new
    mode resolves it."""
    _entry_obj, _oceans, wallbox = _wire_entry(hass, [POWEROCEAN_DEVICE])
    _set_descriptor(wallbox)
    _apply_frame(wallbox, _heartbeat_frame_with_mode(1, 2))  # solar before

    task = asyncio.create_task(wallbox.async_set_powerpulse_charge_mode("custom"))
    await asyncio.sleep(0.05)
    record = wallbox._pending_write
    assert record is not None

    _apply_frame(wallbox, _heartbeat_frame_with_mode(1, 2))  # still solar
    assert not record.future.done()
    _apply_status(wallbox, 1)  # a frame without the key
    assert not record.future.done()

    _apply_frame(wallbox, _heartbeat_frame_with_mode(1, 3))
    await task
    assert wallbox._pending_write is None


async def test_a_stale_value_in_the_store_does_not_confirm(
    hass: HomeAssistant,
) -> None:
    """The check runs on the arriving frame, never on the store: a wallbox
    already reporting `fast` does not confirm a write to `fast` until a
    frame carrying it arrives after the write.

    The frame WITHOUT the key is the part that tests this. A confirming
    frame carrying the store's own value satisfies both a frame-only and a
    store-fallback implementation; a keyless frame while the store already
    holds the expected value is where the two differ. Mutation probe:
    `value = parsed.get(key, self._device_data.get(key))` in
    `_resolve_pending_write` confirms on the keyless frame and fails here.
    """
    _entry_obj, _oceans, wallbox = _wire_entry(hass, [POWEROCEAN_DEVICE])
    _set_descriptor(wallbox)
    _apply_frame(wallbox, _heartbeat_frame_with_mode(1, 1))  # fast already

    task = asyncio.create_task(wallbox.async_set_powerpulse_charge_mode("fast"))
    await asyncio.sleep(0.05)
    record = wallbox._pending_write
    assert record is not None
    assert not record.future.done()

    _apply_status(wallbox, 1)  # a frame without the key, store still `fast`
    assert not record.future.done()

    _apply_frame(wallbox, _heartbeat_frame_with_mode(1, 1))
    await task


async def test_timeout_raises_and_names_the_last_reported_mode(
    hass: HomeAssistant,
) -> None:
    """A wallbox that does not report the new mode fails loudly, naming the
    mode it last reported, and clears the record so the next write is not
    refused as still in progress.

    Mutation probe: removing the `finally: self._clear_pending_write(record)`
    makes the second write below fail with `powerpulse_action_in_progress`.
    """
    _entry_obj, oceans, wallbox = _wire_entry(hass, [POWEROCEAN_DEVICE])
    _set_descriptor(wallbox)
    _apply_frame(wallbox, _fixture_frame("2026-09-13T22:50:12.810"))  # smart

    with (
        patch(
            "custom_components.ecoflow_energy.coordinator.set_commands."
            "POWERPULSE2_SETTINGS_WINDOW_S",
            0.05,
        ),
        # This wallbox never sent its own settings report, so the write reads
        # back within the relayed window (60 s), not the one patched above.
        # Without this patch the test waited the real 60 s on every run.
        patch(
            "custom_components.ecoflow_energy.coordinator.set_commands."
            "POWERPULSE2_RELAYED_SETTINGS_WINDOW_S",
            0.05,
        ),
        pytest.raises(HomeAssistantError) as excinfo,
    ):
        await wallbox.async_set_powerpulse_charge_mode("solar")

    assert excinfo.value.translation_key == "powerpulse_charge_mode_not_confirmed"
    assert excinfo.value.translation_placeholders == {"reported": "smart"}
    assert wallbox._pending_write is None

    task = asyncio.create_task(wallbox.async_set_powerpulse_charge_mode("solar"))
    await asyncio.sleep(0.05)
    assert _mqtt(oceans[0]).send_proto_set.call_count == 2
    _apply_frame(wallbox, _fixture_frame("2026-09-13T22:51:13.907"))
    await task


async def test_mode_write_waits_the_settings_window(
    hass: HomeAssistant,
) -> None:
    """The wait for a mode write is `POWERPULSE2_SETTINGS_WINDOW_S` and
    nothing else: shrunk to 50 ms it fails after 50 ms, naming the mode the
    settings report last carried, and the old 75 s heartbeat window no longer
    exists in the constants.

    The write runs under a one-second guard of its own, so a wait that
    ignores the patched constant fails here with a `TimeoutError` instead of
    stalling the suite for the length of the real window.

    Mutation probe: hard-coding 75 in the `asyncio.wait_for` of
    `async_set_powerpulse_charge_mode` makes the patch inert and the guard
    fires.
    """
    _entry_obj, oceans, wallbox = _wire_entry(hass, [POWEROCEAN_DEVICE])
    _set_descriptor(wallbox)
    _apply_frame(wallbox, _settings_frame(_SETTINGS_SOLAR, _SOLAR_REPORT_TS))
    assert wallbox._device_data["ev_charge_mode"] == "solar"

    loop = asyncio.get_running_loop()
    started = loop.time()
    with (
        patch(
            "custom_components.ecoflow_energy.coordinator.set_commands."
            "POWERPULSE2_SETTINGS_WINDOW_S",
            0.05,
        ),
        pytest.raises(HomeAssistantError) as excinfo,
    ):
        async with asyncio.timeout(1.0):
            await wallbox.async_set_powerpulse_charge_mode("custom")
    elapsed = loop.time() - started

    assert excinfo.value.translation_key == "powerpulse_charge_mode_not_confirmed"
    assert excinfo.value.translation_placeholders == {"reported": "solar"}
    assert elapsed < 0.9
    assert _mqtt(oceans[0]).send_proto_set.call_count == 1
    assert wallbox._pending_write is None
    assert ecoflow_const.POWERPULSE2_SETTINGS_WINDOW_S == 20.0
    assert not hasattr(ecoflow_const, "POWERPULSE2_CHARGE_MODE_WINDOW_S")


@pytest.mark.parametrize(
    ("scenario", "option", "expected_key"),
    [
        ("smart_in_app", "smart", "powerpulse_charge_mode_smart_in_app"),
        ("unknown_option", "eco", "powerpulse_charge_mode_unknown"),
        ("c374_no_powerocean", "solar", "powerpulse_charge_mode_needs_powerocean"),
        ("two_poweroceans", "solar", "powerpulse_sibling_missing"),
        ("sibling_offline", "solar", "powerpulse_sibling_offline"),
        ("descriptor_missing", "solar", "powerpulse_descriptor_missing"),
        ("action_in_progress", "solar", "powerpulse_action_in_progress"),
    ],
)
async def test_refusals(
    hass: HomeAssistant, scenario: str, option: str, expected_key: str
) -> None:
    """Every precondition failure refuses without publishing anything.

    `smart_in_app` and `unknown_option` run with a pending record installed
    on purpose: both must be refused for their own reason before the
    in-progress check, so a weakened order would show
    `powerpulse_action_in_progress` for them instead.

    Mutation probe: moving the `option == "smart"` check below the
    `_pending_write` check makes `smart_in_app` fail with the
    in-progress key.
    """
    from tests.ha import test_powerpulse2_charge_action as charge_action_mod

    if scenario == "c374_no_powerocean":
        ocean_devices: list[dict[str, Any]] = []
    elif scenario == "two_poweroceans":
        second = {**POWEROCEAN_DEVICE, "sn": "HJ31TEST00000002"}
        ocean_devices = [POWEROCEAN_DEVICE, second]
    else:
        ocean_devices = [POWEROCEAN_DEVICE]

    if scenario == "c374_no_powerocean":
        with patch.dict(
            charge_action_mod.POWERPULSE2_DEVICE, {"sn": "C374TEST00000001"}
        ):
            _entry_obj, oceans, wallbox = _wire_entry(hass, ocean_devices)
    else:
        _entry_obj, oceans, wallbox = _wire_entry(hass, ocean_devices)
    if scenario != "descriptor_missing":
        _set_descriptor(wallbox)
    _apply_status(wallbox, 1)

    if scenario == "sibling_offline":
        _mqtt(oceans[0]).is_connected.return_value = False
    if scenario in ("action_in_progress", "smart_in_app", "unknown_option"):
        wallbox._pending_write = PendingDeviceWrite(
            action="start", issued_at=0.0, future=hass.loop.create_future()
        )

    with pytest.raises(HomeAssistantError) as excinfo:
        await wallbox.async_set_powerpulse_charge_mode(option)

    assert excinfo.value.translation_key == expected_key
    for ocean in oceans:
        assert _mqtt(ocean).send_proto_set.call_count == 0
    assert _mqtt(wallbox).send_proto_set.call_count == 0


async def test_a_pending_mode_write_refuses_a_current_write_and_a_press(
    hass: HomeAssistant,
) -> None:
    """One pending record for every wallbox write: a mode write in flight
    refuses a maximum-current write and a start press through the same
    check, and neither publishes."""
    _entry_obj, oceans, wallbox = _wire_entry(hass, [POWEROCEAN_DEVICE])
    _set_descriptor(wallbox)
    _apply_status(wallbox, 6)  # finishing - a valid state to start from

    wallbox._pending_write = PendingDeviceWrite(
        action="charge_mode",
        issued_at=0.0,
        future=hass.loop.create_future(),
        state_key="ev_charge_mode",
        expected_value="solar",
    )

    with pytest.raises(HomeAssistantError) as excinfo:
        await wallbox.async_set_powerpulse_max_current(11)
    assert excinfo.value.translation_key == "powerpulse_action_in_progress"
    with pytest.raises(HomeAssistantError) as excinfo:
        await wallbox.async_set_powerpulse_charge_action("start")
    assert excinfo.value.translation_key == "powerpulse_action_in_progress"
    assert _mqtt(oceans[0]).send_proto_set.call_count == 0

    # And a mode frame does not resolve a pending current write.
    wallbox._pending_write = PendingDeviceWrite(
        action="max_current",
        issued_at=0.0,
        future=hass.loop.create_future(),
        state_key="ev_max_current_a",
        expected_value=11.0,
    )
    _apply_frame(wallbox, _heartbeat_frame_with_mode(1, 2))
    assert not wallbox._pending_write.future.done()


class TestSelectPlatform:
    async def test_select_created_with_one_sibling_and_reads_the_real_frame(
        self, hass: HomeAssistant
    ) -> None:
        """Created at setup on the sibling route with the four options, and
        shows the mode a real heartbeat carries once it arrives through the
        normal ingest path."""
        entry, _oceans, wallbox = _wire_entry(hass, [POWEROCEAN_DEVICE])
        _set_descriptor(wallbox)

        entities: list[Any] = []
        await select_setup(hass, entry, add_entities_collector(entities))
        matches = _mode_entities(entities)
        assert len(matches) == 1
        select_entity = matches[0]
        assert select_entity.options == list(POWERPULSE2_CHARGE_MODE_OPTIONS)
        assert select_entity.current_option is None

        _apply_frame(wallbox, _fixture_frame("2026-09-13T22:50:12.810"))
        assert select_entity.current_option == "smart"

    async def test_no_select_with_two_poweroceans(self, hass: HomeAssistant) -> None:
        second = {**POWEROCEAN_DEVICE, "sn": "HJ31TEST00000002"}
        entry, _oceans, wallbox = _wire_entry(hass, [POWEROCEAN_DEVICE, second])
        _set_descriptor(wallbox)
        _apply_frame(wallbox, _heartbeat_frame_with_mode(1, 2))

        entities: list[Any] = []
        await select_setup(hass, entry, add_entities_collector(entities))

        assert _mode_entities(entities) == []

    @pytest.mark.parametrize("sn", ["C374TEST00000001", "C371TEST00000001"])
    async def test_no_select_on_standalone_c374_or_c371(
        self, hass: HomeAssistant, sn: str
    ) -> None:
        from tests.ha import test_powerpulse2_charge_action as charge_action_mod

        with patch.dict(charge_action_mod.POWERPULSE2_DEVICE, {"sn": sn}):
            entry, _oceans, wallbox = _wire_entry(hass, [])
        _apply_frame(wallbox, _heartbeat_frame_with_mode(1, 2))

        entities: list[Any] = []
        await select_setup(hass, entry, add_entities_collector(entities))

        assert _mode_entities(entities) == []

    async def test_select_option_calls_the_coordinator_without_optimistic_apply(
        self, hass: HomeAssistant
    ) -> None:
        entry, _oceans, wallbox = _wire_entry(hass, [POWEROCEAN_DEVICE])
        _set_descriptor(wallbox)
        _apply_frame(wallbox, _heartbeat_frame_with_mode(1, 2))

        entities: list[Any] = []
        await select_setup(hass, entry, add_entities_collector(entities))
        select_entity = _mode_entities(entities)[0]
        assert select_entity.current_option == "solar"

        mock_set = AsyncMock()
        with patch.object(wallbox, "async_set_powerpulse_charge_mode", mock_set):
            await select_entity.async_select_option("custom")

        mock_set.assert_awaited_once_with("custom")
        # No optimistic apply: the store still holds the mode from before the
        # write until the wallbox's own heartbeat changes it.
        assert select_entity.current_option == "solar"
        assert _mqtt(wallbox).send_proto_set.call_count == 0

    async def test_select_available_follows_the_sibling_connection(
        self, hass: HomeAssistant
    ) -> None:
        entry, oceans, wallbox = _wire_entry(hass, [POWEROCEAN_DEVICE])
        _set_descriptor(wallbox)
        _apply_frame(wallbox, _heartbeat_frame_with_mode(1, 2))

        entities: list[Any] = []
        await select_setup(hass, entry, add_entities_collector(entities))
        select_entity = _mode_entities(entities)[0]
        assert select_entity.available

        _mqtt(oceans[0]).is_connected.return_value = False
        assert not select_entity.available


async def test_smart_from_the_settings_report_is_shown_and_still_refused(
    hass: HomeAssistant,
) -> None:
    """The settings report of 2026-08-24 13:50:01 carries Smart: the store and
    the select show it, while selecting Smart is still refused before anything
    is published (the app never sends it without a smart-mode block).

    Mutation probe: letting the settings branch of
    `_resolve_wallbox_charge_mode` skip Smart (only Fast, Solar and Custom
    fill `ev_charge_mode`) leaves the store without the key and the select at
    `None`.
    """
    entry, oceans, wallbox = _wire_entry(hass, [POWEROCEAN_DEVICE])
    _set_descriptor(wallbox)

    entities: list[Any] = []
    await select_setup(hass, entry, add_entities_collector(entities))
    matches = _mode_entities(entities)
    assert len(matches) == 1
    select_entity = matches[0]
    assert select_entity.current_option is None

    parsed = _apply_frame(wallbox, _settings_frame(_RUN_DATA_SYNC, _SMART_REPORT_TS))
    assert parsed["ev_settings_work_mode"] == "smart"
    assert wallbox._device_data.get("ev_charge_mode") == "smart"
    assert select_entity.current_option == "smart"

    with pytest.raises(HomeAssistantError) as excinfo:
        await wallbox.async_set_powerpulse_charge_mode("smart")
    assert excinfo.value.translation_key == "powerpulse_charge_mode_smart_in_app"
    assert _mqtt(oceans[0]).send_proto_set.call_count == 0
    assert _mqtt(wallbox).send_proto_set.call_count == 0
    # The refusal changed nothing the select shows.
    assert select_entity.current_option == "smart"


async def test_select_and_sensor_show_the_same_mode_on_every_frame(
    hass: HomeAssistant,
) -> None:
    """The select and the enum sensor read one key, so they agree on every
    frame: Custom from the settings report, still Custom for a disagreeing
    heartbeat two seconds later, Solar once the report is eleven seconds old.

    The sensor is an accessory entity, created on the first reported mode, so
    both platforms are set up right after the settings report has arrived.

    Mutation probe: pointing the select at `ev_settings_work_mode` (in a
    private copy of `select.py`) keeps it at Custom on the last frame, where
    the sensor shows Solar.
    """
    entry, _oceans, wallbox = _wire_entry(hass, [POWEROCEAN_DEVICE])
    clock = {"now": 8000.0}
    fake_time = SimpleNamespace(monotonic=lambda: clock["now"])
    with patch(f"{_STATE_APPLY}.time", fake_time):
        _apply_frame(wallbox, _settings_frame(_SETTINGS_CUSTOM, _CUSTOM_REPORT_TS))

        select_entities: list[Any] = []
        await select_setup(hass, entry, add_entities_collector(select_entities))
        sensor_entities: list[Any] = []
        await sensor_setup(hass, entry, add_entities_collector(sensor_entities))
        selects = _mode_entities(select_entities)
        sensors = _mode_entities(sensor_entities)
        assert len(selects) == 1
        assert len(sensors) == 1
        select_entity, sensor_entity = selects[0], sensors[0]

        assert select_entity.current_option == "custom"
        assert sensor_entity.native_value == "custom"

        clock["now"] += 2
        _apply_frame(wallbox, _heartbeat_frame_with_mode(1, 2))  # solar
        assert select_entity.current_option == "custom"
        assert sensor_entity.native_value == "custom"

        clock["now"] += 9  # 11 s after the report
        _apply_frame(wallbox, _heartbeat_frame_with_mode(1, 2))
        assert select_entity.current_option == "solar"
        assert sensor_entity.native_value == "solar"


async def test_a_report_during_the_publish_confirms_even_if_the_ack_fails(
    hass: HomeAssistant,
) -> None:
    """A device report that lands while the publish is still waiting for its
    broker acknowledgement settles the write, whatever the publish then
    returns: the stand-in applies the confirming report and then returns False
    (the acknowledgement timed out after the report came in). The call returns
    and the record is cleared.

    Mutation probe: reverting the `_report_confirmed(future)` guard at this
    site in `set_commands.py` to a bare `if not delivered:` raises
    `powerpulse_action_not_delivered` here.
    """
    _entry_obj, oceans, wallbox = _wire_entry(hass, [POWEROCEAN_DEVICE])
    _set_descriptor(wallbox)
    _apply_frame(wallbox, _heartbeat_frame_with_mode(1, 3))  # custom before

    async def _report_then_ack_timeout(payload: bytes, label: str) -> bool:
        _apply_frame(wallbox, _fixture_frame("2026-09-13T22:49:14"))  # solar
        return False

    oceans[0].async_send_proto_set_command = _report_then_ack_timeout

    await wallbox.async_set_powerpulse_charge_mode("solar")

    assert wallbox._pending_write is None
    assert wallbox._device_data["ev_charge_mode"] == "solar"


async def test_a_failed_publish_without_a_report_is_not_delivered(
    hass: HomeAssistant,
) -> None:
    """Negative control of the test above: the same failed publish with no
    report in between still raises `powerpulse_action_not_delivered` and
    clears the record."""
    _entry_obj, oceans, wallbox = _wire_entry(hass, [POWEROCEAN_DEVICE])
    _mqtt(oceans[0]).send_proto_set.return_value = False
    _set_descriptor(wallbox)
    _apply_frame(wallbox, _heartbeat_frame_with_mode(1, 3))  # custom before

    with pytest.raises(HomeAssistantError) as excinfo:
        await wallbox.async_set_powerpulse_charge_mode("solar")

    assert excinfo.value.translation_key == "powerpulse_action_not_delivered"
    assert _mqtt(oceans[0]).send_proto_set.call_count == 1
    assert wallbox._pending_write is None


# --- Standalone C376 charging mode (2/81 write, 2/33 f16/f62 read-back) ---


def _standalone_hb(
    *,
    f16: int | None = None,
    f17_da: int | None = None,
    f62: tuple[int, int] | None = None,
) -> bytes:
    """Build an unmasked synthetic 2/33 HeartBeat frame for standalone C376."""
    pdata = encode_field_varint(1, 1)
    if f16 is not None:
        pdata += encode_field_varint(16, f16)
    if f17_da is not None:
        pdata += encode_field_varint(17, f17_da)
    if f62 is not None:
        keep_en, current_da = f62
        solar_block = encode_field_varint(1, keep_en) + encode_field_varint(
            2, current_da
        )
        pdata += encode_field_bytes(62, solar_block)
    header = (
        encode_field_bytes(1, pdata)
        + encode_field_varint(8, 2)
        + encode_field_varint(9, 33)
    )
    return encode_field_bytes(1, header)


class TestStandaloneC376ChargingMode:
    """Standalone C376 (0 PowerOceans, including alongside Ocean 2 RE11)."""

    async def test_select_created_without_phase_setting_and_follows_own_mqtt(
        self, hass: HomeAssistant
    ) -> None:
        ocean2_device = {
            "sn": "RE11TEST00000001",
            "name": "Ocean 2",
            "type": "ocean2",
        }
        entry, _others, wallbox = _wire_entry(hass, [ocean2_device])
        _apply_frame(wallbox, _standalone_hb(f16=3, f17_da=156, f62=(0, 160)))
        wallbox.set_device_value("ev_phase_setting", 0)

        entities: list[Any] = []
        await select_setup(hass, entry, add_entities_collector(entities))

        wb_selects = [e for e in entities if e.unique_id.startswith(POWERPULSE2_SN)]
        assert [e._definition.key for e in wb_selects] == ["ev_charge_mode"]
        select_entity = wb_selects[0]
        assert select_entity.current_option == "solar"
        assert select_entity.available is True

        _mqtt(wallbox).is_connected.return_value = False
        assert select_entity.available is False

    async def test_solar_mode_param_popped_before_device_data(
        self, hass: HomeAssistant
    ) -> None:
        from custom_components.ecoflow_energy.ecoflow.const import (
            POWERPULSE2_SOLAR_MODE_PARAM_KEY,
        )

        _entry, _oceans, wallbox = _wire_entry(hass, [])
        _apply_frame(wallbox, _standalone_hb(f16=3, f62=(1, 60)))

        assert wallbox._powerpulse_solar_mode_param == (1, 60)
        assert POWERPULSE2_SOLAR_MODE_PARAM_KEY not in wallbox._device_data
        assert POWERPULSE2_SOLAR_MODE_PARAM_KEY not in (wallbox.data or {})

        # Non-own_connection update must not overwrite `_powerpulse_solar_mode_param`.
        wallbox._apply_data(
            {POWERPULSE2_SOLAR_MODE_PARAM_KEY: (0, 160)}, own_connection=False
        )
        assert wallbox._powerpulse_solar_mode_param == (1, 60)
        assert POWERPULSE2_SOLAR_MODE_PARAM_KEY not in wallbox._device_data

    async def test_write_fast_custom_rounded_and_solar_preserved(
        self, hass: HomeAssistant
    ) -> None:
        _entry, _oceans, wallbox = _wire_entry(hass, [])
        # Start in solar with non-integer f17=15.6 A and f62=(0, 160).
        _apply_frame(wallbox, _standalone_hb(f16=3, f17_da=156, f62=(0, 160)))

        sent_pdatas: list[str] = []

        async def _send_and_confirm(payload: bytes, label: str) -> bool:
            headers, _ = decode_header_message(payload)
            assert headers[0]["cmd_func"] == 2
            assert headers[0]["cmd_id"] == 81
            assert headers[0]["dest"] == 2
            pdata_hex = headers[0]["pdata"]
            sent_pdatas.append(pdata_hex)
            if pdata_hex == "3801":
                _apply_frame(wallbox, _standalone_hb(f16=1))
            elif pdata_hex.endswith("3802"):
                _apply_frame(wallbox, _standalone_hb(f16=2))
            elif pdata_hex.startswith("3803"):
                _apply_frame(wallbox, _standalone_hb(f16=3, f62=(1, 60)))
            return True

        wallbox.async_send_proto_set_command = _send_and_confirm

        # 1. fast: pdata = 3801
        await wallbox.async_set_powerpulse_charge_mode("fast")
        assert wallbox._device_data["ev_charge_mode"] == "fast"

        # 2. custom: rounds 15.6 A -> 16 A (160 dA = 28 a0 01, f7=2 = 38 02)
        await wallbox.async_set_powerpulse_charge_mode("custom")
        assert wallbox._device_data["ev_charge_mode"] == "custom"

        # 3. solar with f62=(0, 160) -> 3803820205080010a001
        await wallbox.async_set_powerpulse_charge_mode("solar")
        assert wallbox._device_data["ev_charge_mode"] == "solar"

        # 4. solar again after read-back updated f62=(1, 60) -> 38038202040801103c
        await wallbox.async_set_powerpulse_charge_mode("solar")

        assert sent_pdatas == [
            "3801",
            "28a0013802",
            "3803820205080010a001",
            "38038202040801103c",
        ]
        assert wallbox._pending_write is None

    async def test_standalone_fail_closed_state_missing_and_refusals(
        self, hass: HomeAssistant
    ) -> None:
        _entry, _oceans, wallbox = _wire_entry(hass, [])

        # Missing f62 -> solar fails closed before publish
        with pytest.raises(HomeAssistantError) as excinfo:
            await wallbox.async_set_powerpulse_charge_mode("solar")
        assert excinfo.value.translation_key == "powerpulse_charge_mode_state_missing"

        # Out-of-range f62 -> solar fails closed before publish
        wallbox._powerpulse_solar_mode_param = (0, 50)
        with pytest.raises(HomeAssistantError) as excinfo:
            await wallbox.async_set_powerpulse_charge_mode("solar")
        assert excinfo.value.translation_key == "powerpulse_charge_mode_state_missing"

        # Missing ev_charge_current_a -> custom fails closed before publish
        with pytest.raises(HomeAssistantError) as excinfo:
            await wallbox.async_set_powerpulse_charge_mode("custom")
        assert excinfo.value.translation_key == "powerpulse_charge_mode_state_missing"

        # Out-of-range ev_charge_current_a -> custom fails closed before publish
        wallbox.set_device_value("ev_charge_current_a", 2.0)
        with pytest.raises(HomeAssistantError) as excinfo:
            await wallbox.async_set_powerpulse_charge_mode("custom")
        assert excinfo.value.translation_key == "powerpulse_charge_mode_state_missing"

        # smart refused before publish
        with pytest.raises(HomeAssistantError) as excinfo:
            await wallbox.async_set_powerpulse_charge_mode("smart")
        assert excinfo.value.translation_key == "powerpulse_charge_mode_smart_in_app"

        # offline wallbox MQTT refused before publish
        _mqtt(wallbox).is_connected.return_value = False
        with pytest.raises(HomeAssistantError) as excinfo:
            await wallbox.async_set_powerpulse_charge_mode("fast")
        assert excinfo.value.translation_key == "powerpulse_own_channel_offline"

        assert _mqtt(wallbox).send_proto_set.call_count == 0

    async def test_standalone_timeout_uses_20s_window(
        self, hass: HomeAssistant
    ) -> None:
        _entry, _oceans, wallbox = _wire_entry(hass, [])
        _apply_frame(wallbox, _standalone_hb(f16=3))

        assert ecoflow_const.POWERPULSE2_STANDALONE_CHARGE_MODE_WINDOW_S == 20.0
        with (
            patch(
                "custom_components.ecoflow_energy.coordinator.set_commands."
                "POWERPULSE2_STANDALONE_CHARGE_MODE_WINDOW_S",
                0.05,
            ),
            pytest.raises(HomeAssistantError) as excinfo,
        ):
            await wallbox.async_set_powerpulse_charge_mode("fast")

        assert excinfo.value.translation_key == "powerpulse_charge_mode_not_confirmed"
        assert excinfo.value.translation_placeholders == {"reported": "solar"}
        assert _mqtt(wallbox).send_proto_set.call_count == 1
        assert wallbox._pending_write is None
