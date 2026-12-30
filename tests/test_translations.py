"""Tests for translation file consistency with config_flow.py.

Validates that:
1. Every {placeholder} in translation descriptions has a matching
   description_placeholders entry in the config flow code.
2. Every step_id used in config_flow.py exists in both en.json and de.json.
3. Every data_schema field in a step has a matching translation data key.
"""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path
from typing import Any

import pytest

TRANSLATIONS_DIR = Path("custom_components/ecoflow_energy/translations")
CONFIG_FLOW_PATHS = sorted(
    Path("custom_components/ecoflow_energy").glob("config_flow*.py")
)

EN_PATH = TRANSLATIONS_DIR / "en.json"
DE_PATH = TRANSLATIONS_DIR / "de.json"

# Every shipped language. A file missing here is a file no test reads, so a
# new language is added to this tuple in the same commit that adds the file.
LANGS = ("en", "de", "fr", "it", "nl", "pl")
TRANSLATION_FILES = {lang: TRANSLATIONS_DIR / f"{lang}.json" for lang in LANGS}


# ---------------------------------------------------------------------------
# AST helpers
# ---------------------------------------------------------------------------


def _parse_config_flow() -> ast.Module:
    """Parse config_flow.py and its sibling flow modules into one AST."""
    merged = ast.Module(body=[], type_ignores=[])
    for path in CONFIG_FLOW_PATHS:
        merged.body.extend(ast.parse(path.read_text()).body)
    return merged


def _get_string_value(node: ast.expr) -> str | None:
    """Extract a plain string from an AST node."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _get_dict_keys(node: ast.expr) -> set[str]:
    """Extract string keys from an AST Dict node."""
    keys: set[str] = set()
    if isinstance(node, ast.Dict):
        for k in node.keys:
            val = _get_string_value(k) if k else None
            if val:
                keys.add(val)
    return keys


def _find_async_show_form_calls(tree: ast.Module) -> list[dict]:
    """Find all self.async_show_form() calls and extract step_id, placeholders, schema
    fields.

    Returns a list of dicts:
        {
            "step_id": str,
            "placeholders": set[str],  # keys from description_placeholders={}
            "schema_fields": set[str], # CONF_* keys from data_schema
            # vol.Required/Optional
            "flow_type": "config" | "options",
            "class_name": str,
        }
    """
    results = []

    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue

        class_name = node.name
        if "OptionsFlow" in class_name or "Options" in class_name:
            flow_type = "options"
        elif "ConfigFlow" in class_name or "FlowMixin" in class_name:
            flow_type = "config"
        else:
            continue

        for child in ast.walk(node):
            if not isinstance(child, ast.Call):
                continue
            # Match self.async_show_form(...) and self.async_show_menu(...):
            # a menu is a step with its own translations (title, description,
            # menu_options), and without it the gate would call that step an
            # orphan. A menu has no data_schema, so it adds no schema fields.
            if not (
                isinstance(child.func, ast.Attribute)
                and child.func.attr in ("async_show_form", "async_show_menu")
            ):
                continue

            step_ids: list[str] = []
            placeholders: set[str] = set()
            schema_fields: set[str] = set()

            for kw in child.keywords:
                if kw.arg == "step_id":
                    step_ids = _step_ids_of(kw.value)

                elif kw.arg == "description_placeholders":
                    placeholders = _get_dict_keys(kw.value)

                elif kw.arg == "data_schema":
                    # Walk into the vol.Schema(...) to find Required/Optional keys
                    schema_fields = _extract_schema_keys(kw.value)

            for step_id in step_ids:
                results.append(
                    {
                        "step_id": step_id,
                        "placeholders": placeholders,
                        "flow_type": flow_type,
                        "schema_fields": schema_fields,
                        "class_name": class_name,
                    }
                )

    return results


def _step_ids_of(node: ast.expr) -> list[str]:
    """Return every step id a `step_id=` argument can evaluate to.

    A literal is one id. A conditional is two, and both halves are real
    steps that need their own translations: one form rendered under two
    keys is how a help text varies by sign-in method, since Home Assistant
    parses translations with `string.Formatter` and an ICU select in the
    string is a parse error (#296).

    Reading only literals made both branches look like steps nobody
    renders, which would have turned a correct change into a test failure
    and, worse, would have hidden a genuinely orphaned branch.
    """
    if isinstance(node, ast.IfExp):
        return _step_ids_of(node.body) + _step_ids_of(node.orelse)
    value = _get_string_value(node)
    return [value] if value else []


def _extract_schema_keys(node: ast.expr) -> set[str]:
    """Extract field keys from a vol.Schema({vol.Required(KEY): ...}) AST node.

    Handles both string literals and CONF_* name references.
    """
    keys: set[str] = set()
    for child in ast.walk(node):
        if not isinstance(child, ast.Call):
            continue
        # Match vol.Required(...) or vol.Optional(...)
        if (
            isinstance(child.func, ast.Attribute)
            and child.func.attr in ("Required", "Optional")
            and child.args
        ):
            arg = child.args[0]
            # Direct string literal
            s = _get_string_value(arg)
            if s:
                keys.add(s)
            # CONF_* name reference - resolve from const.py
            elif isinstance(arg, ast.Name):
                resolved = _resolve_const(arg.id)
                if resolved:
                    keys.add(resolved)
    return keys


def _resolve_const(name: str) -> str | None:
    """Resolve a CONF_* constant name to its string value by parsing const.py."""
    const_path = Path("custom_components/ecoflow_energy/const.py")
    tree = ast.parse(const_path.read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == name:
                    return _get_string_value(node.value)
    return None


def _find_placeholders_in_text(text: str) -> set[str]:
    """Find all {placeholder} patterns in a translation string."""
    return set(re.findall(r"\{(\w+)\}", text))


def _collect_translation_placeholders(
    step_data: dict,
) -> dict[str, set[str]]:
    """For each step_id in translation data, collect all {placeholder} references.

    Scans title, description, and data label values.
    """
    result: dict[str, set[str]] = {}
    for step_id, step_content in step_data.items():
        placeholders: set[str] = set()
        if isinstance(step_content, dict):
            for field in ("title", "description"):
                text = step_content.get(field, "")
                if isinstance(text, str):
                    placeholders |= _find_placeholders_in_text(text)
            # Also check data labels (unlikely but thorough)
            data = step_content.get("data", {})
            if isinstance(data, dict):
                for label in data.values():
                    if isinstance(label, str):
                        placeholders |= _find_placeholders_in_text(label)
        result[step_id] = placeholders
    return result


# ---------------------------------------------------------------------------
# Load helpers
# ---------------------------------------------------------------------------


def _load_translations(path: Path) -> dict:
    return json.loads(path.read_text())


def _flatten(tree: dict, prefix: str = "") -> dict[str, str]:
    """Flatten a translation tree to `a.b.c -> text` for set arithmetic."""
    flat: dict[str, str] = {}
    for key, value in tree.items():
        path = f"{prefix}{key}"
        if isinstance(value, dict):
            flat.update(_flatten(value, f"{path}."))
        else:
            flat[path] = value
    return flat


def _get_config_steps(translations: dict) -> dict:
    return translations.get("config", {}).get("step", {})


def _get_options_steps(translations: dict) -> dict:
    return translations.get("options", {}).get("step", {})


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestPlaceholderConsistency:
    """Every {placeholder} in translation descriptions must be provided by code."""

    def test_config_flow_placeholders_provided(self):
        """Config flow: translation placeholders are a subset of code placeholders."""
        tree = _parse_config_flow()
        form_calls = _find_async_show_form_calls(tree)

        config_calls = [c for c in form_calls if c["flow_type"] == "config"]

        for lang, path in TRANSLATION_FILES.items():
            translations = _load_translations(path)
            config_steps = _get_config_steps(translations)
            trans_placeholders = _collect_translation_placeholders(config_steps)

            for call in config_calls:
                step_id = call["step_id"]
                code_placeholders = call["placeholders"]
                needed = trans_placeholders.get(step_id, set())

                missing = needed - code_placeholders
                assert not missing, (
                    f"[{lang}] config step '{step_id}': translation uses "
                    f"placeholders {missing} but code does not provide them "
                    f"in description_placeholders. "
                    f"Code provides: {code_placeholders or '{}'}"
                )

    def test_options_flow_placeholders_provided(self):
        """Options flow: translation placeholders are a subset of code placeholders."""
        tree = _parse_config_flow()
        form_calls = _find_async_show_form_calls(tree)

        options_calls = [c for c in form_calls if c["flow_type"] == "options"]

        for lang, path in TRANSLATION_FILES.items():
            translations = _load_translations(path)
            options_steps = _get_options_steps(translations)
            trans_placeholders = _collect_translation_placeholders(options_steps)

            for call in options_calls:
                step_id = call["step_id"]
                code_placeholders = call["placeholders"]
                needed = trans_placeholders.get(step_id, set())

                missing = needed - code_placeholders
                assert not missing, (
                    f"[{lang}] options step '{step_id}': translation uses "
                    f"placeholders {missing} but code does not provide them "
                    f"in description_placeholders. "
                    f"Code provides: {code_placeholders or '{}'}"
                )


class TestTranslationCompleteness:
    """Every step_id in config_flow.py must exist in all translation files."""

    def test_config_steps_present_in_all_languages(self):
        tree = _parse_config_flow()
        form_calls = _find_async_show_form_calls(tree)

        config_step_ids = {
            c["step_id"] for c in form_calls if c["flow_type"] == "config"
        }

        for lang, path in TRANSLATION_FILES.items():
            translations = _load_translations(path)
            config_steps = _get_config_steps(translations)

            for step_id in config_step_ids:
                assert step_id in config_steps, (
                    f"[{lang}] config step '{step_id}' used in code "
                    f"but missing from {path.name}"
                )

    def test_options_steps_present_in_all_languages(self):
        tree = _parse_config_flow()
        form_calls = _find_async_show_form_calls(tree)

        options_step_ids = {
            c["step_id"] for c in form_calls if c["flow_type"] == "options"
        }

        for lang, path in TRANSLATION_FILES.items():
            translations = _load_translations(path)
            options_steps = _get_options_steps(translations)

            for step_id in options_step_ids:
                assert step_id in options_steps, (
                    f"[{lang}] options step '{step_id}' used in code "
                    f"but missing from {path.name}"
                )

    def test_no_orphan_translation_steps(self):
        """Translation files should not have steps that exist in no flow at all.

        Note: HA allows config.step entries to be used by OptionsFlow as well
        (legacy pattern). A step is only orphaned if it appears in neither the
        ConfigFlow nor the OptionsFlow code.
        """
        tree = _parse_config_flow()
        form_calls = _find_async_show_form_calls(tree)

        all_step_ids = {c["step_id"] for c in form_calls}

        for lang, path in TRANSLATION_FILES.items():
            translations = _load_translations(path)

            config_steps = set(_get_config_steps(translations).keys())
            orphan_config = config_steps - all_step_ids
            assert not orphan_config, (
                f"[{lang}] config steps {orphan_config} exist in {path.name} "
                f"but have no matching async_show_form() in any flow class"
            )

            options_steps = set(_get_options_steps(translations).keys())
            orphan_options = options_steps - all_step_ids
            assert not orphan_options, (
                f"[{lang}] options steps {orphan_options} exist in {path.name} "
                f"but have no matching async_show_form() in any flow class"
            )


class TestDataSchemaMatch:
    """Every schema field in async_show_form data_schema should have a translation."""

    def test_config_schema_fields_have_translations(self):
        tree = _parse_config_flow()
        form_calls = _find_async_show_form_calls(tree)

        config_calls = [c for c in form_calls if c["flow_type"] == "config"]

        for lang, path in TRANSLATION_FILES.items():
            translations = _load_translations(path)
            config_steps = _get_config_steps(translations)

            for call in config_calls:
                step_id = call["step_id"]
                schema_fields = call["schema_fields"]

                if not schema_fields:
                    continue

                step_trans = config_steps.get(step_id, {})
                data_keys = set(step_trans.get("data", {}).keys())

                missing = schema_fields - data_keys
                assert not missing, (
                    f"[{lang}] config step '{step_id}': schema fields {missing} "
                    f"have no translation in data dict. "
                    f"Translation data keys: {data_keys}"
                )

    def test_options_schema_fields_have_translations(self):
        tree = _parse_config_flow()
        form_calls = _find_async_show_form_calls(tree)

        options_calls = [c for c in form_calls if c["flow_type"] == "options"]

        for lang, path in TRANSLATION_FILES.items():
            translations = _load_translations(path)
            options_steps = _get_options_steps(translations)

            for call in options_calls:
                step_id = call["step_id"]
                schema_fields = call["schema_fields"]

                if not schema_fields:
                    continue

                step_trans = options_steps.get(step_id, {})
                data_keys = set(step_trans.get("data", {}).keys())

                missing = schema_fields - data_keys
                assert not missing, (
                    f"[{lang}] options step '{step_id}': schema fields {missing} "
                    f"have no translation in data dict. "
                    f"Translation data keys: {data_keys}"
                )


class TestLanguageConsistency:
    """All translation files must have the same step structure."""

    def test_config_step_ids_match_across_languages(self):
        all_step_ids: dict[str, set[str]] = {}
        for lang, path in TRANSLATION_FILES.items():
            translations = _load_translations(path)
            all_step_ids[lang] = set(_get_config_steps(translations).keys())

        langs = list(all_step_ids.keys())
        for i in range(len(langs) - 1):
            a, b = langs[i], langs[i + 1]
            assert all_step_ids[a] == all_step_ids[b], (
                f"Config step mismatch between {a} and {b}: "
                f"only in {a}: {all_step_ids[a] - all_step_ids[b]}, "
                f"only in {b}: {all_step_ids[b] - all_step_ids[a]}"
            )

    def test_options_step_ids_match_across_languages(self):
        all_step_ids: dict[str, set[str]] = {}
        for lang, path in TRANSLATION_FILES.items():
            translations = _load_translations(path)
            all_step_ids[lang] = set(_get_options_steps(translations).keys())

        langs = list(all_step_ids.keys())
        for i in range(len(langs) - 1):
            a, b = langs[i], langs[i + 1]
            assert all_step_ids[a] == all_step_ids[b], (
                f"Options step mismatch between {a} and {b}: "
                f"only in {a}: {all_step_ids[a] - all_step_ids[b]}, "
                f"only in {b}: {all_step_ids[b] - all_step_ids[a]}"
            )

    def test_options_data_and_description_keys_match_across_languages(self):
        """A field's help text has to exist in every language or in none.

        `data` is already covered by the schema test, which asserts that every
        schema field has a label. Nothing covered `data_description`, so a
        help text added in English only would have shipped as a field that
        explains itself to some users and not to others.
        """
        for section in ("data", "data_description"):
            all_keys: dict[str, dict[str, set[str]]] = {}
            for lang, path in TRANSLATION_FILES.items():
                steps = _get_options_steps(_load_translations(path))
                all_keys[lang] = {
                    sid: set(content.get(section, {}).keys())
                    for sid, content in steps.items()
                    if isinstance(content, dict)
                }

            langs = list(all_keys.keys())
            for i in range(len(langs) - 1):
                a, b = langs[i], langs[i + 1]
                for step_id in all_keys[a]:
                    if step_id not in all_keys[b]:
                        continue  # covered by step_ids_match test
                    assert all_keys[a][step_id] == all_keys[b][step_id], (
                        f"Options step '{step_id}' {section} keys differ between "
                        f"{a} and {b}: only in {a}: "
                        f"{all_keys[a][step_id] - all_keys[b][step_id]}, "
                        f"only in {b}: "
                        f"{all_keys[b][step_id] - all_keys[a][step_id]}"
                    )

    def test_config_data_keys_match_across_languages(self):
        """Each config step's data dict keys should match across languages."""
        all_data: dict[str, dict[str, set[str]]] = {}
        for lang, path in TRANSLATION_FILES.items():
            translations = _load_translations(path)
            steps = _get_config_steps(translations)
            all_data[lang] = {
                sid: set(content.get("data", {}).keys())
                for sid, content in steps.items()
                if isinstance(content, dict)
            }

        langs = list(all_data.keys())
        for i in range(len(langs) - 1):
            a, b = langs[i], langs[i + 1]
            for step_id in all_data[a]:
                if step_id not in all_data[b]:
                    continue  # covered by step_ids_match test
                assert all_data[a][step_id] == all_data[b][step_id], (
                    f"Config step '{step_id}' data keys differ between {a} and {b}: "
                    f"only in {a}: {all_data[a][step_id] - all_data[b][step_id]}, "
                    f"only in {b}: {all_data[b][step_id] - all_data[a][step_id]}"
                )


# ---------------------------------------------------------------------------
# Exception messages (raised via HomeAssistantError with a translation key)
# ---------------------------------------------------------------------------


STRINGS_PATH = Path("custom_components/ecoflow_energy/strings.json")
ENTITY_PATH = Path("custom_components/ecoflow_energy/entity.py")
SELECT_PATH = Path("custom_components/ecoflow_energy/select.py")
INIT_PATH = Path("custom_components/ecoflow_energy/__init__.py")
CHARGING_HISTORY_PATH = Path("custom_components/ecoflow_energy/charging_history.py")
SET_COMMANDS_PATH = Path("custom_components/ecoflow_energy/coordinator/set_commands.py")
LOCAL_MODBUS_PATH = Path("custom_components/ecoflow_energy/coordinator/local_modbus.py")
SETUP_PATH = Path("custom_components/ecoflow_energy/coordinator/setup.py")
CLIMATE_PATH = Path("custom_components/ecoflow_energy/climate.py")
INTEGRATION_DIR = Path("custom_components/ecoflow_energy")

TRANSLATED_EXCEPTION_CLASSES = frozenset(
    {
        "HomeAssistantError",
        "ServiceValidationError",
        "ConfigEntryError",
        "ConfigEntryNotReady",
        "UpdateFailed",
        "_UpdateFailedUnreachable",
    }
)

# The source file and every rendered language, for tests about the text itself.
ALL_PATHS = [STRINGS_PATH, *TRANSLATION_FILES.values()]


def _lang_of(path: Path) -> str:
    """`strings.json` is English; every other file is named by its language."""
    return "en" if path.name == "strings.json" else path.stem


def _raised_translation_keys() -> set[str]:
    """Collect translation_key values passed to translated HA exceptions."""
    keys: set[str] = set()
    for path in _integration_sources():
        keys |= _raised_translation_keys_in(path)
        keys |= _helper_translation_keys_in(path)
    return keys


def _integration_sources() -> list[Path]:
    """Every module of the integration, subpackages included."""
    return sorted(INTEGRATION_DIR.rglob("*.py"))


def _literal_strings(node: ast.expr) -> set[str] | None:
    """The strings an expression can evaluate to, or None when any branch is not
    a literal (`"a" if c else "b"` is fully literal, `"a" if c else name` is not)."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value}
    if isinstance(node, ast.IfExp):
        body = _literal_strings(node.body)
        orelse = _literal_strings(node.orelse)
        if body is not None and orelse is not None:
            return body | orelse
    return None


def _helper_calls_in_source(source: str) -> tuple[set[str], list[int]]:
    """Keys handed to `raise_set_partner_unreported`, and the lines of calls whose
    key the walk cannot read.

    The helper builds the HomeAssistantError itself, so the walk over
    HomeAssistantError calls sees its parameter, not the key the caller passes.
    The key can come as the second positional argument or as `translation_key=`.
    """
    keys: set[str] = set()
    nonliteral: list[int] = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        if _call_name(node) != "raise_set_partner_unreported":
            continue
        expr = node.args[1] if len(node.args) >= 2 else None
        for kw in node.keywords:
            if kw.arg == "translation_key":
                expr = kw.value
        literal = _literal_strings(expr) if expr is not None else None
        if literal is None:
            nonliteral.append(node.lineno)
        else:
            keys |= literal
    return keys, nonliteral


def _helper_translation_keys_in(path: Path) -> set[str]:
    return _helper_calls_in_source(path.read_text())[0]


def _exception_calls_in_source(source: str) -> tuple[set[str], list[int]]:
    """Return literal translation keys and untranslated HA exception call lines."""
    tree = ast.parse(source)
    keys: set[str] = set()
    untranslated_lines: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
        if name not in TRANSLATED_EXCEPTION_CLASSES:
            continue
        tk_kw = next((kw for kw in node.keywords if kw.arg == "translation_key"), None)
        if node.args or tk_kw is None:
            untranslated_lines.append(node.lineno)
            continue
        literal = _literal_strings(tk_kw.value)
        if literal:
            keys |= literal
    return keys, untranslated_lines


def _raised_translation_keys_in(path: Path) -> set[str]:
    return _exception_calls_in_source(path.read_text())[0]


class TestExceptionTranslations:
    """A raised error the user cannot read is as silent as no error at all."""

    def test_the_gate_reads_all_raising_files(self):
        """Positive control: a file or exception class the walker misses would
        drop its keys from the message check silently."""
        assert "set_value_rejected" in _raised_translation_keys_in(ENTITY_PATH)
        assert "invalid_select_option" in _raised_translation_keys_in(SELECT_PATH)
        assert {
            "local_entry_needs_single_device",
            "local_shared_modbus_conflict",
        } <= _raised_translation_keys_in(INIT_PATH)
        assert {
            "charging_history_load_failed",
            "charging_history_save_failed",
        } <= _raised_translation_keys_in(CHARGING_HISTORY_PATH)
        assert "cloud_not_reachable" in _raised_translation_keys_in(SETUP_PATH)
        assert {
            "local_heartbeat_not_acknowledged",
            "local_register_write_failed",
            "local_register_unusable_readback",
            "local_register_mismatch",
            "local_device_not_reachable",
            "battery_setpoint_out_of_range",
        } <= _raised_translation_keys_in(LOCAL_MODBUS_PATH)
        wallbox_keys = _raised_translation_keys_in(SET_COMMANDS_PATH)
        assert {
            "powerpulse_action_in_progress",
            "powerpulse_action_not_confirmed",
            "powerpulse_action_not_delivered",
            "powerpulse_action_state",
            "powerpulse_descriptor_missing",
            "powerpulse_own_channel_offline",
            "powerpulse_sibling_missing",
            "powerpulse_sibling_offline",
            "powerpulse_max_current_range",
            "powerpulse_charge_mode_unknown",
            "powerglow_target_power_range",
            "powerglow_target_temp_range",
        } <= wallbox_keys

    def test_every_ha_exception_call_is_translated(self):
        """Every HA exception call uses translation_key= and no positional text."""
        untranslated: dict[str, list[int]] = {}
        for path in _integration_sources():
            _, bad = _exception_calls_in_source(path.read_text())
            if bad:
                untranslated[path.name] = bad
        assert not untranslated, (
            f"Untranslated HA exception calls (positional arg or missing "
            f"translation_key): {untranslated}"
        )

    def test_exception_call_gate_catches_plain_text_and_missing_key(self):
        """Negative control: plain-text and missing-key exception calls must fail."""
        keys, untranslated = _exception_calls_in_source(
            "HomeAssistantError('plain text')\n"
            "ServiceValidationError('raw', translation_domain=DOMAIN,\n"
            "    translation_key='x')\n"
            "UpdateFailed('raw error')\n"
            "ConfigEntryError()\n"
            "ServiceValidationError(\n"
            "    translation_domain=DOMAIN, translation_key='a' if x else 'b'\n"
            ")\n"
        )
        assert untranslated == [1, 2, 4, 5]
        assert keys == {"a", "b"}

    def test_the_gate_reads_keys_passed_through_the_partner_helper(self):
        """Positive control: the two keys #631 added reach the helper as a
        parameter, so only the call-site walk can see them."""
        assert {
            "set_command_surplus_unreported",
            "set_command_backup_unreported",
        } <= _raised_translation_keys()

    def test_the_partner_helper_is_only_called_with_a_literal_key(self):
        """A key held in a variable is invisible to the message check above."""
        nonliteral = {
            path.name: lines
            for path in _integration_sources()
            if (lines := _helper_calls_in_source(path.read_text())[1])
        }
        assert not nonliteral, (
            f"raise_set_partner_unreported called with a non-literal key: {nonliteral}"
        )

    def test_the_literal_key_check_flags_a_variable_and_reads_both_forms(self):
        """Negative control: the check above must be able to fail."""
        keys, nonliteral = _helper_calls_in_source(
            "raise_set_partner_unreported(entity_id, key)\n"
            "raise_set_partner_unreported(entity_id, 'a' if c else other)\n"
            "raise_set_partner_unreported(entity_id, translation_key=key)\n"
            "raise_set_partner_unreported(entity_id)\n"
        )
        assert nonliteral == [1, 2, 3, 4]
        assert keys == set()
        keys, nonliteral = _helper_calls_in_source(
            "raise_set_partner_unreported(e, 'a')\n"
            "raise_set_partner_unreported(e, translation_key='b')\n"
            "raise_set_partner_unreported(e, 'c' if x else 'd')\n"
        )
        assert nonliteral == []
        assert keys == {"a", "b", "c", "d"}

    def test_every_raised_key_has_a_message(self):
        keys = _raised_translation_keys()
        assert keys, "No HomeAssistantError translation keys found"

        for path in ALL_PATHS:
            exceptions = json.loads(path.read_text()).get("exceptions", {})
            missing = keys - set(exceptions)
            assert not missing, f"{path.name} is missing exception messages: {missing}"
            for key in keys:
                assert exceptions[key].get("message"), (
                    f"{path.name}: exception '{key}' has no message"
                )

    def test_exception_placeholders_match_across_languages(self):
        placeholder_re = re.compile(r"\{(\w+)\}")
        per_lang: dict[str, dict[str, set[str]]] = {}
        for lang, path in TRANSLATION_FILES.items():
            exceptions = json.loads(path.read_text()).get("exceptions", {})
            per_lang[lang] = {
                key: set(placeholder_re.findall(content["message"]))
                for key, content in exceptions.items()
            }

        for lang in LANGS[1:]:
            for key, en_placeholders in per_lang["en"].items():
                assert per_lang[lang].get(key) == en_placeholders, (
                    f"Exception '{key}' placeholders differ: "
                    f"en={en_placeholders}, {lang}={per_lang[lang].get(key)}"
                )


# ---------------------------------------------------------------------------
# Abort reasons and form errors: every literal one the flows raise has a text
# ---------------------------------------------------------------------------

ABORTING_CALLS = {"async_abort", "async_update_reload_and_abort", "update_and_reload"}


def _call_name(node: ast.Call) -> str:
    func = node.func
    return func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")


def _strings_in(node: ast.expr) -> set[str]:
    """Every string literal inside an expression (covers `a if c else b`)."""
    return {
        n.value
        for n in ast.walk(node)
        if isinstance(n, ast.Constant) and isinstance(n.value, str)
    }


def _flow_reasons_in(source: str) -> dict[str, set[str]]:
    """Literal abort reasons and error keys one flow module can hand out.

    Errors come from `errors[...] = "key"`, from `LocalDeviceError("key")`
    (the local read raises its key) and from the strings a `*_error` helper
    returns. A key held in a variable is out of reach, which is why the
    positive control below names the ones that must be found.
    """
    aborts: set[str] = set()
    errors: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call):
            name = _call_name(node)
            if name in ABORTING_CALLS:
                for kw in node.keywords:
                    if kw.arg == "reason":
                        aborts |= _strings_in(kw.value)
            elif name == "LocalDeviceError" and node.args:
                errors |= _strings_in(node.args[0])
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if (
                    isinstance(target, ast.Subscript)
                    and isinstance(target.value, ast.Name)
                    and target.value.id == "errors"
                ):
                    errors |= _strings_in(node.value)
        elif isinstance(node, ast.FunctionDef) and node.name.endswith("_error"):
            for sub in ast.walk(node):
                if isinstance(sub, ast.Return) and sub.value is not None:
                    errors |= _strings_in(sub.value)
    return {"abort": aborts, "error": errors}


def _flow_reasons() -> dict[tuple[str, str], set[str]]:
    """`(scope, kind) -> reasons`; the options flow lives in one module."""
    found: dict[tuple[str, str], set[str]] = {
        (scope, kind): set()
        for scope in ("config", "options")
        for kind in ("abort", "error")
    }
    for path in CONFIG_FLOW_PATHS:
        scope = "options" if path.name == "config_flow_options.py" else "config"
        for kind, reasons in _flow_reasons_in(path.read_text()).items():
            found[(scope, kind)] |= reasons
    return found


def _reasons_without_text(
    reasons: dict[tuple[str, str], set[str]], translations: dict
) -> list[str]:
    """`scope.kind.reason` for every reason with no non-empty text."""
    missing = []
    for (scope, kind), names in sorted(reasons.items()):
        texts = translations.get(scope, {}).get(kind, {})
        missing += [
            f"{scope}.{kind}.{name}"
            for name in sorted(names)
            if not isinstance(texts.get(name), str) or not texts[name]
        ]
    return missing


class TestFlowReasonsHaveText:
    """A reason the user cannot read is as silent as no reason at all.

    The step gates above only look at forms; an abort reason is never a form
    field, and one nested under `error` instead of `abort` rendered as an
    empty dialog while every other gate stayed green.
    """

    def test_the_collector_finds_the_reasons_it_must(self):
        """Positive control: an empty set would make the check vacuous."""
        found = _flow_reasons()
        assert "local_use_reconfigure" in found[("options", "abort")]
        assert {"mode_switched", "local_updated", "already_configured"} <= found[
            ("config", "abort")
        ]
        assert {
            "device_in_other_entry",
            "invalid_host",
            "serial_mismatch",
            "cannot_connect",
            "device_not_on_account",
        } <= found[("config", "error")]
        assert "device_in_other_entry" in found[("options", "error")]

    def test_a_reason_without_text_is_reported(self):
        """Negative control: the check can fail, and names what is missing."""
        tree = {
            "config": {"abort": {"present": "text", "blank": ""}, "error": {}},
            "options": {"error": {"present": "text"}, "abort": {}},
        }
        reasons = {
            ("config", "abort"): {"present", "blank", "absent"},
            ("options", "abort"): {"present"},  # sits under error, not abort
            ("options", "error"): {"present"},
        }
        assert _reasons_without_text(reasons, tree) == [
            "config.abort.absent",
            "config.abort.blank",
            "options.abort.present",
        ]

    @pytest.mark.parametrize(
        "path", [STRINGS_PATH, EN_PATH, DE_PATH], ids=["strings", "en", "de"]
    )
    def test_every_reason_the_flows_raise_has_text(self, path: Path):
        missing = _reasons_without_text(_flow_reasons(), _load_translations(path))
        assert not missing, f"{path.name} has no text for: {missing}"


# ---------------------------------------------------------------------------
# Device picker: the marker and the text that explains it
# ---------------------------------------------------------------------------


class TestDevicePickerExplanation:
    """The device picker has to explain itself in both flows.

    #296: the marker on an unsupported device shipped with an explanation
    that only the initial setup step carried. A user reconfiguring an
    existing entry - which is the route the reporter took - saw the marker
    and no text saying what selecting a device is for, so the label read as
    a warning against a checkbox that was ticked anyway.
    """

    MARKER = "not supported yet"

    # The two facts the reporter needed and could not infer from the marker:
    # what an unsupported device costs him, and what he can do about it.
    # Asserting only that the text mentions the marker passes on a stub that
    # repeats the marker and explains nothing.
    CONSEQUENCE = {
        "en": "diagnostic sensors",
        "de": "Diagnose-Sensoren",
        "fr": "capteurs de diagnostic",
        "it": "sensori diagnostici",
        "nl": "diagnostische sensoren",
        "pl": "czujniki diagnostyczne",
    }
    REMEDY = {
        "en": "diagnostics download",
        "de": "Diagnose-Download",
        "fr": "téléchargement des diagnostics",
        "it": "download della diagnostica",
        "nl": "download van diagnostische gegevens",
        "pl": "plik diagnostyki",
    }
    # The word each language uses for the raw data recording, so the test can
    # tell the account rendering (which names it) from the developer-keys one.
    RECORDING = {
        "en": "recording",
        "de": "Aufzeichnung",
        "fr": "enregistrement",
        "it": "registrazione",
        "nl": "opname",
        "pl": "nagrywanie",
    }

    @staticmethod
    def _lang(path: Path) -> str:
        return _lang_of(path)

    @classmethod
    def _assert_explains(cls, path: Path, text: str) -> None:
        """The text has to carry the marker, its cost and the way out."""
        lang = cls._lang(path)
        assert cls.MARKER in text, (
            f"{path.name}: text does not mention the '{cls.MARKER}' marker it explains"
        )
        assert cls.CONSEQUENCE[lang] in text, (
            f"{path.name}: text names the marker without saying what an "
            f"unsupported device produces instead"
        )
        assert cls.REMEDY[lang] in text, (
            f"{path.name}: text names the problem without saying what the "
            f"owner can do about it"
        )

    @pytest.mark.parametrize("path", ALL_PATHS, ids=lambda p: p.name)
    def test_config_devices_step_explains_the_marker(self, path: Path) -> None:
        """The fresh-setup picker explains what the marker costs."""
        step = _get_config_steps(_load_translations(path)).get("devices", {})
        text = step.get("description", "")
        assert text, f"{path.name}: config step 'devices' has no description"
        self._assert_explains(path, text)

    @pytest.mark.parametrize("path", ALL_PATHS, ids=lambda p: p.name)
    def test_options_init_explains_the_marker(self, path: Path) -> None:
        """The options picker explains it too, not only the fresh setup."""
        step = _get_options_steps(_load_translations(path)).get("init", {})
        text = step.get("data_description", {}).get("devices", "")
        assert text, (
            f"{path.name}: options step 'init' has no help text for the "
            f"device selector, so a user reconfiguring an entry sees the "
            f"marker with nothing explaining it (#296)"
        )
        self._assert_explains(path, text)

    @pytest.mark.parametrize("path", ALL_PATHS, ids=lambda p: p.name)
    def test_both_sign_in_methods_get_their_own_step(self, path: Path) -> None:
        """One form, two translation keys, and both must stay complete.

        The tail of this help text is an instruction only one sign-in method
        can act on, so the flow renders the form under `init` or `init_app`
        and each carries its own wording. A file that lost one of them, or
        let them drift apart in everything except the sentence that differs,
        would send half the users the other half's instruction (#296).
        """
        steps = _get_options_steps(_load_translations(path))
        assert "init_app" in steps, (
            f"{path.name}: no account sign-in rendering of the options step"
        )

        plain, app = steps["init"], steps["init_app"]
        assert set(plain) == set(app), (
            f"{path.name}: the two renderings carry different keys, "
            f"{sorted(set(plain) ^ set(app))}"
        )
        assert plain["title"] == app["title"]
        assert plain["data"] == app["data"]

        plain_help = plain["data_description"]["devices"]
        app_help = app["data_description"]["devices"]
        assert plain_help != app_help, (
            f"{path.name}: both renderings give the same help text, which is "
            f"the split not having happened"
        )
        # Everything except the closing instruction is shared, so a rewrite
        # of one cannot quietly drop the explanation from the other.
        shared = plain_help[: plain_help.rindex(".", 0, len(plain_help) - 200) + 1]
        assert app_help.startswith(shared[:80])

    @pytest.mark.parametrize("path", ALL_PATHS, ids=lambda p: p.name)
    def test_only_the_account_rendering_mentions_the_recording(
        self, path: Path
    ) -> None:
        """The one sentence the reporter could not act on.

        He ran developer keys and was told to switch on a recording his
        dialog never shows. The instruction belongs to the account
        rendering alone, in every language.
        """
        phrase = self.RECORDING[self._lang(path)]
        steps = _get_options_steps(_load_translations(path))

        app_help = steps["init_app"]["data_description"]["devices"]
        plain_help = steps["init"]["data_description"]["devices"]

        assert phrase in app_help, (
            f"{path.name}: the account rendering no longer says what to switch on"
        )
        assert phrase not in plain_help, (
            f"{path.name}: the developer-keys rendering mentions the "
            f"recording, and that mode has no such switch in its dialog "
            f"(#296)"
        )

    @pytest.mark.parametrize("path", ALL_PATHS, ids=lambda p: p.name)
    def test_the_setup_step_is_split_the_same_way(self, path: Path) -> None:
        """The picker is reached from setup too, and was equally mode-blind."""
        steps = _get_config_steps(_load_translations(path))
        assert "devices_app" in steps
        assert steps["devices"]["description"] != steps["devices_app"]["description"]

    @pytest.mark.parametrize("path", ALL_PATHS, ids=lambda p: p.name)
    def test_no_translation_uses_syntax_home_assistant_cannot_parse(
        self, path: Path
    ) -> None:
        """Every string passes `string.Formatter`, because HA parses it.

        `homeassistant/helpers/translation.py` runs each localized string
        through `string.Formatter().parse()` and logs an error it cannot
        recover from when that raises. An ICU `select` is the obvious way to
        vary text by mode and is exactly what this rejects: it shipped to a
        Docker run on 2026-08-26 and produced two parse errors before any
        user saw it.
        """
        import string as _string

        failures = []

        def walk(node: object, path_parts: tuple[str, ...] = ()) -> None:
            if isinstance(node, dict):
                for key, value in node.items():
                    walk(value, path_parts + (key,))
            elif isinstance(node, str):
                try:
                    list(_string.Formatter().parse(node))
                except ValueError:
                    failures.append(".".join(path_parts))

        walk(_load_translations(path))

        assert not failures, f"{path.name}: Home Assistant cannot parse {failures}"

    def test_strings_and_en_are_the_same_text(self) -> None:
        """`strings.json` and `en.json` are one language, so they must agree.

        The three-way parametrisation above reads like a source-to-shipped
        symmetry check and is three independent substring checks: giving
        `en.json` entirely different wording, marker intact, left the whole
        suite green. `strings.json` is the file a reviewer reads and
        `en.json` is the file Home Assistant renders, so any divergence
        between them is a mistake rather than a translation.

        The whole document is compared, not only the flow steps. Until
        2026-09-11 this test read the `config` and `options` steps alone,
        and the `entity` section had drifted by 114 keys underneath it:
        108 entity names and states that existed only in `en.json`, and
        six states for the three connectivity sensors that `strings.json`
        still spelled `not_detected` / `ok` while the definitions and the
        rendered file said `disconnected` / `connected`.
        """
        strings = _load_translations(STRINGS_PATH)
        english = _load_translations(EN_PATH)
        assert set(strings) == set(english), (
            f"strings.json sections {sorted(strings)} and "
            f"en.json sections {sorted(english)} differ"
        )
        for section in sorted(strings):
            only_strings = (
                _flatten(strings[section]).items() - _flatten(english[section]).items()
            )
            only_english = (
                _flatten(english[section]).items() - _flatten(strings[section]).items()
            )
            assert not only_strings and not only_english, (
                f"strings.json and en.json disagree in '{section}'; the rendered "
                f"text is en.json, so the difference ships. "
                f"Only in strings.json: {sorted(only_strings)[:5]}, "
                f"only in en.json: {sorted(only_english)[:5]}"
            )

    @pytest.mark.parametrize("lang", LANGS[1:])
    def test_the_language_is_actually_translated(self, lang: str) -> None:
        """The help texts are in their language, not the English left in place.

        One English fragment is deliberate: the marker itself is built as a
        hardcoded English literal in `unsupported_suffix()` and never passes
        through the translation layer, so quoting it untranslated is what a
        German user actually sees. That is a phrase, not the whole text.
        """
        english = _load_translations(EN_PATH)
        german = _load_translations(TRANSLATION_FILES[lang])
        pairs = (
            (
                "config devices description",
                _get_config_steps(english)["devices"]["description"],
                _get_config_steps(german)["devices"]["description"],
            ),
            (
                "options devices help",
                _get_options_steps(english)["init"]["data_description"]["devices"],
                _get_options_steps(german)["init"]["data_description"]["devices"],
            ),
        )
        for label, en_text, de_text in pairs:
            assert en_text != de_text, (
                f"{label}: {lang}.json still carries the English text"
            )

    def test_marker_names_the_consequence(self) -> None:
        """The marker says what it costs, not only that something is off.

        "Not supported" is a status. The reporter who asked for the marker
        could not infer from it that the device would expose nothing, which
        is the fact he needed (#296).
        """
        from custom_components.ecoflow_energy.config_flow_setup import (
            unsupported_suffix,
        )
        from custom_components.ecoflow_energy.const import DEVICE_TYPE_UNKNOWN

        marker = unsupported_suffix(DEVICE_TYPE_UNKNOWN)
        assert self.MARKER in marker
        assert "no data" in marker, (
            f"marker {marker!r} states the status without its consequence"
        )


class TestWallboxChargingStatusLabels:
    """#590: the three plug-related states read as the app words them."""

    EXPECTED_EN = {
        "available": "Unplugged",
        "preparing": "Vehicle connected",
        "finishing": "Charging session ended",
    }

    @staticmethod
    def _states(path: Path) -> dict[str, str]:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data["entity"]["sensor"]["ev_charge_status"]["state"]

    def test_english_labels(self):
        for path in (STRINGS_PATH, EN_PATH):
            states = self._states(path)
            for key, label in self.EXPECTED_EN.items():
                assert states[key] == label, (path.name, key)

    def test_german_labels(self):
        states = self._states(DE_PATH)
        assert states["available"] == "Nicht angeschlossen"
        assert states["preparing"] == "Fahrzeug angeschlossen"
        assert states["finishing"] == "Ladevorgang beendet"

    EXPECTED_OTHER = {
        "fr": ("Non branché", "Véhicule branché", "Session de charge terminée"),
        "it": ("Non collegato", "Veicolo collegato", "Sessione di ricarica terminata"),
        "nl": ("Niet aangesloten", "Voertuig aangesloten", "Laadsessie beëindigd"),
        "pl": ("Nie podłączono", "Pojazd podłączony", "Sesja ładowania zakończona"),
    }

    def test_other_languages_carry_their_own_words(self):
        """An English leftover or an empty string would pass the old-word check."""
        for lang, labels in self.EXPECTED_OTHER.items():
            states = self._states(TRANSLATIONS_DIR / f"{lang}.json")
            assert (
                states["available"],
                states["preparing"],
                states["finishing"],
            ) == labels, lang

    def test_every_language_changed_the_three_labels(self):
        """Negative control for the two tests above: no language keeps the old word."""
        old = {
            "Available",
            "Preparing",
            "Finishing",
            "Bereit",
            "Vorbereitung",
            "Beendet",
            "Disponibile",
            "Disponible",
            "Préparation",
            "Finalisation",
            "In preparazione",
            "In completamento",
            "Beschikbaar",
            "Voorbereiden",
            "Afronden",
            "Dostępny",
            "Przygotowywanie",
            "Kończenie",
        }
        for path in ALL_PATHS:
            states = self._states(path)
            for key in self.EXPECTED_EN:
                assert states[key] not in old, (path.name, key)

    def test_refusal_message_carries_no_raw_status(self):
        for path in ALL_PATHS:
            data = json.loads(path.read_text(encoding="utf-8"))
            message = data["exceptions"]["powerpulse_action_state"]["message"]
            assert "{" not in message, (path.name, message)


class TestIssueTranslations:
    """Every repair issue key exists across all languages with matching placeholders."""

    SIMPLE_ISSUE_KEYS = (
        "local_device_not_answering",
        "device_requires_standard_mode",
        "device_requires_enhanced_mode",
    )
    FIX_FLOW_ISSUE_KEYS = ("local_counter_held",)
    ALL_ISSUE_KEYS = SIMPLE_ISSUE_KEYS + FIX_FLOW_ISSUE_KEYS

    @staticmethod
    def _issue_texts(issues: dict[str, Any], key: str) -> dict[str, str]:
        entry = issues[key]
        if key in TestIssueTranslations.FIX_FLOW_ISSUE_KEYS:
            confirm = entry["fix_flow"]["step"]["confirm"]
            return {
                "title": entry["title"],
                "confirm.title": confirm["title"],
                "confirm.description": confirm["description"],
            }
        return {
            "title": entry["title"],
            "description": entry["description"],
        }

    @pytest.mark.parametrize("path", ALL_PATHS, ids=lambda p: p.name)
    def test_all_issue_keys_present_and_non_empty(self, path: Path) -> None:
        issues = _load_translations(path).get("issues", {})
        missing = set(self.ALL_ISSUE_KEYS) - set(issues)
        assert not missing, f"{path.name} is missing repair issues: {sorted(missing)}"

        for key in self.ALL_ISSUE_KEYS:
            texts = self._issue_texts(issues, key)
            for field, text in texts.items():
                assert isinstance(text, str) and text.strip(), (
                    f"{path.name}: issues.{key}.{field} is empty"
                )
                assert "\u2014" not in text, (
                    f"{path.name}: issues.{key}.{field} contains an em-dash"
                )

    def test_issue_placeholders_match_english(self) -> None:
        en_issues = _load_translations(EN_PATH)["issues"]
        expected = {
            key: {
                field: _find_placeholders_in_text(text)
                for field, text in self._issue_texts(en_issues, key).items()
            }
            for key in self.ALL_ISSUE_KEYS
        }
        assert expected["device_requires_standard_mode"] == {
            "title": {"device"},
            "description": {"device"},
        }
        assert expected["device_requires_enhanced_mode"] == {
            "title": {"device"},
            "description": {"device"},
        }

        for path in ALL_PATHS:
            issues = _load_translations(path)["issues"]
            for key in self.ALL_ISSUE_KEYS:
                actual = {
                    field: _find_placeholders_in_text(text)
                    for field, text in self._issue_texts(issues, key).items()
                }
                assert actual == expected[key], (
                    f"{path.name}: issues.{key} placeholders {actual} "
                    f"differ from en.json {expected[key]}"
                )

    @pytest.mark.parametrize("lang", LANGS[1:])
    def test_non_english_issue_translations_differ_from_english(
        self, lang: str
    ) -> None:
        en_issues = _load_translations(EN_PATH)["issues"]
        lang_issues = _load_translations(TRANSLATION_FILES[lang])["issues"]
        for key in self.ALL_ISSUE_KEYS:
            en_texts = self._issue_texts(en_issues, key)
            lang_texts = self._issue_texts(lang_issues, key)
            for field, en_text in en_texts.items():
                assert lang_texts[field] != en_text, (
                    f"{lang}.json: issues.{key}.{field} still carries English text"
                )


def _climate_preset_modes() -> set[str]:
    """Read PRESET_MODES literal from climate.py without importing HA."""
    tree = ast.parse(CLIMATE_PATH.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if (
                    isinstance(target, ast.Name)
                    and target.id == "PRESET_MODES"
                    and isinstance(node.value, (ast.List, ast.Tuple))
                ):
                    return {
                        elt.value
                        for elt in node.value.elts
                        if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                    }
    raise AssertionError("PRESET_MODES not found in climate.py")


class TestClimateAndSelectorTranslations:
    """WAVE 3 climate preset labels, mode selector options, and field help texts."""

    @pytest.mark.parametrize("path", ALL_PATHS, ids=lambda p: p.name)
    def test_wave3_climate_presets_match_and_omit_name(self, path: Path) -> None:
        data = _load_translations(path)
        wave3 = data["entity"]["climate"]["wave3"]
        # ADR-021 D-C2: EcoFlowWave3Climate keeps _attr_name = None so HA uses
        # the device name; a "name" entry here must stay absent.
        assert "name" not in wave3
        presets = wave3["state_attributes"]["preset_mode"]["state"]
        assert set(presets) == _climate_preset_modes()
        submode_states = data["entity"]["select"]["operating_submode"]["state"]
        assert presets == submode_states
        for val in presets.values():
            assert isinstance(val, str) and val.strip()
            assert "\u2014" not in val

    @pytest.mark.parametrize("path", ALL_PATHS, ids=lambda p: p.name)
    def test_connection_mode_selector_options(self, path: Path) -> None:
        data = _load_translations(path)
        options = data["selector"]["connection_mode"]["options"]
        assert set(options) == {"standard", "enhanced", "local"}
        for val in options.values():
            assert isinstance(val, str) and val.strip()
            assert "\u2014" not in val

    @pytest.mark.parametrize("path", ALL_PATHS, ids=lambda p: p.name)
    def test_all_flow_steps_have_matching_data_descriptions(self, path: Path) -> None:
        data = _load_translations(path)
        for section in ("config", "options"):
            for step_id, step in data[section]["step"].items():
                fields = step.get("data")
                if not fields:
                    continue
                descriptions = step.get("data_description", {})
                assert set(descriptions) == set(fields), (
                    f"{path.name}: {section}.step.{step_id} data_description keys "
                    f"{set(descriptions)} != data keys {set(fields)}"
                )
                for field_key, text in descriptions.items():
                    assert isinstance(text, str) and text.strip(), (
                        f"{path.name}: {section}.step.{step_id}"
                        f".data_description.{field_key} empty"
                    )
                    assert "\u2014" not in text

    def test_german_flow_steps_use_informal_du_register(self) -> None:
        de_steps = _load_translations(DE_PATH)["config"]["step"]
        for step_id in (
            "reauth_confirm",
            "reauth_enhanced",
            "reconfigure_confirm",
            "reconfigure_enhanced",
        ):
            desc = de_steps[step_id]["description"]
            assert "Geben Sie" not in desc
            assert "Ihre " not in desc
            assert "Ihren " not in desc
