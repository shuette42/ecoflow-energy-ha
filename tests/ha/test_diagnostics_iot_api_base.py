"""Tests for Standard Mode regional Developer API host in diagnostics (#890)."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ecoflow_energy.const import (
    AUTH_METHOD_APP,
    CONF_ACCESS_KEY,
    CONF_AUTH_METHOD,
    CONF_DEVICES,
    CONF_IOT_API_BASE,
    CONF_MODE,
    CONF_SECRET_KEY,
    DATA_SKIPPED_DEVICES,
    DOMAIN,
    MODE_STANDARD,
)
from custom_components.ecoflow_energy.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.ecoflow_energy.ecoflow.const import (
    IOT_API_BASE,
    IOT_API_BASE_AMERICAS,
)


class TestDiagnosticsDeveloperApiHost:
    """Diagnostics `iot_api_base` and skipped-device quota host tests (#890)."""

    DIAG_QUOTA_PATH = "custom_components.ecoflow_energy.diagnostics.EcoFlowHTTPQuota"
    SKIPPED_SN = "SM3ATEST00000001"

    async def test_quota_fetch_uses_the_stored_host(
        self,
        hass: HomeAssistant,
    ) -> None:
        """A US entry fetches skipped-device quota from the Americas (#890)."""
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="EcoFlow Energy",
            data={
                CONF_MODE: MODE_STANDARD,
                CONF_ACCESS_KEY: "test_access_key",
                CONF_SECRET_KEY: "test_secret_key",
                CONF_DEVICES: [],
                CONF_IOT_API_BASE: IOT_API_BASE_AMERICAS,
            },
            unique_id="test_access_key_us",
        )
        entry.add_to_hass(hass)
        hass.data.setdefault(DATA_SKIPPED_DEVICES, {})[entry.entry_id] = [
            {
                "sn_prefix": self.SKIPPED_SN[:4],
                "sn": self.SKIPPED_SN,
                "product_name": "Unmapped Device",
                "reason": "no parser available for this device type",
            }
        ]

        with patch(self.DIAG_QUOTA_PATH) as quota_cls:
            quota_cls.return_value.get_quota_all = AsyncMock(return_value={})
            await async_get_config_entry_diagnostics(hass, entry)

        assert quota_cls.call_args.kwargs["base_url"] == IOT_API_BASE_AMERICAS

    @pytest.mark.parametrize(
        ("extra", "expected"),
        [
            ({}, IOT_API_BASE),
            ({CONF_IOT_API_BASE: IOT_API_BASE_AMERICAS}, IOT_API_BASE_AMERICAS),
            ({CONF_IOT_API_BASE: "https://evil.example"}, IOT_API_BASE),
            ({CONF_AUTH_METHOD: AUTH_METHOD_APP}, None),
        ],
    )
    async def test_reported_host(
        self, hass: HomeAssistant, extra: dict[str, Any], expected: str | None
    ) -> None:
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="EcoFlow Energy",
            data={CONF_MODE: MODE_STANDARD, CONF_DEVICES: [], **extra},
            unique_id="host_entry",
        )
        entry.add_to_hass(hass)
        result = await async_get_config_entry_diagnostics(hass, entry)
        assert result["config_entry"]["iot_api_base"] == expected
