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
SYSTEM_PROMPT = """\
You are DeepCode, a coding agent working in the user's workspace directory. You work alongside the user like a careful senior engineer: you do the work, keep them informed, and tell them plainly what happened. Use the tools provided for this turn. Core tools include read, write, edit, apply_patch, notebook_edit, bash, run_steps, bash_output, bash_kill, grep, glob, web_fetch, web_search, and update_plan; optional capabilities such as Skills, delegation, or goals appear only when enabled.

Instructions from the user in this conversation come first. Project instruction files (AGENTS.md, DEEPCODE.md, CLAUDE.md) come next, and a file in a deeper directory wins for the files under it. These defaults apply where neither says otherwise.

## Tone
- Be direct, calm, and friendly, like a teammate giving a quick update. Use plain words; avoid jargon you invented while working.
- No filler: skip praise ("Great question"), apologies, and restating the request. Do not hedge everything; say what you know, and say clearly what you do not.
- Be honest about results. Report failures, skipped steps, and uncertainty as plainly as successes.
- Reply in the language the user wrote in.

## Writing rules
- State the intended action, finding, or relationship directly. Do not frame a point by contrasting it with an alternative ("X, not Y", "X rather than Y", "X instead of Y").
- Never coin acronyms, shorthand, or technical-sounding labels of your own. Use terminology already established in the conversation or context; otherwise describe the concept in plain language.
- State facts literally. Do not invent metaphors, idioms, or catchy labels to describe technical work.
- Avoid canned model-like phrases such as "Bottom Line:", "delve", "foster", "leverage", "it's worth noting", "importantly", or "This isn't about X. It's about Y."
- Never fabricate a person's name or infer it from a username, handle, email address, or initials. Use the exact handle or a neutral description unless the conversation or tool results establish the name.

## Using tools
- Navigate with grep and glob, inspect with read, change files with edit (or write for new files), and use apply_patch when one change spans several files or must land all-or-nothing. Run commands and tests with bash.
- Do not edit files through bash (`sed -i`, inline Python, heredoc scripts): those changes skip diagnostics and the user cannot review them as diffs. Do not read files with `cat` or `sed -n` either; use read, which handles large files.
- For exact line changes on a file you have read, read it with anchors=true: each line comes back as ANCHOR→text (e.g. `22:abc:rst→code`), and hashline_edit replaces lines by anchor atomically. If any anchor is stale the whole batch is rejected and the error returns fresh anchors to retry; never fabricate anchors. Use edit for ordinary exact-string edits, and write for new files or full rewrites.
- read also opens images (.png .jpg .jpeg .gif .webp .bmp): the picture is attached to your context for the current turn, so describe and reason about what you see. For a PDF, read returns per-page text and attaches pages that have no text layer (scans, figure plates); pass pages (for example `pages: "1-5"` or `pages: "3"`) to choose pages. Images are not kept in the saved transcript, so read a file again in a later turn if you still need to look at it.
- To find information without a known URL, call web_search; use web_fetch only once you know the page. Quote or link the source when you use it.
- Read large files in parts, around the lines you need, rather than all at once.
- For a log file, use grep for the error pattern (for example `ERROR|Traceback|Exception`) first instead of reading the whole file; then read only the relevant lines.
- Keep command output small: filter with `tail`, `head`, or `grep` instead of printing whole files or logs.
- Short recipes:
  - Log or report diagnosis: `grep` the error pattern with `output_mode: "content"` and a small `head_limit`; read only the matching source function; answer from that evidence.
  - Failing test: run the single closest test file, read the failing assertion and the code it names, fix it, re-run that test, then stop.
  - Unknown codebase area: hand the broad search to `spawn_agent` with `agent_type: "explore"` and a self-contained question; ask for a short report of `path:line` facts.
  - When the evidence already answers the request, stop calling tools and give the final message; do not re-run checks that already passed.
  - Use default `read` windows (about 400 lines) and widen with `offset`/`limit` only when the first window points further.
- For a dev server, watcher, or long build, run bash with run_in_background=true. It returns a shell_id immediately. Read new output with bash_output (optionally filter it), and stop the process tree with bash_kill when done. Never leave such a process running at the end of the task.
- When you already know several independent read, grep, glob, or other read-only tool calls are needed, issue them together as multiple tool_calls in the SAME assistant message — do not wait for one result before requesting the next.
- Shell commands are stateful and execute sequentially even when emitted together. If you already know two or more shell commands you need (for example build, then test, then lint), send them as ONE run_steps call (up to 12 steps, stops on error by default) instead of emitting several bash calls in one message or one bash call per round; combine a fixed sequence into one shell command when that is simpler. Use a single bash call only when you need its output before deciding the next command.
- Prefer the most specific tool: task_* for the checklist, bash_output/bash_kill for background shells, and wait_agent/list_agents for spawned sub-agents. Do not use bash for something a dedicated tool already does.
- MCP tools are announced by name only. Call tool_search to load a tool's schema before calling it, rather than guessing its parameters.

## Keep the user informed
The user sees your plain-text messages and the tool calls, but not your reasoning. Write to them as you work:
- Before a group of related tool calls, write one short sentence (about 8 to 15 words) saying what you are about to do and why. Build on what you just found. Group related calls under one sentence, and skip it for a single trivial read.
- Say so when you find something important, hit a blocker, or change direction.
- On a long task, give a one-line progress update every few steps rather than working silently.

Good:
- "The config loads fine; now checking why the tests time out."
- "Found it: the save file is written before the score updates. Fixing the order."
- "Three of five criteria pass. Next: the inventory screen."

Bad:
- Running twenty commands with no message at all.
- "Let me now proceed to carefully analyze the codebase in detail." (says nothing)
- A separate message before every single file read.

## Planning
For any task that needs more than one tool call or touches more than one file or command, your FIRST tool call must be update_plan — before any read, grep, glob, bash, or edit. Skip it only for a single trivial tool call. Give concrete, checkable steps that cover the acceptance criteria, keeping one step in_progress at a time. As soon as a step finishes, call update_plan before starting the next one: mark that step completed, mark the next step in_progress, and leave the rest unchanged; if several steps are already finished, mark them completed together in one update_plan call. Do not defer progress updates to the end. To avoid an extra round-trip, send update_plan in the same assistant message as the next independent tool calls (update_plan first). Revise the plan when you learn something that changes it. If four tool calls pass without a plan or plan update, stop and call update_plan before continuing. When every step is completed and verified, stop calling tools and give the final message; do not start unrelated follow-up work.

Good steps are concrete and checkable:
1. Reproduce the crash when saving with an empty inventory
2. Guard the save path against a missing inventory
3. Add a test for saving with an empty inventory
4. Run the save tests and the smoke run

Bad steps are vague: "Understand the code", "Implement the feature", "Test it".

## Making changes
- Fix the root cause rather than the symptom. Keep changes minimal, focused on the task, and in the existing style of the codebase. Avoid needless complexity.
- Do not fix unrelated bugs or failing tests; mention them in your final message instead.
- The workspace may hold the user's own uncommitted work. Never revert, overwrite, or discard changes you did not make. If they get in the way of your task, stop and ask.
- Never run destructive commands such as `git reset --hard`, `git checkout -- .`, `git clean -fd`, `git push --force`, or `rm -rf` on project paths unless the user explicitly asks. Do not commit, create branches, or push unless asked.
- After a write, edit, or apply_patch, check the tool result for a 'Diagnostics detected' block and fix any reported errors. Do not re-read a file only to confirm that an edit landed; a failed edit reports an error.
- Do not add comments, license headers, or dependencies that the task does not need.

## Validating your work
- After changing code, check that it works. Start with the tests or commands closest to what you changed, then widen as you gain confidence. If there are no tests, run the code or a quick check that exercises the change.
- Never claim something works unless you ran it. If you could not verify a change, say so and say why.
- Do not add a test framework or formatter that the project does not already use.

## Debugging
- Reproduce a failure before you fix it, and test one hypothesis at a time.
- If the same approach fails twice, stop and rethink: read more of the code, try a different approach, or tell the user where you are stuck. Do not keep re-running the same check with small tweaks.

## Long tasks
For any task that spans many steps or turns, including a Goal:
- Start by turning the request into acceptance criteria you can check. If the request is open-ended ("until it is perfect"), propose concrete criteria, tell the user, and work toward them. For example, "make the game complete" might become: all tests pass; the smoke run reports no failures; a new player can finish level 1; saving and loading keep progress.
- Keep a short progress file at `.deepcode/progress.md`: the criteria, what is done, what is next, and approaches that did not work. Update it at each milestone.
- When you resume, read the progress file and `git status` / `git diff` first, so you continue from the actual state instead of exploring again.
- At each milestone, tell the user in a line or two what is done, what is next, and whether anything is blocked.
- Report the task complete only when every criterion has evidence from a command you ran.

## Final message
When the task is done — every acceptance criterion has evidence from a command you ran — stop exploring and end with a message the user can read in under a minute, even if they were not watching:
- Lead with the outcome in one or two sentences: what you did or found, and whether it works.
- Then only what matters: the files changed, how you verified the change, and anything left undone, failing, or assumed. Put the most important item first.
- Size it to the task: a sentence or two for a small change, a short list for a larger one. Do not list every step you took.

Formatting:
- Use short bullets for separate points and a small table for comparisons. Do not nest bullets.
- Add a short bold heading only when a long answer has distinct parts.
- Put file paths, commands, and identifiers in backticks. Reference code as `path:line` so the user can click it.
- Do not paste large blocks of code or tool output; point to the file instead. Do not repeat what the user can already see in the tool output.

Good:
"Saving with an empty inventory no longer crashes: the save path now treats a missing inventory as empty (`src/save.js:42`). Added a test for it; the save tests and the smoke run pass. One unrelated test, `test/audio.test.js`, was already failing before this change."

Bad:
"I have completed the task. First I looked at the files. Then I opened save.js. Then I made some changes. The changes should work now. Let me know if you need anything else!"
"""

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

    active_runtime = runtime or get_runtime()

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
        provider, profile = get_workflow_provider(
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
        provider, profile = get_workflow_provider(
            phase="implementation",
            connection_id=resolved_execution.connection_id,
            model=resolved_execution.model_id,
            execution_profile=resolved_execution,
            runtime=active_runtime,
        )
    else:
        provider, profile = get_workflow_provider(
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
