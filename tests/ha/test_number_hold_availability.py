"""The hold after a write keeps a number's value, never its availability.

For five seconds after a change a number ignores reports, so the old value does
not flash back. A device that goes offline in that time must still show as
unavailable at once, on every device family. The Stream limits have their own
tests; this one uses a Delta 3 number, whose availability has no role in it.
"""

from __future__ import annotations

import time
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant

from .test_delta3_port_priority_entities import (
    DELTA3_MAX_PLUS,
    REPORTED,
    _coordinator,
    _number,
)


@pytest.mark.parametrize(("device_available", "writes"), [(False, 1), (True, 0)])
async def test_a_held_number_writes_only_an_availability_change(
    hass: HomeAssistant, device_available: bool, writes: int
) -> None:
    coordinator, _ = _coordinator(hass, DELTA3_MAX_PLUS, REPORTED)
    number = _number(coordinator, "port_priority_ac1_soc")
    assert number.available
    number._last_written_available = True
    number._optimistic_lock_until = time.monotonic() + 5
    written = MagicMock()

    with (
        patch.object(number, "_write_state_always", written),
        patch.object(
            type(number), "available", property(lambda _self: device_available)
        ),
    ):
        number._handle_coordinator_update()

    assert written.call_count == writes
