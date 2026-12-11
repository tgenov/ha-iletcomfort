"""UI text: Home Assistant reads translations/en.json, not strings.json."""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[1] / "custom_components" / "iletcomfort"
STRINGS = PACKAGE / "strings.json"
EN = PACKAGE / "translations" / "en.json"


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def test_english_translation_matches_strings_json() -> None:
    """strings.json is the source; translations/en.json is what HA loads.

    After you edit strings.json, copy it to translations/en.json.
    """
    assert _load(EN) == _load(STRINGS), (
        "translations/en.json differs from strings.json; copy strings.json to "
        "translations/en.json"
    )


def test_no_core_only_key_references() -> None:
    """``[%key:…%]`` references are resolved only by HA core tooling."""
    assert "[%key:" not in EN.read_text(encoding="utf-8")


def _const_value(name: str) -> str:
    """Resolve a constant name from const.py or homeassistant.const."""
    from homeassistant import const as ha_const

    const_text = (PACKAGE / "const.py").read_text(encoding="utf-8")
    match = re.search(rf'^{name}\s*=\s*"([^"]*)"', const_text, flags=re.M)
    if match:
        return match.group(1)
    if hasattr(ha_const, name):
        return str(getattr(ha_const, name))
    raise AssertionError(f"unknown constant {name}")


def _all_text(node: object) -> list[str]:
    if isinstance(node, dict):
        return [t for value in node.values() for t in _all_text(value)]
    return [node] if isinstance(node, str) else []


def test_form_fields_have_labels_and_descriptions_are_real_fields() -> None:
    en = _load(EN)
    flow = (PACKAGE / "config_flow.py").read_text(encoding="utf-8")
    fields = {
        _const_value(name)
        for name in re.findall(r"vol\.(?:Required|Optional)\(\s*(\w+)", flow)
    }
    steps = list(en["config"]["step"].values()) + list(en["options"]["step"].values())
    labels = {key for step in steps for key in step.get("data", {})}
    described = {key for step in steps for key in step.get("data_description", {})}

    assert fields, "no form fields found in config_flow.py"
    assert fields <= labels, f"fields without a label: {sorted(fields - labels)}"
    assert labels <= fields, f"labels for unknown fields: {sorted(labels - fields)}"
    assert described <= fields, f"descriptions for unknown fields: {sorted(described - fields)}"


def test_selector_options_match_the_code() -> None:
    en = _load(EN)
    flow = (PACKAGE / "config_flow.py").read_text(encoding="utf-8")
    blocks = re.findall(
        r"SelectSelectorConfig\((.*?)translation_key=\"(\w+)\"", flow, flags=re.S
    )
    assert blocks, "no translated selectors found in config_flow.py"
    for body, key in blocks:
        names = re.findall(r"options=\[(.*?)\]", body, flags=re.S)
        assert names, f"selector {key}: options list not found"
        values = {_const_value(n) for n in re.findall(r"\w+", names[0])}
        assert set(en["selector"][key]["options"]) == values, key


def test_placeholders_match_the_code() -> None:
    en = _load(EN)
    code = "".join(p.read_text(encoding="utf-8") for p in PACKAGE.glob("*.py"))
    provided = set(
        re.findall(
            r"\"(\w+)\"\s*:",
            "".join(
                re.findall(
                    r"(?:translation|description)_placeholders=\{(.*?)\}", code, flags=re.S
                )
            ),
        )
    )
    used = {m for text in _all_text(en) for m in re.findall(r"\{(\w+)\}", text)}
    assert used <= provided, f"placeholders without a value: {sorted(used - provided)}"
    for issue, issue_text in en["issues"].items():
        issue_used = set(re.findall(r"\{(\w+)\}", " ".join(_all_text(issue_text))))
        assert issue_used <= provided, issue


def test_keys_used_in_code_have_text() -> None:
    en = _load(EN)
    flow = (PACKAGE / "config_flow.py").read_text(encoding="utf-8")
    coordinator = (PACKAGE / "coordinator.py").read_text(encoding="utf-8")

    for error in set(re.findall(r'errors\["base"\] = "(\w+)"', flow)):
        assert error in en["config"]["error"], error
    for step in set(re.findall(r'step_id="(\w+)"', flow)):
        assert step in en["config"]["step"] or step in en["options"]["step"], step
    for selector in set(re.findall(r'translation_key="(\w+)"', flow)):
        assert selector in en["selector"], selector
    for issue in set(re.findall(r'ir\.async_create_issue\([^)]*translation_key="(\w+)"', coordinator, flags=re.S)):
        assert issue in en["issues"], issue
    for reason in set(re.findall(r'async_abort\(\s*reason="(\w+)"', flow)):
        assert reason in en["config"]["abort"], reason
    if "_abort_if_unique_id_configured" in flow:
        assert "already_configured" in en["config"]["abort"]
    if "_abort_if_unique_id_mismatch" in flow:
        assert "unique_id_mismatch" in en["config"]["abort"]
    if "async_step_reauth" in flow:
        assert "reauth_successful" in en["config"]["abort"]
    if "async_step_reconfigure" in flow:
        assert "reconfigure_successful" in en["config"]["abort"]
    if "async_set_unique_id" in flow:
        # Older HA raises this implicitly under the integration's domain.
        assert "already_in_progress" in en["config"]["abort"]


def test_energy_history_keys_have_text() -> None:
    """Repair issues, exception keys and services have matching translation text."""
    en = _load(EN)
    sync = (PACKAGE / "energy_sync.py").read_text(encoding="utf-8")
    policy = (PACKAGE / "energy_policy.py").read_text(encoding="utf-8")

    for name in ("REPAIR_SIGNATURE", "REPAIR_REGION"):
        match = re.search(rf'^{name}: Final = "(\w+)"', policy, flags=re.M)
        assert match, name
        assert match.group(1) in en["issues"], name

    all_exception_keys = set(re.findall(r'_refuse\("(\w+)"\)', sync))
    translated_exc_names = {
        "HomeAssistantError",
        "ServiceValidationError",
        "ConfigEntryAuthFailed",
        "ConfigEntryNotReady",
    }
    untranslated: list[str] = []
    for path in sorted(PACKAGE.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Raise) or not isinstance(node.exc, ast.Call):
                continue
            func = node.exc.func
            name = func.id if isinstance(func, ast.Name) else None
            if name not in translated_exc_names:
                continue
            kw = {k.arg: k.value for k in node.exc.keywords if k.arg is not None}
            key_node = kw.get("translation_key")
            domain_node = kw.get("translation_domain")
            if (
                domain_node is None
                or not isinstance(key_node, ast.Constant)
                or not isinstance(key_node.value, str)
            ):
                untranslated.append(f"{path.name}:{node.lineno} ({name})")
            else:
                all_exception_keys.add(key_node.value)
    assert not untranslated, (
        "All user-facing HA exceptions must set translation_domain and translation_key:\n"
        + "\n".join(untranslated)
    )
    assert all_exception_keys, "no translated exceptions found"
    assert all_exception_keys <= set(en["exceptions"]), sorted(
        all_exception_keys - set(en["exceptions"])
    )
    assert set(en["exceptions"]) <= all_exception_keys, sorted(
        set(en["exceptions"]) - all_exception_keys
    )

    import yaml

    services_data = yaml.safe_load((PACKAGE / "services.yaml").read_text(encoding="utf-8"))
    for service, spec in services_data.items():
        assert service in en["services"], service
        fields = set((spec or {}).get("fields", {}))
        assert set(en["services"][service]["fields"]) == fields


def test_all_entities_use_translation_keys_and_have_text() -> None:
    """Every entity platform uses translation_key (no hardcoded _attr_name) with matching text."""
    en = _load(EN)
    entity_platforms = (
        "binary_sensor",
        "climate",
        "number",
        "select",
        "sensor",
        "switch",
        "water_heater",
    )
    hardcoded_names: list[str] = []
    for platform in entity_platforms:
        path = PACKAGE / f"{platform}.py"
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == "_attr_name":
                        hardcoded_names.append(f"{platform}.py:{node.lineno}")
                    elif isinstance(target, ast.Attribute) and target.attr == "_attr_name":
                        hardcoded_names.append(f"{platform}.py:{node.lineno}")
            elif isinstance(node, ast.Call):
                for kw in node.keywords:
                    if kw.arg == "name" and isinstance(kw.value, ast.Constant):
                        hardcoded_names.append(f"{platform}.py:{node.lineno}")

        # Verify every literal translation_key in the platform exists in translations/en.json.
        platform_keys = set(en.get("entity", {}).get(platform, {}))
        assert platform_keys, f"no entity translations for {platform}"
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if (
                        isinstance(target, ast.Name)
                        and target.id == "_attr_translation_key"
                        and isinstance(node.value, ast.Constant)
                        and isinstance(node.value.value, str)
                    ):
                        assert node.value.value in platform_keys, (
                            f"{platform}.py: missing translation key {node.value.value!r}"
                        )
            elif isinstance(node, ast.Call):
                func_name = node.func.id if isinstance(node.func, ast.Name) else None
                if func_name in {
                    "HomeAssistantError",
                    "ServiceValidationError",
                    "ConfigEntryAuthFailed",
                    "ConfigEntryNotReady",
                }:
                    continue
                for kw in node.keywords:
                    if (
                        kw.arg == "translation_key"
                        and isinstance(kw.value, ast.Constant)
                        and isinstance(kw.value.value, str)
                    ):
                        assert kw.value.value in platform_keys, (
                            f"{platform}.py: missing translation key {kw.value.value!r}"
                        )
        for key, entry in en["entity"][platform].items():
            assert isinstance(entry.get("name"), str) and entry["name"], (
                f"entity.{platform}.{key} missing non-empty name"
            )
    assert not hardcoded_names, (
        "Entities must use translation_key instead of hardcoded _attr_name/name:\n"
        + "\n".join(hardcoded_names)
    )


def _flatten_strings(node: object, prefix: str = "") -> dict[str, str]:
    """Flatten a translation JSON tree into ``dotted.key -> leaf string``."""
    if isinstance(node, dict):
        out: dict[str, str] = {}
        for key, value in node.items():
            assert isinstance(key, str), f"non-string key under {prefix!r}: {key!r}"
            path = f"{prefix}.{key}" if prefix else key
            out.update(_flatten_strings(value, path))
        return out
    assert isinstance(node, str), f"non-string leaf at {prefix!r}: {type(node).__name__}"
    return {prefix: node}


def test_all_locale_translations_are_valid() -> None:
    """Every ``translations/<lang>.json`` must be valid, stale-key-free, and placeholder-safe.

    Partial community translations are allowed (Home Assistant falls back to
    ``en.json`` for omitted keys), so adding a new key to ``strings.json`` does
    not block feature PRs. Every key that *is* present must exist in ``en.json``,
    be a non-empty string, avoid ``[%key:...]`` references, and preserve the exact
    ``{placeholder}`` set from ``en.json``.
    """
    translations_dir = PACKAGE / "translations"
    en_flat = _flatten_strings(_load(EN))
    locale_files = sorted(translations_dir.glob("*.json"))
    assert len(locale_files) >= 1

    for path in locale_files:
        raw = path.read_text(encoding="utf-8")
        assert "[%key:" not in raw, f"{path.name}: contains HA-core-only [%key:...] reference"
        data = json.loads(raw)
        assert isinstance(data, dict), f"{path.name}: top-level JSON must be an object"
        flat = _flatten_strings(data)

        unknown = sorted(set(flat) - set(en_flat))
        assert not unknown, f"{path.name}: unknown/stale keys not in en.json: {unknown}"

        empty = sorted(k for k, v in flat.items() if not v.strip())
        assert not empty, f"{path.name}: empty translation values: {empty}"

        mismatched_placeholders: list[str] = []
        for key, value in flat.items():
            expected_ph = set(re.findall(r"\{(\w+)\}", en_flat[key]))
            actual_ph = set(re.findall(r"\{(\w+)\}", value))
            if actual_ph != expected_ph:
                mismatched_placeholders.append(
                    f"{key}: expected {sorted(expected_ph)}, got {sorted(actual_ph)}"
                )
        assert not mismatched_placeholders, (
            f"{path.name}: placeholder mismatches:\n" + "\n".join(mismatched_placeholders)
        )
