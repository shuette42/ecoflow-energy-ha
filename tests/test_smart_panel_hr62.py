"""The US OCEAN Smart Panel (`HR62`) routes to the HR61 panel parser."""

from __future__ import annotations

import pytest

from ecoflow_energy.ecoflow.const import (
    DEVICE_TYPE_SMART_PANEL_40,
    get_device_name,
    get_device_type,
)
from ecoflow_energy.ecoflow.parsers.smart_panel_40_proto import (
    parse_hr61_proto_message,
)

_HR62_SN = "HR62TESTDUMMYAAA"

# One 254/21 property push captured from a live HR62 panel (serial bytes in the
# header replaced with "X").
_FRAME = bytes.fromhex(
    "0ab5020ad8019d2000a8e144a52094192345ad2052164944fd2752164944dd3252164944e5"
    "3b0000ea42953ccc5c98449d3ccdf40d44a53c327b8843ad3c32232cc4b53c01e2bb44bd3c"
    "99238144ba410f0d0000e44215b6535ec41d00001041c2410a0d0000e642158a227841ca41"
    "0f0d0000dc4215b7d035c41d00001041d2410a0d0000dc42153ddca8c1da410a0d0000e642"
    "1575596241e2410f0d0000e642156d9cf0431d00008040ea410a0d0000dc42155b35b1c1f2"
    "410f0d0000dc421563f7a0431d00004040dd4c7d7acfc4e54cd8335044e85ca263f05ce547"
    "100b182020012801380340fe01481550d8015801708f017881be01800104880101c2011058"
    "585858585858585858585858585858ca011058585858585858585858585858585858d20110"
    "58585858585858585858585858585858"
)


def test_hr62_serial_maps_to_the_panel_type() -> None:
    assert get_device_type("", _HR62_SN) == DEVICE_TYPE_SMART_PANEL_40
    assert get_device_name("", _HR62_SN) == "OCEAN Smart Panel"


def test_hr62_frame_decodes_on_the_panel_table() -> None:
    parsed = parse_hr61_proto_message(_FRAME)
    assert parsed is not None
    # Four two-pole circuits on blocks 33-40, voltage/power/current each.
    for n in range(33, 41):
        assert f"circuit_{n}_voltage_v" in parsed
        assert f"circuit_{n}_power_w" in parsed
    assert parsed["grid_l1_voltage_v"] == pytest.approx(117.0)
    # The generating pair (38 + 40, negative after the consumption-positive
    # flip) equals the system PV total on the same frame.
    pv_pair = -(parsed["circuit_38_power_w"] + parsed["circuit_40_power_w"])
    assert pv_pair == pytest.approx(parsed["pv_power_w"], abs=2)
    # Load balance: load = grid + pv - battery (no battery here).
    assert parsed["load_power_w"] == pytest.approx(
        parsed["grid_power_w"] + parsed["pv_power_w"], abs=2
    )
