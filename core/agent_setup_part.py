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


def _agent_setup_attr(name: str):
    """Resolve monkeypatchable helpers through core.agent_setup."""
    import sys

    mod = sys.modules.get("core.agent_setup")
    if mod is not None and hasattr(mod, name):
        return getattr(mod, name)
    return globals()[name]

from core.agent_runtime.agent_prompts import SYSTEM_PROMPT
from core.agent_runtime.prompt_cue import PROMPT_CUE_SECTION

try:
    from .agent_setup_common import (
        _DELEGATION_PROMPT,
        _build_harness_audit_logger,
        _build_harness_write_scope,
        _completion_verifier,
        _compose_tool_filters,
        _env_value,
        _legacy_execution_profile,
        _register_engine_bridge,
        _wire_code_mode,
        _wire_tool_permissions,
    )
except ImportError:
    from agent_setup import (
        _DELEGATION_PROMPT,
        _build_harness_audit_logger,
        _build_harness_write_scope,
        _completion_verifier,
        _compose_tool_filters,
        _env_value,
        _legacy_execution_profile,
        _register_engine_bridge,
        _wire_code_mode,
        _wire_tool_permissions,
    )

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
from core.harness.tools.shell import follow_bash
from core.llm_runtime import get_workflow_provider
from core.providers.catalog import resolve_model_info




def build_agent_session(
    *,
    workspace: str,
    model: str | None = None,
    connection_id: str | None = None,
    reasoning_effort: str | None = None,
    execution_profile: ExecutionProfile | None = None,
    max_iterations: int | None = None,
    system_prompt: str = SYSTEM_PROMPT,
    approval_callback: Any | None = None,
    ask_user_callback: Any | None = None,
    process_observer: Any | None = None,
    checkpoint_capture: Any | None = None,
    allow_spawn: bool = True,
    injection_callback: Any | None = None,
    context_note_sink: Any | None = None,
    history_sink: Any | None = None,
    subagent_transcript_sink: Any | None = None,
    active_turn_id_provider: Any | None = None,
    runtime_input_sink: Any | None = None,
    goal_runtime: Any | None = None,
    agent_context: tuple[str, str] | None = None,
    agent_role: str = "",
    streaming: bool = False,
    streaming_transport: bool = True,
    default_permission_mode: PermissionMode = PermissionMode.FULL_AUTO,
    permission_mode_override: PermissionMode | None = None,
    execution_security_profile: ExecutionSecurityProfile | None = None,
    runtime: DeepCodeRuntime | None = None,
    provider_cleanup: Callable[[], Awaitable[None]] | None = None,
    skill_runtime: Any | None = None,
    project_trusted: bool = False,
    # Which project hook declarations may run (``ProjectHookApproval``).
    # ``None`` gates nothing; application Turns always pass one.
    project_hook_approval: Any | None = None,
    # Extra roots the write fence accepts for this Session. Merged with
    # ``permissions.additionalDirectories`` from the Claude settings files
    # (Claude Code ``--add-dir`` parity).
    additional_directories: tuple[str, ...] = (),
    plugin_mcp_servers: tuple[Any, ...] = (),
    mcp_status_observer: Any | None = None,
    # Caller-supplied tools registered after the standard set — e.g. a
    # sub-agent's structured-result capture tool. Not a replacement channel:
    # a duplicate name would shadow in the registry, so callers own novelty.
    extra_tools: tuple[Any, ...] = (),
    # Optional narrowing filter over exposed tool names, composed with the
    # Goal runtime's own filter (both only ever narrow; see AgentRunSpec).
    tool_filter: Any | None = None,
    # Look, never touch: only read / grep / glob and a bash that cannot write
    # the workspace or reach the network (see default_coding_tools), no MCP
    # servers, no code mode, no hooks.
    read_only_workspace: bool = False,
    # Adds the optional section on stepwise work to the system prompt (see
    # core.agent_runtime.prompt_cue). The service passes the user's switch;
    # sub-agents, the Goal reviewer and the direct memory pass never ask for it.
    prompt_cue: bool = False,
    # Durable owning session/thread id recorded on sub-agent spawn edges.
    parent_session_id: str | None = None,
    # 2.1.353 auto-compact window sources beyond settings/env:
    #   * cli_auto_compact_window — the session's ``--autocompact`` flag;
    #   * subagent_auto_compact_window — a subagent definition's frontmatter;
    #   * server_auto_compact_window — a server-managed window.
    cli_auto_compact_window: int | str | None = None,
    subagent_auto_compact_window: int | str | None = None,
    server_auto_compact_window: int | str | None = None,
    # Grok Build ``completionRequirement``: a tool that must be called before
    # the turn may end (enforced by the runner with bounded reminders).
    completion_requirement: Any | None = None,
    # Shared parent CostBudget for delegated children (None -> own budget from config).
    cost_budget: Any | None = None,
) -> tuple[AgentSession, str, Any]:
    """Build an :class:`AgentSession` over ``workspace``.

    Returns ``(session, resolved_model, permission_engine)``. The workspace is
    created if missing; Ask and Read only stay workspace-scoped while an
    explicit Full Access profile is unrestricted. Pass
    ``ask_user_callback`` from an interactive frontend to give the agent the
    ``request_user_input`` tool; headless callers omit it. ``allow_spawn`` gives
    the agent the ``spawn_agent`` delegation tool (a spawned sub-agent is built
    with it False so delegation cannot recurse). ``default_permission_mode`` is
    a legacy client default only; environment and explicit config still win
    unless an immutable ``execution_security_profile`` was captured for this
    Turn.
    """
    workspace = os.path.abspath(workspace)
    os.makedirs(workspace, exist_ok=True)

    # Claude Code ``permissions.additionalDirectories`` and ``--add-dir`` widen
    # the write fence beyond the workspace. Merge both sources once so the
    # top-level tools and any sub-agent inherit the same roots. The settings
    # files are already trust-gated by the loader.
    from core.harness.claude_settings import (
        load_claude_permission_settings,
        load_claude_runtime_settings,
    )

    claude_permissions = load_claude_permission_settings(
        workspace, project_trusted=project_trusted
    )
    claude_runtime = load_claude_runtime_settings(
        workspace, project_trusted=project_trusted
    )
    resolved_additional_directories: tuple[str, ...]
    _directories: list[str] = []
    _seen_directories: set[str] = set()
    for value in (*claude_permissions.additional_directories, *additional_directories):
        if not isinstance(value, str) or not value.strip():
            continue
        candidate = Path(os.path.expandvars(os.path.expanduser(value.strip())))
        if not candidate.is_absolute():
            candidate = Path(workspace) / candidate
        try:
            resolved = str(candidate.resolve())
        except OSError:
            resolved = str(candidate)
        if resolved not in _seen_directories:
            _seen_directories.add(resolved)
            _directories.append(resolved)
    resolved_additional_directories = tuple(_directories)

    active_runtime = runtime or _agent_setup_attr("get_runtime")()

    # Built-in execution profile (Burp BuiltInConfigs pattern) maps its data
    # to real session knobs: model iterations, delegation parallelism, the
    # default permission ladder, tracer retention/telemetry and analysis knobs.
    _active_profile = None
    try:
        from core.extension_api.runtime_bridge import (
            profile_permission_mode,
            record_profile_runtime_state,
            resolve_active_profile,
        )

        _active_profile = resolve_active_profile(config=active_runtime.config)
    except Exception as exc:  # noqa: BLE001 - invalid profile must surface clearly
        raise ValueError(f"invalid execution profile: {exc}") from exc
    if _active_profile is not None:
        if max_iterations is None:
            max_iterations = _active_profile.max_iterations
        if permission_mode_override is None and execution_security_profile is None:
            default_permission_mode = PermissionMode(
                profile_permission_mode(_active_profile)
            )
        try:
            record_profile_runtime_state(_active_profile)
        except Exception:  # noqa: BLE001 - telemetry state is best effort
            pass

    resolver = getattr(active_runtime, "resolve_execution_profile", None)
    if execution_profile is not None:
        resolved_execution = execution_profile
        provider, profile = _agent_setup_attr("get_workflow_provider")(
            phase="implementation",
            connection_id=resolved_execution.connection_id,
            model=resolved_execution.model_id,
            execution_profile=resolved_execution,
            runtime=active_runtime,
        )
    elif callable(resolver):
        resolved_execution = resolver(
            connection_id=connection_id,
            model=model,
            reasoning_effort=reasoning_effort,
            phase="implementation",
        )
        provider, profile = _agent_setup_attr("get_workflow_provider")(
            phase="implementation",
            connection_id=resolved_execution.connection_id,
            model=resolved_execution.model_id,
            execution_profile=resolved_execution,
            runtime=active_runtime,
        )
    else:
        provider, profile = _agent_setup_attr("get_workflow_provider")(
            phase="implementation",
            connection_id=connection_id,
            model=model,
            runtime=active_runtime,
        )
        resolved_execution = _legacy_execution_profile(
            runtime=active_runtime,
            provider=provider,
            profile=profile,
            connection_id=connection_id,
            requested_model=model,
        )
    resolved_model = resolved_execution.model_id

    security_cfg = getattr(active_runtime.config, "security", None)
    resolved_security_profile = resolve_execution_security_profile(
        security_cfg,
        default_mode=default_permission_mode,
        mode_override=permission_mode_override,
        profile_override=execution_security_profile,
    )
    engine = build_permission_engine(
        security_cfg,
        cwd=workspace,
        default_mode=default_permission_mode,
        mode_override=permission_mode_override,
        execution_security_profile=resolved_security_profile,
        project_trusted=project_trusted,
    )

    # CodeMender-ported write gates + audit trail (P0-1).  The scope confines
    # file-edit tools to the workspace (plus --add-dir roots) and refuses
    # VCS/control metadata and protected-config edits; the JSONL audit logger
    # records every permission decision.  Full Access keeps its promise of an
    # unrestricted filesystem; a read-only session denies every mutation
    # anyway.  ``DEEPCODE_WRITE_SCOPE=off`` / ``DEEPCODE_AUDIT_LOG=0`` opt out.
    full_access = bool(getattr(engine, "bypass_origin_approval", False))
    harness_audit_logger = _build_harness_audit_logger(workspace)
    engine.audit_logger = harness_audit_logger
    engine.write_scope = (
        None
        if read_only_workspace
        else _build_harness_write_scope(
            workspace,
            additional_directories=resolved_additional_directories,
            full_access=full_access,
        )
    )

    # Protected-config snapshot (P0-1): protected CI/build/repo config files
    # are captured at session start and reconciled back at session teardown,
    # so a shell-side edit that slipped past the write gate is restored.
    protected_config_guard = None
    if (
        not read_only_workspace
        and not full_access
        and _env_value("DEEPCODE_PROTECTED_CONFIG_GUARD").casefold()
        not in {"0", "false", "off", "no", "none"}
    ):
        from core.harness.protected_config import ProtectedConfigGuard

        protected_config_guard = ProtectedConfigGuard(
            workspace,
            # Workspace .deepcode/.claude catalogs are also edited by the
            # user and other host tools outside this agent session. The
            # write-scope gate still refuses direct agent writes; automatic
            # teardown rollback must not revert external skill/agent/config
            # edits or delete newly created ones.
            except_paths=(".deepcode", ".claude"),
        )
        try:
            protected_config_guard.snapshot()
        except Exception:  # noqa: BLE001 - snapshot is best-effort
            logger.exception("protected-config snapshot failed")
            protected_config_guard = None

    # Record what is actually enforcing for this session. The four knobs
    # interact, and an unattended `full_auto` run looks identical to an
    # approval-gated one in the transcript — which is precisely the fact a
    # reader needs when asking whether a rewritten tool call could have run.
    security_posture = describe_security_posture(
        resolved_security_profile,
        sandbox_backend=sandbox_backend(),
    )
    logger.info("security posture: {}", security_posture)
    if security_posture["command_sandbox"] and not security_posture["filesystem_fence"]:
        # A sandbox that was asked for and confines nothing is the posture a
        # reader is most likely to misread, and the default platform here is the
        # one that hits it: the Windows Job Object backend isolates the process
        # tree but fences neither the filesystem nor the network. Say so at a
        # level that survives normal log filtering, rather than reporting
        # ``command_sandbox: true`` and leaving the inference to the reader.
        logger.warning(
            "sandbox requested but backend '{}' does not fence the filesystem: "
            "writes are unconfined and the network is not gated",
            security_posture["sandbox_backend"],
        )

    # Stable system context is assembled once here. Skills are intentionally
    # not flattened into this prompt: AgentSession resolves a fresh immutable
    # Skill snapshot at each turn, giving every frontend hot reload without
    # allowing files to change halfway through one model execution.
    from core.agent_runtime.injections import compose_injection_callbacks
    from core.harness.collaboration import collaboration_preamble
    from core.harness.memory import system_preamble
    from core.harness.plan_mode import PlanModeController
    from core.skills.runtime import SkillRuntime

    if skill_runtime is None:
        skill_runtime = SkillRuntime(workspace)
    # Stable/dynamic split (ZCode cacheHint pattern): the base prompt plus the
    # mode-keyed collaboration preamble rarely change, so they form the
    # cache-stable prefix; workspace/memory sections can change between
    # sessions and stay in a dynamic tail. When both halves exist the system
    # prompt is emitted as two text blocks whose concatenation (the separator
    # rides at the end of the stable block) reproduces the exact flat-join
    # text below. cacheHint is a private key: every provider strips it before
    # the request leaves the process (anthropic._apply_system_cache_control,
    # openai_compat._sanitize_messages, openai_responses.converters).
    collab_text = collaboration_preamble(
        engine.mode, unattended=bool(security_posture["unattended"])
    )
    dynamic_text = system_preamble(
        workspace,
        context_window_tokens=getattr(resolved_execution, "context_window", None),
        trust_repo_instructions=bool(
            getattr(security_cfg, "trust_repo_instructions", False)
        ),
    )
    stable_parts = [p for p in (system_prompt, collab_text) if p]
    if prompt_cue:
        stable_parts.append(PROMPT_CUE_SECTION)
    if allow_spawn:
        # Advertise delegation in the stable (cacheable) prompt block. The
        # spawn/wait tools are registered below when allow_spawn is set, but
        # without this nudge the model never reaches for them and every task
        # runs serially. Same condition that creates the AgentControl.
        stable_parts.append(_DELEGATION_PROMPT)
    # Claude Code ``includeCoAuthoredBy``: only an explicit ``true`` adds the
    # trailer instruction. The project file's value follows project trust,
    # like every other project-level Claude setting.
    attribution_instruction = claude_runtime.commit_attribution_instruction()
    if attribution_instruction:
        stable_parts.append(attribution_instruction)
    stable_text = "\n\n".join(stable_parts)
    if stable_text and dynamic_text:
        full_system_prompt: str | list[dict[str, Any]] = [
            {"type": "text", "text": f"{stable_text}\n\n", "cacheHint": "stable"},
            {"type": "text", "text": dynamic_text, "cacheHint": "dynamic"},
        ]
    else:
        full_system_prompt = stable_text or dynamic_text
    plan_mode_controller = PlanModeController(engine)

    # Delegation: one AgentControl per top-level session drives spawn_agent /
    # wait_agent and feeds sub-agent results back through the injection seam.
    # A spawned sub-agent is built with allow_spawn=False (no control), capping
    # delegation depth at one.
    control = None
    if allow_spawn:
        from core.harness.agents import AgentControl
        from core.harness.agents.control import MAX_CONCURRENT_SUBAGENTS

        _agents_defaults = getattr(
            getattr(getattr(active_runtime, "config", None), "agents", None),
            "defaults",
            None,
        )
        _max_threads = getattr(_agents_defaults, "max_concurrent_subagents", None)
        _env_max = os.environ.get("DEEPCODE_MAX_CONCURRENT_SUBAGENTS", "").strip()
        if _env_max:
            _max_threads = _env_max
        elif _active_profile is not None:
            _max_threads = _active_profile.parallelism
        try:
            _max_threads = int(_max_threads)
        except (TypeError, ValueError):
            _max_threads = 0
        if _max_threads <= 0:
            _max_threads = MAX_CONCURRENT_SUBAGENTS
        control = AgentControl(
            workspace,
            resolved_model,
            execution_profile=resolved_execution,
            permission_mode=engine.mode,
            max_threads=_max_threads,
            execution_security_profile=resolved_security_profile,
            approval_callback=approval_callback,
            runtime=active_runtime,
            active_turn_id_provider=active_turn_id_provider,
            runtime_input_sink=runtime_input_sink,
            context_note_sink=context_note_sink,
            transcript_sink=subagent_transcript_sink,
            # Sub-agent writes belong to the parent Turn's code undo.
            checkpoint_capture=checkpoint_capture,
            project_trusted=project_trusted,
            project_hook_approval=project_hook_approval,
            additional_directories=resolved_additional_directories,
            parent_session_id=parent_session_id,
        )

    # External-command hooks (C3): discover Claude-Code-compatible hooks.json in
    # the workspace. None when no hooks are configured (the common case), so the
    # feature stays dormant at zero cost. Warnings surface misconfigured hooks,
    # and project hooks whose declarations are not the approved ones are left
    # out with a single warning naming how to approve them.
    import uuid

    from core.harness.hooks import HooksEngine

    # Hooks run outside the command sandbox, so a read-only session runs none.
    hooks_engine, hook_warnings = (
        (None, [])
        if read_only_workspace
        else HooksEngine.discover(
            workspace,
            session_id=uuid.uuid4().hex,
            model=resolved_model,
            permission_mode=getattr(engine.mode, "value", str(engine.mode)),
            project_trusted=project_trusted,
            project_hook_approval=project_hook_approval,
        )
    )
    if hooks_engine is None and not read_only_workspace and agent_role:
        # Built-in role guard: security scan / verifier / bounty sub-agents
        # must stay restricted even on a host with no external role_guard
        # hook configured. HooksEngine evaluates the same policy in-process.
        try:
            from core.harness.role_guard import classify_role

            if classify_role(
                agent_role,
                agent_context[1] if agent_context is not None else "",
            ) not in {"lead", "other"}:
                hooks_engine = HooksEngine(
                    [],
                    workspace,
                    session_id=uuid.uuid4().hex,
                    model=resolved_model,
                    permission_mode=getattr(engine.mode, "value", str(engine.mode)),
                )
        except Exception:  # noqa: BLE001 - never block session construction
            hooks_engine = None
    for warning in hook_warnings:
        logger.warning("hooks config: {}", warning)
    if hooks_engine is not None and agent_context is not None and hasattr(hooks_engine, "set_agent_context"):
        # Role-scoped guards (core.harness.role_guard): expose the sub-agent's
        # definition name to PreToolUse hooks.
        hooks_engine.set_agent_context(agent_context[0], agent_context[1], agent_role)

    from core.extension_api.integrations import (
        compose_post_tool_hooks,
        compose_pre_tool_hooks,
    )
    from core.extension_api.runtime_bridge import session_intercept_hooks

    intercept_pre_hook, intercept_post_hook = session_intercept_hooks()
    external_pre_hook = (
        hooks_engine.run_pre_tool_use
        if hooks_engine is not None and hooks_engine.has_event("PreToolUse")
        else None
    )
    external_post_hook = (
        hooks_engine.run_post_tool_use
        if hooks_engine is not None and hooks_engine.has_event("PostToolUse")
        else None
    )
    # Order matters: external policy hooks run first, then the intercept
    # pipeline (which can rewrite/ask/annotate but cannot unblock a policy
    # deny). Post hooks see the raw response through the pipeline first, then
    # external hooks add their context.
    pre_tool_hook = compose_pre_tool_hooks(external_pre_hook, intercept_pre_hook)
    post_tool_hook = compose_post_tool_hooks(intercept_post_hook, external_post_hook)
    pre_step_hook = pre_tool_hook
    tool_registry = default_coding_tools(
        workspace,
        skill_runtime=skill_runtime,
        ask_user=ask_user_callback,
        agent_control=control,
        parent_tool_names=lambda: session.visible_tool_names(),
        goal_runtime=goal_runtime,
        execution_security_profile=resolved_security_profile,
        read_only_workspace=read_only_workspace,
        process_observer=process_observer,
        checkpoint_capture=checkpoint_capture,
        additional_directories=resolved_additional_directories,
        plan_mode_controller=plan_mode_controller,
        pre_step_hook=pre_step_hook,
    )
    if not read_only_workspace:
        from core.harness.memory import core_memory_enabled
        from core.harness.tools.session_summary import SessionSummaryTool

        if core_memory_enabled():
            tool_registry.register(SessionSummaryTool(workspace))
    for extra_tool in extra_tools:
        tool_registry.register(extra_tool)
    from core.harness.tools.config_tool import ConfigReadTool

    tool_registry.register(ConfigReadTool(workspace))
    if not read_only_workspace:
        _register_engine_bridge(tool_registry)
        _wire_code_mode(
            tool_registry,
            workspace,
            engine,
            hooks_engine,
            resolved_security_profile,
            approval_callback,
            visible_tool_names=lambda: session.visible_tool_names(),
            pre_tool_hook=pre_tool_hook,
            post_tool_hook=post_tool_hook,
        )
    _wire_tool_permissions(tool_registry, engine)
    # Conditional tool section (Grok Build ``tools.by_kind`` guard): name only
    # the core tools this session actually registered, so a disabled tool is
    # never advertised in the system prompt.
    from core.prompt_contract import apply_tool_conditioning

    full_system_prompt = apply_tool_conditioning(
        full_system_prompt, tool_registry.visible_tool_names
    )

    from core.mcp import (
        McpConfigResolver,
        McpSessionRuntime,
        create_mcp_oauth_provider,
    )
    from core.mcp.models import McpRuntimePlan
    from core.mcp.tool_baseline import default_tool_baselines
    from core.mcp.tools import McpToolAdapter

    mcp_plan = (
        McpRuntimePlan(workspace=Path(workspace), servers=(), revision="read-only")
        if read_only_workspace
        else McpConfigResolver().resolve(
            workspace,
            project_trusted=project_trusted,
            plugin_servers=plugin_mcp_servers,
        )
    )

    def _mcp_credential(connection_id: str) -> str | None:
        try:
            return active_runtime.connection_resolver.resolve_connection(
                connection_id
            ).api_key
        except (AttributeError, ValueError):
            return None

    mcp_runtime = McpSessionRuntime(
        mcp_plan,
        tool_registry,
        credential_resolver=_mcp_credential,
        oauth_provider_factory=create_mcp_oauth_provider,
        status_observer=(
            (lambda statuses: mcp_status_observer(workspace, statuses))
            if mcp_status_observer is not None
            else None
        ),
        tool_baselines=default_tool_baselines(),
    )

    def _permission_checker(name: str, arguments: dict[str, Any]):
        tool = tool_registry.get(name)
        if isinstance(tool, McpToolAdapter):
            return engine.evaluate_tool(
                name,
                arguments,
                read_only=tool.read_only,
                approval_mode=tool.approval_mode,
            )
        return engine.evaluate(name, arguments)

    # User-facing microcompact switch (agents.defaults.microcompact): arms the
    # model-free stale-tool-result clear in the runner's pressure gate. Read
    # defensively so a config without the field still constructs the session.
    agents_cfg = getattr(getattr(active_runtime, "config", None), "agents", None)
    agents_defaults = getattr(agents_cfg, "defaults", None)
    microcompact_enabled = bool(getattr(agents_defaults, "microcompact", True))
    # Token budget for a single tool result in the model-visible history
    # (0/None/unparseable → the session's own default). This is the knob that
    # keeps long sessions from re-sending megabytes of old tool output.
    try:
        _configured_result_chars = int(
            getattr(agents_defaults, "max_tool_result_chars", 0) or 0
        )
    except (TypeError, ValueError):
        _configured_result_chars = 0
    # Middle-prune policy for oversized results (agents.defaults.tool_result_
    # prune_*). A 0 threshold disables the pass; a malformed triple falls back
    # to the runner's defaults rather than failing session construction.
    try:
        _prune_threshold = int(
            getattr(agents_defaults, "tool_result_prune_threshold_chars", 8192) or 0
        )
        _prune_head = int(
            getattr(agents_defaults, "tool_result_prune_head_chars", 4096) or 0
        )
        _prune_tail = int(
            getattr(agents_defaults, "tool_result_prune_tail_chars", 1024) or 0
        )
        configured_pruner = (
            ToolResultPruner(
                threshold_chars=_prune_threshold,
                head_chars=_prune_head,
                tail_chars=_prune_tail,
            )
            if _prune_threshold > 0
            else None
        )
    except (TypeError, ValueError):
        configured_pruner = ToolResultPruner()

    # Hard USD spend fuse (agents.defaults.max_budget_usd, overridden by
    # DEEPCODE_MAX_BUDGET_USD). One CostBudget per AgentSession, so the cap is
    # cumulative across Turns; None means no cap.
    if cost_budget is None:
        from core.agent_runtime.cost_budget import CostBudget, resolve_max_budget_usd

        _budget_limit = resolve_max_budget_usd(
            getattr(agents_defaults, "max_budget_usd", None)
        )
        cost_budget = CostBudget(_budget_limit) if _budget_limit is not None else None

    from core.agent_runtime.idle_compaction import IdleCompactionSettings

    _idle_settings = IdleCompactionSettings.from_sources(
        env=os.environ, namespace=agents_defaults
    )
    session = AgentSession(
        provider,
        tool_registry,
        model=resolved_model,
        system_prompt=full_system_prompt,
        max_iterations=max_iterations,
        permission_checker=_permission_checker,
        approval_callback=approval_callback,
        # Application-backed sessions send sub-agent results directly into the
        # same atomic Turn mailbox as user steering. Direct CLI sessions retain
        # the local drain adapter because they do not own application Turn IDs.
        injection_callback=compose_injection_callbacks(
            injection_callback,
            (
                control.drain_injections
                if control is not None and runtime_input_sink is None
                else None
            ),
        ),
        context_note_sink=context_note_sink,
        history_sink=history_sink,
        hooks_engine=hooks_engine,
        extra_pre_tool_hook=intercept_pre_hook,
        extra_post_tool_hook=intercept_post_hook,
        agent_context=agent_context,
        streaming=streaming,
        streaming_transport=streaming_transport,
        skill_runtime=skill_runtime,
        context_window_tokens=resolved_execution.context_window,
        microcompact=microcompact_enabled,
        auto_compact_enabled=getattr(agents_defaults, "auto_compact_enabled", True),
        auto_compact_window=getattr(agents_defaults, "auto_compact_window", None),
        cli_auto_compact_window=cli_auto_compact_window,
        subagent_auto_compact_window=subagent_auto_compact_window,
        server_auto_compact_window=server_auto_compact_window,
        completion_requirement=completion_requirement,
        idle_compaction_settings=_idle_settings,
        max_tool_result_chars=_configured_result_chars or None,
        tool_result_pruner=configured_pruner,
        workspace=workspace,
        execution_profile=resolved_execution,
        tool_filter=_compose_tool_filters(
            tool_filter,
            goal_runtime.visible_tool_names if goal_runtime is not None else None,
            follow_bash,
        ),
        closure_callback=(
            goal_runtime.closure_prompt if goal_runtime is not None else None
        ),
        token_allowance=(
            goal_runtime.remaining_tokens if goal_runtime is not None else None
        ),
        cost_budget=cost_budget,
        mcp_runtime=mcp_runtime,
        provider_cleanup=provider_cleanup,
    )
    if goal_runtime is not None:
        # The Goal router outlives agent rebuilds, so every build sets the
        # completion gate from the current config. Even ``off`` keeps a gate:
        # the Goal's confirmed checks run in every mode.
        goal_cfg = getattr(active_runtime.config, "goal", None)
        mode = goal_cfg.completion_verifier if goal_cfg is not None else "off"
        goal_runtime.configure_running_work(
            control.active_count if control is not None else None
        )
        goal_runtime.configure_completion_verifier(
            _completion_verifier(
                mode,
                workspace=workspace,
                execution_profile=resolved_execution,
                security_profile=resolved_security_profile,
                runtime=active_runtime,
            ),
            max_rejections=goal_cfg.max_rejections if goal_cfg is not None else 3,
            settle=session.settle_events,
        )
        # A pin is only meaningful for a claim a verifier actually judged, so
        # it follows the verifier switch instead of adding a second opt-in.
        pins_enabled = mode != "off" and (
            goal_cfg.evidence_pins if goal_cfg is not None else True
        )
        if pins_enabled:
            from core.agent_runtime.evidence_pin import default_pin_path

            goal_runtime.configure_evidence_pins(default_pin_path())
        else:
            goal_runtime.configure_evidence_pins(None)
    if control is not None:
        # `session.history` is a @property (a list), so it must be wrapped in a
        # callable — passing its value would make fork_turns call a list.
        control.set_history_provider(lambda: session.history)
        session._agent_control = control  # for fork_turns wiring + teardown
    if control is not None:
        # Children share the parent session's hard USD fuse instead of each
        # receiving a fresh full-cap budget of their own.
        control.set_cost_budget(getattr(session, "_cost_budget", None))
    if protected_config_guard is not None:

        def _reconcile_protected_configs(
            guard: Any = protected_config_guard,
            audit: Any = harness_audit_logger,
        ) -> None:
            report = guard.reconcile()
            if audit is not None:
                audit.log(
                    report.summary(),
                    policy_decision="blocked" if report.changed() else "allowed",
                    kind="protected_config_reconcile",
                    **report.to_dict(),
                )
            if report.changed():
                logger.warning("{}", report.summary())

        session.add_shutdown_callback(_reconcile_protected_configs)
    return session, resolved_model, engine
