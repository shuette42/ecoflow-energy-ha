"""Coordinator side of the Ocean 2 power saving write (#771, RE11 only).

The builder is tested in `tests/test_ocean2_commands.py` and the parser block in
`tests/test_ocean2_power_saving.py`. These tests prove the wiring: the block is
taken from the frame that answers this write's get-all, the lock is held until
the unit has reported the new value, the store changes only by a report, and a
refusal that echoes this write's sequence number ends the wait.

Time is real but short: the 5 s snapshot wait, the 20 s confirmation window and
the get-all offsets inside it are module constants, patched to fractions of a
second.
"""

from __future__ import annotations

import asyncio
import gc
import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ecoflow_energy.const import (
    AUTH_METHOD_APP,
    CONF_AUTH_METHOD,
    CONF_DEVICES,
    CONF_EMAIL,
    CONF_MODE,
    CONF_PASSWORD,
    CONF_USER_ID,
    DEVICE_TYPE_OCEAN2,
    DOMAIN,
    MODE_ENHANCED,
    ocean2_controls,
    supports_ocean2_power_saving,
)
from custom_components.ecoflow_energy.coordinator import EcoFlowDeviceCoordinator
from custom_components.ecoflow_energy.coordinator.set_commands import (
    DeviceValueNotReported,
)
from custom_components.ecoflow_energy.ecoflow.ocean2_commands import (
    build_ocean2_power_saving_payload,
)
from custom_components.ecoflow_energy.ecoflow.proto.decoder import decode_header_message
from custom_components.ecoflow_energy.ecoflow.proto_encoding import (
    encode_field_bytes,
    encode_field_varint,
)

_SET = "custom_components.ecoflow_energy.coordinator.set_commands."
SERIAL = "RE11TEST00000001"
SET_REPLY_TOPIC = f"/app/user123/{SERIAL}/thing/property/set_reply"

# The recorded RE11 block: mode 0 (Deep), entry 700 W, exit 1500 W, then the
# four fields of the other two mode pairs.
BLOCK_DEEP = (0, 700.0, 1500.0, 300.0, 600.0, 300.0, 400.0)
MODE_NAMES = {0: "deep", 2: "standard", 3: "off"}


def _frame(block: tuple[float, ...] = BLOCK_DEEP) -> dict[str, Any]:
    """A parsed frame carrying the whole block, as the parser delivers it."""
    return {
        "power_saving_mode": MODE_NAMES.get(int(block[0])),
        "power_saving_entry_w": block[1],
        "power_saving_exit_w": block[2],
        "_power_saving_set": tuple(block),
        "edev_soc_ratio_pct": 80,
    }


def _coordinator(
    hass: HomeAssistant, serial: str = SERIAL
) -> tuple[EcoFlowDeviceCoordinator, MagicMock]:
    device = {
        "sn": serial,
        "name": "",
        "product_name": "",
        "device_type": DEVICE_TYPE_OCEAN2,
        "online": 1,
    }
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="EcoFlow Energy",
        data={
            CONF_AUTH_METHOD: AUTH_METHOD_APP,
            CONF_MODE: MODE_ENHANCED,
            CONF_EMAIL: "test@example.com",
            CONF_PASSWORD: "test_password",
            CONF_USER_ID: "user123",
            CONF_DEVICES: [device],
        },
        unique_id="test@example.com",
    )
    entry.add_to_hass(hass)
    coordinator = EcoFlowDeviceCoordinator(hass, entry, device)
    mqtt = MagicMock()
    mqtt.is_connected.return_value = True
    mqtt.send_proto_set.return_value = True
    mqtt.send_get_all.return_value = True
    coordinator._mqtt_client = mqtt
    return coordinator, mqtt


@contextmanager
def _fast(
    snapshot_s: float = 0.3,
    confirm_s: float = 0.3,
    getall_at: tuple[float, ...] = (0.05, 0.1, 0.15),
) -> Iterator[None]:
    with (
        patch(_SET + "_OCEAN2_SNAPSHOT_TIMEOUT_S", snapshot_s),
        patch(_SET + "_OCEAN2_POWER_SAVING_CONFIRM_S", confirm_s),
        patch(_SET + "_OCEAN2_POWER_SAVING_GETALL_AT_S", getall_at),
    ):
        yield


def _sent_seq(mqtt: MagicMock) -> int:
    headers, _ = decode_header_message(mqtt.send_proto_set.call_args[0][0])
    return int(headers[0]["seq"])


def _expected(mqtt: MagicMock, block: tuple[float, ...]) -> bytes:
    """The frame the builder makes for `block`, with the sequence number sent."""
    return build_ocean2_power_saving_payload(
        int(block[0]), block[1:], SERIAL, seq=_sent_seq(mqtt)
    )


def _sent(mqtt: MagicMock) -> bytes:
    return bytes(mqtt.send_proto_set.call_args[0][0])


def _ack(action_id: int, cmd_ok: bool, seq: int | None) -> bytes:
    """A 254/37 acknowledgement; a refusal is a payload without `cmd_ok`."""
    pdata = encode_field_varint(1, action_id)
    if cmd_ok:
        pdata += encode_field_varint(2, 1)
    header = (
        encode_field_bytes(1, pdata)
        + encode_field_varint(8, 254)
        + encode_field_varint(9, 37)
        + encode_field_varint(12, 1)
    )
    if seq is not None:
        header += encode_field_varint(14, seq)
    return encode_field_bytes(1, header)


async def _until(predicate: Any, what: str) -> None:
    for _ in range(300):
        if predicate():
            # The MQTT thread posts a frame after the clear; one turn of the
            # loop lets the posted clear of the request run first.
            await asyncio.sleep(0)
            return
        await asyncio.sleep(0.01)
    raise AssertionError(what)


async def _start(
    hass: HomeAssistant,
    coordinator: EcoFlowDeviceCoordinator,
    mqtt: MagicMock,
    key: str,
    value: Any,
    fresh: tuple[float, ...] | None = BLOCK_DEEP,
) -> asyncio.Task[bool]:
    """Start a write; answer its get-all with `fresh` (None: stay silent)."""
    wanted = mqtt.send_get_all.call_count + 1
    task = hass.async_create_task(coordinator.async_set_ocean2_power_saving(key, value))
    if fresh is not None:
        await _until(
            lambda: mqtt.send_get_all.call_count >= wanted or task.done(),
            "the write never asked the device",
        )
        if not task.done():
            coordinator._apply_data(_frame(fresh))
    return task


async def _published(mqtt: MagicMock, calls: int = 1) -> None:
    await _until(
        lambda: mqtt.send_proto_set.call_count >= calls, "nothing was published"
    )


def _replace(block: tuple[float, ...], index: int, value: float) -> tuple[float, ...]:
    return block[:index] + (value,) + block[index + 1 :]


class TestBlockComesFromTheFreshFrame:
    async def test_mode_write_changes_one_element_and_resends_the_fresh_six(
        self, hass: HomeAssistant
    ) -> None:
        coordinator, mqtt = _coordinator(hass)
        # The store holds an older block; the frame answering the get-all differs.
        coordinator._apply_data(_frame(BLOCK_DEEP))
        fresh = (0, 750.0, 1600.0, 310.0, 610.0, 320.0, 410.0)

        with _fast():
            task = await _start(
                hass, coordinator, mqtt, "power_saving_mode", "standard", fresh
            )
            await _published(mqtt)
            sent = _sent(mqtt)
            coordinator._apply_data(_frame(_replace(fresh, 0, 2)))
            assert await task is True

        assert sent == build_ocean2_power_saving_payload(
            2, fresh[1:], SERIAL, seq=_sent_seq(mqtt)
        )

    async def test_no_fresh_block_raises_and_publishes_nothing(
        self, hass: HomeAssistant
    ) -> None:
        coordinator, mqtt = _coordinator(hass)
        coordinator._apply_data(_frame(BLOCK_DEEP))  # a stored block is no answer

        with _fast(snapshot_s=0.05):
            task = await _start(
                hass, coordinator, mqtt, "power_saving_entry_w", 800, fresh=None
            )
            with pytest.raises(DeviceValueNotReported):
                await task

        mqtt.send_proto_set.assert_not_called()
        assert mqtt.send_get_all.call_count == 1
        assert not coordinator._device_config_lock.locked()

    async def test_a_frame_without_the_block_does_not_answer(
        self, hass: HomeAssistant
    ) -> None:
        coordinator, mqtt = _coordinator(hass)
        coordinator._apply_data(_frame(BLOCK_DEEP))

        with _fast(snapshot_s=0.1):
            task = hass.async_create_task(
                coordinator.async_set_ocean2_power_saving("power_saving_entry_w", 800)
            )
            await _until(lambda: mqtt.send_get_all.called, "no get-all")
            coordinator._apply_data({"edev_soc_ratio_pct": 80})
            with pytest.raises(DeviceValueNotReported):
                await task

        mqtt.send_proto_set.assert_not_called()


class TestStoreChangesOnlyByAReport:
    async def test_store_is_untouched_by_publish_and_ack_and_old_frames(
        self, hass: HomeAssistant
    ) -> None:
        coordinator, mqtt = _coordinator(hass)
        coordinator._apply_data(_frame(BLOCK_DEEP))

        with _fast(confirm_s=2.0, getall_at=(1.0,)):
            task = await _start(hass, coordinator, mqtt, "power_saving_mode", "off")
            await _published(mqtt)
            assert coordinator.data["power_saving_mode"] == "deep"

            coordinator._check_ocean2_ack(_ack(129, True, _sent_seq(mqtt)))
            await asyncio.sleep(0.05)
            assert coordinator.data["power_saving_mode"] == "deep"
            assert not task.done()

            coordinator._apply_data(_frame(BLOCK_DEEP))  # an old report
            await asyncio.sleep(0.05)
            assert not task.done()
            assert coordinator.data["power_saving_mode"] == "deep"

            coordinator._apply_data(_frame(_replace(BLOCK_DEEP, 0, 3)))
            assert await task is True

        assert coordinator.data["power_saving_mode"] == "off"

    async def test_no_confirmation_asks_three_times_then_raises_untouched(
        self, hass: HomeAssistant, caplog: pytest.LogCaptureFixture
    ) -> None:
        coordinator, mqtt = _coordinator(hass)
        coordinator._apply_data(_frame(BLOCK_DEEP))

        with (
            _fast(confirm_s=0.25, getall_at=(0.05, 0.1, 0.15)),
            caplog.at_level(logging.DEBUG),
        ):
            task = await _start(hass, coordinator, mqtt, "power_saving_exit_w", 2000)
            with pytest.raises(HomeAssistantError) as err:
                await task

        assert err.value.translation_key == "ocean2_power_saving_not_confirmed"
        assert mqtt.send_get_all.call_count == 1 + 3
        assert coordinator.data["power_saving_exit_w"] == 1500.0
        assert coordinator._pending_write is None
        assert not coordinator._device_config_lock.locked()
        assert [
            r
            for r in caplog.records
            if r.levelno >= logging.WARNING
            and r.name.startswith("custom_components.ecoflow_energy")
        ] == []

    async def test_a_cancelled_write_frees_the_lock_and_the_record(
        self, hass: HomeAssistant
    ) -> None:
        coordinator, mqtt = _coordinator(hass)

        with _fast(confirm_s=5.0, getall_at=(4.0,)):
            task = await _start(hass, coordinator, mqtt, "power_saving_mode", "off")
            await _published(mqtt)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        assert coordinator._pending_write is None
        assert coordinator._ocean2_power_saving_seq is None
        assert not coordinator._device_config_lock.locked()


class TestTheLockIsHeldUntilTheReport:
    async def test_second_write_waits_and_carries_the_first_ones_mode(
        self, hass: HomeAssistant
    ) -> None:
        coordinator, mqtt = _coordinator(hass)
        standard = _replace(BLOCK_DEEP, 0, 2)

        with _fast(confirm_s=3.0, getall_at=(2.0,)):
            first = await _start(
                hass, coordinator, mqtt, "power_saving_mode", "deep", standard
            )
            await _published(mqtt)
            second = hass.async_create_task(
                coordinator.async_set_ocean2_power_saving("power_saving_entry_w", 800)
            )
            await asyncio.sleep(0.1)
            # Still waiting for the report of the first: no second get-all.
            assert mqtt.send_get_all.call_count == 1
            assert not second.done()

            coordinator._apply_data(_frame(BLOCK_DEEP))  # the first is reported
            assert await first is True
            await _until(
                lambda: mqtt.send_get_all.call_count >= 2, "second never asked"
            )
            coordinator._apply_data(_frame(BLOCK_DEEP))
            await _published(mqtt, 2)
            sent = _sent(mqtt)
            coordinator._apply_data(_frame(_replace(BLOCK_DEEP, 1, 800.0)))
            assert await second is True

        # Mode 0 (the first write's) is in the second frame, with entry 800.
        assert sent == _expected(mqtt, _replace(BLOCK_DEEP, 1, 800.0))


class TestTheBlockIsNeverStored:
    async def test_block_stays_out_of_the_data_but_feeds_the_write(
        self, hass: HomeAssistant
    ) -> None:
        """The record is read from the frame; the store and the dump never hold it."""
        coordinator, _ = _coordinator(hass)

        coordinator._apply_data(_frame(BLOCK_DEEP))

        assert "_power_saving_set" not in coordinator.data
        assert "_power_saving_set" not in coordinator._device_data
        assert coordinator._ocean2_power_saving_block == BLOCK_DEEP
        assert coordinator.data["power_saving_entry_w"] == 700.0


class TestRefusalAck:
    async def test_refusal_of_this_write_ends_the_wait_without_warning(
        self, hass: HomeAssistant, caplog: pytest.LogCaptureFixture
    ) -> None:
        coordinator, mqtt = _coordinator(hass)

        with _fast(confirm_s=5.0, getall_at=(4.0,)), caplog.at_level(logging.DEBUG):
            task = await _start(hass, coordinator, mqtt, "power_saving_mode", "off")
            await _published(mqtt)
            coordinator._check_ocean2_ack(_ack(129, False, _sent_seq(mqtt)))
            with pytest.raises(ValueError):
                await asyncio.wait_for(task, 1.0)

        assert coordinator._pending_write is None
        assert not coordinator._device_config_lock.locked()
        assert [
            r
            for r in caplog.records
            if r.levelno >= logging.WARNING
            and r.name.startswith("custom_components.ecoflow_energy")
        ] == []

    async def test_other_acks_do_not_end_the_wait(self, hass: HomeAssistant) -> None:
        coordinator, mqtt = _coordinator(hass)

        with _fast(confirm_s=3.0, getall_at=(2.0,)):
            task = await _start(hass, coordinator, mqtt, "power_saving_mode", "off")
            await _published(mqtt)
            seq = _sent_seq(mqtt)
            coordinator._check_ocean2_ack(_ack(17, False, seq))  # Storm Guard
            coordinator._check_ocean2_ack(_ack(129, False, seq + 1))  # older write
            # The reply topic is shared with the app: no number, not ours.
            coordinator._check_ocean2_ack(_ack(129, False, None))
            await asyncio.sleep(0.1)
            assert not task.done()
            coordinator._apply_data(_frame(_replace(BLOCK_DEEP, 0, 3)))
            assert await task is True


class TestLimitsAndRefusals:
    @pytest.mark.parametrize(
        ("key", "value", "ok"),
        [
            ("power_saving_entry_w", 1200, True),  # 1500 - 1200 = 300
            ("power_saving_entry_w", 1201, False),  # 299
            ("power_saving_exit_w", 1000, True),  # 1000 - 700 = 300
            ("power_saving_exit_w", 999, False),  # 299
        ],
    )
    async def test_pair_distance_against_the_fresh_partner(
        self, hass: HomeAssistant, key: str, value: int, ok: bool
    ) -> None:
        coordinator, mqtt = _coordinator(hass)

        with _fast(confirm_s=1.0, getall_at=(0.5,)):
            task = await _start(hass, coordinator, mqtt, key, value)
            if not ok:
                with pytest.raises(ValueError, match="300"):
                    await task
                mqtt.send_proto_set.assert_not_called()
            else:
                await _published(mqtt)
                index = 1 if key == "power_saving_entry_w" else 2
                coordinator._apply_data(_frame(_replace(BLOCK_DEEP, index, value)))
                assert await task is True
        assert not coordinator._device_config_lock.locked()

    @pytest.mark.parametrize("wire", [2, 3])
    async def test_threshold_refused_unless_the_fresh_report_says_deep(
        self, hass: HomeAssistant, wire: int
    ) -> None:
        coordinator, mqtt = _coordinator(hass)

        with _fast():
            task = await _start(
                hass,
                coordinator,
                mqtt,
                "power_saving_entry_w",
                800,
                _replace(BLOCK_DEEP, 0, wire),
            )
            with pytest.raises(ValueError, match="Deep"):
                await task

        mqtt.send_proto_set.assert_not_called()
        assert not coordinator._device_config_lock.locked()

    @pytest.mark.parametrize(
        ("key", "value"),
        [
            ("power_saving_exit_w", 10001),
            ("power_saving_entry_w", 650.5),  # whole watts only
            ("power_saving_entry_w", 9701),  # max - 300 = 9700
            ("power_saving_entry_w", -1),
            ("power_saving_exit_w", 299),
            ("power_saving_mode", "eco"),
            ("power_saving_other", 1),
        ],
    )
    async def test_out_of_range_is_refused_before_anything_is_sent(
        self, hass: HomeAssistant, key: str, value: Any
    ) -> None:
        coordinator, mqtt = _coordinator(hass)

        with pytest.raises(ValueError):
            await coordinator.async_set_ocean2_power_saving(key, value)

        mqtt.send_get_all.assert_not_called()
        mqtt.send_proto_set.assert_not_called()

    async def test_the_limit_itself_is_allowed(self, hass: HomeAssistant) -> None:
        coordinator, mqtt = _coordinator(hass)
        fresh = _replace(BLOCK_DEEP, 2, 9000.0)

        with _fast(confirm_s=1.0, getall_at=(0.5,)):
            task = await _start(
                hass, coordinator, mqtt, "power_saving_exit_w", 10000, fresh
            )
            await _published(mqtt)
            coordinator._apply_data(_frame(_replace(fresh, 2, 10000.0)))
            assert await task is True

    async def test_a_reported_value_above_the_limit_is_resent_by_a_mode_write(
        self, hass: HomeAssistant
    ) -> None:
        coordinator, mqtt = _coordinator(hass)
        parallel = _replace(BLOCK_DEEP, 2, 15000.0)

        with _fast(confirm_s=1.0, getall_at=(0.5,)):
            task = await _start(
                hass, coordinator, mqtt, "power_saving_mode", "standard", parallel
            )
            await _published(mqtt)
            sent = _sent(mqtt)
            coordinator._apply_data(_frame(_replace(parallel, 0, 2)))
            assert await task is True

        assert sent == build_ocean2_power_saving_payload(
            2, parallel[1:], SERIAL, seq=_sent_seq(mqtt)
        )

    @pytest.mark.parametrize(
        ("key", "value", "reported"),
        [
            ("power_saving_mode", "deep", BLOCK_DEEP),
            ("power_saving_entry_w", 700, BLOCK_DEEP),
            ("power_saving_exit_w", 1500, BLOCK_DEEP),
            # What would confirm the write also counts as already set.
            ("power_saving_entry_w", 700, _replace(BLOCK_DEEP, 1, 700.03)),
        ],
    )
    async def test_the_value_already_reported_sends_nothing(
        self,
        hass: HomeAssistant,
        key: str,
        value: Any,
        reported: tuple[float, ...],
    ) -> None:
        coordinator, mqtt = _coordinator(hass)

        with _fast():
            task = await _start(hass, coordinator, mqtt, key, value, reported)
            assert await task is True

        mqtt.send_proto_set.assert_not_called()
        assert not coordinator._device_config_lock.locked()

    async def test_mqtt_down_returns_false(self, hass: HomeAssistant) -> None:
        coordinator, mqtt = _coordinator(hass)
        mqtt.is_connected.return_value = False

        result = await coordinator.async_set_ocean2_power_saving(
            "power_saving_mode", "off"
        )

        assert result is False
        mqtt.send_get_all.assert_not_called()

    async def test_a_model_without_the_column_is_refused(
        self, hass: HomeAssistant
    ) -> None:
        coordinator, mqtt = _coordinator(hass, serial="RE41TEST00000001")

        with pytest.raises(ValueError):
            await coordinator.async_set_ocean2_power_saving("power_saving_mode", "off")

        mqtt.send_get_all.assert_not_called()


class TestColumn:
    def test_only_the_re11_carries_the_limit(self) -> None:
        re11 = ocean2_controls(SERIAL)
        assert re11 is not None
        assert re11.power_saving_max_w == 10000
        for prefix in ("RE41", "RE43", "RE17", "RE42"):
            row = ocean2_controls(prefix + "TEST00000001")
            assert row is None or row.power_saving_max_w is None
            assert not supports_ocean2_power_saving(prefix + "TEST00000001")
        assert supports_ocean2_power_saving(SERIAL)


class TestOnlyAFrameAfterTheRequestAnswers:
    async def test_a_report_queued_before_the_request_is_not_the_answer(
        self, hass: HomeAssistant
    ) -> None:
        """A frame already posted to the loop when the request leaves is old.

        The request clears the event on the loop, in order with the frames the
        MQTT thread posts: the queued report (exit 111 W) runs before the
        clear and is not the block this write is built on.
        """
        coordinator, mqtt = _coordinator(hass)
        stale = _replace(BLOCK_DEEP, 3, 111.0)
        real = hass.async_add_executor_job
        posted: list[int] = []

        def job(target: Any, *args: Any) -> Any:
            if not posted:
                posted.append(1)
                hass.loop.call_soon(coordinator._apply_data, _frame(stale))
            return real(target, *args)

        with (
            _fast(confirm_s=1.0, getall_at=(0.9,)),
            patch.object(hass, "async_add_executor_job", side_effect=job),
        ):
            task = hass.async_create_task(
                coordinator.async_set_ocean2_power_saving("power_saving_exit_w", 2000)
            )
            await _until(lambda: mqtt.send_get_all.call_count, "no get-all")
            await asyncio.sleep(0.02)
            coordinator._apply_data(_frame(BLOCK_DEEP))
            await _published(mqtt)
            sent = _sent(mqtt)
            wanted = _expected(mqtt, _replace(BLOCK_DEEP, 2, 2000.0))
            coordinator._apply_data(_frame(_replace(BLOCK_DEEP, 2, 2000.0)))
            assert await task is True

        assert sent == wanted

    @pytest.mark.parametrize("at", ["lock", "snapshot", "report"])
    async def test_shutdown_ends_the_write(self, hass: HomeAssistant, at: str) -> None:
        coordinator, mqtt = _coordinator(hass)

        with _fast(snapshot_s=0.5, confirm_s=2.0, getall_at=()):
            if at == "lock":
                # Queued behind another write when the unload starts.
                await coordinator._device_config_lock.acquire()
                task = hass.async_create_task(
                    coordinator.async_set_ocean2_power_saving(
                        "power_saving_mode", "off"
                    )
                )
                await asyncio.sleep(0)
                coordinator._shutdown = True
                coordinator._device_config_lock.release()
                assert await task is False
                mqtt.send_get_all.assert_not_called()
            elif at == "snapshot":
                task = await _start(
                    hass, coordinator, mqtt, "power_saving_mode", "off", None
                )
                await _until(lambda: mqtt.send_get_all.call_count, "no get-all")
                await asyncio.sleep(0.02)
                coordinator._shutdown = True
                coordinator._apply_data(_frame())
                assert await asyncio.wait_for(task, 1) is False
                mqtt.send_proto_set.assert_not_called()
            else:
                task = await _start(hass, coordinator, mqtt, "power_saving_mode", "off")
                await _published(mqtt)
                await coordinator.async_shutdown()
                with pytest.raises(HomeAssistantError):
                    await asyncio.wait_for(task, 1)

        assert not coordinator._device_config_lock.locked()


class TestEveryEndingIsSettled:
    @pytest.mark.parametrize("said", ["report", "refusal", "silence"])
    async def test_a_failed_publish_reads_what_the_unit_said(
        self, hass: HomeAssistant, said: str
    ) -> None:
        """The broker's answer comes after the unit's: the future decides."""
        coordinator, mqtt = _coordinator(hass)

        def publish(payload: bytes, wait: bool = False) -> bool:
            seq = int(decode_header_message(payload)[0][0]["seq"])
            if said == "report":
                hass.loop.call_soon_threadsafe(
                    coordinator._apply_data, _frame(_replace(BLOCK_DEEP, 0, 3))
                )
            if said == "refusal":
                coordinator._check_ocean2_ack(_ack(129, False, seq))
            time.sleep(0.03)  # the real publish waits for the broker
            return False

        mqtt.send_proto_set = publish
        with _fast():
            task = await _start(hass, coordinator, mqtt, "power_saving_mode", "off")
            if said == "refusal":
                with pytest.raises(ValueError, match="refused"):
                    await task
            else:
                # Heard: the write took effect. Silence: nothing is known.
                assert await task is (said == "report")

        assert coordinator._pending_write is None
        assert not coordinator._device_config_lock.locked()

    async def test_a_refusal_during_a_cancel_is_read(self, hass: HomeAssistant) -> None:
        coordinator, mqtt = _coordinator(hass)
        unread: list[str] = []
        previous = hass.loop.get_exception_handler()
        hass.loop.set_exception_handler(lambda _l, ctx: unread.append(ctx["message"]))

        with _fast(confirm_s=5.0, getall_at=(4.0,)):
            task = await _start(hass, coordinator, mqtt, "power_saving_mode", "off")
            await _published(mqtt)
            await asyncio.sleep(0.02)
            coordinator._ocean2_power_saving_refused(_sent_seq(mqtt))
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        del task
        await asyncio.sleep(0)
        gc.collect()
        await asyncio.sleep(0)
        hass.loop.set_exception_handler(previous)

        assert unread == []
        assert not coordinator._device_config_lock.locked()

    async def test_the_window_starts_at_the_send(self, hass: HomeAssistant) -> None:
        """A slow publish uses up the window: no new full wait after it."""
        coordinator, mqtt = _coordinator(hass)
        waits: list[float | None] = []
        real = asyncio.wait

        async def recording(fs: Any, *, timeout: float | None = None) -> Any:
            waits.append(timeout)
            return await real(fs, timeout=timeout)

        def publish(payload: bytes, wait: bool = False) -> bool:
            time.sleep(0.15)  # longer than the 0.1 s window
            return True

        mqtt.send_proto_set = publish
        with (
            _fast(confirm_s=0.1, getall_at=()),
            patch(_SET + "asyncio.wait", recording),
        ):
            task = await _start(hass, coordinator, mqtt, "power_saving_mode", "off")
            with pytest.raises(HomeAssistantError):
                await task

        assert waits == [0.0]
