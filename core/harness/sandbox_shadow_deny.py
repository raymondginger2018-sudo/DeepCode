"""Persisted denied-shadow path contract shared with sandbox policy."""

from __future__ import annotations

import json
import os


DENY_FILE_NAME = "sandbox-shadow-deny.json"


def _deny_path(workspace: str | os.PathLike[str]) -> str:
    return os.path.join(
        os.path.abspath(str(workspace)), ".deepcode", DENY_FILE_NAME
    )


def load_denied_paths(workspace: str | os.PathLike[str]) -> tuple[str, ...]:
    """Persisted Python shadow paths blocked from in-box reads."""

    try:
        with open(_deny_path(workspace), "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return ()
    items = data.get("paths", []) if isinstance(data, dict) else data
    if not isinstance(items, list):
        return ()
    result: list[str] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, str) or not item.strip():
            continue
        key = os.path.normcase(os.path.abspath(item))
        if key in seen:
            continue
        seen.add(key)
        result.append(item)
    return tuple(result)
