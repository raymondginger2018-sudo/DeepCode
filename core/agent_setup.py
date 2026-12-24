"""Shared assembly of a coding :class:`AgentSession` for every frontend.

The TUI (``cli.tui``), the headless entry (``cli.exec_cli``), and the web
backend (``agent_chat_service``) all need the same wiring: resolve a
provider, build the native tool set, attach the P1 permission engine, and
construct an :class:`AgentSession` armed with the model catalog's context
window. One assembly function keeps them in lockstep.

Lives in ``core`` (not ``cli``) deliberately: it is frontend-neutral, and
the web backend must not import through the top-level ``cli`` package —
that name is generic enough to be shadowed by third-party ``cli``
distributions on some interpreters (observed in the conda env), which is
exactly the module-shadowing failure mode the backend's path setup warns
about.
"""

from __future__ import annotations

from .agent_setup_part import SYSTEM_PROMPT, build_agent_session


import inspect
import os
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from loguru import logger

from core.agent_runtime.pruner import ToolResultPruner
from core.agent_runtime.tools.model_notes import with_hook_context
from core.compat import DeepCodeRuntime, get_runtime
from core.domain.execution_profile import ExecutionProfile
from core.domain.execution_security import ExecutionSecurityProfile
from core.events import AgentSession
from core.harness.permissions import PermissionMode
from core.harness.policy import (
    build_permission_engine,
    describe_security_posture,
    resolve_execution_security_profile,
)
from core.harness.sandbox import sandbox_backend
from core.harness.tools import default_coding_tools
from core.llm_runtime import get_workflow_provider
from core.providers.catalog import resolve_model_info

# The base instructions every DeepCode agent gets. The working style and the
# permission posture follow the session's mode and are appended by
# core.harness.collaboration; the memory guidance by core.harness.memory.

# Delegation guidance, appended to the cache-stable prompt only when the
# session actually registered the spawn/wait tools (``allow_spawn``). The base
# SYSTEM_PROMPT mentions "delegation" as a capability that "appears only when
# enabled" but never tells the model the tools exist or when to reach for them,
# so the model defaults to grinding through everything serially — the exact
# failure that kept DEEPCODE slow. Keep this block in the stable (cacheable)
# prefix: it is identical across turns.
_DELEGATION_PROMPT = (
    "## Delegation (parallel sub-agents)\n"
    "When a task decomposes into two or more genuinely independent subtasks — "
    "parallel searches, independent analyses, or separate file areas — prefer "
    "spawning a sub-agent per subtask via spawn_agent, issuing all spawn calls "
    "in ONE message so they run concurrently, while you keep working the "
    "critical path yourself. Then wait_agent for each result and fold the "
    "findings into your answer. Use list_agents to check status and "
    "send_message to redirect a stuck sub-agent. Sub-agents run one level deep "
    "(they cannot spawn further agents), inherit your permission mode, and "
    "work in an isolated copy, so they are safe for read-heavy fan-out. Do NOT "
    "spawn for trivial single-step work or tightly coupled edits that must "
    "touch the same lines — those are faster serial. Delegation is a speed "
    "tool: use it to overlap independent work, not to fragment one small task. "
    "For broad read-only exploration, pass agent_type \"explore\": it is "
    "read-only, runs at low effort, and returns a compact report, so your main "
    "context keeps only the conclusion."
)


# Tools callable from inside code mode (C5b): file / shell / search — the ones
# worth batching in a loop. Meta tools (plan, delegation, hooks, memory) are
# intentionally not exposed to the code.
_CODE_MODE_TOOLS = frozenset(
    {
        "read",
        "write",
        "edit",
        "apply_patch",
        "notebook_edit",
        "bash",
        "bash_output",
        "bash_kill",
        "grep",
        "glob",
        "web_search",
    }
)


def _register_engine_bridge(tool_registry: Any) -> None:
    """Opt-in: expose selected DeepCode Engine capabilities as native tools.

    Gated on ``DEEPCODE_ENGINE_TOOLS`` so the default session pays zero token
    cost. Set it to a comma-separated list of groups ("checkpoint", "headroom",
    "auto_fix", "cascade") or "all" to register that subset; leave it unset to
    register nothing. The bridge imports the engine subsystems lazily, so this
    call is cheap until one of the tools is actually executed.
    """
    spec = os.environ.get("DEEPCODE_ENGINE_TOOLS", "").strip()
    if not spec:
        return
    from core.agent_runtime.engine_bridge import build_engine_bridge_tools

    names: tuple[str, ...] | None = (
        None
        if spec == "all"
        else tuple(part.strip() for part in spec.split(",") if part.strip())
    )
    for tool in build_engine_bridge_tools(names):
        tool_registry.register(tool)


def _wire_code_mode(
    tool_registry: Any,
    workspace: str,
    engine: Any,
    hooks_engine: Any,
    execution_security_profile: ExecutionSecurityProfile | None = None,
    approval_callback: Any | None = None,
    *,
    pre_tool_hook: Any | None = None,
    post_tool_hook: Any | None = None,
) -> None:
    """Register the ``code`` tool (C5b): a Python program that orchestrates the
    file/shell/search tools in one turn. Each tool call the code makes is run in
    the parent and governed exactly like a normal tool call — PreToolUse hook →
    permission → execute → PostToolUse hook — so code mode never bypasses policy.
    An ``ask`` decision is resolved by the same frontend approval callback as a
    direct tool call; missing, rejected, or failed approval is fail-closed.
    """
    from core.harness.code_mode import CodeModeTool, api_from_definitions

    api = api_from_definitions(tool_registry.get_definitions(), _CODE_MODE_TOOLS)
    if not api:
        return

    async def _execute(tool_name: str, arguments: dict[str, Any]) -> str:
        args = dict(arguments)
        active_pre = pre_tool_hook
        if active_pre is None and hooks_engine is not None and hooks_engine.has_event("PreToolUse"):
            active_pre = hooks_engine.run_pre_tool_use
        if active_pre is not None:
            pre = await active_pre(tool_name, args)
            if pre is not None:
                if getattr(pre, "block", False):
                    return f"Error: blocked by PreToolUse hook: {getattr(pre, 'block_reason', None) or 'blocked by hook'}"
                if getattr(pre, "ask", False):
                    return (
                        "Error: blocked by PreToolUse hook: "
                        + (getattr(pre, "ask_reason", None) or "approval required")
                    )
                updated = getattr(pre, "updated_input", None)
                if isinstance(updated, dict):
                    args = updated
        decision, reason = engine.evaluate(tool_name, args)
        decision_value = getattr(decision, "value", decision)
        if decision_value == "deny":
            return f"Error: permission denied: {reason}"
        if decision_value == "ask":
            if approval_callback is None:
                return (
                    f"Error: permission denied: {reason} — no approver attached "
                    "(non-interactive run)"
                )
            try:
                approved = approval_callback(tool_name, args, reason)
                if inspect.isawaitable(approved):
                    approved = await approved
            except Exception:  # noqa: BLE001 - host callback boundary
                logger.exception("code-mode approval_callback failed for {}", tool_name)
                return (
                    "Error: permission denied: approval request errored (fail-closed)"
                )
            if not approved:
                return f"Error: permission denied: user rejected: {reason}"
        elif decision_value != "allow":
            return "Error: permission denied: unknown permission decision (fail-closed)"
        result = await tool_registry.execute(tool_name, args)
        active_post = post_tool_hook
        if active_post is None and hooks_engine is not None and hooks_engine.has_event("PostToolUse"):
            active_post = hooks_engine.run_post_tool_use
        if active_post is not None:
            post = await active_post(tool_name, args, result)
            if post is not None and post.additional_contexts:
                result = with_hook_context(str(result), post.additional_contexts)
        return result

    tool_registry.register(
        CodeModeTool(
            workspace,
            _execute,
            api,
            sandbox_enabled=(
                execution_security_profile.command_sandbox
                if execution_security_profile is not None
                else None
            ),
        )
    )


def _compose_tool_filters(*filters: Any) -> Any:
    """Chain narrowing filters; each sees the previous one's survivors.

    ``None`` entries are skipped, and zero or one live filter avoids the
    wrapper entirely. Filters follow the AgentRunSpec contract: a callable
    over the visible name tuple whose ``None`` return means "unchanged".
    """
    live = [f for f in filters if f is not None]
    if not live:
        return None
    if len(live) == 1:
        return live[0]

    def chained(names: tuple[str, ...]) -> tuple[str, ...]:
        for tool_filter in live:
            value = tool_filter(names)
            if value is not None:
                names = tuple(str(name) for name in value)
        return names

    return chained


def _wire_tool_permissions(tool_registry: Any, engine: Any) -> None:
    """Make tool-declared read-only metadata authoritative for this session."""
    engine.read_only_tools = engine.read_only_tools.union(
        tool_registry.read_only_tool_names
    )


def _legacy_execution_profile(
    *,
    runtime: Any,
    provider: Any,
    profile: Any,
    connection_id: str | None,
    requested_model: str | None,
) -> ExecutionProfile:
    """Adapt an old runtime/profile pair to the immutable execution contract.

    ``build_agent_session`` has long been a public integration seam. A number
    of embedders and offline tests provide a deliberately tiny runtime object
    and replace ``get_workflow_provider``. Requiring those callers to grow the
    new resolver API would break the stable CLI assembly contract, so this
    adapter derives a complete, secret-free snapshot from the already-resolved
    provider without changing how that provider was selected.
    """

    resolved_model = str(
        requested_model
        or getattr(profile, "model", None)
        or provider.get_default_model()
    )
    model_info = resolve_model_info(resolved_model)
    runtime_config = getattr(runtime, "config", None)

    provider_name = getattr(profile, "provider_name", None)
    if not provider_name and runtime_config is not None:
        get_provider_name = getattr(runtime_config, "get_provider_name", None)
        if callable(get_provider_name):
            provider_name = get_provider_name(resolved_model)
        provider_name = provider_name or getattr(runtime_config, "llm_provider", None)
    provider_name = str(provider_name or "legacy")

    generation = getattr(provider, "generation", None)
    max_tokens = int(
        getattr(profile, "max_tokens", None)
        or getattr(generation, "max_tokens", None)
        or model_info.max_output_tokens
    )
    context_window = int(
        getattr(profile, "context_window", None) or model_info.context_window
    )
    max_output_tokens = max(max_tokens, int(model_info.max_output_tokens))

    temperature = getattr(profile, "temperature", None)
    if temperature is None:
        temperature = getattr(generation, "temperature", None)
    if temperature is None:
        temperature = 0.7

    return ExecutionProfile(
        connection_id=str(
            getattr(profile, "connection_id", None) or connection_id or provider_name
        ),
        provider_name=provider_name,
        adapter=provider_name,
        model_id=resolved_model,
        context_window=context_window,
        max_output_tokens=max_output_tokens,
        max_tokens=min(max_tokens, max_output_tokens),
        temperature=float(temperature),
        reasoning_effort=(
            os.environ.get(
                "DEEPCODE_REASONING_EFFORT"
            )  # per-run override (low/high/max)
            or getattr(profile, "reasoning_effort", None)
            or getattr(generation, "reasoning_effort", None)
        ),
        config_revision="legacy-runtime",
    )


def _reviewer_execution_profile(profile: ExecutionProfile) -> ExecutionProfile:
    """The worker's model, but thinking: a review is careful comparison.

    When the user turned reasoning off for speed, the reviewer still uses the
    model's own default (thinking where the model has it); any explicit level
    is kept.
    """
    from dataclasses import replace

    from core.providers.reasoning import infer_reasoning_capabilities

    if profile.reasoning_effort != "none":
        return profile
    if (
        infer_reasoning_capabilities(
            profile.model_id, provider_name=profile.provider_name
        )
        is None
    ):
        return profile
    return replace(profile, reasoning_effort=None)


def _completion_verifier(
    mode: str,
    *,
    workspace: str,
    execution_profile: ExecutionProfile,
    security_profile: ExecutionSecurityProfile | None,
    runtime: DeepCodeRuntime,
) -> Any:
    """The Goal completion gate for ``goal.completion_verifier``.

    Every mode runs the Goal's confirmed checks; ``rule`` adds the rule check,
    and ``reviewer`` both and then a reviewer built like this session: same
    workspace, model and runtime, but read-only and under its own rules.
    """
    from core.agent_runtime.goal_verifier import CompletionGate

    # Checks get the agent's own command sandbox: the agent may have written
    # the code they run.
    sandbox_enabled = (
        security_profile.command_sandbox if security_profile is not None else None
    )
    if mode != "reviewer":
        return CompletionGate(
            rule=mode == "rule", workspace=workspace, sandbox_enabled=sandbox_enabled
        )
    from core.harness.agents.goal_reviewer import (
        AgentReviewVerifier,
        reviewer_security_profile,
        session_review_runner,
    )

    return CompletionGate(
        rule=True,
        workspace=workspace,
        sandbox_enabled=sandbox_enabled,
        review=AgentReviewVerifier(
            session_review_runner(
                workspace=workspace,
                build_session=build_agent_session,
                session_kwargs={
                    "execution_profile": _reviewer_execution_profile(execution_profile),
                    "execution_security_profile": reviewer_security_profile(
                        security_profile
                    ),
                    "runtime": runtime,
                },
            )
        ),
    )


def _env_value(name: str) -> str:
    return os.environ.get(name, "").strip()


def _split_path_list(raw: str) -> tuple[str, ...]:
    return tuple(part.strip() for part in raw.split(os.pathsep) if part.strip())


def _build_harness_audit_logger(workspace: str) -> Any | None:
    """JSONL policy audit logger (CodeMender ``AuditLogger`` port).

    Default: ``<workspace>/.deepcode/audit.jsonl``.  ``DEEPCODE_AUDIT_LOG=0``
    (or false/off/no) disables it; any other value is a path (relative paths
    resolve against the workspace).
    """

    setting = _env_value("DEEPCODE_AUDIT_LOG")
    lowered = setting.casefold()
    if lowered in {"0", "false", "off", "no", "none"}:
        return None
    if not setting or lowered in {"1", "true", "on", "yes"}:
        path = os.path.join(workspace, ".deepcode", "audit.jsonl")
    else:
        candidate = Path(os.path.expanduser(setting))
        if not candidate.is_absolute():
            candidate = Path(workspace) / candidate
        path = str(candidate)
    from core.observability.audit_log import AuditLogger

    return AuditLogger(path)


def _build_harness_write_scope(
    workspace: str,
    *,
    additional_directories: tuple[str, ...] = (),
    full_access: bool = False,
) -> Any | None:
    """Session write scope (CodeMender write gates port).

    Default: ``session`` scope — the workspace root plus Claude's
    ``additionalDirectories`` (``--add-dir`` parity), with the protected
    metadata/gate checks active.  ``DEEPCODE_WRITE_SCOPE`` may select
    ``session`` / ``fix`` / ``verify`` or ``off``; ``fix`` reads
    ``DEEPCODE_WRITE_SCOPE_ALLOWED`` (pathsep-separated), ``_TARGET``,
    ``_DENIED`` and ``_ARTIFACTS``; ``verify`` reads ``_ARTIFACTS`` (default
    ``.exploit``).  Full Access skips the scope entirely, matching its
    unrestricted-filesystem promise.
    """

    setting = _env_value("DEEPCODE_WRITE_SCOPE").casefold()
    if full_access or setting in {"0", "false", "off", "no", "none"}:
        return None
    from core.harness.write_scope import WriteScope

    root = os.path.abspath(workspace)
    artifact_dirs = _split_path_list(_env_value("DEEPCODE_WRITE_SCOPE_ARTIFACTS")) or (
        ".exploit",
    )
    denied = _split_path_list(_env_value("DEEPCODE_WRITE_SCOPE_DENIED"))
    extra_protected = _split_path_list(_env_value("DEEPCODE_WRITE_SCOPE_PROTECTED"))
    if setting == "verify":
        return WriteScope.verify(
            root,
            artifact_dirs=artifact_dirs,
            denied_write_paths=denied,
            extra_protected_config_patterns=extra_protected,
        )
    if setting == "fix":
        allowed = _split_path_list(_env_value("DEEPCODE_WRITE_SCOPE_ALLOWED"))
        return WriteScope.fix(
            root,
            allowed_paths=allowed,
            target_finding=_env_value("DEEPCODE_WRITE_SCOPE_TARGET") or None,
            artifact_dirs=artifact_dirs,
            denied_write_paths=denied,
            extra_protected_config_patterns=extra_protected,
        )
    extra_roots = tuple(dict.fromkeys((root, *additional_directories)))
    return WriteScope.session(
        root,
        allowed_paths=extra_roots,
        denied_write_paths=denied,
        extra_protected_config_patterns=extra_protected,
    )

import sys as _sys
from . import agent_setup_part as _part_mod
for _k, _v in list(globals().items()):
    if _k not in _part_mod.__dict__:
        _part_mod.__dict__[_k] = _v
