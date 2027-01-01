"""The Ocean 2 Backup Reserve read-only sensor on variants without the number.

The Backup Reserve number exists only where a write is on record
(`OCEAN2_CONTROLS`: RE11, RE16, RE17, RE41, RE43). The unit reports the reserve
on every variant (field 10 of 254/39), so variants without the number (RE42)
show it as a read-only sensor. The recorded frames are the two 254/39 pushes of
an RE17 that followed an app change of the reserve (`fixtures/ocean2/
re17_backup_reserve_frames.json`, discussion #892).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from ecoflow_energy.const import (
    OCEAN2_SENSORS,
    ocean2_reserve_readback_defs,
    supports_ocean2_reserve,
)
from ecoflow_energy.ecoflow.parsers.ocean2_proto import parse_ocean2_proto_message

# Placeholder serials: only the first four characters decide the variant.
RE42_SN = "RE42TEST0001"
WITH_NUMBER = (
    "RE11TEST0001",
    "RE16TEST0001",
    "RE17TEST0001",
    "RE41TEST0001",
    "RE43TEST0001",
)


def _recorded() -> dict[str, bytes]:
    """The recorded frames of the RE17 fixture, by tag."""
    path = Path(__file__).parent / "fixtures" / "ocean2"
    frames = json.loads((path / "re17_backup_reserve_frames.json").read_text())[
        "frames"
    ]
    return {f["tag"]: bytes.fromhex(f["hex"]) for f in frames}


def _parsed(frame: bytes) -> dict[str, Any]:
    parsed = parse_ocean2_proto_message(frame)
    assert parsed is not None
    return parsed


@pytest.mark.parametrize("serial", [RE42_SN])
def test_variants_without_the_number_get_a_read_only_sensor(serial: str) -> None:
    assert not supports_ocean2_reserve(serial)
    (sensor,) = ocean2_reserve_readback_defs(serial)
    assert sensor.key == "backup_reserve_pct"
    assert sensor.name == "Backup Reserve"
    assert sensor.unit == "%"
    assert sensor.state_class is None
    assert sensor.enhanced_only is True
    assert sensor.accessory is True


@pytest.mark.parametrize("serial", WITH_NUMBER)
def test_variants_with_the_number_get_no_second_entity(serial: str) -> None:
    assert supports_ocean2_reserve(serial)
    assert ocean2_reserve_readback_defs(serial) == []


def test_an_empty_serial_gets_nothing() -> None:
    assert ocean2_reserve_readback_defs("") == []


def test_the_sensor_key_does_not_clash_with_an_existing_ocean2_sensor() -> None:
    assert all(sensor.key != "backup_reserve_pct" for sensor in OCEAN2_SENSORS)


def test_the_recorded_re17_pushes_carry_the_reserve() -> None:
    frames = _recorded()
    assert _parsed(frames["re17_property_reserve_7"])["backup_reserve_pct"] == 7
    after_50 = _parsed(frames["re17_property_reserve_50"])
    assert after_50["backup_reserve_pct"] == 50
    assert after_50["edev_soc_ratio_pct"] == 50
