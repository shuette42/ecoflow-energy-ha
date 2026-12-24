"""Delta 3 USB output switch: which units get the entity (#685, #791).

The switch is offered on P231 and P351 only, through an allowlist, so a new
Delta 3 prefix does not get it by default. The parser and command tests live
in tests/test_delta3_usb_switch.py, which needs no Home Assistant.
"""

from __future__ import annotations

import pytest

from custom_components.ecoflow_energy.const import (
    DELTA3_SWITCHES,
    DELTA3_USB_CONTROL_PREFIXES,
    supports_delta3_usb_switch,
)
from custom_components.ecoflow_energy.ecoflow.const import DEVICE_TYPE_DELTA3
from custom_components.ecoflow_energy.switch import _get_switch_defs

P231_SN = "P231TESTDUMMY001"
P351_SN = "P351TESTDUMMY001"


class TestGate:
    def test_allowlist_is_p231_and_p351(self) -> None:
        assert frozenset({"P231", "P351"}) == DELTA3_USB_CONTROL_PREFIXES
        assert supports_delta3_usb_switch(P231_SN)
        assert supports_delta3_usb_switch("p231testdummy001")
        assert supports_delta3_usb_switch(P351_SN)
        assert supports_delta3_usb_switch("p351testdummy001")
        assert not supports_delta3_usb_switch("")

    def test_switch_only_for_listed_prefixes(self) -> None:
        for sn in (P231_SN, P351_SN):
            keys = [d.key for d in _get_switch_defs(DEVICE_TYPE_DELTA3, sn)]
            assert "usb_out_switch" in keys, sn
        for sn in (
            "P232TESTDUMMY001",  # same first three characters as P231
            "P352TESTDUMMY001",  # same first three characters as P351
            "P321TESTDUMMY001",
            "P322TESTDUMMY001",
            "D3N1TESTDUMMY001",
            "D3M1TESTDUMMY001",
            "D511TESTDUMMY001",
            "R655TESTDUMMY001",
            "",
        ):
            keys = [d.key for d in _get_switch_defs(DEVICE_TYPE_DELTA3, sn)]
            assert "usb_out_switch" not in keys, sn

    @pytest.mark.parametrize("sn", [P231_SN, P351_SN])
    def test_switch_is_enhanced_only_and_reads_usb_flow(self, sn: str) -> None:
        (usb,) = [
            d
            for d in _get_switch_defs(DEVICE_TYPE_DELTA3, sn)
            if d.key == "usb_out_switch"
        ]
        assert usb.enhanced_only is True
        assert usb.state_key == "usb_out_flow"

    @pytest.mark.parametrize("sn", [P231_SN, P351_SN])
    def test_existing_switches_unchanged(self, sn: str) -> None:
        """Listed prefixes keep every existing Delta 3 switch in order."""
        defs = _get_switch_defs(DEVICE_TYPE_DELTA3, sn)
        assert defs[: len(DELTA3_SWITCHES)] == DELTA3_SWITCHES
        assert [d.key for d in defs[len(DELTA3_SWITCHES) :]] == ["usb_out_switch"]
        assert _get_switch_defs(DEVICE_TYPE_DELTA3, "D3M1TESTDUMMY001") == (
            DELTA3_SWITCHES
        )
