"""HA 2026.11/2026.12 Repairs linkage, unreachable startup, and wrong-mode repairs."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import update_coordinator as uc
from homeassistant.helpers.update_coordinator import UpdateFailed
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ecoflow_energy import (
    CONFIG_VERSION,
    async_remove_entry,
    repairs,
)
from custom_components.ecoflow_energy.const import (
    AUTH_METHOD_APP,
    AUTH_METHOD_DEVELOPER,
    CONF_ACCESS_KEY,
    CONF_AUTH_METHOD,
    CONF_DEVICES,
    CONF_EMAIL,
    CONF_MODE,
    CONF_PASSWORD,
    CONF_SECRET_KEY,
    CONF_USER_ID,
    DEVICE_TYPE_POWEROCEAN,
    DEVICE_TYPE_UNKNOWN,
    DOMAIN,
    LOCAL_COUNTER_HELD_NOTICE_S,
    MODE_ENHANCED,
    MODE_STANDARD,
)
from custom_components.ecoflow_energy.coordinator import local_modbus
from custom_components.ecoflow_energy.coordinator.local_modbus import (
    _SerialMismatchError,
)
from custom_components.ecoflow_energy.ecoflow.const import device_log_tag
from custom_components.ecoflow_energy.ecoflow.modbus_local import (
    ModbusConnectError,
    ModbusExceptionResponse,
    ModbusLocalError,
    ModbusProtocolError,
    ModbusTimeoutError,
)
from custom_components.ecoflow_energy.repairs import (
    ISSUE_REQUIRES_ENHANCED_MODE,
    ISSUE_REQUIRES_STANDARD_MODE,
    _supports_config_entry_id,
    async_create_entry_issue,
    async_delete_entry_issues,
    async_sync_wrong_mode_issues,
    wrong_mode_issue_id,
)

from .test_local_modbus_coordinator import (
    DAY,
    SERIAL,
    SOLAR,
    _coordinator,
    _frame,
    _held_clock,
    _local_entry,
    _set_up_local_entry,
)
from .test_local_outage_notice import THIRTY_MINUTES, _turn_unavailable

BASE = DAY["solar_total_kwh"]
LOW = BASE - 5.0


class _FakeUpdateFailedUnreachable(UpdateFailed):
    """Simulated HA >= 2026.12 UpdateFailedUnreachable subclass."""


def _app_entry(
    devices: list[dict[str, Any]], *, entry_id: str | None = None
) -> MockConfigEntry:
    kwargs: dict[str, Any] = {}
    if entry_id is not None:
        kwargs["entry_id"] = entry_id
    return MockConfigEntry(
        domain=DOMAIN,
        title="EcoFlow Energy (Enhanced)",
        version=CONFIG_VERSION,
        unique_id=f"app-{entry_id or 'default'}@example.com",
        data={
            CONF_MODE: MODE_ENHANCED,
            CONF_AUTH_METHOD: AUTH_METHOD_APP,
            CONF_EMAIL: "test@example.com",
            CONF_PASSWORD: "secret",
            CONF_USER_ID: "uid-1",
            CONF_DEVICES: devices,
        },
        **kwargs,
    )


def _standard_entry(
    devices: list[dict[str, Any]], *, entry_id: str | None = None
) -> MockConfigEntry:
    kwargs: dict[str, Any] = {}
    if entry_id is not None:
        kwargs["entry_id"] = entry_id
    return MockConfigEntry(
        domain=DOMAIN,
        title="EcoFlow Energy (Standard)",
        version=CONFIG_VERSION,
        unique_id=f"std-{entry_id or 'default'}",
        data={
            CONF_MODE: MODE_STANDARD,
            CONF_AUTH_METHOD: AUTH_METHOD_DEVELOPER,
            CONF_ACCESS_KEY: "test-access-key",
            CONF_SECRET_KEY: "test-secret-key",
            CONF_DEVICES: devices,
        },
        **kwargs,
    )


def _mock_cloud_setup_patches():
    """Patch cloud coordinator setup/refresh so tests stay fast and isolated."""
    return (
        patch(
            "custom_components.ecoflow_energy.coordinator.EcoFlowDeviceCoordinator.async_setup",
            new_callable=AsyncMock,
        ),
        patch(
            "custom_components.ecoflow_energy.coordinator.EcoFlowDeviceCoordinator.async_config_entry_first_refresh",
            new_callable=AsyncMock,
        ),
        patch(
            "custom_components.ecoflow_energy.coordinator.EcoFlowDeviceCoordinator.async_shutdown",
            new_callable=AsyncMock,
        ),
    )


def _install_ha_2026_11_create_issue(
    monkeypatch: pytest.MonkeyPatch,
) -> list[tuple[tuple[Any, ...], dict[str, Any]]]:
    """Install a simulated HA >= 2026.11 ir.async_create_issue with config_entry_id."""
    recorded: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    real = ir.async_create_issue

    def create_with_entry_id(
        hass: HomeAssistant,
        domain: str,
        issue_id: str,
        *,
        is_fixable: bool,
        severity: ir.IssueSeverity,
        translation_key: str,
        translation_placeholders: dict[str, str] | None = None,
        data: dict[str, str | int | float | None] | None = None,
        config_entry_id: str | None = None,
    ) -> None:
        recorded.append(
            (
                (hass, domain, issue_id),
                {
                    "is_fixable": is_fixable,
                    "severity": severity,
                    "translation_key": translation_key,
                    "translation_placeholders": translation_placeholders,
                    "data": data,
                    "config_entry_id": config_entry_id,
                },
            )
        )
        real_kwargs: dict[str, Any] = {
            "is_fixable": is_fixable,
            "severity": severity,
            "translation_key": translation_key,
        }
        if translation_placeholders is not None:
            real_kwargs["translation_placeholders"] = translation_placeholders
        if data is not None:
            real_kwargs["data"] = data
        real(hass, domain, issue_id, **real_kwargs)

    monkeypatch.setattr(ir, "async_create_issue", create_with_entry_id)
    return recorded


# ---------------------------------------------------------------------------
# 1. async_create_entry_issue & _supports_config_entry_id
# ---------------------------------------------------------------------------


def test_async_create_entry_issue_passes_config_entry_id_on_ha_2026_11(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """HA >= 2026.11 receives config_entry_id and positional (hass, DOMAIN, id)."""
    recorded = _install_ha_2026_11_create_issue(monkeypatch)

    async_create_entry_issue(
        hass,
        "entry-2026-11",
        "demo_issue_1",
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_REQUIRES_STANDARD_MODE,
        translation_placeholders={"device": "PowerStream (HW51-abcd)"},
    )

    assert len(recorded) == 1
    pos, kw = recorded[0]
    assert pos == (hass, DOMAIN, "demo_issue_1")
    assert kw["config_entry_id"] == "entry-2026-11"
    assert kw["translation_key"] == ISSUE_REQUIRES_STANDARD_MODE
    assert kw["translation_placeholders"] == {"device": "PowerStream (HW51-abcd)"}


def test_async_create_entry_issue_omits_config_entry_id_on_strict_pre_2026_11(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Strict HA < 2026.11 signature without config_entry_id raises no TypeError."""
    recorded: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def strict_old_create(
        hass: HomeAssistant,
        domain: str,
        issue_id: str,
        *,
        is_fixable: bool,
        severity: ir.IssueSeverity,
        translation_key: str,
        translation_placeholders: dict[str, str] | None = None,
        data: dict[str, str | int | float | None] | None = None,
    ) -> None:
        recorded.append(
            (
                (hass, domain, issue_id),
                {
                    "is_fixable": is_fixable,
                    "severity": severity,
                    "translation_key": translation_key,
                    "translation_placeholders": translation_placeholders,
                    "data": data,
                },
            )
        )

    monkeypatch.setattr(ir, "async_create_issue", strict_old_create)

    async_create_entry_issue(
        hass,
        "entry-old",
        "demo_issue_old",
        is_fixable=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key="local_counter_held",
        data={"entry_id": "entry-old", "key": SOLAR},
    )

    assert len(recorded) == 1
    pos, kw = recorded[0]
    assert pos == (hass, DOMAIN, "demo_issue_old")
    assert "config_entry_id" not in kw
    assert kw["data"] == {"entry_id": "entry-old", "key": SOLAR}


def test_async_create_entry_issue_compatible_with_varargs_spy(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A *args/**kwargs spy on pre-2026.11 sees args[2] and no config_entry_id."""
    seen_ids: list[str] = []
    seen_kwargs: list[dict[str, Any]] = []
    real = ir.async_create_issue

    def spy(*args: Any, **kwargs: Any) -> None:
        seen_ids.append(args[2])
        seen_kwargs.append(dict(kwargs))
        real(*args, **kwargs)

    monkeypatch.setattr(ir, "async_create_issue", spy)

    async_create_entry_issue(
        hass,
        "entry-spy",
        "spy_issue_id",
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_REQUIRES_ENHANCED_MODE,
        translation_placeholders={"device": "Smart Meter (BK21-1234)"},
    )

    assert seen_ids == ["spy_issue_id"]
    assert "config_entry_id" not in seen_kwargs[0]
    assert ir.async_get(hass).async_get_issue(DOMAIN, "spy_issue_id") is not None


def test_supports_config_entry_id_handles_uninspectable_callable() -> None:
    """_supports_config_entry_id returns False cleanly if signature inspection fails."""
    assert _supports_config_entry_id(object()) is False


# ---------------------------------------------------------------------------
# 2. Local Modbus repairs linkage, fix flow, and entry removal parity
# ---------------------------------------------------------------------------


async def test_local_outage_notice_forwards_config_entry_id_on_ha_2026_11(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_sync_outage_notice forwards config_entry_id when HA supports it."""
    recorded = _install_ha_2026_11_create_issue(monkeypatch)
    entry, coordinator, clock = await _turn_unavailable(hass, monkeypatch)

    clock["now"] = clock["started"] + THIRTY_MINUTES
    await coordinator.async_refresh()

    assert len(recorded) == 1
    pos, kw = recorded[0]
    assert (
        pos[2]
        == f"local_device_not_answering_{entry.entry_id}_{device_log_tag(SERIAL)}"
    )
    assert kw["config_entry_id"] == entry.entry_id
    assert kw["translation_key"] == "local_device_not_answering"


async def test_local_held_notice_forwards_config_entry_id_and_fix_flow_works(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_sync_held_notices forwards config_entry_id and the fix flow still works."""
    recorded = _install_ha_2026_11_create_issue(monkeypatch)
    clock = _held_clock(monkeypatch)
    start = clock["now"]
    entry = _local_entry()
    coordinator = _coordinator(
        hass, entry, [_frame(DAY)] + [_frame(DAY, solar_total_kwh=LOW)] * 2
    )
    await coordinator.async_refresh()
    await coordinator.async_refresh()

    clock["now"] = start + timedelta(seconds=LOCAL_COUNTER_HELD_NOTICE_S)
    await coordinator.async_refresh()

    assert len(recorded) == 1
    pos, kw = recorded[0]
    assert pos[2] == f"local_counter_held_{entry.entry_id}_{SOLAR}"
    assert kw["config_entry_id"] == entry.entry_id
    assert kw["translation_key"] == "local_counter_held"

    # Confirm the fix flow still resolves EcoFlowLocalModbusCoordinator lazily.
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {SERIAL: coordinator}
    flow = await repairs.async_create_fix_flow(
        hass, pos[2], {"entry_id": entry.entry_id, "key": SOLAR}
    )
    assert isinstance(flow, repairs.LocalCounterHeldRepairFlow)
    flow.hass = hass
    result = await flow.async_step_confirm(user_input={})
    assert result["type"] == "create_entry"
    assert coordinator.held_counters(0.0) == {}


async def test_async_remove_entry_cleans_all_entry_issues_including_ignored_held_stubs(
    hass: HomeAssistant,
) -> None:
    """HA < 2026.11 entry removal deletes all four prefixes and isolates siblings."""
    entry_1 = _local_entry()
    entry_1 = MockConfigEntry(
        domain=DOMAIN,
        title=entry_1.title,
        version=entry_1.version,
        unique_id="local-entry-1",
        data=entry_1.data,
        entry_id="entry_1",
    )
    entry_10 = MockConfigEntry(
        domain=DOMAIN,
        title=entry_1.title,
        version=entry_1.version,
        unique_id="local-entry-10",
        data=entry_1.data,
        entry_id="entry_10",
    )
    entry_1.add_to_hass(hass)
    entry_10.add_to_hass(hass)

    reg = ir.async_get(hass)
    outage_1 = f"local_device_not_answering_entry_1_{device_log_tag(SERIAL)}"
    held_1 = f"local_counter_held_entry_1_{SOLAR}"
    std_1 = wrong_mode_issue_id(
        "entry_1", ISSUE_REQUIRES_STANDARD_MODE, "HW51TEST00000001"
    )
    enh_1 = wrong_mode_issue_id(
        "entry_1", ISSUE_REQUIRES_ENHANCED_MODE, "BK21TEST00000001"
    )

    outage_10 = f"local_device_not_answering_entry_10_{device_log_tag(SERIAL)}"
    held_10 = f"local_counter_held_entry_10_{SOLAR}"
    std_10 = wrong_mode_issue_id(
        "entry_10", ISSUE_REQUIRES_STANDARD_MODE, "HW51TEST00000001"
    )

    for iid, key in (
        (outage_1, "local_device_not_answering"),
        (held_1, "local_counter_held"),
        (std_1, ISSUE_REQUIRES_STANDARD_MODE),
        (enh_1, ISSUE_REQUIRES_ENHANCED_MODE),
        (outage_10, "local_device_not_answering"),
        (held_10, "local_counter_held"),
        (std_10, ISSUE_REQUIRES_STANDARD_MODE),
    ):
        ir.async_create_issue(
            hass,
            DOMAIN,
            iid,
            is_fixable=(key == "local_counter_held"),
            severity=ir.IssueSeverity.WARNING,
            translation_key=key,
        )

    # Mark entry_1's held notice as ignored (dismissed_version set) to prove
    # HA < 2026.11 entry removal clears ignored stubs too.
    reg.async_ignore(DOMAIN, held_1, True)
    ignored = reg.async_get_issue(DOMAIN, held_1)
    assert ignored is not None and ignored.dismissed_version is not None

    await async_remove_entry(hass, entry_1)

    for removed_id in (outage_1, held_1, std_1, enh_1):
        assert reg.async_get_issue(DOMAIN, removed_id) is None

    # Prefix-similar entry_10 must remain completely untouched.
    for kept_id in (outage_10, held_10, std_10):
        assert reg.async_get_issue(DOMAIN, kept_id) is not None


# ---------------------------------------------------------------------------
# 3. Local Modbus _handle_failure UpdateFailedUnreachable classification
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "err",
    [
        ModbusConnectError("connection refused"),
        ModbusTimeoutError("timed out"),
    ],
    ids=["connect_error", "timeout_error"],
)
async def test_initial_unreachable_raises_update_failed_unreachable_on_ha_2026_12(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, err: ModbusLocalError
) -> None:
    """Connect/timeout on first poll raise _UpdateFailedUnreachable (SETUP_RETRY)."""
    monkeypatch.setattr(
        local_modbus, "_UpdateFailedUnreachable", _FakeUpdateFailedUnreachable
    )
    entry = _local_entry()
    coordinator = _coordinator(hass, entry, [err])

    with pytest.raises(_FakeUpdateFailedUnreachable):
        await coordinator._async_update_data()

    # Full config entry setup still transitions cleanly to SETUP_RETRY.
    entry_setup = _local_entry()
    assert not await _set_up_local_entry(hass, entry_setup, [err])
    assert entry_setup.state is ConfigEntryState.SETUP_RETRY
    await hass.config_entries.async_unload(entry_setup.entry_id)


@pytest.mark.parametrize(
    "err",
    [
        _SerialMismatchError("wrong serial answered"),
        ModbusExceptionResponse(2, 0x0870),
        ModbusProtocolError("truncated frame"),
        ModbusLocalError("generic local error"),
    ],
    ids=["serial_mismatch", "modbus_exception", "protocol_error", "base_local_error"],
)
async def test_initial_non_reachability_errors_raise_plain_update_failed(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, err: ModbusLocalError
) -> None:
    """Non-reachability errors stay exact UpdateFailed even on HA >= 2026.12."""
    monkeypatch.setattr(
        local_modbus, "_UpdateFailedUnreachable", _FakeUpdateFailedUnreachable
    )
    entry = _local_entry()
    coordinator = _coordinator(hass, entry, [err])

    with pytest.raises(UpdateFailed) as exc_info:
        await coordinator._async_update_data()

    assert type(exc_info.value) is UpdateFailed
    assert not isinstance(exc_info.value, _FakeUpdateFailedUnreachable)


@pytest.mark.parametrize(
    "err",
    [
        ModbusConnectError("connection refused"),
        ModbusTimeoutError("timed out"),
    ],
    ids=["connect_error", "timeout_error"],
)
async def test_initial_unreachable_falls_back_to_update_failed_on_ha_pre_2026_12(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, err: ModbusLocalError
) -> None:
    """Without UpdateFailedUnreachable, connect/timeout raise UpdateFailed."""
    monkeypatch.setattr(local_modbus, "_UpdateFailedUnreachable", UpdateFailed)
    entry = _local_entry()
    coordinator = _coordinator(hass, entry, [err])

    with pytest.raises(UpdateFailed) as exc_info:
        await coordinator._async_update_data()
    assert type(exc_info.value) is UpdateFailed

    entry_setup = _local_entry()
    assert not await _set_up_local_entry(hass, entry_setup, [err])
    assert entry_setup.state is ConfigEntryState.SETUP_RETRY
    await hass.config_entries.async_unload(entry_setup.entry_id)


def test_update_failed_unreachable_getattr_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify getattr(uc, 'UpdateFailedUnreachable', UpdateFailed) in both cases."""
    monkeypatch.delattr(uc, "UpdateFailedUnreachable", raising=False)
    assert getattr(uc, "UpdateFailedUnreachable", UpdateFailed) is UpdateFailed

    monkeypatch.setattr(
        uc, "UpdateFailedUnreachable", _FakeUpdateFailedUnreachable, raising=False
    )
    assert (
        getattr(uc, "UpdateFailedUnreachable", UpdateFailed)
        is _FakeUpdateFailedUnreachable
    )


# ---------------------------------------------------------------------------
# 4. Wrong-mode cloud repairs lifecycle & privacy
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("sn", "product_name", "expected_label"),
    [
        ("HW51TEST00001001", "PowerStream", "PowerStream"),
        ("DCABTEST00001002", "DELTA Pro", "DELTA Pro"),
    ],
    ids=["powerstream", "delta_pro"],
)
async def test_enhanced_entry_raises_requires_standard_mode_repair(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    sn: str,
    product_name: str,
    expected_label: str,
) -> None:
    """Standard-only devices in Enhanced Mode raise device_requires_standard_mode."""
    recorded = _install_ha_2026_11_create_issue(monkeypatch)
    entry = _app_entry([{"sn": sn, "product_name": product_name, "online": 1}])
    entry.add_to_hass(hass)

    p_setup, p_refresh, p_shutdown = _mock_cloud_setup_patches()
    with p_setup, p_refresh, p_shutdown:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    expected_id = wrong_mode_issue_id(entry.entry_id, ISSUE_REQUIRES_STANDARD_MODE, sn)
    expected_display = f"{expected_label} ({device_log_tag(sn)})"

    issue = ir.async_get(hass).async_get_issue(DOMAIN, expected_id)
    assert issue is not None
    assert issue.is_fixable is False
    assert issue.severity is ir.IssueSeverity.WARNING
    assert issue.translation_key == ISSUE_REQUIRES_STANDARD_MODE
    assert issue.translation_placeholders == {"device": expected_display}

    # Verify config_entry_id linkage on HA >= 2026.11 and zero serial leakage.
    assert len(recorded) == 1
    assert recorded[0][1]["config_entry_id"] == entry.entry_id
    serialized = json.dumps(
        [issue.issue_id, issue.data, issue.translation_placeholders]
    )
    assert sn not in serialized
    assert sn[-4:] not in serialized


@pytest.mark.parametrize(
    ("sn", "product_name", "expected_label"),
    [
        ("BK21TEST00002001", "Smart Meter", "Smart Meter"),
        ("ES22TEST00002002", "STREAM AC 5000", "STREAM AC 5000"),
        ("HD31TEST00002003", "Smart Home Panel 2", "Smart Home Panel 2"),
        ("D511TEST00002004", "DELTA 3 Ultra Plus", "Delta 3 Series"),
    ],
    ids=[
        "smart_meter",
        "stream_ac5000",
        "smart_home_panel_2",
        "delta_3_ultra_plus_d511",
    ],
)
async def test_standard_entry_raises_requires_enhanced_mode_repair(
    hass: HomeAssistant,
    sn: str,
    product_name: str,
    expected_label: str,
) -> None:
    """Enhanced-only devices in Standard Mode raise device_requires_enhanced_mode."""
    entry = _standard_entry([{"sn": sn, "product_name": product_name, "online": 1}])
    entry.add_to_hass(hass)

    p_setup, p_refresh, p_shutdown = _mock_cloud_setup_patches()
    with p_setup, p_refresh, p_shutdown:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    expected_id = wrong_mode_issue_id(entry.entry_id, ISSUE_REQUIRES_ENHANCED_MODE, sn)
    expected_display = f"{expected_label} ({device_log_tag(sn)})"

    issue = ir.async_get(hass).async_get_issue(DOMAIN, expected_id)
    assert issue is not None
    assert issue.is_fixable is False
    assert issue.severity is ir.IssueSeverity.WARNING
    assert issue.translation_key == ISSUE_REQUIRES_ENHANCED_MODE
    assert issue.translation_placeholders == {"device": expected_display}

    serialized = json.dumps(
        [issue.issue_id, issue.data, issue.translation_placeholders]
    )
    assert sn not in serialized
    assert sn[-4:] not in serialized


@pytest.mark.parametrize("mode", ["enhanced", "standard"])
async def test_unknown_device_raises_no_wrong_mode_repair(
    hass: HomeAssistant, mode: str
) -> None:
    """DEVICE_TYPE_UNKNOWN devices must never raise a wrong-mode repair."""
    device = {
        "sn": "ZZ99TEST00009001",
        "product_name": "Future EcoFlow Model",
        "device_type": DEVICE_TYPE_UNKNOWN,
        "online": 1,
    }
    entry = _app_entry([device]) if mode == "enhanced" else _standard_entry([device])
    entry.add_to_hass(hass)

    p_setup, p_refresh, p_shutdown = _mock_cloud_setup_patches()
    with p_setup, p_refresh, p_shutdown:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    ecoflow_issues = [
        iid for (domain, iid) in ir.async_get(hass).issues if domain == DOMAIN
    ]
    assert ecoflow_issues == []


async def test_two_identical_models_distinct_issues_and_selective_clear(
    hass: HomeAssistant,
) -> None:
    """Two identical models get distinct issues; deselecting one keeps the other."""
    sn_a = "HW51TEST00001111"
    sn_b = "HW51TEST00002222"
    entry = _app_entry(
        [
            {"sn": sn_a, "product_name": "PowerStream", "online": 1},
            {"sn": sn_b, "product_name": "PowerStream", "online": 1},
        ]
    )
    entry.add_to_hass(hass)

    p_setup, p_refresh, p_shutdown = _mock_cloud_setup_patches()
    with p_setup, p_refresh, p_shutdown:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        id_a = wrong_mode_issue_id(entry.entry_id, ISSUE_REQUIRES_STANDARD_MODE, sn_a)
        id_b = wrong_mode_issue_id(entry.entry_id, ISSUE_REQUIRES_STANDARD_MODE, sn_b)
        assert id_a != id_b

        reg = ir.async_get(hass)
        issue_a = reg.async_get_issue(DOMAIN, id_a)
        issue_b = reg.async_get_issue(DOMAIN, id_b)
        assert issue_a is not None and issue_b is not None
        assert issue_a.translation_placeholders != issue_b.translation_placeholders

        # User ignores PowerStream B; then deselects PowerStream A and reloads.
        reg.async_ignore(DOMAIN, id_b, True)
        dismissed_b = reg.async_get_issue(DOMAIN, id_b)
        assert dismissed_b is not None
        assert dismissed_b.dismissed_version is not None

        hass.config_entries.async_update_entry(
            entry,
            data={
                **entry.data,
                CONF_DEVICES: [
                    {"sn": sn_b, "product_name": "PowerStream", "online": 1}
                ],
            },
        )
        await hass.async_block_till_done()

    assert reg.async_get_issue(DOMAIN, id_a) is None
    kept_b = reg.async_get_issue(DOMAIN, id_b)
    assert kept_b is not None
    assert kept_b.dismissed_version is not None


async def test_wrong_mode_reload_preserves_ignore_and_mode_switch_or_removal_clears(
    hass: HomeAssistant,
) -> None:
    """Reload keeps user Ignore; switching mode or removing entry clears the issue."""
    sn = "HW51TEST00003333"
    entry = _app_entry([{"sn": sn, "product_name": "PowerStream", "online": 1}])
    entry.add_to_hass(hass)

    p_setup, p_refresh, p_shutdown = _mock_cloud_setup_patches()
    with p_setup, p_refresh, p_shutdown:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        iid = wrong_mode_issue_id(entry.entry_id, ISSUE_REQUIRES_STANDARD_MODE, sn)
        reg = ir.async_get(hass)
        assert reg.async_get_issue(DOMAIN, iid) is not None

        # Reload (unload + setup) must preserve dismissed_version.
        reg.async_ignore(DOMAIN, iid, True)
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()

        after_reload = reg.async_get_issue(DOMAIN, iid)
        assert after_reload is not None
        assert after_reload.dismissed_version is not None

        # Switching to Standard Mode makes PowerStream valid and clears the issue.
        hass.config_entries.async_update_entry(
            entry,
            data={
                CONF_MODE: MODE_STANDARD,
                CONF_AUTH_METHOD: AUTH_METHOD_DEVELOPER,
                CONF_ACCESS_KEY: "test-access-key",
                CONF_SECRET_KEY: "test-secret-key",
                CONF_DEVICES: [{"sn": sn, "product_name": "PowerStream", "online": 1}],
            },
        )
        await hass.async_block_till_done()
        assert reg.async_get_issue(DOMAIN, iid) is None

        # Recreate a wrong-mode issue (Standard + Smart Meter) and remove entry.
        sm_sn = "BK21TEST00004444"
        hass.config_entries.async_update_entry(
            entry,
            data={
                **entry.data,
                CONF_DEVICES: [
                    {"sn": sm_sn, "product_name": "Smart Meter", "online": 1}
                ],
            },
        )
        await hass.async_block_till_done()
        sm_id = wrong_mode_issue_id(entry.entry_id, ISSUE_REQUIRES_ENHANCED_MODE, sm_sn)
        assert reg.async_get_issue(DOMAIN, sm_id) is not None

        await hass.config_entries.async_remove(entry.entry_id)
        await hass.async_block_till_done()
        assert reg.async_get_issue(DOMAIN, sm_id) is None


async def test_wrong_mode_cross_entry_isolation(hass: HomeAssistant) -> None:
    """Two entries holding the same skipped device have isolated issues."""
    sn = "HW51TEST00005555"
    entry_a = _app_entry(
        [{"sn": sn, "product_name": "PowerStream", "online": 1}],
        entry_id="cloud_1",
    )
    entry_b = _app_entry(
        [{"sn": sn, "product_name": "PowerStream", "online": 1}],
        entry_id="cloud_10",
    )
    entry_a.add_to_hass(hass)

    p_setup, p_refresh, p_shutdown = _mock_cloud_setup_patches()
    with p_setup, p_refresh, p_shutdown:
        assert await hass.config_entries.async_setup(entry_a.entry_id)
        entry_b.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry_b.entry_id)
        await hass.async_block_till_done()

        id_a = wrong_mode_issue_id(entry_a.entry_id, ISSUE_REQUIRES_STANDARD_MODE, sn)
        id_b = wrong_mode_issue_id(entry_b.entry_id, ISSUE_REQUIRES_STANDARD_MODE, sn)
        reg = ir.async_get(hass)
        assert reg.async_get_issue(DOMAIN, id_a) is not None
        assert reg.async_get_issue(DOMAIN, id_b) is not None

        # Deselecting on cloud_1 clears cloud_1 only; cloud_10 stays intact.
        hass.config_entries.async_update_entry(
            entry_a, data={**entry_a.data, CONF_DEVICES: []}
        )
        await hass.async_block_till_done()

        assert reg.async_get_issue(DOMAIN, id_a) is None
        assert reg.async_get_issue(DOMAIN, id_b) is not None


async def test_early_not_ready_preserves_existing_and_emits_no_partial_issues(
    hass: HomeAssistant,
) -> None:
    """First-refresh failure neither deletes existing nor emits partial issues."""
    prior_sn = "HW51TEST00006666"
    new_skipped_sn = "DCABTEST00007777"
    supported_sn = "DAEBTEST00008001"

    entry = _app_entry(
        [
            {"sn": new_skipped_sn, "product_name": "DELTA Pro", "online": 1},
            {
                "sn": supported_sn,
                "product_name": "PowerOcean",
                "device_type": DEVICE_TYPE_POWEROCEAN,
                "online": 1,
            },
        ]
    )
    entry.add_to_hass(hass)

    # Seed an existing wrong-mode issue from a prior successful setup.
    prior_id = wrong_mode_issue_id(
        entry.entry_id, ISSUE_REQUIRES_STANDARD_MODE, prior_sn
    )
    async_sync_wrong_mode_issues(
        hass,
        entry.entry_id,
        {
            prior_id: (
                ISSUE_REQUIRES_STANDARD_MODE,
                f"PowerStream ({device_log_tag(prior_sn)})",
            )
        },
    )
    reg = ir.async_get(hass)
    assert reg.async_get_issue(DOMAIN, prior_id) is not None

    with (
        patch(
            "custom_components.ecoflow_energy.coordinator.EcoFlowDeviceCoordinator.async_setup",
            new_callable=AsyncMock,
        ),
        patch(
            "custom_components.ecoflow_energy.coordinator.EcoFlowDeviceCoordinator.async_config_entry_first_refresh",
            new_callable=AsyncMock,
            side_effect=ConfigEntryNotReady("transient outage"),
        ),
        patch(
            "custom_components.ecoflow_energy.coordinator.EcoFlowDeviceCoordinator.async_shutdown",
            new_callable=AsyncMock,
        ),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY
    # Existing issue was NOT prematurely deleted.
    assert reg.async_get_issue(DOMAIN, prior_id) is not None
    # New skipped device before the failing device was NOT partially emitted.
    new_id = wrong_mode_issue_id(
        entry.entry_id, ISSUE_REQUIRES_STANDARD_MODE, new_skipped_sn
    )
    assert reg.async_get_issue(DOMAIN, new_id) is None


async def test_local_setup_clears_wrong_mode_issues_and_keeps_local_notices(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Local setup clears stale wrong-mode issues while keeping local notices."""
    entry = _local_entry()
    stale_wrong_mode = wrong_mode_issue_id(
        entry.entry_id, ISSUE_REQUIRES_STANDARD_MODE, "HW51TEST00008888"
    )
    local_held = f"local_counter_held_{entry.entry_id}_{SOLAR}"
    ir.async_create_issue(
        hass,
        DOMAIN,
        stale_wrong_mode,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_REQUIRES_STANDARD_MODE,
        translation_placeholders={"device": "PowerStream (HW51-0000)"},
    )
    ir.async_create_issue(
        hass,
        DOMAIN,
        local_held,
        is_fixable=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key="local_counter_held",
    )

    from .test_local_modbus_coordinator import StubClient

    client = StubClient([_frame(DAY)])
    entry.add_to_hass(hass)
    monkeypatch.setattr(local_modbus, "create_link", MagicMock(return_value=client))
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    reg = ir.async_get(hass)
    assert reg.async_get_issue(DOMAIN, stale_wrong_mode) is None
    assert reg.async_get_issue(DOMAIN, local_held) is not None

    # Cleanup helper deletes remaining local notices cleanly.
    async_delete_entry_issues(hass, entry.entry_id)
    assert reg.async_get_issue(DOMAIN, local_held) is None
