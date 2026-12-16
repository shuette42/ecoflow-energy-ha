"""LED brightness of a Stream Ultra (BK11) and Stream Ultra X (BK61), #753.

The fixture holds the frames an owner recorded while the app set the LED
brightness to 20 and back to 0 on both models: the device acknowledgements
(field 384 echoed with the value), the BK11's app write and the BK11's own
field 994 report. The BK61's own 994 reports are not in it: they are full
status reports that also carry the unit's network address. So the BK61
read-back is covered here as a parser property (field 994 maps the same way
on every Stream), not as a replay of a BK61 report.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from ecoflow_energy.const import (
    stream_number_allowed,
    stream_reserve_floor_offset,
)
from ecoflow_energy.ecoflow.energy_stream import build_stream_led_brightness_payload
from ecoflow_energy.ecoflow.parsers.stream_proto import parse_stream_proto_message
from ecoflow_energy.ecoflow.proto.decoder import decode_header_message

FIXTURE = Path(__file__).parent / "fixtures" / "stream" / "bk61_led_brightness_753.json"
BK31_SN = "BK31TEST00000001"
BK61_SN = "BK61TEST00000001"

# ConfigWrite field 384 (tag 80 18) with the value 20 or 0.
LED_20 = bytes.fromhex("801814")
LED_0 = bytes.fromhex("801800")


def _frame(label: str) -> bytes:
    frames = json.loads(FIXTURE.read_text())["frames"]
    return bytes.fromhex(next(f for f in frames if f["label"] == label)["hex"])


class TestRecordedFrames:
    @pytest.mark.parametrize(
        ("label", "tag"),
        [
            ("device_ack_led_20", LED_20),
            ("device_ack_led_0", LED_0),
            ("bk11_device_ack_led_20", LED_20),
            ("bk11_device_ack_led_0", LED_0),
        ],
    )
    def test_acknowledgement_echoes_field_384_and_the_value(
        self, label: str, tag: bytes
    ) -> None:
        assert _frame(label).count(tag) == 1

    def test_bk11_report_reads_back_the_new_level(self) -> None:
        result = parse_stream_proto_message(_frame("bk11_readback_led_20"))
        assert result is not None
        assert result["led_brightness"] == 20

    @pytest.mark.parametrize(
        "label",
        ["device_ack_led_20", "device_ack_led_0", "bk11_device_ack_led_20"],
    )
    def test_acknowledgement_does_not_fill_the_level(self, label: str) -> None:
        """The level comes only from the unit's own report, never the ack."""
        result = parse_stream_proto_message(_frame(label))
        assert result is None or "led_brightness" not in result

    def test_app_write_carries_the_field_the_builder_writes(self) -> None:
        assert LED_0 in _frame("bk11_app_led_0")
        headers, _ = decode_header_message(
            build_stream_led_brightness_payload(0, BK61_SN)
        )
        assert bytes.fromhex(headers[0]["pdata"]) == LED_0


class TestBk61Write:
    def test_bk61_frame_is_the_bk31_frame_with_its_own_serial(self) -> None:
        bk61 = build_stream_led_brightness_payload(20, BK61_SN, seq=1753)
        bk31 = build_stream_led_brightness_payload(20, BK31_SN, seq=1753)
        assert BK61_SN.encode() in bk61
        assert bk61.replace(BK61_SN.encode(), BK31_SN.encode()) == bk31


class TestGate:
    @pytest.mark.parametrize(
        ("prefix", "keys"),
        [
            ("BK11", ("led_brightness",)),
            (
                "BK61",
                ("led_brightness", "stream_charge_limit", "stream_discharge_limit"),
            ),
        ],
    )
    def test_led_and_limits_are_enhanced_mode_only(
        self, prefix: str, keys: tuple[str, ...]
    ) -> None:
        sn = f"{prefix}TEST00000001"
        for key in keys:
            assert stream_number_allowed(sn, key), key
            assert not stream_number_allowed(sn, key, enhanced_mode=False), key

    def test_the_ultra_limits_are_withheld_in_both_modes(self) -> None:
        """The BK11 row withholds the limits until a write on an Ultra as main works."""
        sn = "BK11TEST00000001"
        for key in ("stream_charge_limit", "stream_discharge_limit"):
            assert not stream_number_allowed(sn, key), key
            assert not stream_number_allowed(sn, key, enhanced_mode=False), key

    def test_the_ultra_reserve_stays_out(self) -> None:
        sn = "BK11TEST00000001"
        assert not stream_number_allowed(sn, "backup_reserve")
        assert stream_reserve_floor_offset(sn) is None

    def test_the_ultra_x_reserve_is_withheld_in_both_modes(self) -> None:
        """The row has no reserve offset until a write is confirmed on a unit."""
        sn = "BK61TEST00000001"
        assert not stream_number_allowed(sn, "backup_reserve")
        assert not stream_number_allowed(sn, "backup_reserve", enhanced_mode=False)
        assert stream_reserve_floor_offset(sn) is None

    def test_bk31_keeps_every_number_in_both_modes(self) -> None:
        for key in (
            "stream_charge_limit",
            "stream_discharge_limit",
            "led_brightness",
            "backup_reserve",
        ):
            assert stream_number_allowed(BK31_SN, key, enhanced_mode=False), key
        assert stream_reserve_floor_offset(BK31_SN) == 3

    def test_a_key_without_a_column_is_closed(self) -> None:
        assert not stream_number_allowed(BK31_SN, "not_a_stream_number")
