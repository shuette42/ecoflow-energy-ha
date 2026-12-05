"""Battery Cycles and grid state sources on a Stream (#702).

Standard Mode reads both from the JSON push; a binary report on the same
connection must not supply them. A restored cycle count is no floor for the
first live reading after a restart, so a replaced pack shows its own count.
"""

from __future__ import annotations

from unittest.mock import patch

from homeassistant.core import HomeAssistant

from tests.ha.test_powerheat_coordinator import _ocean

PROTO = (
    "custom_components.ecoflow_energy.coordinator.mqtt_ingest"
    ".parse_stream_proto_message"
)
BINARY = {"bms_cycles": 120, "grid_connection_state": "grid_in", "soc_pct": 50}


async def test_standard_mode_takes_cycles_and_grid_state_from_json_only(
    hass: HomeAssistant,
) -> None:
    coordinator = _ocean(hass)
    coordinator._enhanced_mode = False

    with patch(PROTO, return_value=dict(BINARY)):
        parsed = coordinator._parse_stream_proto(b"")

    assert parsed == {"soc_pct": 50}


async def test_enhanced_mode_keeps_cycles_and_grid_state_from_protobuf(
    hass: HomeAssistant,
) -> None:
    coordinator = _ocean(hass)
    coordinator._enhanced_mode = True

    with patch(PROTO, return_value=dict(BINARY)):
        parsed = coordinator._parse_stream_proto(b"")

    assert parsed == BINARY


async def test_a_restored_cycle_count_does_not_hide_a_replaced_pack(
    hass: HomeAssistant,
) -> None:
    """A restored count is no floor: a replaced pack's lower count shows."""
    coordinator = _ocean(hass)
    coordinator.seed_energy_total("bms_cycles", 500.0)

    coordinator._apply_data({"bms_cycles": 1})
    assert coordinator._device_data["bms_cycles"] == 1

    coordinator._apply_data({"bms_cycles": 2})
    assert coordinator._device_data["bms_cycles"] == 2
