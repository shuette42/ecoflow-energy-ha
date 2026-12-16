"""A SET reply is captured before anything that could keep it out of the capture.

The debug line of the reply path masks the frame, which is a full pass over its
bytes. It is built only when the line is emitted, and it runs after the
capture, so a failure in it cannot cost the diagnostics download the reply.
"""

from __future__ import annotations

import logging
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ecoflow_energy.coordinator import EcoFlowDeviceCoordinator
from custom_components.ecoflow_energy.ecoflow.frame_capture import sanitize_frame

from .conftest import MOCK_POWEROCEAN_DEVICE

_INGEST = "custom_components.ecoflow_energy.coordinator.mqtt_ingest"


def _frame(sn: str) -> bytes:
    """A protobuf-shaped frame that carries the serial in ASCII."""
    return b"\x0a" + bytes([len(sn)]) + sn.encode()


class TestSetReplyCaptureOrder:
    async def test_without_debug_the_reply_is_captured_and_not_masked_for_the_log(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        topic = f"/app/user123/{coordinator.device_sn}/thing/property/set_reply"

        with (
            patch(f"{_INGEST}.sanitize_frame", wraps=sanitize_frame) as spy,
            caplog.at_level(logging.INFO, logger=_INGEST),
        ):
            coordinator._on_mqtt_message(topic, _frame(coordinator.device_sn))

        assert [frame["topic"] for frame in coordinator.raw_frames] == ["set_reply"]
        assert spy.call_count == 0

    async def test_with_debug_the_line_is_masked_once(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The control of the test above: the spy does see the debug path."""
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        topic = f"/app/user123/{coordinator.device_sn}/thing/property/set_reply"

        with (
            patch(f"{_INGEST}.sanitize_frame", wraps=sanitize_frame) as spy,
            caplog.at_level(logging.DEBUG, logger=_INGEST),
        ):
            coordinator._on_mqtt_message(topic, _frame(coordinator.device_sn))

        assert spy.call_count == 1
        assert coordinator.device_sn not in caplog.text

    async def test_a_failing_debug_line_does_not_cost_the_capture(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        enhanced_config_entry.add_to_hass(hass)
        coordinator = EcoFlowDeviceCoordinator(
            hass, enhanced_config_entry, MOCK_POWEROCEAN_DEVICE
        )
        topic = f"/app/user123/{coordinator.device_sn}/thing/property/set_reply"

        with (
            patch(f"{_INGEST}.sanitize_frame", side_effect=RuntimeError("boom")),
            caplog.at_level(logging.DEBUG, logger=_INGEST),
            pytest.raises(RuntimeError, match="boom"),
        ):
            coordinator._on_mqtt_message(topic, _frame(coordinator.device_sn))

        assert [frame["topic"] for frame in coordinator.raw_frames] == ["set_reply"]
