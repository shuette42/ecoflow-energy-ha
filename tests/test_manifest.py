"""Tests for manifest.json - validates HACS/hassfest requirements."""

import json
from pathlib import Path

MANIFEST_PATH = Path("custom_components/ecoflow_energy/manifest.json")


def _load_manifest() -> dict:
    return json.loads(MANIFEST_PATH.read_text())


class TestManifest:
    def test_manifest_exists(self):
        assert MANIFEST_PATH.exists()

    def test_domain(self):
        m = _load_manifest()
        assert m["domain"] == "ecoflow_energy"

    def test_iot_class_is_cloud_push(self):
        """Enhanced Mode + Delta MQTT push - iot_class reflects primary data source."""
        m = _load_manifest()
        assert m["iot_class"] == "cloud_push", (
            f"iot_class must be 'cloud_push', got '{m['iot_class']}'"
        )

    def test_categories(self):
        """The Marketplace categories are the three chosen ones."""
        m = _load_manifest()
        assert m["categories"] == [
            "energy.solar_batteries",
            "energy.backup_power",
            "plugs_switches",
        ]

    def test_connectivity(self):
        """The Marketplace connectivity filter: cloud (Standard, Enhanced) and
        modbus (Local). Both are values of Home Assistant's
        ``integration_connectivity`` list; an unknown value gets a
        Hassfest warning and fails the HACS validation."""
        m = _load_manifest()
        assert m["connectivity"] == ["cloud", "modbus"]

    def test_config_flow_enabled(self):
        m = _load_manifest()
        assert m["config_flow"] is True

    def test_integration_type(self):
        m = _load_manifest()
        assert m["integration_type"] == "hub"

    def test_no_pycryptodome_dependency(self):
        """cryptography (HA core dep) is used instead of pycryptodome."""
        m = _load_manifest()
        for req in m["requirements"]:
            assert "pycryptodome" not in req.lower(), (
                f"pycryptodome must not be in requirements - use cryptography instead "
                f"(found: {req})"
            )

    def test_requirements_does_not_redeclare_paho_mqtt(self):
        """paho-mqtt ships with HA core via the `mqtt` integration - must not be
        redeclared here."""
        m = _load_manifest()
        for req in m["requirements"]:
            assert "paho-mqtt" not in req.lower(), (
                f"paho-mqtt is already part of Home Assistant core; do not list it in "
                f"manifest.json (found: {req})"
            )

    def test_requirements_does_not_redeclare_protobuf(self):
        """protobuf ships with HA core via several core integrations - must not be
        redeclared here."""
        m = _load_manifest()
        for req in m["requirements"]:
            assert "protobuf" not in req.lower(), (
                f"protobuf is already part of Home Assistant core; do not list it in "
                f"manifest.json (found: {req})"
            )

    def test_version_format(self):
        m = _load_manifest()
        parts = m["version"].split(".")
        assert len(parts) == 3, f"Version must be semver, got '{m['version']}'"
        assert all(p.isdigit() for p in parts)

    def test_codeowners(self):
        m = _load_manifest()
        assert isinstance(m["codeowners"], list)
        assert len(m["codeowners"]) >= 1

    def test_required_keys_present(self):
        m = _load_manifest()
        for key in (
            "domain",
            "name",
            "version",
            "config_flow",
            "iot_class",
            "requirements",
        ):
            assert key in m, f"Required key '{key}' missing from manifest.json"
