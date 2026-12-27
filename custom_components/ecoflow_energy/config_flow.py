"""Config flow for EcoFlow Energy integration.

Step 1: User selects the connection mode - Standard (default), Enhanced
        (WSS real-time) or Local (Modbus/TCP, three-phase PowerOcean only)
Step 2a (Standard): User enters access_key + secret_key
Step 2b (Enhanced): User enters email + password; a disclaimer is shown
Step 2c (Local): User enters host, port and unit ID; the device identity is
        read over Modbus/TCP and the config entry is created
Step 3: Standard and Enhanced only - user selects devices from the
        auto-discovered list
Step 4: Config entry created
"""

from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry, ConfigFlow, OptionsFlow
from homeassistant.core import callback

from .config_flow_options import OptionsFlowMixin
from .config_flow_reauth import ReauthFlowMixin
from .config_flow_reconfigure import ReconfigureFlowMixin
from .config_flow_setup import SetupFlowMixin
from .const import (
    AUTH_METHOD_DEVELOPER,
    CONF_MODE,
    DOMAIN,
    IOT_API_BASE,
    MODE_LOCAL,
    MODE_STANDARD,
)

# hassfest requires config_flow to be a literal file - do not convert this
# module into a config_flow/ package.


class EcoFlowEnergyConfigFlow(
    SetupFlowMixin, ReauthFlowMixin, ReconfigureFlowMixin, ConfigFlow, domain=DOMAIN
):
    """Handle a config flow for EcoFlow Energy."""

    VERSION = 3  # Must match CONFIG_VERSION in __init__.py

    @classmethod
    @callback
    def async_supports_options_flow(cls, config_entry: ConfigEntry) -> bool:
        """Offer the options button for cloud entries only.

        A Local entry has no connection mode to change, so the form behind
        the button would only abort; the abort in the options flow stays as
        the second guard.
        """
        return config_entry.data.get(CONF_MODE) != MODE_LOCAL

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> EcoFlowOptionsFlow:
        """Get the options flow handler."""
        return EcoFlowOptionsFlow()

    def __init__(self) -> None:
        """Initialize the config flow."""
        self._access_key: str = ""
        self._secret_key: str = ""
        self._iot_api_base: str = IOT_API_BASE
        self._email: str = ""
        self._password: str = ""
        self._user_id: str = ""
        self._mode: str = MODE_STANDARD
        self._auth_type: str = AUTH_METHOD_DEVELOPER
        self._devices: list[dict[str, Any]] = []
        self._selected_devices: list[dict[str, Any]] = []


class EcoFlowOptionsFlow(OptionsFlowMixin, OptionsFlow):
    """Handle options for EcoFlow Energy."""

    def __init__(self) -> None:
        """Initialize options flow."""
        self._all_devices: list[dict[str, Any]] = []
        self._pending_mode: str = ""
        self._pending_devices: list[str] = []
        # None means the raw capture checkbox was not part of this submission
        # (Standard mode does not show it), so the stored value stays as is.
        self._pending_raw_capture: bool | None = None
        self._pending_vehicle_energy: bool | None = None
