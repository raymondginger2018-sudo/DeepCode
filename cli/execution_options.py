"""Shared command-line options for selecting an LLM execution profile."""

from __future__ import annotations

import argparse
import re

from core.domain.execution_permission import ExecutionPermissionMode
from core.domain.execution_profile import (
    MAX_CONTEXT_WINDOW_TOKENS,
    MIN_CONTEXT_WINDOW_TOKENS,
)
from core.domain.execution_security import ExecutionAccessPreset

_CONTEXT_WINDOW = re.compile(r"^(\d+(?:\.\d+)?)\s*([km]?)$", re.IGNORECASE)


def add_profile_argument(parser: argparse.ArgumentParser) -> None:
    """Add the built-in execution profile selector (env DEEPCODE_PROFILE)."""
    from core.extension_api.profiles import available_profiles

    parser.add_argument(
        "--profile",
        choices=available_profiles(),
        default=None,
        help=(
            "Built-in execution profile: fast, balanced, deep, ci or low_noise. "
            "Maps iterations, delegation parallelism, approval mode, retention, "
            "telemetry and analysis defaults."
        ),
    )


def add_reasoning_effort_argument(parser: argparse.ArgumentParser) -> None:
    """Add the model-aware reasoning override used by every CLI surface.

    The accepted levels are intentionally not an argparse ``choices`` list:
    providers advertise their own capabilities at runtime, and the shared
    execution-profile resolver is the single authority that validates them.
    """

    parser.add_argument(
        "--effort",
        dest="reasoning_effort",
        default=None,
        metavar="LEVEL",
        help=(
            "Reasoning effort for this Session or command: auto, off, or a "
            "level supported by the selected model. With auto/unset, headless "
            "runs route by task shape (low/medium/high); disable with "
            "DEEPCODE_AUTO_EFFORT=0."
        ),
    )


def parse_context_window(value: str) -> int | None:
    """Parse a human context cap (``32k``, ``1m``), or ``auto`` to inherit."""

    clean = value.strip().lower()
    if clean in {"auto", "default", "inherit"}:
        return None
    match = _CONTEXT_WINDOW.fullmatch(clean)
    if match is None:
        raise ValueError("context window must be auto or a token count such as 32k")
    amount = float(match.group(1))
    multiplier = {"": 1, "k": 1_000, "m": 1_000_000}[match.group(2).lower()]
    tokens = amount * multiplier
    if not tokens.is_integer():
        raise ValueError("context window must resolve to a whole token count")
    parsed = int(tokens)
    if not MIN_CONTEXT_WINDOW_TOKENS <= parsed <= MAX_CONTEXT_WINDOW_TOKENS:
        raise ValueError(
            "context window must be between "
            f"{MIN_CONTEXT_WINDOW_TOKENS} and {MAX_CONTEXT_WINDOW_TOKENS} tokens"
        )
    return parsed


def add_access_preset_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--access",
        choices=("ask", "read-only", "full-access"),
        default=None,
        help=(
            "Tool access for this command: ask, read-only, or full-access. "
            "Full access disables approvals and the workspace sandbox."
        ),
    )


def add_workspace_trust_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--trust",
        action="store_true",
        help=(
            "Trust this canonical workspace for agent execution and remember "
            "the decision. This does not grant Full access."
        ),
    )


def add_additional_directory_argument(parser: argparse.ArgumentParser) -> None:
    """Add Claude Code's ``--add-dir``: writable roots beyond the workspace.

    Values are persisted on the Session so a resume keeps the same fence;
    ``permissions.additionalDirectories`` in the Claude settings files is the
    equivalent that needs no flag.
    """

    parser.add_argument(
        "--add-dir",
        dest="additional_directories",
        action="append",
        default=[],
        metavar="DIR",
        help=(
            "Allow file writes inside DIR beyond the workspace (repeatable). "
            "Equivalent to Claude Code's --add-dir and the "
            "permissions.additionalDirectories setting."
        ),
    )


def add_permission_mode_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--permission-mode",
        choices=[mode.value for mode in ExecutionPermissionMode],
        default=None,
        help=(
            "Permission ladder for this command: default (ask on mutation), "
            "plan (read-only deny), full_auto (no implicit gate), "
            "accept_edits (file edits auto-allowed), auto (mutations allowed, "
            "destructive shell still asks), bypass (no asks; deny rules and "
            "the sensitive-path denylist still apply)."
        ),
    )


def add_autocompact_argument(parser: argparse.ArgumentParser) -> None:
    """Add Claude Code's ``--autocompact <auto|tokens>`` flag."""
    parser.add_argument(
        "--autocompact",
        dest="autocompact",
        default=None,
        metavar="auto|tokens",
        help=(
            "Auto-compact window size (auto, or at least 100k tokens; "
            "200000 / 200 as shorthand). Overrides settings and the env var."
        ),
    )


def parse_autocompact_argument(value: str | None) -> str | int | None:
    """Validate ``--autocompact`` using the same rules as Claude Code 2.1.353."""
    if value is None:
        return None
    from core.agent_runtime.auto_compact_window import parse_autocompact_cli_value

    return parse_autocompact_cli_value(value)


def parse_permission_mode(value: str | None) -> ExecutionPermissionMode | None:
    if value is None:
        return None
    return ExecutionPermissionMode(value)


def parse_access_preset(value: str | None) -> ExecutionAccessPreset | None:
    if value is None:
        return None
    return ExecutionAccessPreset(value.replace("-", "_"))


__all__ = [
    "add_access_preset_argument",
    "add_profile_argument",
    "add_additional_directory_argument",
    "add_autocompact_argument",
    "add_permission_mode_argument",
    "add_reasoning_effort_argument",
    "add_workspace_trust_argument",
    "parse_access_preset",
    "parse_autocompact_argument",
    "parse_context_window",
    "parse_permission_mode",
]
