"""Scenarios for ``test_ha_deprecation_guard.py``, not collected on their own.

The file name keeps them out of a normal run: with the guard active four of
them must fail. They run in a child pytest under the real conftest files.
"""

from __future__ import annotations

import os
from typing import Any

import pytest
from homeassistant.core import HomeAssistant

REPORT_USAGE = """
from homeassistant.helpers.frame import report_usage
report_usage("does something deprecated", breaks_in_ha_version="2099.1")
"""
# Home Assistant logs this kind under the module that defines the old function.
DEPRECATED_FUNCTION = """
from homeassistant.helpers.deprecation import deprecated_function
def old_function(): pass
old_function.__module__ = "homeassistant.helpers.example"
deprecated_function("new_function")(old_function)()
"""
# Logged under the module of the entity class. Home Assistant's own check only
# exists in releases newer than the pinned one, so its wording is copied from
# homeassistant.helpers.deprecation.migrate_deprecated_entity_members (2026.12).
ENTITY_DEPRECATION = """
import logging
logging.getLogger(__name__).warning(
    "%s, please %s",
    f"{__name__}::LegacyClimate provides the deprecated _attr_temperature_unit, "
    "this will stop working in Home Assistant 2027.11, "
    "use _attr_native_temperature_unit instead",
    "report it to the author of the custom integration",
)
"""
ENTITY_READ_DEPRECATION = """
import logging
logging.getLogger(__name__).warning(
    "Detected code that reads the deprecated LegacyClimate.current_temperature, "
    "use native_current_temperature instead. "
    "This will stop working in Home Assistant 2027.11"
)
"""
ENTITY_WRITE_DEPRECATION = """
import logging
logging.getLogger(__name__).warning(
    "Detected code that writes the deprecated LegacyClimate._attr_current_temperature, "
    "use _attr_native_current_temperature instead. "
    "This will stop working in Home Assistant 2027.11"
)
"""
PYTHON_WARNING = """
import warnings
warnings.warn("old call", DeprecationWarning)
"""


def _run_as(domain: str, source: str) -> None:
    """Run the source as if it were a module of the given custom integration.

    Home Assistant finds the integration by the file name on the stack, Python
    finds the warning's module by the ``__name__`` of the globals.
    """
    code = compile(source, f"/config/custom_components/{domain}/probe.py", "exec")
    scope: dict[str, Any] = {"__name__": f"custom_components.{domain}.probe"}
    exec(code, scope)


# Set by the test of the guard: report while this module is imported.
_AT_IMPORT_MAP = {
    "1": ENTITY_DEPRECATION,
    "read": ENTITY_READ_DEPRECATION,
    "write": ENTITY_WRITE_DEPRECATION,
}
_at_import_kind = os.environ.get("DEPRECATION_SCENARIO_AT_IMPORT", "")
if _at_import_kind in _AT_IMPORT_MAP:
    _at_import_domain = os.environ.get(
        "DEPRECATION_SCENARIO_AT_IMPORT_DOMAIN", "ecoflow_energy"
    )
    _run_as(_at_import_domain, _AT_IMPORT_MAP[_at_import_kind])


@pytest.mark.parametrize(
    "domain", ["ecoflow_energy", "ecoflow_energy_helper", "other_integration"]
)
@pytest.mark.parametrize(
    "source",
    [
        REPORT_USAGE,
        DEPRECATED_FUNCTION,
        ENTITY_DEPRECATION,
        ENTITY_READ_DEPRECATION,
        ENTITY_WRITE_DEPRECATION,
        PYTHON_WARNING,
    ],
    ids=[
        "report_usage",
        "deprecated_function",
        "entity_deprecation",
        "entity_read_deprecation",
        "entity_write_deprecation",
        "python_warning",
    ],
)
async def test_scenario(hass: HomeAssistant, source: str, domain: str) -> None:
    _run_as(domain, source)
