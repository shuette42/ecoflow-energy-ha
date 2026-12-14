"""A rare app write survives the periodic writes of its own type (#835).

The recording keeps a thinned history per message type plus a few frames
that said something new. App writes used to offer the novelty test nothing,
so on a Stream Ultra X, where the app repeats two `254/17` writes every few
minutes, the one Backup Reserve write of the session was thinned away.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ecoflow_energy.coordinator import EcoFlowDeviceCoordinator
from custom_components.ecoflow_energy.ecoflow import frame_capture
from custom_components.ecoflow_energy.ecoflow.proto_encoding import (
    encode_field_bytes,
    encode_field_varint,
)

from .conftest import MOCK_STREAM_DEVICE

_FIXTURE = (
    Path(__file__).parent.parent
    / "fixtures"
    / "stream_bk"
    / "stream_bk61_app_writes_masked.json"
)

_DEVICE: dict[str, Any] = {
    **MOCK_STREAM_DEVICE,
    "sn": "BK61_TEST_DEVICE",
    "name": "Stream Ultra X",
    "product_name": "Stream Ultra X",
}

_RESERVE_PCT = 13


def _reserve_write(ts: float) -> bytes:
    """The app's Backup Reserve write: `254/17`, timestamp field 6 and field 102.

    Field 102 is the single-unit reserve setting the app writes; the shape
    otherwise follows the periodic `254/17` writes of the same session
    (timestamp in field 6, the app's name in the header).
    """
    pdata = encode_field_varint(6, int(ts)) + encode_field_varint(102, _RESERVE_PCT)
    header = (
        encode_field_bytes(1, pdata)
        + encode_field_varint(2, 32)
        + encode_field_varint(3, 2)
        + encode_field_varint(8, 254)
        + encode_field_varint(9, 17)
        + encode_field_varint(10, len(pdata))
        + encode_field_varint(11, 1)
        + encode_field_bytes(23, b"Android")
    )
    return encode_field_bytes(1, header)


def _replay(coordinator: EcoFlowDeviceCoordinator) -> bytes:
    """Send every app write of the session at its recorded time.

    A write the downloads kept is sent as kept. A write they lost is sent as
    the newest kept frame before it, which is what the session's writes are
    apart from the one under test: the same periodic shapes, repeated. The
    reserve write goes out at the time its event was logged.
    """
    fixture = json.loads(_FIXTURE.read_text())
    kept = [
        (frame["ts"], bytes.fromhex(frame["hex"])) for frame in fixture["kept_frames"]
    ]
    reserve_ts = fixture["reserve_write_ts"]
    reserve = _reserve_write(reserve_ts)
    topic = f"/app/user123/{_DEVICE['sn']}/thing/property/set"
    clock = SimpleNamespace(time=lambda: 0.0)

    with patch.object(frame_capture, "time", clock):
        for ts in fixture["app_writes"]:
            if ts == reserve_ts:
                payload = reserve
            else:
                earlier = [frame for frame_ts, frame in kept if frame_ts <= ts + 0.01]
                payload = earlier[-1] if earlier else kept[0][1]
            clock.time = lambda ts=ts: ts
            coordinator._on_mqtt_message(topic, payload)
    return reserve


async def test_the_reserve_write_is_kept_among_periodic_app_writes(
    hass: HomeAssistant,
    enhanced_config_entry: MockConfigEntry,
) -> None:
    """The #753 session replayed: the one field-102 write is in the download."""
    enhanced_config_entry.add_to_hass(hass)
    coordinator = EcoFlowDeviceCoordinator(hass, enhanced_config_entry, _DEVICE)
    coordinator._enhanced_mode = True
    coordinator._shutdown = True

    reserve = _replay(coordinator)

    stats = coordinator._raw_frames.stats()["per_key"]["set:proto/254.17"]
    # The control for the replay: the periodic writes outnumber the budget,
    # so thinning had to drop frames and the reserve frame had to compete.
    assert stats["seen"] > 20
    assert stats["kept"] < stats["seen"]

    # Compared as stored: the download holds the masked frame, so the raw
    # bytes could differ for a reason that has nothing to do with keeping it.
    stored = frame_capture.sanitize_frame(reserve, coordinator._frame_secrets()).hex()
    reserve_ts = json.loads(_FIXTURE.read_text())["reserve_write_ts"]
    kept = [
        frame
        for frame in coordinator._raw_frames.frames()
        if frame["topic"] == "set" and frame["ts"] == reserve_ts
    ]
    assert [frame["hex"] for frame in kept] == [stored]


async def test_a_periodic_write_repeated_is_not_novel_again(
    hass: HomeAssistant,
    enhanced_config_entry: MockConfigEntry,
) -> None:
    """Novelty does not turn the app's repeats into kept frames.

    Each periodic shape counts once, when its field first appears. The
    session's two `254/17` shapes and the reserve write make three novel
    frames, whatever the number of repeats.
    """
    enhanced_config_entry.add_to_hass(hass)
    coordinator = EcoFlowDeviceCoordinator(hass, enhanced_config_entry, _DEVICE)
    coordinator._enhanced_mode = True
    coordinator._shutdown = True

    _replay(coordinator)

    stats = coordinator._raw_frames.stats()["per_key"]["set:proto/254.17"]
    assert stats["novel"] == 3
