"""HooksEngine — dispatch events to configured hook handlers (C3).

Ports the reference agent's ``registry.rs`` + ``engine/mod.rs`` +
``dispatcher.rs`` + per-event fold. For each event the engine:

1. **selects** handlers by event name and matcher (a tool name for tool
   events, the source string for ``SessionStart``);
2. **executes** the selected commands concurrently, feeding each the JSON
   payload on stdin;
3. **folds** their decisions in declaration order — block if *any* blocks
   (first block's reason wins), accumulate every ``additionalContext``, and
   take the last-completed ``updatedInput`` rewrite.

The engine is created once per session (it holds ``cwd`` + ``session_id``); an
empty handler list makes every ``run_*`` a cheap no-op.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from dataclasses import dataclass, field
from typing import Any

from loguru import logger

from core.harness.hooks.discovery import Handler, discover_hooks
from core.harness.hooks.events import matches_matcher
from core.harness.hooks.execution import (
    HandlerDecision,
    parse_handler_output,
    run_command,
)
from core.harness.hooks.trust import ProjectHookApproval

_TOOL_EVENT_NAMES = frozenset({"PreToolUse", "PostToolUse", "PermissionRequest"})
# Claude-compatible hooks spell tool names in TitleCase while DEEPCODE's
# registry uses lowercase ids (write/edit/apply_patch). Match both spellings
# so existing .claude/settings.json hooks do not silently become dead rules.
_TOOL_MATCHER_ALIASES: dict[str, tuple[str, ...]] = {
    "bash": ("Bash",),
    "powershell": ("PowerShell",),
    "read": ("Read",),
    "write": ("Write",),
    "edit": ("Edit",),
    "apply_patch": ("MultiEdit", "ApplyPatch"),
    "notebook_edit": ("NotebookEdit",),
    "hashline_edit": ("Edit", "HashlineEdit"),
    "grep": ("Grep",),
    "glob": ("Glob",),
    "bash_output": ("BashOutput",),
    "bash_kill": ("BashKill",),
    "task_stop": ("TaskStop",),
}


def _tool_matcher_candidates(tool_name: str | None) -> tuple[str, ...]:
    if tool_name is None:
        return ()
    raw = str(tool_name)
    candidates = [raw]
    lowered = raw.lower()
    if lowered != raw:
        candidates.append(lowered)
    for alias in _TOOL_MATCHER_ALIASES.get(lowered, ()):
        if alias not in candidates:
            candidates.append(alias)
    return tuple(candidates)


_MAX_BACKGROUND_HOOKS = 32


@dataclass(slots=True)
class _FoldedOutcome:
    block: bool = False
    block_reason: str | None = None
    additional_contexts: list[str] = field(default_factory=list)
    updated_input: dict[str, Any] | None = None
    ask: bool = False
    ask_reason: str | None = None
    system_messages: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


# Public per-event outcomes (only the fields a caller acts on).


@dataclass(slots=True)
class PreToolUseOutcome:
    block: bool = False
    block_reason: str | None = None
    additional_contexts: list[str] = field(default_factory=list)
    updated_input: dict[str, Any] | None = None
    # A hook requested human confirmation. The runner forces its ordinary
    # approval path to ``ask`` so an engine ``allow`` cannot skip it.
    ask: bool = False
    ask_reason: str | None = None


@dataclass(slots=True)
class PostToolUseOutcome:
    block: bool = False
    block_reason: str | None = None
    additional_contexts: list[str] = field(default_factory=list)


@dataclass(slots=True)
class ContextOutcome:
    """SessionStart / UserPromptSubmit: inject context, maybe block (prompt)."""

    block: bool = False
    block_reason: str | None = None
    additional_contexts: list[str] = field(default_factory=list)


@dataclass(slots=True)
class StopOutcome:
    block: bool = False  # block == "do not stop; keep going"
    block_reason: str | None = None


@dataclass(slots=True)
class PermissionRequestOutcome:
    """A hook verdict in the approval path: allow / deny / no verdict (None)."""

    decision: str | None = None  # "allow" | "deny" | None
    message: str = ""


class HooksEngine:
    """Per-session dispatcher over discovered hook handlers."""

    def __init__(
        self,
        handlers: list[Handler],
        cwd: str,
        session_id: str,
        *,
        model: str = "",
        permission_mode: str = "default",
        context_window_size: int = 0,
    ) -> None:
        # Blocked handlers exist for reporting only; the engine never dispatches
        # them, so it only ever holds runnable ones.
        self._handlers = [handler for handler in handlers if not handler.blocked]
        self._cwd = cwd
        self._session_id = session_id
        self._model = model
        self._permission_mode = permission_mode
        # 2.1.347: hooks receive the session's context window size alongside
        # the model name. The session sets it once its window is resolved.
        self._context_window_size = int(context_window_size or 0)
        # Sub-agent identity (role name) for role-scoped guards. Only set for
        # spawned sub-agents; main sessions leave these empty so role_guard is
        # a no-op unless a role is explicitly known.
        self._agent_id = ""
        self._agent_type = ""
        self._agent_role = ""
        # Set by the session once its provider is available: model-backed
        # ``prompt`` / ``agent`` handlers run through this callable.
        self._prompt_runner: Any | None = None
        # Fire-and-forget hook tasks (``"async": true``). Held so the event loop
        # never garbage-collects a running task; discarded on completion.
        self._background_tasks: set[asyncio.Task[Any]] = set()
        # CLAUDE_ENV_FILE (Claude Code 2.1.347): SessionStart hooks may append
        # ``export KEY=VALUE`` lines to this file; the engine applies them and
        # rewrites the baseline before every dispatch so a re-run on resume /
        # compaction never duplicates previously appended lines.
        self._hook_env_file: str | None = None
        self._hook_env_values: dict[str, str] = {}

    def _write_hook_env_file(self) -> None:
        """Rewrite CLAUDE_ENV_FILE as the canonical, deduplicated baseline."""
        if self._hook_env_file is None:
            return
        lines = [
            f"export {key}={json.dumps(value)}"
            for key, value in sorted(self._hook_env_values.items())
        ]
        with open(self._hook_env_file, "w", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + ("\n" if lines else ""))

    def _prepare_hook_env_file(self) -> dict[str, str]:
        """Return the child env extras carrying ``CLAUDE_ENV_FILE``.

        The file is rewritten from the currently applied values first, so an
        append-only hook re-run on resume/compaction starts from a clean
        baseline instead of stacking duplicate lines.
        """
        import tempfile

        if self._hook_env_file is None:
            fd, path = tempfile.mkstemp(
                prefix="deepcode-claude-env-", suffix=".sh"
            )
            os.close(fd)
            self._hook_env_file = path
        self._write_hook_env_file()
        return {"CLAUDE_ENV_FILE": self._hook_env_file}

    def _absorb_hook_env_file(self) -> None:
        """Apply KEY=VALUE lines a hook appended to ``$CLAUDE_ENV_FILE``."""
        if not self._hook_env_file:
            return
        from pathlib import Path

        try:
            text = Path(self._hook_env_file).read_text(
                encoding="utf-8", errors="replace"
            )
        except OSError:
            return
        for raw in text.splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[len("export ") :].strip()
            if "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip()
            if not key.isidentifier() or key.startswith("CLAUDE_ENV_FILE"):
                continue
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                value = value[1:-1]
            self._hook_env_values[key] = value
            os.environ[key] = value
        # Normalize: one line per key, so repeated SessionStart hooks never
        # accumulate duplicate appends (changelog 2.1.347).
        self._write_hook_env_file()

    @classmethod
    def discover(
        cls,
        workspace: str,
        session_id: str,
        home: str | None = None,
        *,
        model: str = "",
        permission_mode: str = "default",
        project_trusted: bool = False,
        project_hook_approval: ProjectHookApproval | None = None,
    ):
        """Build an engine for ``workspace``, or ``None`` if no hooks configured.

        ``project_trusted`` gates workspace-supplied config: handlers from an
        untrusted project are discovered but marked blocked, and are therefore
        never dispatched (see :func:`discover_hooks`).

        With ``project_hook_approval``, project hooks run only while their
        declaration digest is the approved one (see
        :mod:`core.harness.hooks.trust`); without it, nothing is gated.
        """
        result = discover_hooks(
            workspace,
            home=home,
            project_trusted=project_trusted,
            project_hook_approval=project_hook_approval,
        )
        if all(handler.blocked for handler in result.handlers):
            # Nothing runnable — including the "no hooks configured" case, where
            # the list is empty. Behave exactly like the dormant feature so the
            # caller skips hook wiring entirely. Warnings are still returned so a
            # blocked project reports *why* its hooks did not run.
            return None, result.warnings
        engine = cls(
            result.handlers,
            workspace,
            session_id,
            model=model,
            permission_mode=permission_mode,
        )
        return engine, result.warnings

    def set_prompt_runner(self, runner: Any | None) -> None:
        """Attach the session's model callable for ``prompt``/``agent`` hooks."""
        self._prompt_runner = runner

    def set_context_window_size(self, tokens: int | None) -> None:
        """Expose the resolved context window to hook payloads."""
        self._context_window_size = int(tokens or 0)

    def set_agent_context(self, agent_id: str, agent_type: str = "subagent", role: str = "") -> None:
        """Expose a sub-agent's id/type/role to hook payloads (role-scoped guards)."""
        self._agent_id = str(agent_id or "")
        self._agent_type = str(agent_type or "")
        self._agent_role = str(role or "")

    def _base_payload(self) -> dict[str, Any]:
        """Fields every hook event carries (2.1.347: model + window size)."""
        base = {
            "session_id": self._session_id,
            "cwd": self._cwd,
            "model": self._model,
            "permission_mode": self._permission_mode,
            "context_window_size": self._context_window_size,
        }
        if self._agent_type or self._agent_role:
            base["agent_id"] = self._agent_id
            base["agent_type"] = self._agent_type or "subagent"
            base["agent_role"] = self._agent_role
        return base

    def _role_guard_active(self) -> bool:
        if not self._agent_role and not self._agent_type:
            return False
        try:
            from core.harness.role_guard import classify_role

            return classify_role(self._agent_role, self._agent_type) not in {
                "lead",
                "other",
            }
        except Exception:  # noqa: BLE001 - guard import must never break dispatch
            return False

    def _builtin_role_guard(self, tool_name: str, tool_input: Any) -> dict[str, Any] | None:
        if not self._role_guard_active():
            return None
        try:
            from core.harness.role_guard import evaluate_tool_call

            return evaluate_tool_call(
                tool_name,
                tool_input,
                role=self._agent_role,
                agent_type=self._agent_type,
                cwd=self._cwd,
            )
        except Exception:  # noqa: BLE001 - preserve fail-open hook contract
            return None

    def has_event(self, event_name: str) -> bool:
        if event_name == "PreToolUse" and self._role_guard_active():
            return True
        return any(h.event_name == event_name for h in self._handlers)

    # -- per-event entry points ------------------------------------------------

    async def run_pre_tool_use(
        self, tool_name: str, tool_input: Any, *, tool_use_id: str = ""
    ) -> PreToolUseOutcome:
        payload = {
            "hook_event_name": "PreToolUse",
            "tool_name": tool_name,
            "tool_input": tool_input,
            "tool_use_id": tool_use_id,
        }
        folded = await self._dispatch("PreToolUse", tool_name, payload)
        if not folded.block:
            verdict = self._builtin_role_guard(tool_name, tool_input)
            if verdict is not None and verdict.get("decision") == "deny":
                folded.block = True
                folded.block_reason = (
                    f"[role_guard:{verdict.get('rule')}] {verdict.get('reason')}"
                )
        return PreToolUseOutcome(
            block=folded.block,
            block_reason=folded.block_reason,
            additional_contexts=folded.additional_contexts,
            updated_input=None if folded.block else folded.updated_input,
            ask=folded.ask and not folded.block,
            ask_reason=folded.ask_reason,
        )

    async def run_post_tool_use(
        self,
        tool_name: str,
        tool_input: Any,
        tool_response: Any,
        *,
        tool_use_id: str = "",
    ) -> PostToolUseOutcome:
        payload = {
            "hook_event_name": "PostToolUse",
            "tool_name": tool_name,
            "tool_input": tool_input,
            "tool_response": tool_response,
            "tool_use_id": tool_use_id,
        }
        folded = await self._dispatch("PostToolUse", tool_name, payload)
        return PostToolUseOutcome(
            block=folded.block,
            block_reason=folded.block_reason,
            additional_contexts=folded.additional_contexts,
        )

    async def run_session_start(self, source: str = "startup") -> ContextOutcome:
        payload = {"hook_event_name": "SessionStart", "source": source}
        folded = await self._dispatch("SessionStart", source, payload)
        return ContextOutcome(
            block=folded.block,
            block_reason=folded.block_reason,
            additional_contexts=folded.additional_contexts,
        )

    async def run_session_end(self, reason: str = "other") -> ContextOutcome:
        """Session lifecycle end — fires exactly once when the session terminates.

        Called from ``AgentSession.submit(Shutdown)``, never per turn. The
        reason doubles as the matcher input. DeepCode runtime shutdown maps to
        the compatible ``other`` reason. The caller logs failures so a hook
        can never crash the session close.
        """
        payload = {"hook_event_name": "SessionEnd", "reason": reason}
        folded = await self._dispatch("SessionEnd", reason, payload)
        return ContextOutcome(
            block=folded.block,
            block_reason=folded.block_reason,
            additional_contexts=folded.additional_contexts,
        )

    async def run_user_prompt_submit(self, prompt: str) -> ContextOutcome:
        payload = {"hook_event_name": "UserPromptSubmit", "prompt": prompt}
        folded = await self._dispatch("UserPromptSubmit", None, payload)
        return ContextOutcome(
            block=folded.block,
            block_reason=folded.block_reason,
            additional_contexts=folded.additional_contexts,
        )

    async def run_stop(self, stop_hook_active: bool = False) -> StopOutcome:
        payload = {"hook_event_name": "Stop", "stop_hook_active": stop_hook_active}
        folded = await self._dispatch("Stop", None, payload)
        return StopOutcome(block=folded.block, block_reason=folded.block_reason)

    async def run_notification(
        self,
        message: str,
        *,
        title: str = "",
        notification_type: str = "general",
    ) -> ContextOutcome:
        """Fire-and-observe notification hook (approval waiting, idle, …).

        The notification type doubles as the matcher input, matching Claude's
        ``permission_prompt`` / ``idle_prompt`` matchers. A notification hook
        cannot block anything; context is surfaced only for parity.
        """
        payload = {
            "hook_event_name": "Notification",
            "message": message,
            "title": title,
            "notification_type": notification_type,
        }
        folded = await self._dispatch("Notification", notification_type, payload)
        return ContextOutcome(additional_contexts=folded.additional_contexts)

    async def run_pre_compact(self, trigger: str = "auto") -> ContextOutcome:
        """Before a summarization pass. A ``block`` (continue:false) asks to skip
        compaction this turn; the matcher runs against ``trigger`` (auto/manual).

        ``additional_contexts`` from hook ``hookSpecificOutput.additionalContext``
        are passed through so a PreCompact hook can inject a checkpoint summary
        (memento-style) that survives the compaction."""
        payload = {"hook_event_name": "PreCompact", "trigger": trigger}
        folded = await self._dispatch("PreCompact", trigger, payload)
        return ContextOutcome(
            block=folded.block,
            block_reason=folded.block_reason,
            additional_contexts=folded.additional_contexts,
        )

    async def run_post_compact(self, trigger: str = "auto") -> ContextOutcome:
        """After a summarization pass — a notification hook (state saved, etc.)."""
        payload = {"hook_event_name": "PostCompact", "trigger": trigger}
        await self._dispatch("PostCompact", trigger, payload)
        return ContextOutcome()

    async def run_permission_request(
        self, tool_name: str, tool_input: Any, *, tool_use_id: str = ""
    ) -> PermissionRequestOutcome:
        payload = {
            "hook_event_name": "PermissionRequest",
            "tool_name": tool_name,
            "tool_input": tool_input,
            "tool_use_id": tool_use_id,
        }
        completions = await self._run_handlers("PermissionRequest", tool_name, payload)
        # Fold conservatively: any deny wins immediately (declaration order);
        # otherwise the last allow wins; otherwise no verdict.
        resolved_allow = False
        for _order, dec in sorted(completions, key=lambda item: item[0]):
            if dec.status == "failed":
                continue
            if dec.permission == "deny":
                return PermissionRequestOutcome(
                    decision="deny", message=dec.block_reason or "denied by hook"
                )
            if dec.permission == "allow":
                resolved_allow = True
        return PermissionRequestOutcome(decision="allow" if resolved_allow else None)

    # SubagentStart / SubagentStop mirror SessionStart / Stop but for a spawned
    # sub-agent's own session; the caller passes the sub-agent's id/type as
    # context so hooks can tell which sub-agent they are running inside.

    async def run_subagent_start(
        self, agent_id: str, agent_type: str = "subagent", source: str = "startup"
    ) -> ContextOutcome:
        payload = {
            "hook_event_name": "SubagentStart",
            "source": source,
            "agent_id": agent_id,
            "agent_type": agent_type,
        }
        folded = await self._dispatch("SubagentStart", source, payload)
        return ContextOutcome(
            block=folded.block,
            block_reason=folded.block_reason,
            additional_contexts=folded.additional_contexts,
        )

    async def run_subagent_stop(
        self,
        agent_id: str,
        agent_type: str = "subagent",
        stop_hook_active: bool = False,
    ) -> StopOutcome:
        payload = {
            "hook_event_name": "SubagentStop",
            "agent_id": agent_id,
            "agent_type": agent_type,
            "stop_hook_active": stop_hook_active,
        }
        folded = await self._dispatch("SubagentStop", None, payload)
        return StopOutcome(block=folded.block, block_reason=folded.block_reason)

    # -- dispatch core ---------------------------------------------------------

    def _select(self, event_name: str, matcher_input: str | None) -> list[Handler]:
        candidates = (
            _tool_matcher_candidates(matcher_input)
            if event_name in _TOOL_EVENT_NAMES
            else (matcher_input,)
        )
        return [
            h
            for h in self._handlers
            if h.event_name == event_name
            and any(matches_matcher(h.matcher, candidate) for candidate in candidates)
        ]

    async def _run_handlers(
        self, event_name: str, matcher_input: str | None, payload_fields: dict
    ) -> list[tuple[tuple[int, int], HandlerDecision]]:
        """Select, execute (concurrently), and return per-handler decisions.

        Returns ``(sort_key, decision)`` pairs in completion order — the caller
        folds them. ``sort_key`` is ``(-priority, display_order)``: the negation
        encodes "higher priority speaks first" for a plain ascending sort, while
        declaration order still breaks every tie. Empty when no handler matches.
        """
        selected = self._select(event_name, matcher_input)
        if not selected:
            return []

        payload = {**self._base_payload(), **payload_fields}
        payload_json = json.dumps(payload)
        completions: list[tuple[tuple[int, int], HandlerDecision]] = []

        # Async handlers never participate in the fold: their verdict would
        # arrive after the event was already decided. Start them and move on —
        # this is what keeps an observational hook (index writers, telemetry)
        # off the tool-call critical path.
        sync_selected = [h for h in selected if not h.async_]
        hook_env_extra = (
            self._prepare_hook_env_file()
            if any(h.handler_type == "command" for h in selected)
            else None
        )
        for handler in selected:
            if handler.async_:
                self._start_background(handler, payload_json, hook_env_extra)

        # Async handlers never participate in the fold: their verdict would
        # arrive after the event was already decided. Start them and move on —
        # this is what keeps an observational hook (index writers, telemetry)
        # off the tool-call critical path.
        sync_selected = [h for h in selected if not h.async_]

        async def _run_one(handler: Handler) -> None:
            if handler.handler_type == "command":
                if hook_env_extra is None:
                    result = await run_command(handler, payload_json, self._cwd)
                else:
                    result = await run_command(
                        handler, payload_json, self._cwd, extra_env=hook_env_extra
                    )
            elif self._prompt_runner is None:
                completions.append(
                    (
                        (-handler.priority, handler.display_order),
                        HandlerDecision(
                            status="failed",
                            error=(
                                f"{handler.handler_type} hook has no model runner "
                                "attached in this session"
                            ),
                        ),
                    )
                )
                return
            else:
                result = await self._prompt_runner(handler, payload_json)
            if os.environ.get("DEEPCODE_PERF_LOG", "").strip().lower() in {
                "1",
                "true",
                "yes",
                "on",
            }:
                from loguru import logger as _perf_logger

                _perf_logger.info(
                    "perf-hook event={} order={} command={} duration_ms={}",
                    event_name,
                    handler.display_order,
                    handler.command,
                    result.duration_ms,
                )
            completions.append(
                (
                    (-handler.priority, handler.display_order),
                    parse_handler_output(event_name, result),
                )
            )

        _perf_enabled = os.environ.get("DEEPCODE_PERF_LOG", "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        _t0 = time.monotonic() if _perf_enabled else 0.0
        await asyncio.gather(*(_run_one(h) for h in sync_selected))
        if hook_env_extra is not None:
            self._absorb_hook_env_file()
        if _perf_enabled:
            from loguru import logger as _perf_logger

            _perf_logger.info(
                "perf-hook-event event={} handlers={} total_s={}",
                event_name,
                len(sync_selected),
                round(time.monotonic() - _t0, 3),
            )
        return completions

    def _start_background(
        self,
        handler: Handler,
        payload_json: str,
        hook_env_extra: dict[str, str] | None = None,
    ) -> None:
        if len(self._background_tasks) >= _MAX_BACKGROUND_HOOKS:
            logger.warning(
                "skipping async {} hook at session capacity", handler.event_name
            )
            return
        task = asyncio.create_task(
            self._run_background(handler, payload_json, hook_env_extra)
        )
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def _run_background(
        self,
        handler: Handler,
        payload_json: str,
        hook_env_extra: dict[str, str] | None = None,
    ) -> None:
        """Run one fire-and-forget hook; failures are logged, never raised."""
        try:
            if handler.handler_type == "command":
                if hook_env_extra is None:
                    result = await run_command(handler, payload_json, self._cwd)
                else:
                    result = await run_command(
                        handler, payload_json, self._cwd, extra_env=hook_env_extra
                    )
            elif self._prompt_runner is not None:
                result = await self._prompt_runner(handler, payload_json)
            else:
                return
            if result.error or result.exit_code != 0:
                logger.warning(
                    "async {} hook failed (exit {})",
                    handler.event_name,
                    result.exit_code,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - a hook must not crash the session
            logger.warning(
                "async hook failed: event={} command={} error={}",
                handler.event_name,
                handler.command,
                exc,
            )
            return
        finally:
            if hook_env_extra is not None:
                self._absorb_hook_env_file()
        if os.environ.get("DEEPCODE_PERF_LOG", "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }:
            from loguru import logger as _perf_logger

            _perf_logger.info(
                "perf-hook-async event={} order={} command={} duration_ms={}",
                handler.event_name,
                handler.display_order,
                handler.command,
                result.duration_ms,
            )

    async def wait_for_background(self, timeout: float | None = None) -> None:
        """Wait for in-flight async hooks (clean shutdown and tests).

        Best-effort: with ``timeout`` set, remaining tasks are cancelled and their subprocesses
        are reaped by the command runner.
        """
        if not self._background_tasks:
            return
        pending = asyncio.gather(*self._background_tasks, return_exceptions=True)
        if timeout is None:
            await pending
            return
        try:
            await asyncio.wait_for(pending, timeout)
        except TimeoutError:
            pass

    async def _dispatch(
        self, event_name: str, matcher_input: str | None, payload_fields: dict
    ) -> _FoldedOutcome:
        return self._fold(
            await self._run_handlers(event_name, matcher_input, payload_fields)
        )

    @staticmethod
    def _fold(
        completions: list[tuple[tuple[int, int], HandlerDecision]],
    ) -> _FoldedOutcome:
        folded = _FoldedOutcome()
        # Reason / context fold by priority (higher first, declaration order breaking
        # ties — stable reporting); the updatedInput rewrite follows completion order
        # (last writer wins).
        by_priority = sorted(completions, key=lambda item: item[0])
        for _order, decision in by_priority:
            if decision.system_message:
                folded.system_messages.append(decision.system_message)
            if decision.invalid_reason:
                folded.warnings.append(decision.invalid_reason)
            if decision.error:
                folded.warnings.append(decision.error)
            # A failed handler (spawn error, timeout, invalid or unsupported
            # output) contributes no context, block, or rewrite — only a warning.
            if decision.status == "failed":
                continue
            if decision.additional_context:
                folded.additional_contexts.append(decision.additional_context)
            if decision.ask and not folded.ask:
                folded.ask = True
                folded.ask_reason = decision.ask_reason
            if decision.block and not folded.block:
                folded.block = True
                folded.block_reason = decision.block_reason
        for _order, decision in completions:  # completion order
            if (
                decision.status != "failed"
                and decision.updated_input is not None
                and not decision.block
            ):
                folded.updated_input = decision.updated_input
        return folded
