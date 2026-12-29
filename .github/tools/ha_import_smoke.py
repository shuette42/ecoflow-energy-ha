"""Import the whole integration on the installed Home Assistant and stay silent.

The test framework follows Home Assistant with a delay of weeks, so this check
runs without it, on whatever Home Assistant is installed. It fails when

* a module of the integration cannot be imported,
* the integration triggers a Python ``DeprecationWarning``, or
* Home Assistant reports the integration for deprecated usage, while importing
  or while building the ``DeviceInfo`` of either coordinator.

Run from anywhere: ``python .github/tools/ha_import_smoke.py``. Exit code 0
means clean, 1 means findings, each printed with the step that caused it.
"""

from __future__ import annotations

import asyncio
import importlib
import logging
import re
import sys
import tempfile
import traceback
import warnings
from collections.abc import Callable
from importlib.metadata import version
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NamedTuple

ROOT = Path(__file__).resolve().parents[2]
DOMAIN = "ecoflow_energy"
PACKAGE = f"custom_components.{DOMAIN}"

sys.path.insert(0, str(ROOT))

from homeassistant import loader  # noqa: E402
from homeassistant.const import __version__ as HA_VERSION  # noqa: E402
from homeassistant.core import HomeAssistant  # noqa: E402
from homeassistant.helpers import frame  # noqa: E402

# What Home Assistant logs about an integration. tests/conftest.py uses the same
# pattern and explains it: change both together.
HA_REPORT = re.compile(
    r"Detected that (?:custom )?integration 'ecoflow_energy' "
    r"|The deprecated .+ from ecoflow_energy\."
    r"|(?:custom_components\.)?ecoflow_energy(?:\.[A-Za-z0-9_]+)*::\S+ "
    r"(?:provides|is overriding|is setting)(?: the)? deprecated "
)
OWN_LOGGERS = (PACKAGE, DOMAIN)
OWN_LOGGER_REPORT = re.compile(r"Detected code that (?:reads|writes) the deprecated ")
# A deprecated entity member is reported under the module of the entity class,
# which does not propagate to "homeassistant".
REPORTING_LOGGERS = ("homeassistant", *OWN_LOGGERS)


def _is_own_logger(name: str) -> bool:
    return any(
        name == prefix or name.startswith(f"{prefix}.") for prefix in OWN_LOGGERS
    )


# Deprecated code, run as if it were a module of the integration.
CONTROLS = {
    "usage report": """
from homeassistant.helpers.frame import report_usage
report_usage("does something deprecated")
""",
    "deprecated function": """
from homeassistant.helpers.deprecation import deprecated_function
def old_function(): pass
old_function.__module__ = "homeassistant.helpers.example"
deprecated_function("new_function")(old_function)()
""",
    "entity deprecation": """
import logging
logging.getLogger(__name__).warning(
    "%s, please %s",
    f"{__name__}::LegacyClimate provides the deprecated _attr_temperature_unit, "
    "this will stop working in Home Assistant 2027.11, "
    "use _attr_native_temperature_unit instead",
    "report it to the author of the custom integration",
)
""",
    "entity read deprecation": """
import logging
logging.getLogger(__name__).warning(
    "Detected code that reads the deprecated LegacyClimate.current_temperature, "
    "use native_current_temperature instead. "
    "This will stop working in Home Assistant 2027.11"
)
""",
    "entity write deprecation": """
import logging
logging.getLogger(__name__).warning(
    "Detected code that writes the deprecated LegacyClimate._attr_current_temperature, "
    "use _attr_native_current_temperature instead. "
    "This will stop working in Home Assistant 2027.11"
)
""",
    "Python warning": """
import warnings
warnings.warn("old call", DeprecationWarning)
""",
}
# The report each control must cause. The Python warning causes none, it raises.
EXPECTED_REPORT = {
    "usage report": f"Detected that custom integration '{DOMAIN}' does something",
    "deprecated function": "The deprecated function old_function was called from ",
    "entity deprecation": f"{PACKAGE}.probe::LegacyClimate provides the deprecated ",
    "entity read deprecation": "Detected code that reads the deprecated ",
    "entity write deprecation": "Detected code that writes the deprecated ",
}
# Its name starts with ours, and nothing it does may be blamed on us.
OTHER_DOMAIN = f"{DOMAIN}_helper"


class Reports(logging.Handler):
    """Collect the Home Assistant warnings that blame the integration."""

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.found: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        message = record.getMessage()
        if HA_REPORT.match(message) or (
            _is_own_logger(record.name) and OWN_LOGGER_REPORT.match(message)
        ):
            self.found.append(message)


class Outcome(NamedTuple):
    """What one action caused, an exception kept apart from the reports."""

    reports: list[str]
    exc: Exception | None
    tb: str | None

    def problems(self) -> list[str]:
        """Return everything that was wrong, ready to print."""
        return [*self.reports, *([self.tb] if self.tb else [])]


def module_names() -> list[str]:
    """Return the dotted name of every module file of the integration."""
    names = []
    for path in sorted((ROOT / "custom_components" / DOMAIN).rglob("*.py")):
        parts = path.relative_to(ROOT).with_suffix("").parts
        names.append(".".join(parts[:-1] if parts[-1] == "__init__" else parts))
    return names


def run_control(source: str, domain: str) -> None:
    """Run deprecated code as if it were a module of the given integration."""
    code = compile(source, f"/config/custom_components/{domain}/probe.py", "exec")
    exec(code, {"__name__": f"custom_components.{domain}.probe"})


def control_passed(label: str, outcome: Outcome) -> bool:
    """Tell whether a control caused exactly what it is meant to cause."""
    if label == "Python warning":
        return (
            isinstance(outcome.exc, DeprecationWarning)
            and "old call" in str(outcome.exc)
            and not outcome.reports
        )
    return (
        outcome.exc is None
        and len(outcome.reports) == 1
        and outcome.reports[0].startswith(EXPECTED_REPORT[label])
    )


def build_device_info(module: str, name: str, firmware: str) -> None:
    """Build the DeviceInfo of a coordinator class without a running device."""
    coordinator = getattr(importlib.import_module(module), name)
    fake = SimpleNamespace(
        _auth_method="app",
        device_sn="TEST0001",
        product_name="Test",
        device_name="Test",
        _sw_version=firmware,
    )
    coordinator.device_info.fget(fake)


async def main() -> int:
    """Run the controls, then the checks, and return the exit code."""
    names = module_names()
    if not names:
        print("NO MODULES FOUND")
        return 1

    warnings.filterwarnings(
        "error",
        category=DeprecationWarning,
        module=rf"(custom_components\.)?{DOMAIN}(\.|$)",
    )
    reports = Reports()

    def run(action: Callable[..., object], *args: Any) -> Outcome:
        """Run one action and return what it caused."""
        reports.found = []
        try:
            action(*args)
        except Exception as exc:
            return Outcome(reports.found, exc, traceback.format_exc())
        return Outcome(reports.found, None, None)

    findings: list[str] = []
    for logger_name in REPORTING_LOGGERS:
        logging.getLogger(logger_name).addHandler(reports)
    try:
        with tempfile.TemporaryDirectory() as config_dir:
            hass = HomeAssistant(config_dir)
            try:
                # Without these two the frame helper cannot attribute a report
                # to an integration, and the message would name nobody.
                loader.async_setup(hass)
                frame.async_setup(hass)

                # A check that cannot fail proves nothing: each kind must be
                # seen for us, and none for an integration with a similar name.
                for label, source in CONTROLS.items():
                    outcome = run(run_control, source, DOMAIN)
                    if not control_passed(label, outcome):
                        print(f"CONTROL FAILED: {label} gave {outcome}")
                        return 1
                    outcome = run(run_control, source, OTHER_DOMAIN)
                    if outcome.reports or outcome.exc is not None:
                        print(f"CONTROL FAILED: {label} blames us: {outcome}")
                        return 1

                for name in names:
                    for problem in run(importlib.import_module, name).problems():
                        findings.append(f"import {name}: {problem}")
                for module, coordinator in (
                    ("core", "EcoFlowDeviceCoordinator"),
                    ("local_modbus", "EcoFlowLocalModbusCoordinator"),
                ):
                    path = f"{PACKAGE}.coordinator.{module}"
                    for firmware in ("1.2.3", ""):
                        outcome = run(build_device_info, path, coordinator, firmware)
                        for problem in outcome.problems():
                            findings.append(f"{coordinator}.device_info: {problem}")
            finally:
                await hass.async_stop(force=True)
    finally:
        for logger_name in REPORTING_LOGGERS:
            logging.getLogger(logger_name).removeHandler(reports)

    for finding in findings:
        print(f"FINDING: {finding}")
    print(
        f"Home Assistant {HA_VERSION}, protobuf {version('protobuf')}: "
        f"{len(names)} modules, {len(findings)} finding(s)"
    )
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
