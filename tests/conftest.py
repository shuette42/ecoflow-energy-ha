"""Shared fixtures for EcoFlow Energy tests.

The ecoflow/ sub-package (core library) has no HA dependencies and can be
tested standalone.  We add its parent to sys.path so tests can import
``ecoflow_energy.ecoflow.*`` - but the HA integration modules
(coordinator, config_flow, sensor, …) are NOT importable here because
they require homeassistant.

For the ecoflow sub-package we also register it directly so that
``from ecoflow_energy.ecoflow.X import Y`` works even though the
parent ``ecoflow_energy.__init__`` would fail (HA imports).
"""

import logging
import os
import re
import sys
import time
import types
from collections.abc import Iterator
from pathlib import Path

import pytest

_CC = Path(__file__).resolve().parent.parent / "custom_components"

# Put custom_components/ on sys.path
if str(_CC) not in sys.path:
    sys.path.insert(0, str(_CC))

# Register the ecoflow_energy package as a namespace so that importing
# ecoflow_energy.ecoflow.* works without triggering ecoflow_energy/__init__.py
# (which imports homeassistant).
_PKG = "ecoflow_energy"
if _PKG not in sys.modules:
    pkg = types.ModuleType(_PKG)
    pkg.__path__ = [str(_CC / _PKG)]
    pkg.__package__ = _PKG
    sys.modules[_PKG] = pkg


@pytest.fixture
def long_running_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let the monotonic clock read as on a host that is up for an hour or more.

    On Linux it counts from boot, and the "last call" times of the clients
    start at 0.0. On a CI runner that booted less than a minute ago the first
    call therefore looks like a repeat inside the rate limit and is refused.
    """
    real_monotonic = time.monotonic
    monkeypatch.setattr(time, "monotonic", lambda: real_monotonic() + 3600.0)


# ---------------------------------------------------------------------------
# Opt-in: Home Assistant deprecations fail the test that triggers them
# ---------------------------------------------------------------------------

# The weekly deprecation workflow sets this to "1". Without it nothing below
# has any effect.
STRICT_DEPRECATIONS_ENV = "ECOFLOW_STRICT_HA_DEPRECATIONS"

# What Home Assistant logs about an integration: the usage report
# (homeassistant.helpers.frame), the deprecated function, constant or alias
# (homeassistant.helpers.deprecation), and the deprecated member of an entity
# class (the same module, and some entity platforms). The positive controls in
# tests/ha/test_ha_deprecation_guard.py cover each kind. If a release rewords
# one of the first two, they fail; the third is a copy of the wording.
# .github/tools/ha_import_smoke.py uses the same pattern: change both together.
_HA_REPORT = re.compile(
    r"Detected that (?:custom )?integration 'ecoflow_energy' "
    r"|The deprecated .+ from ecoflow_energy\."
    r"|(?:custom_components\.)?ecoflow_energy(?:\.[A-Za-z0-9_]+)*::\S+ "
    r"(?:provides|is overriding|is setting)(?: the)? deprecated "
)

_OWN_LOGGERS = (
    "custom_components.ecoflow_energy",
    "ecoflow_energy",
)
# Before Home Assistant's frame helper is set up (for example during module
# import or test collection), entity deprecation helpers log read/write
# warnings on the entity module's own logger without naming the domain in the
# message text.
_OWN_LOGGER_REPORT = re.compile(r"Detected code that (?:reads|writes) the deprecated ")

# An entity member is reported under the module of the entity class, which is
# ours and does not propagate to "homeassistant". The suite imports the
# integration under two names. None of the three is a parent of another, so a
# message arrives once.
_REPORTING_LOGGERS = ("homeassistant", *_OWN_LOGGERS)


def _is_own_logger(name: str) -> bool:
    return any(
        name == prefix or name.startswith(f"{prefix}.") for prefix in _OWN_LOGGERS
    )


def _strict_deprecations() -> bool:
    return os.environ.get(STRICT_DEPRECATIONS_ENV) == "1"


class _HaReports(logging.Handler):
    """Collect the Home Assistant warnings that blame this integration."""

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.found: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        message = record.getMessage()
        if _HA_REPORT.match(message) or (
            _is_own_logger(record.name) and _OWN_LOGGER_REPORT.match(message)
        ):
            self.found.append(message)

    def take(self) -> list[str]:
        """Return what was collected since the last call."""
        found, self.found = self.found, []
        return found


_REPORTS = _HaReports()


def pytest_configure(config: pytest.Config) -> None:
    """Turn Python deprecations into errors and listen to Home Assistant.

    The filter is set here because ``-W`` on the command line escapes the module
    part and matches it exactly, so it cannot name a package and its submodules.
    The handler is attached here because an entity class is reported once, when
    its module is imported, which mostly happens while tests are collected.
    """
    if not _strict_deprecations():
        return
    config.addinivalue_line(
        "filterwarnings",
        r"error::DeprecationWarning:(custom_components\.)?ecoflow_energy(\.|$)",
    )
    for name in _REPORTING_LOGGERS:
        logging.getLogger(name).addHandler(_REPORTS)


def pytest_unconfigure() -> None:
    """Detach the handler; does nothing when it was never attached."""
    for name in _REPORTING_LOGGERS:
        logging.getLogger(name).removeHandler(_REPORTS)


@pytest.fixture(autouse=True)
def _fail_on_ha_deprecations() -> Iterator[None]:
    """Fail a test during which Home Assistant reported this integration.

    Defined in the root conftest so it is set up before the ``hass`` fixture
    and still listens while that one is torn down. Reports from importing modules
    during collection fail the first test of the process.
    """
    if not _strict_deprecations():
        yield
        return
    earlier = _REPORTS.take()
    yield
    during = _REPORTS.take()
    problems: list[str] = []
    if earlier:
        problems += ["Reported before this test, during collection:", *earlier]
    if during:
        problems += ["Reported during this test:", *during]
    if problems:
        pytest.fail(
            "Home Assistant reported deprecated usage.\n" + "\n".join(problems),
            pytrace=False,
        )
