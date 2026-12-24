"""A small continuity annex for a compacted history.

A summary keeps the narrative but drops concrete state — which files the work
touched, what is still in progress. This renders a deterministic, bounded
annex from the messages being compacted. It never calls a model and never
carries raw tool output.
"""

from __future__ import annotations

import json
from typing import Any

MAX_ANNEX_CHARS = 2_000
_FILE_TOOLS = {"write", "edit", "apply_patch", "notebook_edit", "read"}
_PATH_KEYS = ("file_path", "path")


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            str(part.get("text", ""))
            for part in content
            if isinstance(part, dict) and part.get("text")
        )
    return ""


def _tool_calls(message: dict[str, Any]) -> list[dict[str, Any]]:
    calls = message.get("tool_calls")
    if not isinstance(calls, list):
        return []
    normalised: list[dict[str, Any]] = []
    for call in calls:
        function = call.get("function") if isinstance(call, dict) else None
        if isinstance(function, dict):
            normalised.append(function)
    return normalised


def _arguments(function: dict[str, Any]) -> dict[str, Any]:
    raw = function.get("arguments")
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str):
        return {}
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return value if isinstance(value, dict) else {}


def _is_in_progress(value: Any) -> bool:
    key = "_".join(str(value or "").strip().lower().replace("-", " ").split())
    return key in {"in_progress", "inprogress", "active", "started", "working", "current"}


def build_continuity_annex(
    messages: list[dict[str, Any]], *, max_chars: int = MAX_ANNEX_CHARS
) -> str:
    """Render goal, touched files and in-progress plan steps, or ``""``."""
    goal = ""
    files: list[str] = []
    plan_steps: list[str] = []

    for message in messages:
        role = message.get("role")
        if role == "user":
            text = _text(message.get("content")).strip()
            if text:
                goal = text
            continue
        for function in _tool_calls(message):
            name = str(function.get("name") or "")
            arguments = _arguments(function)
            if name in _FILE_TOOLS:
                for key in _PATH_KEYS:
                    value = arguments.get(key)
                    if isinstance(value, str) and value and value not in files:
                        files.append(value)
            if name in {"update_plan", "plan"}:
                plan = arguments.get("plan")
                if isinstance(plan, list):
                    plan_steps = [
                        str(step.get("step"))
                        for step in plan
                        if isinstance(step, dict)
                        and _is_in_progress(step.get("status"))
                        and step.get("step")
                    ]

    sections: list[str] = []
    if goal:
        sections.append("Goal: " + " ".join(goal.split())[:400])
    if files:
        sections.append("Files touched: " + ", ".join(files[-8:]))
    if plan_steps:
        sections.append("Plan in progress: " + "; ".join(plan_steps[-4:]))
    if not sections:
        return ""
    text = "[Continuity annex]\n" + "\n".join(sections)
    return text[:max_chars]


__all__ = ["MAX_ANNEX_CHARS", "build_continuity_annex"]
