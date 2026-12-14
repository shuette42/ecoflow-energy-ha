"""The Stream ingest hands the parser the coordinator's own serial.

A charge task of a linked system lists each unit's SoC target and power, and
the parser reads the entry with that serial (Stream work mode and task list,
read only).
"""

from __future__ import annotations

from unittest.mock import patch

from homeassistant.core import HomeAssistant

from tests.ha.test_powerheat_coordinator import _ocean

PROTO = (
    "custom_components.ecoflow_energy.coordinator.mqtt_ingest"
    ".parse_stream_proto_message"
)


async def test_the_parser_gets_the_coordinators_own_serial(
    hass: HomeAssistant,
) -> None:
    coordinator = _ocean(hass)
    coordinator._enhanced_mode = True

    with patch(PROTO, return_value={"soc_pct": 50}) as parse:
        coordinator._parse_stream_proto(b"frame")

    parse.assert_called_once_with(b"frame", coordinator.device_sn)
    assert coordinator.device_sn
