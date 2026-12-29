"""Repairs helpers and fix flows for EcoFlow Energy.

A Local lifetime counter held back for a day raises a fixable notice (see
``coordinator/local_modbus.py``). Submitting it takes the inverter's value;
Home Assistant's own Ignore keeps the current total.

Shared helpers here link repair issues to their config entry on Home
Assistant 2026.11+ while remaining compatible with older releases, and manage
wrong-mode skipped-device notices for cloud config entries.
"""

from __future__ import annotations

import inspect
from collections.abc import Mapping
from typing import Any, cast

from homeassistant.components.repairs import ConfirmRepairFlow, RepairsFlow
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from .const import DOMAIN
from .ecoflow.const import device_log_tag

ISSUE_REQUIRES_STANDARD_MODE = "device_requires_standard_mode"
ISSUE_REQUIRES_ENHANCED_MODE = "device_requires_enhanced_mode"
_WRONG_MODE_ISSUE_KEYS: tuple[str, str] = (
    ISSUE_REQUIRES_STANDARD_MODE,
    ISSUE_REQUIRES_ENHANCED_MODE,
)
_ENTRY_REMOVAL_ISSUE_PREFIXES: tuple[str, ...] = (
    "local_device_not_answering",
    "local_counter_held",
    ISSUE_REQUIRES_STANDARD_MODE,
    ISSUE_REQUIRES_ENHANCED_MODE,
)


def _supports_config_entry_id(create_issue: Any) -> bool:
    """Return True when ``create_issue`` declares a ``config_entry_id`` parameter."""
    try:
        return "config_entry_id" in inspect.signature(create_issue).parameters
    except (TypeError, ValueError):
        return False


def async_create_entry_issue(
    hass: HomeAssistant,
    entry_id: str,
    issue_id: str,
    *,
    is_fixable: bool,
    severity: ir.IssueSeverity,
    translation_key: str,
    translation_placeholders: dict[str, str] | None = None,
    data: dict[str, str | int | float | None] | None = None,
) -> None:
    """Create or update an entry-linked repair issue (HA >= 2026.11 config_entry_id)."""
    extra: dict[str, Any] = {}
    if translation_placeholders is not None:
        extra["translation_placeholders"] = translation_placeholders
    if data is not None:
        extra["data"] = data
    if _supports_config_entry_id(ir.async_create_issue):
        extra["config_entry_id"] = entry_id
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=is_fixable,
        severity=severity,
        translation_key=translation_key,
        **extra,
    )


def wrong_mode_issue_id(entry_id: str, translation_key: str, sn: str) -> str:
    """Return a deterministic, ADR-019 non-PII issue id for a skipped device."""
    tag = device_log_tag(sn) or "unknown"
    return f"{translation_key}_{entry_id}_{tag}"


def async_sync_wrong_mode_issues(
    hass: HomeAssistant,
    entry_id: str,
    active: Mapping[str, tuple[str, str]],
) -> None:
    """Reconcile wrong-mode skipped-device repair issues for a config entry.

    Issues are intentionally kept across ``async_unload_entry`` so user Ignore
    survives reloads; on Home Assistant 2026.11+ entry-linked issues are hidden
    automatically while an entry is disabled and deleted on entry removal.
    """
    for issue_id, (translation_key, device_display) in active.items():
        async_create_entry_issue(
            hass,
            entry_id,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=translation_key,
            translation_placeholders={"device": device_display},
        )

    prefixes = tuple(f"{key}_{entry_id}_" for key in _WRONG_MODE_ISSUE_KEYS)
    registry = ir.async_get(hass)
    for (domain, issue_id), _issue in list(registry.issues.items()):
        if (
            domain == DOMAIN
            and issue_id.startswith(prefixes)
            and issue_id not in active
        ):
            ir.async_delete_issue(hass, DOMAIN, issue_id)


def async_delete_entry_issues(hass: HomeAssistant, entry_id: str) -> None:
    """Delete all repair issues owned by ``entry_id`` across HA versions."""
    prefixes = tuple(
        f"{prefix}_{entry_id}_" for prefix in _ENTRY_REMOVAL_ISSUE_PREFIXES
    )
    registry = ir.async_get(hass)
    for (domain, issue_id), _issue in list(registry.issues.items()):
        if domain == DOMAIN and issue_id.startswith(prefixes):
            ir.async_delete_issue(hass, DOMAIN, issue_id)


class LocalCounterHeldRepairFlow(ConfirmRepairFlow):
    """Take the inverter's reading as the new floor of a held counter."""

    def __init__(self, entry_id: str, key: str) -> None:
        """Remember which entry's counter this notice is about."""
        self._entry_id = entry_id
        self._key = key

    # ``Any``: newer Home Assistant versions name this result type differently
    # (``RepairsFlowResult``), and an override must match the installed one.
    async def async_step_confirm(self, user_input: dict[str, str] | None = None) -> Any:
        """Accept the device value; a gone entry or key still finishes the flow."""
        if user_input is not None:
            from .coordinator.local_modbus import EcoFlowLocalModbusCoordinator

            coordinators = self.hass.data.get(DOMAIN, {}).get(self._entry_id, {})
            for coordinator in coordinators.values():
                if isinstance(coordinator, EcoFlowLocalModbusCoordinator):
                    coordinator.accept_device_counter(self._key)
            return self.async_create_entry(data={})
        return await super().async_step_confirm(user_input)


async def async_create_fix_flow(
    hass: HomeAssistant,
    issue_id: str,
    data: dict[str, str | int | float | None] | None,
) -> RepairsFlow:
    """Return the fix flow of a repairs issue this integration raised."""
    data = data or {}
    return LocalCounterHeldRepairFlow(
        cast(str, data.get("entry_id", "")), cast(str, data.get("key", ""))
    )
