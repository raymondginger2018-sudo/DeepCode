"""Structured output contracts: typed terminate tool + XML tag fallback.

Borrowed from RoboDuck ``tool_required_agent.py`` / ``xml_agent.py`` and
oss-fuzz-gen ``crash_analyzer.py``:

* the agent's final answer is a ``terminate(**kwargs)`` tool whose argument
  schema is derived from a JSON schema; invalid payloads return field-level
  errors as the tool result instead of crashing the orchestrator;
* when a model has no native tool calling, the same schema is rendered as XML
  tag instructions and validation errors are fed back as a user message.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

_JSON_TYPES: dict[str, tuple[type, ...]] = {
    "object": (dict,),
    "array": (list,),
    "string": (str,),
    "integer": (int,),
    "number": (int, float),
    "boolean": (bool,),
    "null": (type(None),),
}


def validate_payload(payload: Any, schema: dict[str, Any]) -> list[str]:
    """Minimal JSON-schema validation; returns a list of human-readable errors."""

    errors: list[str] = []
    expected = schema.get("type")
    if isinstance(expected, list):
        # JSON-schema union types (["string", "null"]) - any match passes.
        if not any(
            isinstance(payload, _JSON_TYPES.get(t, ()))
            for t in expected
            if isinstance(t, str)
        ):
            errors.append(f"expected one of {expected}, got {type(payload).__name__}")
            return errors
        expected = None
    if expected:
        types = _JSON_TYPES.get(expected, ())
        if expected == "integer" and isinstance(payload, bool):
            errors.append("expected integer, got boolean")
            return errors
        if types and not isinstance(payload, types):
            errors.append(f"expected {expected}, got {type(payload).__name__}")
            return errors
    if "enum" in schema and payload not in schema["enum"]:
        errors.append(f"value {payload!r} not in enum {schema['enum']!r}")
    if isinstance(payload, dict):
        for key in schema.get("required", []):
            if key not in payload:
                errors.append(f"missing required field: {key}")
        props = schema.get("properties", {})
        for key, value in payload.items():
            if key in props:
                for err in validate_payload(value, props[key]):
                    errors.append(f"{key}: {err}")
    if isinstance(payload, list) and "items" in schema:
        for idx, item in enumerate(payload):
            for err in validate_payload(item, schema["items"]):
                errors.append(f"[{idx}]: {err}")
    return errors


@dataclass
class TerminateContract:
    """A synthetic ``terminate`` tool that is the only results channel."""

    schema: dict[str, Any] = field(
        default_factory=lambda: {"type": "object", "properties": {}, "required": []}
    )
    name: str = "terminate"

    def tool_spec(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": "Return the final structured result and finish.",
                "parameters": self.schema,
            },
        }

    def validate(self, args: Any) -> tuple[bool, Any]:
        if args is None:
            args = {}
        if not isinstance(args, dict):
            return False, [f"expected object arguments, got {type(args).__name__}"]
        errors = validate_payload(args, self.schema)
        if errors:
            return False, errors
        return True, args

    def no_tool_message(self) -> str:
        return (
            "You must call a tool. When you are finished, use the "
            f"`{self.name}` tool."
        )

    def feedback(self, errors: list[str] | tuple[str, ...] | str) -> str:
        if isinstance(errors, str):
            errors = [errors]
        return f"{self.name}(...) schema errors: " + "; ".join(errors)


def schema_from_fields(
    fields: dict[str, dict[str, Any]], required: list[str] | tuple[str, ...] = ()
) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": fields,
        "required": list(required),
    }


def parse_xml_tags(text: str, tags: list[str] | tuple[str, ...]) -> dict[str, str]:
    """Extract the last ``<tag>...</tag>`` block for each requested tag."""

    found: dict[str, str] = {}
    for tag in tags:
        matches = re.findall(
            rf"<{re.escape(tag)}>(.*?)</{re.escape(tag)}>", text or "", re.DOTALL
        )
        if matches:
            found[tag] = matches[-1].strip()
    return found


def xml_schema_instructions(schema: dict[str, Any], *, root_tag: str = "result") -> str:
    """Render a simple JSON schema as XML tag instructions for non-tool models."""

    props = schema.get("properties", {})
    required = set(schema.get("required", []))
    lines = [f"Respond with XML tags inside <{root_tag}>...</{root_tag}>:"]
    for name, spec in props.items():
        kind = spec.get("type", "string")
        req = "required" if name in required else "optional"
        lines.append(f"  <{name}> ({kind}, {req})</{name}>")
    return "\n".join(lines)


def validate_xml_response(
    text: str, schema: dict[str, Any], *, root_tag: str = "result"
) -> tuple[bool, Any]:
    """Parse XML-tag reply into a payload and validate against the schema."""

    props = schema.get("properties", {})
    tags = list(props)
    found = parse_xml_tags(text, tags)
    payload: dict[str, Any] = {}
    for name, spec in props.items():
        if name not in found:
            continue
        raw = found[name]
        if spec.get("type") == "integer":
            try:
                payload[name] = int(raw)
            except ValueError:
                payload[name] = raw
        elif spec.get("type") == "boolean":
            payload[name] = raw.strip().lower() in {"true", "yes", "1"}
        else:
            payload[name] = raw
    errors = validate_payload(payload, schema)
    if errors or not found:
        if not found:
            errors.insert(0, "no XML tags found")
        return False, errors
    return True, payload


def validation_error_message(errors: list[str] | tuple[str, ...] | str) -> str:
    if isinstance(errors, str):
        errors = [errors]
    return (
        "The previous response failed schema validation: "
        + "; ".join(errors)
        + ". Please reply again with all required fields."
    )


def dumps_payload(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)
