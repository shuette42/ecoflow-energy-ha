"""The opt-in deprecation guard fails on our deprecations and on nothing else.

Each case is one child pytest over ``deprecation_guard_scenarios.py``, so the
guard is measured through the real conftest files, and a scenario that must fail
does not fail this run.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from tests.conftest import STRICT_DEPRECATIONS_ENV

REPO_ROOT = Path(__file__).resolve().parents[2]
SCENARIOS = "tests/ha/deprecation_guard_scenarios.py"
KINDS = (
    "report_usage",
    "deprecated_function",
    "entity_deprecation",
    "entity_read_deprecation",
    "entity_write_deprecation",
    "python_warning",
)

_NOT_OK = re.compile(r"^(?:FAILED|ERROR) \S+::test_scenario\[(\S+)\]", re.MULTILINE)


def _run_scenarios(
    strict: str | None,
    *,
    at_import: str | None = None,
    at_import_domain: str | None = None,
) -> tuple[int, set[str], str]:
    """Return the exit code, the scenarios that did not pass, and the output."""
    # Options of the outer run and CI annotations must not alter child output.
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("PYTEST_", "GITHUB_"))
        and key
        not in {
            "CI",
            STRICT_DEPRECATIONS_ENV,
            "DEPRECATION_SCENARIO_AT_IMPORT",
            "DEPRECATION_SCENARIO_AT_IMPORT_DOMAIN",
        }
    }
    if strict is not None:
        env[STRICT_DEPRECATIONS_ENV] = strict
    if at_import is not None:
        env["DEPRECATION_SCENARIO_AT_IMPORT"] = at_import
    if at_import_domain is not None:
        env["DEPRECATION_SCENARIO_AT_IMPORT_DOMAIN"] = at_import_domain
    command = [sys.executable, "-m", "pytest", SCENARIOS, "-q", "-rfE", "--color=no"]
    # Parallel workers of the outer run must not share one cache directory, and
    # intentional scenario failures must not emit GitHub Actions annotations.
    command += [
        "-p",
        "no:cacheprovider",
        "-p",
        "no:pytest_github_actions_annotate_failures",
    ]
    result = subprocess.run(
        command,
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    output = result.stdout + result.stderr
    return result.returncode, set(_NOT_OK.findall(output)), output


def test_active_guard_fails_exactly_on_this_integration() -> None:
    """Every kind is caught for us, none for another integration."""
    code, not_ok, output = _run_scenarios("1")

    assert code == pytest.ExitCode.TESTS_FAILED, output
    assert not_ok == {f"{kind}-ecoflow_energy" for kind in KINDS}, output
    assert "Detected that custom integration 'ecoflow_energy'" in output
    assert "during collection" not in output


@pytest.mark.parametrize("at_import", ["1", "read", "write"])
def test_active_guard_sees_reports_from_collection(at_import: str) -> None:
    """A report from importing a module fails the first test that runs."""
    code, _, output = _run_scenarios("1", at_import=at_import)
    detail = output.split("short test summary info", 1)[0]

    assert code == pytest.ExitCode.TESTS_FAILED, output
    assert detail.count("Reported before this test, during collection:") == 1, output


@pytest.mark.parametrize("domain", ["ecoflow_energy_helper", "other_integration"])
@pytest.mark.parametrize("at_import", ["read", "write"])
def test_active_guard_ignores_other_domain_collection_reports(
    at_import: str, domain: str
) -> None:
    """Collection-time read/write reports on other loggers are never blamed on us."""
    code, not_ok, output = _run_scenarios(
        "1", at_import=at_import, at_import_domain=domain
    )

    assert code == pytest.ExitCode.TESTS_FAILED, output
    assert not_ok == {f"{kind}-ecoflow_energy" for kind in KINDS}, output
    assert "during collection" not in output


@pytest.mark.parametrize("strict", [None, "0"], ids=["unset", "zero"])
def test_guard_is_inactive_without_the_switch(strict: str | None) -> None:
    """The same scenarios all pass when the switch is not "1"."""
    code, not_ok, output = _run_scenarios(strict)

    assert code == pytest.ExitCode.OK, output
    assert not not_ok, output
    assert "18 passed" in output
