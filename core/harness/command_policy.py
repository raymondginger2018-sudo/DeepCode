"""File-based command policy (CodeMender ``command_policy.yaml`` model).

The built-in screens in :mod:`core.harness.command_guard` catch semantic
classes (``rm -rf``, remote-code pipelines, ...). A policy file lets a user or
a project pin an explicit denylist:

    # ~/.deepcode/command_policy.yaml  (global, user-owned)
    block: [curl, wget, nc, ssh]
    block_patterns:
      - '\\bgit\\s+(push|commit|reset\\s+--hard)\\b'

    # <workspace>/.deepcode/command_policy.yaml  (project-scoped, additive)
    block: [terraform]

Merge rules (same as CodeMender):
* the project policy is *union only* — it can add blocks, never remove a
  global one (``allow`` is not a concept here);
* a broken/unreadable project policy is ignored with a warning and the global
  policy still applies (fail-safe, not fail-open: the global blocks stay);
* a broken global policy is ignored (degrade to built-in screens only);
* ``--allow-all-commands`` / ``DEEPCODE_ALLOW_ALL_COMMANDS=1`` explicitly
  disables policy enforcement for a run.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from loguru import logger

from core.harness.command_args import _command_argvs, _unwrap

ALLOW_ALL_ENV = "DEEPCODE_ALLOW_ALL_COMMANDS"
POLICY_FILENAME = "command_policy.yaml"


@dataclass(frozen=True)
class CommandPolicy:
    """Merged deny rules: binary names plus full-command regexes."""

    block: frozenset[str] = field(default_factory=frozenset)
    block_patterns: tuple[re.Pattern[str], ...] = ()
    source: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    def check(self, command: str) -> str | None:
        """Return a reason string when ``command`` is denied, else ``None``."""

        if not command or not str(command).strip():
            return None
        text = str(command)
        for pattern in self.block_patterns:
            if pattern.search(text):
                return f"blocked by command policy pattern {pattern.pattern!r}"
        for argv in _command_argvs(text):
            tokens = _unwrap(list(argv))
            if not tokens:
                continue
            names = _program_names(tokens[0])
            for name in names:
                if name in self.block:
                    return f"blocked binary {name!r} (command policy)"
        return None


def _program_names(token: str) -> set[str]:
    """All spellings a token can be named by: raw, basename, no extension."""

    raw = str(token).strip().strip('"').strip("'").lower()
    if not raw:
        return set()
    names = {raw}
    base = raw.replace("\\", "/").rsplit("/", 1)[-1]
    names.add(base)
    for suffix in (".exe", ".cmd", ".bat", ".ps1", ".com"):
        if base.endswith(suffix):
            names.add(base[: -len(suffix)])
    return names


def _load_yaml(path: Path) -> dict[str, Any]:
    import yaml  # PyYAML is already a runtime dependency

    with path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise TypeError("policy file must contain a mapping")
    return data


def _parse_one(path: Path, warnings: list[str]) -> tuple[set[str], list[str]]:
    try:
        data = _load_yaml(path)
    except Exception as exc:  # noqa: BLE001 - a bad policy never crashes a run
        warnings.append(f"ignoring unreadable command policy {path}: {exc}")
        logger.warning("Ignoring unreadable command policy {}: {}", path, exc)
        return set(), []
    block = {
        str(item).strip().lower()
        for item in (data.get("block") or [])
        if str(item).strip()
    }
    patterns = [str(item) for item in (data.get("block_patterns") or []) if str(item)]
    return block, patterns


def policy_paths(workspace: str | Path | None = None) -> tuple[Path, Path | None]:
    """Global policy path (home) and optional project policy path."""

    from core.deepcode_paths import deepcode_home

    global_path = deepcode_home() / POLICY_FILENAME
    project_path: Path | None = None
    if workspace is not None:
        project_path = Path(workspace).resolve() / ".deepcode" / POLICY_FILENAME
    return global_path, project_path


def load_policy(workspace: str | Path | None = None) -> CommandPolicy:
    """Load and merge the global and project policies."""

    warnings: list[str] = []
    global_path, project_path = policy_paths(workspace)
    block: set[str] = set()
    raw_patterns: list[str] = []
    sources: list[str] = []

    if global_path.is_file():
        b, p = _parse_one(global_path, warnings)
        block |= b
        raw_patterns.extend(p)
        sources.append(str(global_path))
    if project_path is not None and project_path.is_file():
        b, p = _parse_one(project_path, warnings)
        # Project policy is additive and cannot remove global blocks; a
        # broken project file leaves the global policy in force.
        block |= b
        raw_patterns.extend(p)
        sources.append(str(project_path))

    compiled: list[re.Pattern[str]] = []
    for raw in raw_patterns:
        try:
            compiled.append(re.compile(raw))
        except re.error as exc:
            warnings.append(f"invalid command policy pattern {raw!r}: {exc}")
            logger.warning("Invalid command policy pattern {!r}: {}", raw, exc)
    return CommandPolicy(
        block=frozenset(block),
        block_patterns=tuple(compiled),
        source=tuple(sources),
        warnings=tuple(warnings),
    )


def policy_disabled() -> bool:
    raw = os.environ.get(ALLOW_ALL_ENV, "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def screen_command_policy(
    command: str,
    *,
    workspace: str | Path | None = None,
    policy: CommandPolicy | None = None,
) -> str | None:
    """Apply the file policy (if any) to ``command``."""

    if policy_disabled():
        return None
    active = policy if policy is not None else load_policy(workspace)
    return active.check(command)


__all__ = [
    "ALLOW_ALL_ENV",
    "POLICY_FILENAME",
    "CommandPolicy",
    "load_policy",
    "policy_disabled",
    "policy_paths",
    "screen_command_policy",
]
