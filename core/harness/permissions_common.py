"""Shared constants/types for permissions and its split modules."""

from __future__ import annotations

from __future__ import annotations
import fnmatch
import logging
import os
import re
import shlex
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urlparse
from core.domain.execution_security import (
    ApprovalPolicy,
    ExecutionPermissionRuleSnapshot,
    normalize_permission_rules,
)
from core.harness.claude_settings import ClaudePermissionSettings
from core.harness.command_guard import screen_command
from core.harness.risk_evaluator import RiskEvaluator
from core.harness.tool_kind import FILE_EDIT_TOOL_NAMES as _KIND_FILE_EDIT_TOOL_NAMES
from core.harness.tool_kind import READ_ONLY_TOOL_NAMES as _KIND_READ_ONLY_TOOL_NAMES
from core.harness.tool_kind import SHELL_TOOL_NAMES as _KIND_SHELL_TOOL_NAMES
from core.harness.write_scope import WriteScope


class PermissionDecision(str, Enum):
    ALLOW = "allow"
    ASK = "ask"
    DENY = "deny"


class PermissionMode(str, Enum):
    DEFAULT = "default"
    PLAN = "plan"
    FULL_AUTO = "full_auto"
    # Six-mode ladder (2026-10-14): each rung relaxes exactly one constraint —
    # plan (deny mutations) < default (ask) < accept_edits (edits auto-allow) <
    # auto (all mutations auto-allow, destructive shell still asks) <
    # full_auto (rules only) < bypass (no asks at all; deny rules and the
    # sensitive-path denylist still hold — only the Full Access preset lifts
    # the denylist).
    ACCEPT_EDITS = "accept_edits"
    AUTO = "auto"
    BYPASS = "bypass"


@dataclass(frozen=True)
class PermissionRule:
    """A single ``(permission, pattern) -> action`` rule.

    ``permission`` matches the tool name; ``pattern`` matches the argument
    string (command line or path). Both use fnmatch; ``*`` matches anything.
    """

    permission: str
    pattern: str
    action: PermissionDecision

    def matches(self, tool_name: str, argument: str) -> bool:
        return fnmatch.fnmatch(tool_name, self.permission) and fnmatch.fnmatch(
            argument, self.pattern
        )


def _is_file_edit_tool(tool_name: str) -> bool:
    if tool_name in _FILE_EDIT_TOOL_NAMES:
        return True
    if tool_name.startswith("mcp_"):
        return any(tool_name.endswith(f"_{name}") for name in _FILE_EDIT_TOOL_NAMES)
    return False


def _is_shell_like_tool(tool_name: str) -> bool:
    return tool_name in _SHELL_LIKE_TOOL_NAMES or any(
        tool_name.endswith(f"_{name}") for name in _SHELL_LIKE_TOOL_NAMES
    )


def confirmation_reason(tool_name: str) -> str:
    """Why a call waits for the user, in words every client can show.

    The approval prompt shows this sentence (the TUI under its heading, the
    Desktop and Web card as its body) and a denied call reports it to the
    model, so it names the action, not the engine's internals.
    """

    if _is_shell_tool(tool_name):
        return "Running a command needs your approval."
    if is_file_edit_tool(tool_name):
        return "Changing files needs your approval."
    return f"{tool_name} can make changes, so it needs your approval."


def is_file_edit_tool(tool_name: str) -> bool:
    """Whether ``tool_name`` changes files and nothing else."""

    return (
        _is_file_edit_tool(tool_name)
        or tool_name in _FILE_EDIT_TOOL_SUFFIXES
        or any(tool_name.endswith(f"_{name}") for name in _FILE_EDIT_TOOL_SUFFIXES)
    )


_FILE_EDIT_TOOL_NAMES = frozenset(
    {
        "write",
        "edit",
        "hashline_edit",
        "apply_patch",
        "create_file",
        "multi_edit",
        "notebook_edit",
        "write_file",
        "edit_file",
    }
) | _KIND_FILE_EDIT_TOOL_NAMES


_FILE_EDIT_TOOL_SUFFIXES = ("write_file", "edit_file", "create_file")


_SHELL_TOOL_NAMES = (
    "bash",
    "exec",
    "execute_bash",
    "execute_commands",
) + tuple(sorted(_KIND_SHELL_TOOL_NAMES - {"bash", "exec", "execute_bash", "execute_commands"}))


_SHELL_LIKE_TOOL_NAMES = (*_SHELL_TOOL_NAMES, "powershell")


def _is_shell_tool(tool_name: str) -> bool:
    return tool_name in _SHELL_TOOL_NAMES or any(
        tool_name.endswith(f"_{name}") for name in _SHELL_TOOL_NAMES
    )
