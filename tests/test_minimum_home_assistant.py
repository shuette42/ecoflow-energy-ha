"""The declared minimum Home Assistant release must ship what the code needs.

`hacs.json` names the oldest Home Assistant release the integration claims to
run on. The generated protobuf module refuses to load on a protobuf older than
the one it was generated with, and the MQTT client needs the paho 2 callback
API. Both are pinned by Home Assistant per release, so the minimum is only true
while the pins of that release satisfy the code. See ADR-041.

Standard library only: no `homeassistant` import and no network. The import of
the generated module is avoided on purpose, it would answer for the protobuf
installed here and not for the one the minimum release ships.
"""

import ast
import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HACS_JSON = ROOT / "hacs.json"
GENERATED = sorted((ROOT / "custom_components").rglob("*_pb2.py"))

# What the minimum release in hacs.json ships. When the minimum changes, copy
# the two pins from
# https://raw.githubusercontent.com/home-assistant/core/<release>/homeassistant/package_constraints.txt
MINIMUM = {"homeassistant": "2025.6.0", "protobuf": "6.31.1", "paho-mqtt": "2.1.0"}

PROTOBUF_PIN = re.compile(r"protobuf>=(\d+(?:\.\d+)*)")


def _version(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in text.split("."))


def _generated_version() -> tuple[int, int, int]:
    """Return the newest protobuf version a generated module was built with."""
    assert GENERATED, "no generated protobuf module found"
    return max(_module_version(path) for path in GENERATED)


def _module_version(path: Path) -> tuple[int, int, int]:
    """Read the protobuf version one generated module was built with."""
    tree = ast.parse(path.read_text())
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "ValidateProtobufRuntimeVersion"
    ]
    assert len(calls) == 1, (
        f"{path.name}: expected one ValidateProtobufRuntimeVersion call, "
        f"found {len(calls)}"
    )
    # Arguments: domain, major, minor, patch, suffix, file name.
    numbers = [
        arg.value
        for arg in calls[0].args[1:4]
        if isinstance(arg, ast.Constant) and isinstance(arg.value, int)
    ]
    assert len(numbers) == 3, "version constants of the generated code not readable"
    return (numbers[0], numbers[1], numbers[2])


def test_pins_are_recorded_for_the_declared_minimum():
    declared = json.loads(HACS_JSON.read_text())["homeassistant"]
    assert declared == MINIMUM["homeassistant"], (
        f"hacs.json declares {declared}, the pins in MINIMUM belong to "
        f"{MINIMUM['homeassistant']}: change both together"
    )


def test_minimum_ships_the_protobuf_the_generated_code_needs():
    needed = _generated_version()
    shipped = _version(MINIMUM["protobuf"])
    assert shipped >= needed, (
        f"the generated code needs protobuf {'.'.join(map(str, needed))}, Home "
        f"Assistant {MINIMUM['homeassistant']} ships {MINIMUM['protobuf']}: "
        "raise the minimum in hacs.json or regenerate with an older compiler"
    )


def test_minimum_ships_paho_with_the_callback_api():
    assert _version(MINIMUM["paho-mqtt"]) >= (2, 0), (
        f"paho-mqtt {MINIMUM['paho-mqtt']} has no CallbackAPIVersion"
    )


@pytest.mark.parametrize(
    ("relative", "expected_count"),
    [
        ("documentation/contributing/testing.md", 1),
        ("CONTRIBUTING.md", 1),
        (".github/workflows/tests.yml", 1),
        (".github/workflows/ha-deprecation-check.yml", 2),
    ],
    ids=["testing.md", "CONTRIBUTING.md", "tests.yml", "ha-deprecation-check.yml"],
)
def test_contributor_setup_installs_a_matching_protobuf(relative, expected_count):
    """The setup guides and the workflows name the generated code's floor."""
    text = (ROOT / relative).read_text()
    pins = PROTOBUF_PIN.findall(text)
    assert len(pins) == expected_count, (
        f"{relative}: expected {expected_count} protobuf>= pin(s), found {pins}"
    )
    generated = _generated_version()
    for pin in pins:
        assert _version(pin) == generated, (
            f"{relative} installs protobuf>={pin}, the generated code is "
            f"{'.'.join(map(str, generated))}"
        )
