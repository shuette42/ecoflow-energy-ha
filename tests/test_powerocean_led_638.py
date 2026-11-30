"""PowerOcean LED brightness: the 96/8 reading and the 96/119 write (Discussion #638).

No recording is stored in the repo. Every frame below is built in code from
the values quoted in the discussion: a 96/8 report carrying field 152
`ems_ctrl_led_bright`, sometimes next to the undeclared field 151 = 1, and a
96/119 write whose payload is `08 01 10 <level>` under the header the app
sent (no check_type, product_id 1, version 19, from "android").
"""

from __future__ import annotations

from typing import Any

import pytest
from ecoflow_energy.ecoflow.const import (
    DEVICE_TYPE_POWEROCEAN,
    supports_powerocean_led_write,
)
from ecoflow_energy.ecoflow.energy_stream import (
    build_powerocean_led_brightness_payload,
)
from ecoflow_energy.ecoflow.parsers.powerocean_proto import remap_bp_keys
from ecoflow_energy.ecoflow.proto.decoder import decode_header_message
from ecoflow_energy.ecoflow.proto.ecocharge_pb2 import JTS1EmsChangeReport
from ecoflow_energy.ecoflow.proto.runtime import decode_proto_runtime_headers
from ecoflow_energy.ecoflow.proto_encoding import (
    encode_field_bytes,
    encode_field_varint,
)

_KEY = "ems_led_brightness"


def _envelope(pdata: bytes, cmd_func: int, cmd_id: int) -> bytes:
    header = (
        encode_field_bytes(1, pdata)
        + encode_field_varint(8, cmd_func)
        + encode_field_varint(9, cmd_id)
    )
    return encode_field_bytes(1, header)


def _sensor_keys(pdata: bytes) -> dict[str, Any]:
    """Run a 96/8 payload through the runtime decoder and the sensor remap."""
    frame = _envelope(pdata, 96, 8)
    decoded = decode_proto_runtime_headers(frame, device_type=DEVICE_TYPE_POWEROCEAN)
    (result,) = [r for r in decoded if r.parse_path == "typed_runtime:ems_change"]
    raw = {k: v for k, v in result.mapped.items() if not k.startswith("_")}
    return remap_bp_keys(raw, {}, "HJ31")


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


def test_echo_with_field_152_maps_to_the_sensor_key() -> None:
    """The single-field echo after an app write, level 40, built in code."""
    pdata = JTS1EmsChangeReport(ems_ctrl_led_bright=40).SerializeToString()
    assert _sensor_keys(pdata) == {_KEY: 40}


def test_report_with_neighbour_field_151_maps_only_152() -> None:
    """Field 151 = 1 sits next to 152 in every report; it is not declared.

    Built in code: the pb2 bytes for level 10 plus a raw varint for 151.
    """
    pdata = JTS1EmsChangeReport(
        ems_ctrl_led_bright=10
    ).SerializeToString() + encode_field_varint(151, 1)
    keys = _sensor_keys(pdata)
    assert keys[_KEY] == 10
    assert all("151" not in k for k in keys)


def test_report_without_152_publishes_no_led_key() -> None:
    """A 96/8 that carries another field only leaves the LED key untouched."""
    pdata = JTS1EmsChangeReport(sys_grid_sta=1).SerializeToString()
    keys = _sensor_keys(pdata)
    assert keys
    assert _KEY not in keys


# ---------------------------------------------------------------------------
# Write payload
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("level", "pdata_hex"),
    [(10, "0801100a"), (40, "08011028"), (100, "08011064")],
)
def test_builder_pdata_matches_the_quoted_bytes(level: int, pdata_hex: str) -> None:
    headers, _ = decode_header_message(
        build_powerocean_led_brightness_payload(level, seq=7, device_sn="HJ31")
    )
    assert headers[0]["pdata"] == pdata_hex


def test_builder_header_matches_the_app_write() -> None:
    """src 32, dest 96, version 19, product_id 1, android, no check_type."""
    headers, _ = decode_header_message(
        build_powerocean_led_brightness_payload(40, seq=7, device_sn="HJ31")
    )
    header = headers[0]
    assert header.get("check_type") is None
    expected = {
        "src": 32,
        "dest": 96,
        "d_src": 1,
        "d_dest": 1,
        "cmd_func": 96,
        "cmd_id": 119,
        "data_len": 4,
        "need_ack": 1,
        "seq": 7,
        "product_id": 1,
        "version": 19,
        "payload_ver": 1,
        "from": "android",
        "device_sn": "HJ31",
    }
    assert {k: header.get(k) for k in expected} == expected


@pytest.mark.parametrize("bad", [9, 101, True, 10.5])
def test_builder_refuses_values_outside_the_written_range(bad: Any) -> None:
    with pytest.raises(ValueError):
        build_powerocean_led_brightness_payload(bad, seq=7, device_sn="HJ31")


# ---------------------------------------------------------------------------
# Write gate
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("serial", "allowed"),
    [("HJ31", True), ("hj31", True), ("HJ37", False), ("R371", False), ("", False)],
)
def test_write_gate_admits_hj31_only(serial: str, allowed: bool) -> None:
    assert supports_powerocean_led_write(serial) is allowed
