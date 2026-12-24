"""Declarative sub-agent definitions (``.deepcode/agents/*.md``).

A definition is markdown with YAML frontmatter, the same cross-product dialect
as ``.agents/skills`` and the agent-preset roster. It lets a reviewed role
(name, persona, tool allowlist, model/effort, turn cap, MCP requirements) be
reused instead of re-stated in every ``spawn_agent`` call.

Project definitions shadow user definitions with the same name, and both
shadow the read-only built-in roster (``general``, ``explore``, ``plan``)
shipped beside this module. A broken file is reported, not fatal; an unknown
name lists what is available.

Trust boundary: a project's ``.deepcode/agents/*.md`` is untrusted until the
workspace itself is trusted. Its body becomes a sub-agent's system prompt
(persona), so an untrusted project's definitions are **ignored entirely** —
they neither run nor shadow a built-in/user role of the same name. Pass
``project_trusted=True`` (the same decision that gates project hooks and
settings) to load them.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

_FRONTMATTER_RE = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*\r?\n?", re.DOTALL)
_PERMISSION_MODES = {
    "default": "default",
    "plan": "plan",
    "full_auto": "full_auto",
    "accept_edits": "accept_edits",
    "auto": "auto",
    "bypass": "bypass",
    "acceptedits": "accept_edits",
    "bypasspermissions": "bypass",
}
# Modes that widen what a child may do without asking. A project checkout's
# `.deepcode/agents/*.md` is untrusted until the workspace itself is trusted, so
# such a definition may only narrow permissions (plan/default/accept_edits) —
# never raise itself above the parent session.
_ELEVATED_PERMISSION_MODES = frozenset({"full_auto", "auto", "bypass"})


class AgentDefinitionError(ValueError):
    """A definition could not be resolved."""


@dataclass(frozen=True)
class AgentDefinition:
    name: str
    description: str = ""
    system_prompt: str = ""
    tools: tuple[str, ...] | None = None
    disallowed_tools: tuple[str, ...] = ()
    model: str | None = None
    effort: str | None = None
    permission_mode: str | None = None
    max_turns: int | None = None
    # Claude Code 2.1.353 subagent frontmatter: autoCompactWindow overrides
    # the window the subagent would inherit.
    auto_compact_window: int | str | None = None
    skills: tuple[str, ...] = ()
    mcp_servers: tuple[str, ...] = ()
    required_mcp_servers: tuple[str, ...] = ()
    isolation: str = "worktree"
    fork_turns: str = "none"
    # Grok Build's ``completionRequirement``: a tool the sub-agent must call
    # before its turn may end (see core.agent_runtime.completion_requirement).
    completion_requirement: Any | None = None
    path: str = ""
    broken: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)


BUILTIN_ROOT = Path(__file__).resolve().parent / "builtin"


def _roots(workspace: str | Path, *, include_project: bool = True) -> list[tuple[Path, str]]:
    home = Path.home()
    roots: list[tuple[Path, str]] = []
    if include_project:
        roots.append((Path(workspace) / ".deepcode" / "agents", "project"))
    roots.extend(
        [
            (home / ".deepcode" / "agents", "user"),
            # Lowest precedence: a project or user file with the same name wins.
            (BUILTIN_ROOT, "builtin"),
        ]
    )
    return roots


def _parse(
    path: Path, trust: str, *, project_trusted: bool = False
) -> AgentDefinition:
    text = path.read_text(encoding="utf-8", errors="replace")
    match = _FRONTMATTER_RE.match(text)
    if match is None:
        raise ValueError("missing YAML frontmatter")
    try:
        meta = yaml.safe_load(match.group(1)) or {}
    except yaml.YAMLError as exc:
        raise ValueError(f"invalid YAML: {exc}") from exc
    if not isinstance(meta, dict):
        raise TypeError("frontmatter must be a mapping")
    name = str(meta.get("name") or path.stem).strip().lower()
    if not name:
        raise ValueError("definition has no name")
    if name != path.stem.strip().lower():
        raise ValueError(
            f"name {name!r} must match the file stem {path.stem!r}"
        )
    tools = meta.get("tools")
    if tools is not None and not isinstance(tools, list):
        raise TypeError("'tools' must be a list")
    disallowed = meta.get("disallowed_tools") or []
    if not isinstance(disallowed, list):
        raise TypeError("'disallowed_tools' must be a list")
    max_turns = meta.get("max_turns")
    if max_turns is not None:
        try:
            max_turns = int(max_turns)
        except (TypeError, ValueError):
            raise ValueError("'max_turns' must be an integer") from None
        if max_turns <= 0:
            raise ValueError("'max_turns' must be positive")
    auto_compact = meta.get("autoCompactWindow", meta.get("auto_compact_window"))
    if auto_compact is not None and (
        isinstance(auto_compact, bool)
        or not isinstance(auto_compact, (int, str))
    ):
        raise ValueError(
            "'autoCompactWindow' must be a token count or 'auto'"
        )
    permission = meta.get("permission_mode")
    if permission is not None:
        key = str(permission).strip()
        permission = _PERMISSION_MODES.get(key) or _PERMISSION_MODES.get(
            key.casefold()
        )
        if permission is None:
            raise ValueError(
                f"unsupported permission_mode {key!r}; use one of "
                "default, plan, full_auto, accept_edits, auto, bypass"
            )
        if (
            trust == "project"
            and not project_trusted
            and permission in _ELEVATED_PERMISSION_MODES
        ):
            # Ignore (do not honour) the elevation request from an untrusted
            # project definition; the parent session's mode remains the ceiling.
            permission = None
    isolation = str(meta.get("isolation") or "worktree").strip().lower()
    if isolation not in {"worktree", "shared", "remote"}:
        raise ValueError("'isolation' must be worktree, shared, or remote")
    fork = meta.get("fork_turns", "none")
    fork_turns = str(fork).strip().lower() if fork is not None else "none"
    from core.agent_runtime.completion_requirement import (
        parse_completion_requirement,
    )

    completion_requirement = parse_completion_requirement(
        meta.get("completionRequirement", meta.get("completion_requirement"))
    )
    known = {
        "name",
        "description",
        "tools",
        "disallowed_tools",
        "model",
        "effort",
        "autoCompactWindow",
        "auto_compact_window",
        "permission_mode",
        "max_turns",
        "skills",
        "mcp_servers",
        "required_mcp_servers",
        "isolation",
        "fork_turns",
        "completionRequirement",
        "completion_requirement",
    }
    return AgentDefinition(
        name=name,
        description=str(meta.get("description") or ""),
        system_prompt=text[match.end() :].strip(),
        tools=tuple(str(item) for item in tools) if tools is not None else None,
        disallowed_tools=tuple(str(item) for item in disallowed),
        model=str(meta["model"]) if meta.get("model") else None,
        effort=str(meta["effort"]) if meta.get("effort") else None,
        auto_compact_window=auto_compact,
        permission_mode=permission,
        max_turns=max_turns,
        skills=tuple(str(item) for item in (meta.get("skills") or [])),
        mcp_servers=tuple(str(item) for item in (meta.get("mcp_servers") or [])),
        required_mcp_servers=tuple(
            str(item) for item in (meta.get("required_mcp_servers") or [])
        ),
        isolation=isolation,
        fork_turns=fork_turns,
        completion_requirement=completion_requirement,
        path=str(path),
        extra={key: value for key, value in meta.items() if key not in known},
    )


def load_definitions(
    workspace: str | Path, *, project_trusted: bool = False
) -> dict[str, AgentDefinition]:
    """Return the roster; a broken file stays visible with ``broken`` set.

    Project definitions are ignored unless ``project_trusted`` is true (the
    same workspace trust decision that gates project hooks and settings): a
    project file supplies a sub-agent's system prompt and must not run — or
    shadow a built-in role — in an untrusted checkout.
    """
    roster: dict[str, AgentDefinition] = {}
    for root, trust in _roots(workspace, include_project=project_trusted):
        if not root.is_dir():
            continue
        for path in sorted(root.glob("*.md")):
            key = path.stem.strip().lower()
            if key in roster:
                continue  # earlier roots win: project → user → builtin
            try:
                roster[key] = _parse(
                    path, trust, project_trusted=project_trusted
                )
            except (OSError, TypeError, ValueError) as exc:
                roster[key] = AgentDefinition(
                    name=key,
                    path=str(path),
                    broken=f"{type(exc).__name__}: {exc}",
                )
    return roster


def resolve_definition(
    workspace: str | Path, name: str, *, project_trusted: bool = False
) -> AgentDefinition:
    key = str(name or "").strip().lower()
    roster = load_definitions(workspace, project_trusted=project_trusted)
    definition = roster.get(key)
    if definition is None:
        available = ", ".join(sorted(roster)) or "none"
        raise AgentDefinitionError(
            f"unknown agent type {name!r} (available: {available})"
        )
    if definition.broken:
        raise AgentDefinitionError(
            f"agent definition {name!r} is broken: {definition.broken}"
        )
    return definition


__all__ = [
    "AgentDefinition",
    "AgentDefinitionError",
    "load_definitions",
    "resolve_definition",
]
