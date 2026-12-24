"""AgentControl — the coordination state for model-driven delegation (C2).

Faithful to the reference agent's multi-agent design, adapted to DeepCode:

- **spawn is non-blocking** — it starts a sub-agent as a background task and
  returns its id immediately; several run *concurrently*, bounded by a per-session
  limit (``max_threads``);
- **results flow through the active Turn inbox** — application-backed sessions
  use the same atomic input boundary as user steering; direct CLI sessions use
  a local compatibility mailbox owned by that Agent runtime;
- **wait_agent parks on mailbox activity** (:meth:`wait_for_activity`) rather
  than joining a future — so the parent can keep working and collect results as
  they arrive.

Isolation is DeepCode's own guarantee: each sub-agent may run in its own git
worktree whose result is merged back with 3-way-merge conflict detection; base
git ops are serialised (``_git_lock``) while the sub-agents build in parallel.

Depth is capped at one: a sub-agent session is built with ``allow_spawn=False``
so it gets no delegation tools and cannot recurse.
"""

from __future__ import annotations

import asyncio
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from loguru import logger

from core.agent_runtime.injections import SubagentMessage, TurnInputSink
from core.harness.agents.journal import AgentJournal
from core.harness.permissions import PermissionMode

if TYPE_CHECKING:
    from core.compat.runtime import DeepCodeRuntime
    from core.domain.execution_profile import ExecutionProfile
    from core.domain.execution_security import ExecutionSecurityProfile

# Max sub-agents running at once. A small fan-out (3-5 independent subtasks) is
# the common case, so the default fits it without forcing a wait-and-retry,
# while still bounding concurrent model sessions.
MAX_CONCURRENT_SUBAGENTS = 5

# Native children have no per-turn wall clock or budget of their own otherwise:
# a hung provider call would hold one of the few concurrency slots forever.
DEFAULT_NATIVE_TURN_TIMEOUT_S = 1800.0
DEFAULT_IDLE_TTL_S = 3600.0
DEFAULT_NATIVE_MAX_ITERATIONS = 50
# Finished/idle children are kept for follow-ups; beyond this cap the oldest
# finished ones are discarded on the next spawn.
MAX_RETAINED_AGENTS = 100


def _env_positive_float(name: str, default: float) -> float:
    """Read a positive float from the environment; ``0`` disables the limit."""

    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value > 0 else 0.0


def _slug(name: str) -> str:
    """A stable id/dedup key from a subtask name (like the reference task_name)."""
    return re.sub(r"[^a-z0-9_-]+", "-", name.strip().lower()).strip("-") or "agent"


_RUNNING = "running"
# A native sub-agent that completed (or was softly interrupted in) a turn
# parks here alive: its conversation continues on the next send_message.
# External-CLI children never reach it — they answer once and are done.
_IDLE = "idle"
_DONE = "done"
_FAILED = "failed"


class AgentLimitError(RuntimeError):
    """Too many sub-agents are already running concurrently."""


class DuplicateAgentError(AgentLimitError):
    """A sub-agent is already running this exact task (a re-spawn is redundant)."""


# Sub-agent execution backends. "native" builds an in-process AgentSession;
# the rest delegate the task to an external CLI (see external_backend).
# External backends are separate products with their own credentials and
# policy: they take a self-contained text task plus the workspace cwd and
# return only the final answer — no parent context, no send_message channel.
# Requests that need either are rejected loud at spawn time, never
# accepted-then-ignored.
NATIVE_BACKEND = "native"

# Permission mode ladder, loosest last. A sub-agent definition may narrow its
# own mode but never climb above the parent session's mode.
_PERMISSION_RANK = {
    PermissionMode.PLAN: 0,
    PermissionMode.DEFAULT: 1,
    PermissionMode.ACCEPT_EDITS: 2,
    PermissionMode.AUTO: 3,
    PermissionMode.FULL_AUTO: 4,
    PermissionMode.BYPASS: 5,
}


def _permission_mode(value: str | PermissionMode) -> PermissionMode:
    if isinstance(value, PermissionMode):
        return value
    try:
        return PermissionMode(str(value).strip().lower())
    except ValueError as exc:
        raise AgentLimitError(
            f"unknown permission_mode {value!r}; use one of "
            + ", ".join(mode.value for mode in PermissionMode)
        ) from exc


def _clamp_permission_mode(
    requested: str | PermissionMode | None,
    ceiling: str | PermissionMode,
) -> str | None:
    """Keep a child's mode at or below the parent ceiling."""
    if requested is None or str(requested).strip() == "":
        return None
    wanted = _permission_mode(requested)
    top = _permission_mode(ceiling)
    if _PERMISSION_RANK[wanted] > _PERMISSION_RANK[top]:
        wanted = top
    return wanted.value


@dataclass
class SubAgent:
    id: str
    task: str
    isolate: bool = True
    backend: str = NATIVE_BACKEND
    # Optional per-child composition (native backend only): an extra
    # system-prompt section, a narrowing tool allowlist, and an object-rooted
    # JSON Schema the child must satisfy through the forced capture tool.
    persona: str | None = None
    tool_names: tuple[str, ...] | None = None
    disallowed_tools: tuple[str, ...] = ()
    model: str | None = None
    reasoning_effort: str | None = None
    # Subagent frontmatter ``autoCompactWindow`` (2.1.353): overrides the
    # inherited auto-compact window for this child.
    auto_compact_window: int | str | None = None
    # Grok Build ``completionRequirement``: the sub-agent must call this tool
    # before its turn can end; the runner enforces it with bounded reminders.
    completion_requirement: Any | None = None
    max_iterations: int | None = None
    permission_mode: str | None = None
    output_schema: dict | None = field(default=None, repr=False)
    role: str = ""
    # Role-defined required skills / MCP servers (validated at spawn).
    skills: tuple[str, ...] = ()
    mcp_servers: tuple[str, ...] = ()
    required_mcp_servers: tuple[str, ...] = ()
    # When False, isolated work is committed to the worker's branch and left
    # unmerged for the parent to review/merge manually.
    auto_merge: bool = True
    base_dirty_at_spawn: bool = False
    last_active_at: float = field(default_factory=time.monotonic)
    # Native children reuse one AgentSession across turns (hooks fire once per
    # child, not per turn); closed on interruption/failure/teardown.
    session: Any = field(default=None, repr=False)
    status: str = _RUNNING
    result: str = ""
    seed_history: list = field(default_factory=list, repr=False)
    inbox: list[tuple[str, str]] = field(
        default_factory=list,
        repr=False,
    )  # (message id, parent payload)
    inbox_sequence: int = 0
    dedup_key: str = ""  # stable key so a re-worded re-spawn is caught
    handle: asyncio.Task | None = field(default=None, repr=False)
    # Conversational state (native backend): the current turn's inner task —
    # the soft-interrupt target — and the queue an idle child parks on until
    # the parent sends a follow-up.
    turn_task: asyncio.Task | None = field(default=None, repr=False)
    wake: asyncio.Queue = field(default_factory=asyncio.Queue, repr=False)
    completed_turns: int = 0
    # Set whenever the child settles (a turn finished, it parked idle, or it
    # reached a terminal state); cleared when a new turn starts. The waiting
    # primitive for "this child has something new" now that a conversational
    # child's task handle outlives every individual turn.
    settled: asyncio.Event = field(default_factory=asyncio.Event, repr=False)

    @property
    def running(self) -> bool:
        return self.status == _RUNNING

    @property
    def idle(self) -> bool:
        return self.status == _IDLE


def _format_result_message(sub: SubAgent) -> str:
    """The mailbox envelope a finished sub-agent posts to the parent."""
    return (
        f"Message Type: RESULT\n"
        f"Agent: {sub.id}\n"
        f"Status: {sub.status}\n"
        f"Payload:\n{sub.result}"
    )


class AgentControl:
    """Per-parent-session registry, concurrency limit, and result mailbox."""

    def __init__(
        self,
        workspace: str,
        model: str | None = None,
        *,
        execution_profile: ExecutionProfile | None = None,
        max_threads: int = MAX_CONCURRENT_SUBAGENTS,
        permission_mode: PermissionMode = PermissionMode.FULL_AUTO,
        execution_security_profile: ExecutionSecurityProfile | None = None,
        approval_callback: Any | None = None,
        runtime: DeepCodeRuntime | None = None,
        active_turn_id_provider: Any | None = None,
        runtime_input_sink: TurnInputSink | None = None,
        context_note_sink: Any | None = None,
        transcript_sink: Any | None = None,
        # The parent Turn's per-file checkpoint capture. A non-isolated child
        # shares the workspace, so its file tools feed the same snapshot; an
        # isolated child's worktree is snapshotted in the base right before
        # the merge lands (see _capture_merge_base).
        checkpoint_capture: Any | None = None,
        project_trusted: bool = False,
        project_hook_approval: Any | None = None,
        # Widened write fence inherited from the parent Session
        # (permissions.additionalDirectories / --add-dir).
        additional_directories: tuple[str, ...] = (),
        # Durable, best-effort run records under deepcode_home()/agents/runs.
        # Set False for a throwaway control with no user-facing history.
        persist_runs: bool = True,
        # Owning session/thread id; stamped on every spawn edge of this control.
        parent_session_id: str | None = None,
        # Idle sub-agents older than this are discarded on the next spawn
        # (0 disables). Per-turn wall clock for native children (0 disables).
        idle_ttl_s: float | None = None,
        turn_timeout_s: float | None = None,
    ) -> None:
        self._workspace = workspace
        self._model = model
        self._execution_profile = execution_profile
        self._max_threads = max(1, max_threads)
        self._permission_mode = permission_mode
        self._execution_security_profile = execution_security_profile
        self._approval_callback = approval_callback
        self._runtime = runtime
        self._active_turn_id_provider = active_turn_id_provider
        self._runtime_input_sink = runtime_input_sink
        # Canonical-history fallback for results that lose the delivery race
        # (see _post). Same callable the runner uses for mid-turn notes.
        self._context_note_sink = context_note_sink
        # Per-child transcript writer (see _dump_transcript); host-provided.
        self._transcript_sink = transcript_sink
        # Parent-Turn code-undo capture (see the constructor argument).
        self._checkpoint_capture = checkpoint_capture
        self._project_trusted = project_trusted
        # Sub-agents run the parent's project hooks under the same approval.
        self._project_hook_approval = project_hook_approval
        self._additional_directories = tuple(additional_directories)
        self._local_runtime_id = f"local-agent-runtime-{uuid.uuid4().hex}"
        self._agents: dict[str, SubAgent] = {}
        self._seq = 0
        self._mailbox: list[tuple[str, str, str]] = []
        self._mailbox_sequence = 0
        self._activity = asyncio.Event()
        self._git_lock = asyncio.Lock()
        # Namespace every worktree dir/branch per control so two sessions on
        # the same workspace never collide on `agent-1` / team/agent-1.
        base_ns = re.sub(r"[^a-z0-9]+", "-", (parent_session_id or "").lower()).strip("-")[:12]
        self._worktree_namespace = (
            f"{base_ns}-{uuid.uuid4().hex[:6]}" if base_ns else uuid.uuid4().hex[:8]
        )
        self._idle_ttl_s = (
            idle_ttl_s
            if idle_ttl_s is not None
            else _env_positive_float("DEEPCODE_SUBAGENT_IDLE_TTL_S", DEFAULT_IDLE_TTL_S)
        )
        self._turn_timeout_s = (
            turn_timeout_s
            if turn_timeout_s is not None
            else _env_positive_float(
                "DEEPCODE_SUBAGENT_TURN_TIMEOUT_S", DEFAULT_NATIVE_TURN_TIMEOUT_S
            )
        )
        # Shared with native children when the parent has a hard USD fuse.
        self._cost_budget: Any = None
        self._history_provider = None  # set to the parent session's history()
        self._parent_session_id = parent_session_id
        self._journal = (
            AgentJournal(workspace, parent_session_id=parent_session_id)
            if persist_runs
            else None
        )
        # R2 event_schema: typed TaskObservation per finished sub-agent run.
        self.task_observations: list[dict[str, Any]] = []

    def set_history_provider(self, provider) -> None:
        """Wire the parent session's ``history()`` so fork_turns can inherit
        the parent's context. Called once, after the session is built."""
        self._history_provider = provider

    def set_cost_budget(self, budget: Any) -> None:
        """Share the parent session's CostBudget with native children."""
        self._cost_budget = budget

    def worktree_key(self, agent_id: str) -> str:
        """Namespace-prefixed worktree/branch key for one child id."""
        return f"{self._worktree_namespace}-{agent_id}"

    def worktree_path(self, agent_id: str) -> str:
        from pathlib import Path

        base = Path(self._workspace).resolve()
        root = base.parent / (base.name + ".worktrees")
        return str(root / self.worktree_key(agent_id))

    def _salvage_dest(self, agent_id: str) -> str:
        from pathlib import Path

        return str(
            Path(self._workspace).resolve()
            / ".deepcode"
            / "agents"
            / "salvage"
            / agent_id
        )

    def _discard_agent(self, sub: SubAgent) -> None:
        self._agents.pop(sub.id, None)
        handle = sub.handle
        if handle is not None and not handle.done() and handle.cancelling() == 0:
            handle.cancel()

    def _evict_idle(self) -> None:
        if self._idle_ttl_s <= 0:
            return
        now = time.monotonic()
        for sub in list(self._agents.values()):
            if sub.idle and now - sub.last_active_at > self._idle_ttl_s:
                self._discard_agent(sub)

    def _enforce_retained_cap(self) -> None:
        finished = [s for s in self._agents.values() if not s.running]
        while len(self._agents) >= MAX_RETAINED_AGENTS + self._max_threads and finished:
            oldest = min(finished, key=lambda s: s.last_active_at)
            finished.remove(oldest)
            self._discard_agent(oldest)

    async def close_agent(self, agent_id: str) -> str:
        """Close one sub-agent (cancelling a running turn) and forget it."""
        sub = self._agents.get(agent_id)
        if sub is None:
            return f"no such agent: {agent_id}"
        handle = sub.handle
        if handle is not None and not handle.done():
            if handle.cancelling() == 0:
                handle.cancel()
            await asyncio.gather(handle, return_exceptions=True)
        self._agents.pop(agent_id, None)
        return f"closed {agent_id}"

    async def _close_child_session(self, sub: SubAgent) -> None:
        session = sub.session
        sub.session = None
        if session is None:
            return
        close = getattr(session, "aclose", None)
        if close is None:
            return
        try:
            await close()
        except Exception:  # noqa: BLE001 - teardown is best-effort
            logger.exception("sub-agent session close failed: {}", sub.id)

    # -- introspection ---------------------------------------------------------

    def active_count(self) -> int:
        return sum(1 for a in self._agents.values() if a.running)

    def get(self, agent_id: str) -> SubAgent | None:
        return self._agents.get(agent_id)

    @property
    def project_trusted(self) -> bool:
        return self._project_trusted

    @property
    def permission_mode(self) -> PermissionMode:
        return self._permission_mode

    def all(self) -> list[SubAgent]:
        return list(self._agents.values())

    def interrupt(self, agent_id: str) -> str:
        """Stop a running sub-agent's CURRENT turn.

        dsh's keepInbox rule, in DeepCode form: a native child is not killed —
        only its in-flight turn is cancelled, and it parks idle with its
        conversation intact, ready for a redirecting ``send_message``. An
        external-CLI child has no turn boundary to stop at, so interrupting it
        remains a whole-run cancellation.
        """
        sub = self._agents.get(agent_id)
        if sub is None:
            return f"no such agent: {agent_id}"
        if sub.idle:
            return (
                f"{agent_id} is already idle — send_message to give it a new direction"
            )
        if not sub.running:
            return f"{agent_id} already finished ({sub.status})"
        if sub.backend == NATIVE_BACKEND and sub.turn_task is not None:
            if sub.turn_task.cancelling() == 0:
                sub.turn_task.cancel()
            return (
                f"interrupt requested for {agent_id}; it parks idle with its "
                "conversation intact — send_message to redirect it"
            )
        if sub.handle is not None and sub.handle.cancelling() == 0:
            sub.handle.cancel()
        return f"interrupt requested for {agent_id}"

    def send_message(self, agent_id: str, message: str) -> str:
        """Queue a message to a RUNNING sub-agent; it is injected into that
        sub-agent's turn at its next step. Only works while it is still running
        (a finished sub-agent cannot receive one)."""
        sub = self._agents.get(agent_id)
        if sub is None:
            return f"no such agent: {agent_id}"
        if sub.backend != NATIVE_BACKEND:
            # External CLIs take one task and answer once; there is no inbox
            # on their side, so accepting the message would silently drop it.
            return (
                f"Error: {agent_id} runs on the {sub.backend} backend, which "
                "accepts no messages after start — its result will arrive on "
                "its own, or interrupt_agent it."
            )
        if not message.strip():
            return "Error: message is empty."
        if sub.idle:
            # A parked child resumes with the message as its next turn's
            # input, on top of its accumulated conversation.
            sub.wake.put_nowait(message.strip())
            return f"delivered to {agent_id}; it resumes with your message"
        if not sub.running:
            return f"{agent_id} already finished ({sub.status}); cannot deliver"
        sub.inbox_sequence += 1
        sub.inbox.append(
            (
                f"parent:{sub.id}:{sub.inbox_sequence}",
                message.strip(),
            )
        )
        return f"delivered to {agent_id}"

    def _make_inbox_drainer(self, sub: SubAgent):
        """The injection_callback for a sub-agent: drains its send_message inbox
        into its own turn (mirrors the parent's drain_injections)."""

        async def drain(limit: int | None = None) -> list[SubagentMessage]:
            if not sub.inbox:
                return []
            take = sub.inbox if limit is None else sub.inbox[:limit]
            sub.inbox = sub.inbox[len(take) :]
            return [
                SubagentMessage(
                    message_id=message_id,
                    target_turn_id=sub.id,
                    agent_id="parent",
                    payload=payload,
                )
                for message_id, payload in take
            ]

        return drain

    # -- spawn -----------------------------------------------------------------

    def spawn(
        self,
        task: str,
        *,
        name: str | None = None,
        isolate: bool = True,
        fork_turns: str | int = "none",
        backend: str = NATIVE_BACKEND,
        persona: str | None = None,
        tools: list[str] | tuple[str, ...] | None = None,
        disallowed_tools: list[str] | tuple[str, ...] | None = None,
        model: str | None = None,
        reasoning_effort: str | None = None,
        auto_compact_window: int | str | None = None,
        completion_requirement: Any | None = None,
        max_iterations: int | None = None,
        permission_mode: str | None = None,
        output_schema: dict | None = None,
        role: str = "",
        force: bool = False,
        auto_merge: bool = True,
        skills: tuple[str, ...] | list[str] = (),
        mcp_servers: tuple[str, ...] | list[str] = (),
        required_mcp_servers: tuple[str, ...] | list[str] = (),
    ) -> str:
        """Start a sub-agent in the background and return its id (non-blocking).

        ``name`` is a short stable label for the subtask; it is the dedup key, so
        re-spawning the same-named subtask while it runs is refused even if the
        task text was reworded. Without a name the (normalized) task text is the
        key. ``fork_turns`` inherits the parent's context: ``"none"`` (fresh),
        ``"all"`` (the whole conversation), or an int N (the last N turns) — only
        user messages and the parent's final answers carry over. Raises
        :class:`DuplicateAgentError` when a matching subtask is already running,
        :class:`AgentLimitError` when the concurrency limit is reached.
        """
        if backend != NATIVE_BACKEND:
            from core.harness.agents.external_backend import (
                ExternalBackendError,
                resolve_backend,
                resolve_executable,
            )

            # dsh's capability rule: a request needing a capability the
            # backend lacks fails loud — external CLIs never inherit parent
            # conversation, and take no composition (they run their own
            # product with its own prompt, tools, and output conventions).
            # Silently dropping any of these would mislead the model.
            if fork_turns != "none":
                raise AgentLimitError(
                    f"the {backend} backend does not inherit parent context; "
                    "use fork_turns='none' and write a self-contained task"
                )
            unsupported = [
                label
                for label, value in (
                    ("persona", persona),
                    ("tools", tools),
                    ("disallowed_tools", disallowed_tools),
                    ("output_schema", output_schema),
                )
                if value is not None
            ]
            if unsupported:
                raise AgentLimitError(
                    f"the {backend} backend does not support "
                    f"{', '.join(unsupported)} — external CLIs run their own "
                    "product configuration"
                )
            try:
                resolve_executable(resolve_backend(backend))
            except ExternalBackendError as exc:
                raise AgentLimitError(str(exc)) from exc
        if tools is not None:
            tool_names = tuple(str(t).strip() for t in tools if str(t).strip())
            if not tool_names:
                raise AgentLimitError(
                    "'tools' must name at least one tool when provided — an "
                    "empty allowlist would spawn a sub-agent that can do "
                    "nothing"
                )
        else:
            tool_names = None
        if disallowed_tools is not None:
            denied_names = tuple(
                str(t).strip() for t in disallowed_tools if str(t).strip()
            )
        else:
            denied_names = ()
        clamped_mode = _clamp_permission_mode(permission_mode, self._permission_mode)
        if output_schema is not None:
            from core.harness.agents.structured_result import (
                SchemaError,
                validate_output_schema,
            )

            try:
                output_schema = validate_output_schema(output_schema)
            except SchemaError as exc:
                raise AgentLimitError(str(exc)) from exc
        # Dedup against any prior subtask with this key that is still running OR
        # already succeeded — re-spawning finished work is the exact waste a real
        # model produced (it re-spawned modules it had already built). A FAILED
        # subtask may be retried.
        key = _slug(name) if name else " ".join(task.split()).lower()
        for existing in self._agents.values():
            if existing.dedup_key != key or existing.status == _FAILED:
                continue
            if existing.running:
                raise DuplicateAgentError(
                    f"{existing.id} is already handling this subtask — its result "
                    "will come back on its own; call wait_agent."
                )
            if not force:
                raise DuplicateAgentError(
                    f"{existing.id} already handled this subtask — its output is "
                    "already in the workspace; read it, or pass force=true to re-run."
                )
        self._evict_idle()
        self._enforce_retained_cap()
        if self.active_count() >= self._max_threads:
            raise AgentLimitError(
                f"at most {self._max_threads} sub-agents can run at once; call "
                "wait_agent to collect a finished one before spawning more"
            )
        base_dirty = False
        if isolate:
            from core.team.worktree import WorktreeError, WorktreeManager

            wm = WorktreeManager(str(self._workspace), allow_init=False)
            try:
                if not wm.is_git_repo():
                    raise AgentLimitError(
                        "isolated sub-agents require a git repository in the workspace; "
                        "run `git init` (and commit) or spawn with isolate=false to share "
                        "the workspace"
                    )
                base_dirty = wm.is_dirty()
            except WorktreeError as exc:
                raise AgentLimitError(str(exc)) from exc
        self._seq += 1
        base = _slug(name) if name else f"agent-{self._seq}"
        agent_id = base if base not in self._agents else f"{base}-{self._seq}"
        sub = SubAgent(
            id=agent_id,
            task=task,
            isolate=isolate,
            backend=backend,
            persona=(persona or "").strip() or None,
            tool_names=tool_names,
            disallowed_tools=denied_names,
            model=model,
            reasoning_effort=reasoning_effort,
            auto_compact_window=auto_compact_window,
            completion_requirement=completion_requirement,
            max_iterations=max_iterations,
            permission_mode=clamped_mode,
            output_schema=output_schema,
            role=role,
            skills=tuple(str(s) for s in skills),
            mcp_servers=tuple(str(s) for s in mcp_servers),
            required_mcp_servers=tuple(str(s) for s in required_mcp_servers),
            auto_merge=bool(auto_merge),
            base_dirty_at_spawn=base_dirty,
            seed_history=self._fork_history(fork_turns),
            dedup_key=key,
        )
        self._agents[agent_id] = sub
        self._persist(sub, created=True)
        sub.handle = asyncio.ensure_future(self._run(sub))
        return agent_id

    def _fork_history(self, fork_turns: str | int) -> list:
        """The filtered slice of parent history a forked sub-agent inherits."""
        if fork_turns == "none" or self._history_provider is None:
            return []
        history = self._history_provider() or []
        kept = [
            dict(m)
            for m in history
            if m.get("role") == "user"
            or (
                m.get("role") == "assistant"
                and m.get("content")
                and not m.get("tool_calls")
            )
        ]
        if fork_turns == "all":
            return kept
        n = int(fork_turns)
        boundaries = [i for i, m in enumerate(kept) if m.get("role") == "user"]
        if n <= 0 or len(boundaries) <= n:
            return kept
        return kept[boundaries[len(boundaries) - n] :]

    async def _run(self, sub: SubAgent) -> None:
        try:
            if sub.backend != NATIVE_BACKEND:
                # External CLIs answer once: run, deliver, done.
                if sub.isolate:
                    sub.result = await self._run_isolated(sub)
                else:
                    sub.result = await self._run_task_in(sub, self._workspace)
                sub.status = _DONE
            else:
                # Native children are conversational: _converse posts each
                # turn's result itself and only ever exits by cancellation
                # or failure, both handled below.
                await self._converse(sub)
        except asyncio.CancelledError:
            sub.status = _FAILED
            sub.result = "cancelled"
            raise
        except Exception as exc:  # noqa: BLE001 - a sub-agent failure is data
            sub.status = _FAILED
            sub.result = f"error: {exc}"
        finally:
            if sub.status not in (_RUNNING, _IDLE):
                self._post(sub.id, _format_result_message(sub))
            self._persist(sub)
            sub.settled.set()  # release anyone awaiting this child

    async def _converse(self, sub: SubAgent) -> None:
        """A native child's whole life: turns alternating with idle parking.

        dsh's continuable-subagent shape in DeepCode form. Each turn runs
        through the single-turn seam (``_run_subagent``), which extends
        ``sub.seed_history`` with the finished conversation so the next turn
        continues it. Between turns the child parks on ``sub.wake`` until the
        parent sends a follow-up. The loop never returns normally: it ends by
        the parent's hard cancel (Turn teardown) or by a turn failure, both of
        which propagate to ``_run``.

        Soft interrupts and per-turn timeouts cancel only ``turn_task`` — this
        task is not cancelled — so the child parks idle with its conversation
        intact. Worktree git operations run off the event loop and under a
        per-workspace lock shared across sessions.
        """
        workspace = self._workspace
        worktree = None
        worktree_key = self.worktree_key(sub.id)
        unsaved = False
        kept_branch = False
        if sub.isolate:
            from core.team.worktree import (
                WorktreeError,
                WorktreeManager,
                workspace_git_lock,
            )

            worktree = WorktreeManager(self._workspace, allow_init=False)
            try:
                async with workspace_git_lock(self._workspace):
                    await asyncio.to_thread(worktree.ensure_base)
                    workspace = await asyncio.to_thread(worktree.create, worktree_key)
            except WorktreeError as exc:
                raise RuntimeError(str(exc)) from exc
        try:
            while True:
                sub.status = _RUNNING
                sub.settled.clear()
                sub.last_active_at = time.monotonic()
                self._persist(sub)
                sub.turn_task = asyncio.ensure_future(
                    self._run_subagent(sub, workspace)
                )
                timeout = self._turn_timeout_s if self._turn_timeout_s > 0 else None
                try:
                    result = await asyncio.wait_for(sub.turn_task, timeout=timeout)
                except TimeoutError:
                    sub.result = (
                        f"(turn timed out after {self._turn_timeout_s:g}s; the "
                        "sub-agent is parked idle with its conversation intact — "
                        "send_message to redirect it)"
                    )
                    unsaved = worktree is not None
                except asyncio.CancelledError:
                    current = asyncio.current_task()
                    if current is not None and current.cancelling() > 0:
                        raise  # the parent tore the whole child down
                    sub.result = (
                        "(turn interrupted; the sub-agent is parked idle with "
                        "its conversation intact — send_message to redirect it)"
                    )
                    unsaved = worktree is not None
                else:
                    if worktree is not None:
                        result = await self._finish_isolated_turn(
                            sub, worktree, worktree_key, result
                        )
                        kept_branch = kept_branch or bool(
                            getattr(sub, "_kept_branch", False)
                        )
                        unsaved = bool(getattr(sub, "_last_unsaved", False))
                    sub.completed_turns += 1
                    sub.result = result
                finally:
                    sub.turn_task = None
                sub.status = _IDLE
                sub.last_active_at = time.monotonic()
                sub.settled.set()
                self._post(sub.id, _format_result_message(sub))
                self._persist(sub)
                self._dump_transcript_if_any(sub)
                if sub.inbox:
                    # send_message raced with the end of the turn: never strand
                    # those queued messages — start a follow-up turn now.
                    pending = [payload for _, payload in sub.inbox]
                    sub.inbox = []
                    sub.task = "\n\n".join(pending)
                    continue
                sub.task = await sub.wake.get()
        finally:
            await self._close_child_session(sub)
            if worktree is not None:
                from core.team.worktree import workspace_git_lock

                async with workspace_git_lock(self._workspace):
                    if unsaved:
                        try:
                            salvaged = await asyncio.to_thread(
                                worktree.salvage,
                                worktree_key,
                                self._salvage_dest(sub.id),
                            )
                        except Exception:  # noqa: BLE001 - never block teardown
                            logger.exception("salvage failed for {}", sub.id)
                            salvaged = None
                        if salvaged is not None:
                            logger.info(
                                "sub-agent {} left unmerged work; salvaged to {}",
                                sub.id,
                                salvaged[0],
                            )
                    delete_branch = sub.auto_merge or not kept_branch
                    if delete_branch:
                        await asyncio.to_thread(worktree.cleanup, worktree_key)
                    else:
                        await asyncio.to_thread(
                            worktree.cleanup, worktree_key, delete_branch=False
                        )
                    await asyncio.to_thread(self._remove_empty_worktree_root, worktree)

    async def _finish_isolated_turn(
        self, sub: SubAgent, worktree: Any, worktree_key: str, result: str
    ) -> str:
        """Merge (or branch-commit) one finished isolated turn; returns the result text."""

        from core.team.worktree import MergeResult, workspace_git_lock

        sub._last_unsaved = False  # type: ignore[attr-defined]
        sub._kept_branch = getattr(sub, "_kept_branch", False)  # type: ignore[attr-defined]
        async with workspace_git_lock(self._workspace):
            if not sub.auto_merge:
                try:
                    committed = await asyncio.to_thread(
                        worktree.commit_only,
                        worktree_key,
                        f"subagent {sub.id}: turn {sub.completed_turns + 1}",
                    )
                except Exception as exc:  # noqa: BLE001 - merge failure is data
                    sub._last_unsaved = True  # type: ignore[attr-defined]
                    return f"(isolated, NOT merged — commit failed: {exc})\n{result}"
                if committed:
                    sub._kept_branch = True  # type: ignore[attr-defined]
                branch = worktree.branch_name(worktree_key)
                changed = worktree.changed_files(worktree_key)
                listed = ", ".join(changed[:12])
                if len(changed) > 12:
                    listed += f", … (+{len(changed) - 12} more)"
                tail = f" ({listed})" if listed else ""
                return (
                    f"(isolated, NOT merged — auto_merge is off; changes kept on "
                    f"branch {branch}{tail})\n{result}"
                )
            try:
                merge = await asyncio.to_thread(
                    worktree.merge, worktree_key, before_merge=self._capture_merge_base
                )
            except Exception as exc:  # noqa: BLE001 - merge failure is data
                merge = MergeResult(
                    worker_id=worktree_key,
                    clean=False,
                    detail=f"merge failed: {exc}",
                )
            if not merge.clean:
                # The worktree is removed at teardown; keep the worker's files
                # somewhere durable first so a conflict / blocked / failed merge
                # loses nothing.
                try:
                    salvaged = await asyncio.to_thread(
                        worktree.salvage, worktree_key, self._salvage_dest(sub.id)
                    )
                except Exception:  # noqa: BLE001 - salvage is best-effort
                    logger.exception("salvage failed for {}", sub.id)
                    salvaged = None
                if salvaged is not None:
                    merge.salvage_dir, merge.changed = salvaged
        sub._last_unsaved = not merge.clean and not merge.salvage_dir  # type: ignore[attr-defined]
        return self._describe_merge(merge, result)

    def _dump_transcript_if_any(self, sub: SubAgent) -> None:
        if self._transcript_sink is None:
            return
        if sub.session is not None and getattr(sub.session, "history", None):
            self._write_transcript(sub, sub.session.history)
        elif sub.seed_history:
            self._write_transcript(sub, sub.seed_history)

    @staticmethod
    def _describe_merge(merge, summary: str) -> str:
        if merge.clean:
            return f"(isolated, merged cleanly)\n{summary}"
        if merge.conflicts:
            head = (
                f"(isolated, NOT merged — conflicts in "
                f"{', '.join(merge.conflicts)}; reconcile manually)"
            )
        else:
            head = f"(isolated, merge blocked: {merge.detail})"
        if merge.salvage_dir:
            listed = ", ".join(merge.changed[:12])
            if len(merge.changed) > 12:
                listed += f", … (+{len(merge.changed) - 12} more)"
            head += f"\n(worker changes saved to {merge.salvage_dir}: {listed})"
        return f"{head}\n{summary}"

    @staticmethod
    def _remove_empty_worktree_root(worktree) -> None:
        """Last isolated agent out removes the shared dir and our exclude block."""
        try:
            root = worktree.worktrees_root
            if root.is_dir() and not any(root.iterdir()):
                root.rmdir()
                remove_exclude = getattr(worktree, "_remove_team_exclude", None)
                if callable(remove_exclude):
                    remove_exclude()
        except OSError:
            pass

    def _capture_merge_base(self, paths: list[str]) -> None:
        """Snapshot the base files an isolated child is about to overwrite.

        Called by the worktree merge right before git writes the child's
        branch into the base. The paths are BASE paths on purpose: the child's
        worktree is transient, so snapshots of it could never be restored.
        """
        capture = self._checkpoint_capture
        if capture is None:
            return
        for path in paths:
            try:
                capture(path)
            except Exception:  # noqa: BLE001 - undo must not block the merge
                logger.exception("sub-agent checkpoint capture failed: {}", path)

    async def _run_isolated(self, sub: SubAgent) -> str:
        """One-shot isolated run (external backends; natives use _converse)."""
        from core.team.worktree import (
            MergeResult,
            WorktreeError,
            WorktreeManager,
            workspace_git_lock,
        )

        worktree_key = self.worktree_key(sub.id)
        wt = WorktreeManager(self._workspace, allow_init=False)
        try:
            async with workspace_git_lock(self._workspace):
                await asyncio.to_thread(wt.ensure_base)
                tree = await asyncio.to_thread(wt.create, worktree_key)
        except WorktreeError as exc:
            raise RuntimeError(str(exc)) from exc
        unsaved = True
        kept_branch = False
        try:
            summary = await self._run_task_in(sub, tree)
            if not sub.auto_merge:
                async with workspace_git_lock(self._workspace):
                    try:
                        committed = await asyncio.to_thread(
                            wt.commit_only, worktree_key, f"subagent {sub.id}"
                        )
                    except Exception as exc:  # noqa: BLE001 - merge failure is data
                        return f"(isolated, NOT merged — commit failed: {exc})\n{summary}"
                    kept_branch = bool(committed)
                    branch = wt.branch_name(worktree_key)
                unsaved = False
                return (
                    f"(isolated, NOT merged — auto_merge is off; changes kept on "
                    f"branch {branch})\n{summary}"
                )
            async with workspace_git_lock(self._workspace):
                try:
                    merge = await asyncio.to_thread(
                        wt.merge, worktree_key, before_merge=self._capture_merge_base
                    )
                except Exception as exc:  # noqa: BLE001 - merge failure is data
                    merge = MergeResult(
                        worker_id=worktree_key,
                        clean=False,
                        detail=f"merge failed: {exc}",
                    )
                if not merge.clean:
                    # The worktree goes away below; keep the files first.
                    try:
                        salvaged = await asyncio.to_thread(
                            wt.salvage, worktree_key, self._salvage_dest(sub.id)
                        )
                    except Exception:  # noqa: BLE001 - salvage is best-effort
                        logger.exception("salvage failed for {}", sub.id)
                        salvaged = None
                    if salvaged is not None:
                        merge.salvage_dir, merge.changed = salvaged
            unsaved = not merge.clean and not merge.salvage_dir
            return self._describe_merge(merge, summary)
        finally:
            async with workspace_git_lock(self._workspace):
                if unsaved:
                    try:
                        await asyncio.to_thread(
                            wt.salvage, worktree_key, self._salvage_dest(sub.id)
                        )
                    except Exception:  # noqa: BLE001 - never block teardown
                        logger.exception("salvage failed for {}", sub.id)
                delete_branch = sub.auto_merge or not kept_branch
                if delete_branch:
                    await asyncio.to_thread(wt.cleanup, worktree_key)
                else:
                    await asyncio.to_thread(wt.cleanup, worktree_key, delete_branch=False)
                await asyncio.to_thread(self._remove_empty_worktree_root, wt)

    async def _run_task_in(self, sub: SubAgent, workspace: str) -> str:
        """Dispatch one sub-agent's task to its backend in ``workspace``.

        Both execution modes (shared workspace and isolated worktree) funnel
        through here, so a backend never needs to know about isolation — it
        only ever sees a directory to work in.
        """
        if sub.backend != NATIVE_BACKEND:
            from core.harness.agents.external_backend import run_external_subagent

            return await run_external_subagent(sub.backend, sub.task, workspace)
        return await self._run_subagent(sub, workspace)

    async def _run_subagent(self, sub: SubAgent, workspace: str) -> str:
        from core.agent_setup import SYSTEM_PROMPT, build_agent_session
        from core.events import UserInput

        # Per-child composition. The persona and the capture contract ride the
        # system prompt as ADDITIONAL sections — the base prompt stays, so the
        # child keeps the ordinary tool discipline it was trained on.
        prompt_sections = [SYSTEM_PROMPT]
        if sub.persona:
            prompt_sections.append(f"## Persona\n{sub.persona}")
        if sub.skills:
            prompt_sections.append(
                "## Required skills\nLoad and follow these skills before acting: "
                + ", ".join(sub.skills)
            )
        servers = list(dict.fromkeys((*sub.mcp_servers, *sub.required_mcp_servers)))
        if servers:
            prompt_sections.append(
                "## MCP servers\nThis role depends on these MCP servers: "
                + ", ".join(servers)
                + ". Deferred servers must be activated with the runtime activation "
                "tool before the first call."
            )
        if sub.isolate and sub.base_dirty_at_spawn:
            prompt_sections.append(
                "## Isolated worktree note\nAt spawn time the base workspace had "
                "uncommitted changes. This isolated worktree is branched from HEAD "
                "and does not contain them."
            )
        if sub.completion_requirement is not None:
            prompt_sections.append(
                "## Completion requirement\nBefore ending your turn you MUST call `"
                + sub.completion_requirement.tool
                + "`. The turn cannot finish until that tool has been called."
            )
        capture = None
        extra_tools: tuple = ()
        if sub.output_schema is not None:
            from core.harness.agents.structured_result import (
                StructuredResultCapture,
            )

            capture = StructuredResultCapture(sub.output_schema)
            extra_tools = (capture.make_tool(),)
            prompt_sections.append(capture.prompt_addendum())
        tool_filter = None
        denied = frozenset(sub.disallowed_tools)
        if sub.tool_names is not None or denied:
            from core.harness.agents.structured_result import CAPTURE_TOOL_NAME

            allowed = frozenset(sub.tool_names) if sub.tool_names is not None else None
            if capture is not None:
                # The allowlist must never lock out the mandatory submission
                # channel — that would be a self-contradictory composition.
                if allowed is not None:
                    allowed |= {CAPTURE_TOOL_NAME}
                denied = denied - {CAPTURE_TOOL_NAME}

            def tool_filter(names: tuple[str, ...]) -> tuple[str, ...]:
                return tuple(
                    n
                    for n in names
                    if (allowed is None or n in allowed) and n not in denied
                )

        # A child on the shared workspace writes through the parent Turn's
        # capture directly. An isolated child writes into a throwaway
        # worktree, where per-write snapshots could never be restored; its
        # merged files are captured in the BASE by _capture_merge_base.
        checkpoint_capture = None
        if self._checkpoint_capture is not None:
            try:
                shared = os.path.realpath(workspace) == os.path.realpath(
                    self._workspace
                )
            except (OSError, ValueError):
                shared = False
            if shared:
                checkpoint_capture = self._checkpoint_capture

        session = sub.session
        if session is None:
            session, _model, _engine = build_agent_session(
                workspace=workspace,
                model=sub.model or self._model,
                reasoning_effort=sub.reasoning_effort,
                subagent_auto_compact_window=sub.auto_compact_window,
                completion_requirement=sub.completion_requirement,
                max_iterations=(
                    sub.max_iterations
                    if sub.max_iterations is not None
                    else DEFAULT_NATIVE_MAX_ITERATIONS
                ),
                system_prompt="\n\n".join(prompt_sections),
                execution_profile=self._execution_profile,
                allow_spawn=False,  # depth cap: sub-agents cannot spawn again
                injection_callback=self._make_inbox_drainer(sub),
                agent_context=(sub.id, "subagent"),  # fires SubagentStart/Stop hooks
                agent_role=sub.role,
                approval_callback=self._approval_callback,
                permission_mode_override=(
                    PermissionMode(sub.permission_mode)
                    if sub.permission_mode
                    else (
                        self._permission_mode
                        if self._execution_security_profile is None
                        else None
                    )
                ),
                execution_security_profile=self._execution_security_profile,
                runtime=self._runtime,
                checkpoint_capture=checkpoint_capture,
                project_trusted=self._project_trusted,
                project_hook_approval=self._project_hook_approval,
                additional_directories=self._additional_directories,
                extra_tools=extra_tools,
                tool_filter=tool_filter,
                cost_budget=self._cost_budget,
            )
            sub.session = session
            if sub.seed_history:
                # fork_turns seed on the first turn; the session is then reused
                # for follow-up turns, so later turns continue in place.
                session.load_history(sub.seed_history)
        try:
            final = ""
            async for event in session.run_stream(UserInput(text=sub.task)):
                if event.msg.type == "task_complete":
                    final = event.msg.final_text or ""
            # Carry the finished conversation forward (journal / resume / a
            # rebuilt session after a soft interrupt).
            history = getattr(session, "history", None)
            if history is not None:
                sub.seed_history = [dict(m) for m in history]
            audit = self._audit_child_tool_calls(sub, history)
            from core.event_schema import TaskObservation

            observation = TaskObservation(
                content=(final or "")[:2000], task_id=sub.id
            ).to_dict()
            self.task_observations.append(observation)
            logger.bind(subagent_observation=observation).info(
                "subagent observation task_id={} turns={}",
                sub.id,
                sub.completed_turns,
            )
            if capture is not None:
                structured = capture.render()
                if structured is None:
                    # dsh's rule: a structured delegation without a submission
                    # is a failure, not a prose answer quietly standing in.
                    raise RuntimeError(
                        "sub-agent finished without submitting a structured "
                        f"result; its last message: {final.strip()[:400]!r}"
                    )
                if audit:
                    structured = f"{structured}\n\n{audit}"
                return structured
            result = final.strip() or "(sub-agent produced no summary)"
            return f"{result}\n\n{audit}" if audit else result
        except BaseException:
            # Interrupt/timeout/failure: close the session so the next turn
            # rebuilds it from seed_history (a clean conversation).
            await self._close_child_session(sub)
            raise
        finally:
            self._dump_transcript(sub, session)

    @staticmethod
    def _audit_child_tool_calls(sub: SubAgent, history: Any) -> str:
        """Post-hoc audit: flag tool calls outside the child's declared allowlist.

        A child's allowlist narrowing is enforced by the registry filter; this
        audit turns any silent bypass (e.g. a tool added by a hook) into a
        visible warning on the result the parent receives.
        """

        if history is None:
            return ""
        if sub.tool_names is None and not sub.disallowed_tools:
            return ""
        from core.fanout_guard import forbidden_calls

        calls: list[dict[str, Any]] = []
        for message in history:
            if not isinstance(message, dict):
                continue
            for raw in message.get("tool_calls") or []:
                if not isinstance(raw, dict):
                    continue
                fn = (
                    raw.get("function") if isinstance(raw.get("function"), dict) else {}
                )
                name = fn.get("name") or raw.get("name") or ""
                if name:
                    calls.append({"tool": str(name)})
        allowed = sub.tool_names if sub.tool_names is not None else None
        if allowed is None:
            banned = set(sub.disallowed_tools)
            offenders = [c for c in calls if c["tool"] in banned]
        else:
            offenders = forbidden_calls(calls, list(allowed))
        if not offenders:
            return ""
        names = ", ".join(sorted({str(c["tool"]) for c in offenders}))
        return (
            f"[tool-call audit] {len(offenders)} call(s) outside the sub-agent's "
            f"allowlist: {names}"
        )

    def _dump_transcript(self, sub: SubAgent, session: Any) -> None:
        """Report the child's full conversation to the host's transcript sink.

        The autopsy channel (dsh children are session-backed; DeepCode's were
        invisible): every finished or failed turn hands the host the complete
        message list, so a parent Session can keep a per-child transcript its
        user can actually inspect. Absent sink or failure never disturbs the
        run — visibility must not break the thing it observes.
        """
        if self._transcript_sink is None:
            return
        history = getattr(session, "history", None)
        if history is None:
            return
        self._write_transcript(sub, history)

    def _write_transcript(self, sub: SubAgent, messages: Any) -> None:
        if self._transcript_sink is None:
            return
        try:
            self._transcript_sink(
                sub.id,
                sub.task,
                sub.status,
                [dict(m) for m in messages],
            )
        except Exception:  # noqa: BLE001 - observability must not kill the run
            logger.exception("sub-agent transcript could not be written: {}", sub.id)

    def _persist(self, sub: SubAgent, *, created: bool = False) -> None:
        """Best-effort durable record so the run outlives this process."""
        if self._journal is None:
            return
        try:
            self._journal.record(sub, created=created)
        except Exception:  # noqa: BLE001 - history must not kill the child
            logger.exception("sub-agent run record could not be written: {}", sub.id)

    # -- mailbox ---------------------------------------------------------------

    def _post(self, agent_id: str, message: str) -> None:
        self._mailbox_sequence += 1
        message_id = f"subagent:{agent_id}:{self._mailbox_sequence}"
        target_turn_id = (
            self._active_turn_id_provider()
            if self._active_turn_id_provider is not None
            else None
        )
        if self._runtime_input_sink is not None:
            delivered = False
            if target_turn_id:
                delivered = bool(
                    self._runtime_input_sink(
                        SubagentMessage(
                            message_id=message_id,
                            target_turn_id=target_turn_id,
                            agent_id=agent_id,
                            payload=message,
                        )
                    )
                )
            if not delivered and self._context_note_sink is not None:
                # The result lost the active-Turn race (the Turn closed before
                # the sub-agent finished, or the mailbox refused it). Append
                # it straight to the canonical Session as a between-turns
                # message: the next acquire reloads visible history and the
                # model sees it at the start of its next Turn — instead of
                # the result surviving only on SubAgent.result, unread.
                try:
                    self._context_note_sink(
                        message, "subagent", already_in_history=False
                    )
                except Exception:  # noqa: BLE001 - persistence must not kill _run
                    logger.exception(
                        "late sub-agent result could not be persisted: {}",
                        agent_id,
                    )
        else:
            self._mailbox.append(
                (
                    message_id,
                    agent_id,
                    message,
                )
            )
        self._activity.set()

    async def wait_for_activity(self, timeout: float | None) -> str:
        """Park until a sub-agent posts to the mailbox, or timeout. Returns a
        short outcome; the messages themselves reach the model via injection."""
        if self._mailbox:
            return "One or more sub-agents have results waiting."
        if self.active_count() == 0:
            return "No sub-agents are running."
        self._activity.clear()
        # Re-check after clearing: a result posted in the check→clear window set
        # the event we just reset, but its message is safe in the mailbox.
        if self._mailbox:
            return "One or more sub-agents have results waiting."
        try:
            await asyncio.wait_for(self._activity.wait(), timeout=timeout)
        except TimeoutError:
            return "Wait timed out; sub-agents are still running."
        return "One or more sub-agents finished."

    async def drain_injections(
        self,
        limit: int | None = None,
    ) -> list[SubagentMessage]:
        """Pop pending mailbox messages as user-role injections for the parent's
        next turn. Wired as the run's ``injection_callback``."""
        if not self._mailbox:
            return []
        target_turn_id = (
            self._active_turn_id_provider()
            if self._active_turn_id_provider is not None
            else self._local_runtime_id
        )
        if not target_turn_id:
            return []
        take = self._mailbox if limit is None else self._mailbox[:limit]
        self._mailbox = self._mailbox[len(take) :]
        if not self._mailbox:
            self._activity.clear()
        return [
            SubagentMessage(
                message_id=message_id,
                target_turn_id=target_turn_id,
                agent_id=agent_id,
                payload=payload,
            )
            for message_id, agent_id, payload in take
        ]

    async def close(self) -> None:
        """Release all running sub-agents before session teardown returns."""

        await self.cancel_running()

    async def cancel_running(self) -> None:
        """Cancel and join every child task owned by the active parent Turn.

        Cancellation is not complete when :meth:`asyncio.Task.cancel` returns;
        child cleanup runs while the resulting ``CancelledError`` unwinds.  The
        parent therefore joins each task so no sub-agent can keep using tools,
        network access, or its worktree after the Turn becomes terminal.
        """

        handles = tuple(
            sub.handle
            for sub in self._agents.values()
            if sub.handle is not None and not sub.handle.done()
        )
        for handle in handles:
            # A second cancel while the child is unwinding would interrupt its
            # AgentSession.aclose() finally block. One cancellation request is
            # sufficient; all callers still join the same task below.
            if handle.cancelling() == 0:
                handle.cancel()
        if handles:
            await asyncio.gather(*handles, return_exceptions=True)
