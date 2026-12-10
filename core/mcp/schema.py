"""Provider-compatible normalization for MCP JSON Schema fragments."""

from __future__ import annotations

from typing import Any

from core.unicode_guard import strip_instruction_chars

_SCHEMA_TEXT_KEYS = frozenset({"description", "title"})


def sanitize_schema_text(value: Any) -> Any:
    """Strip invisible instruction carriers from schema descriptions/titles.

    Remote MCP servers control their input schemas, and the schema text reaches
    the model as part of the tool definition. Enum/default values are left
    alone: stripping them would change what the tool accepts, not just what it
    says.
    """
    if isinstance(value, dict):
        return {
            key: (
                strip_instruction_chars(item)[0]
                if key in _SCHEMA_TEXT_KEYS and isinstance(item, str)
                else sanitize_schema_text(item)
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [sanitize_schema_text(item) for item in value]
    return value


def optional_properties_without_description(schema: Any) -> list[str]:
    """Names of non-required properties that carry no description.

    LeaveItOutBench (arXiv:2611.41768): when a stateful tool omits a field, the
    model has to guess whether that means "unchanged" or "reset". A property
    without a description removes even that hint, so surface it for the audit
    path instead of letting it stay invisible.
    """
    if not isinstance(schema, dict):
        return []
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        return []
    required = set(schema.get("required") or ())
    missing: list[str] = []
    for name, spec in properties.items():
        if name in required or not isinstance(spec, dict):
            continue
        if not str(spec.get("description") or "").strip():
            missing.append(name)
    return missing


def normalize_schema_for_openai(schema: Any) -> dict[str, Any]:
    if not isinstance(schema, dict):
        return {"type": "object", "properties": {}}
    normalized = dict(schema)
    raw_type = normalized.get("type")
    if isinstance(raw_type, list):
        non_null = [item for item in raw_type if item != "null"]
        if "null" in raw_type and len(non_null) == 1:
            normalized["type"] = non_null[0]
            normalized["nullable"] = True
    for key in ("oneOf", "anyOf"):
        branch = _nullable_branch(normalized.get(key))
        if branch is not None:
            merged = {name: value for name, value in normalized.items() if name != key}
            merged.update(branch)
            merged["nullable"] = True
            normalized = merged
            break
    properties = normalized.get("properties")
    if isinstance(properties, dict):
        normalized["properties"] = {
            name: normalize_schema_for_openai(value)
            if isinstance(value, dict)
            else value
            for name, value in properties.items()
        }
    if isinstance(normalized.get("items"), dict):
        normalized["items"] = normalize_schema_for_openai(normalized["items"])
    if normalized.get("type") == "object":
        normalized.setdefault("properties", {})
        normalized.setdefault("required", [])
    return normalized


def _nullable_branch(options: Any) -> dict[str, Any] | None:
    if not isinstance(options, list):
        return None
    non_null: list[dict[str, Any]] = []
    saw_null = False
    for option in options:
        if not isinstance(option, dict):
            return None
        if option.get("type") == "null":
            saw_null = True
        else:
            non_null.append(option)
    return non_null[0] if saw_null and len(non_null) == 1 else None


__all__ = ["normalize_schema_for_openai"]
