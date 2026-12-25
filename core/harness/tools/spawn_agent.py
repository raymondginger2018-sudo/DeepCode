"""spawn_agent / wait_agent — model-driven concurrent delegation (C2).

The model decides when to hand a concrete, self-contained subtask to a fresh
sub-agent. ``spawn_agent`` is NON-blocking: it starts the sub-agent in the
background and returns its id, so the model can spawn several that run
concurrently, keep working, then ``wait_agent`` to let their results arrive.
Results are delivered through the parent's mailbox (injected into the next turn).

Both tools share one :class:`~core.harness.agents.control.AgentControl`, created
per top-level session. A spawned sub-agent is built without these tools, so
delegation cannot recurse. A child spawned without an explicit ``tools``
allowlist inherits the parent's tool face, so a restricted parent cannot grant
its child a broader capability set.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable
from typing import Any

from core.agent_runtime.tools.base import Tool, tool_parameters
from core.harness.agents.control import (
    NATIVE_BACKEND,
    AgentControl,
    AgentLimitError,
)
from core.harness.tools.shell import NEEDS_BASH


def _parse_fork_turns(value: Any) -> str | int:
    """Normalize the fork_turns arg to 'none' | 'all' | positive int."""
    if value is None:
        return "none"
    text = str(value).strip().lower()
    if text in ("none", "all"):
        return text
    try:
        n = int(text)
    except ValueError:
        return "none"
    return n if n > 0 else "none"


def _available_skill_names(workspace: str) -> frozenset[str]:
    """Active skill names discoverable in the workspace (for role validation)."""

    from core.skills.models import SkillStatus
    from core.skills.runtime import SkillRuntime

    return frozenset(
        record.name
        for record in SkillRuntime(workspace).catalog().records
        if record.status is SkillStatus.ACTIVE
    )


def _configured_mcp_names(workspace: str, project_trusted: bool) -> frozenset[str]:
    """MCP server names/ids configured for the workspace (for role validation)."""

    from core.mcp import McpConfigResolver

    plan = McpConfigResolver().resolve(workspace, project_trusted=project_trusted)
    names: set[str] = set()
    for server in plan.servers:
        names.add(server.name)
        names.add(server.server_id)
    return frozenset(names)


@tool_parameters(
    {
        "type": "object",
        "properties": {
            "name": {
                "type": "string",
                "description": "A short stable label for this subtask (e.g. the "
                "target module name). Re-spawning the same name while it runs is "
                "refused, so name each subtask once and don't re-spawn it.",
            },
            "task": {
                "type": "string",
                "description": "A concrete, self-contained subtask for the "
                "sub-agent, with enough context to complete it on its own.",
            },
            "agent_type": {
                "type": "string",
                "description": (
                    "Optional reusable role from .deepcode/agents/<name>.md "
                    "or ~/.deepcode/agents/<name>.md. Built-ins: 'general' "
                    "(full tools), 'explore' (read-only search) and 'plan' "
                    "(read-only research). A role supplies a persona, a tool "
                    "allowlist, model/effort, a turn cap and isolation "
                    "defaults; project/user files shadow built-ins, and "
                    "explicit arguments still narrow them."
                ),
            },
            "isolate": {
                "type": "boolean",
                "description": "Run the sub-agent in an isolated worktree and "
                "merge its result back with conflict detection (default true — "
                "parallel-safe). Set false to share the workspace directly.",
            },
            "fork_turns": {
                "type": "string",
                "description": "How much of your conversation the sub-agent "
                "inherits: 'none' (default, fresh), 'all', or a number N for the "
                "last N turns. Use it when the subtask needs your prior context.",
            },
            "auto_merge": {
                "type": "boolean",
                "description": "Only for isolate=true: merge the isolated work "
                "into the workspace when a turn finishes (default true). Set "
                "false to keep changes on the worker's branch for manual review "
                "instead of merging automatically.",
            },
            "force": {
                "type": "boolean",
                "description": "Re-run a named subtask that already finished "
                "(idle/done). Never bypasses a currently running duplicate.",
            },
            "backend": {
                "type": "string",
                "enum": ["native", "codex", "claude-code"],
                "description": "Which agent runs the subtask: 'native' "
                "(default, a DeepCode sub-agent), 'codex' (the Codex CLI), or "
                "'claude-code' (the Claude Code CLI) — external CLIs use their "
                "own models and policies. An external sub-agent gets ONLY the "
                "task text and the workspace — no conversation context, no "
                "send_message, and none of persona/tools/output_schema — so "
                "write it a fully self-contained task.",
            },
            "persona": {
                "type": "string",
                "description": "Optional extra system-prompt section shaping "
                "the sub-agent's role (e.g. 'You are a security reviewer; "
                "report findings, change nothing'). Native backend only.",
            },
            "tools": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Optional allowlist of tool names the "
                'sub-agent may use (e.g. ["read_file", "grep"] for a '
                "read-only reviewer). Defaults to this session's tool face; "
                "it can only narrow that set, never widen it. "
                "Native backend only.",
            },
            "output_schema": {
                "type": "object",
                "description": "Optional object-rooted JSON Schema the "
                "sub-agent's result must satisfy. It is forced to submit a "
                "conforming object, and the RESULT you receive is that JSON — "
                "use this when you need structured data back, not prose. "
                "Native backend only.",
            },
        },
        "required": ["name", "task"],
    }
)
class SpawnAgentTool(Tool):
    """Start a sub-agent on a subtask in the background (non-blocking)."""

    def __init__(
        self,
        control: AgentControl,
        *,
        known_tools: tuple[str, ...] | Callable[[], Collection[str]] = (),
        known_tools_provider: Callable[[], Iterable[str]] | None = None,
        workspace: str | None = None,
    ):
        self._control = control
        self._workspace = workspace
        # The parent's tool vocabulary, used to fail a `tools` allowlist that
        # names nothing real. Verified live: an allowlist of ["read_file"]
        # (the tool is called "read") silently produced a tool-less child
        # that invented its answer instead of reading anything. When a live
        # provider is supplied it is consulted per call, so tools registered
        # after this one (config_read, session_summary, goals, MCP, ...) are
        # part of the vocabulary too.
        self._known_tools = (
            known_tools
            if callable(known_tools)
            else (frozenset(known_tools) or None)
        )
        self._known_tools_provider = known_tools_provider

    def _known_tool_names(self) -> frozenset[str] | None:
        if self._known_tools_provider is not None:
            try:
                names = self._known_tools_provider()
            except Exception:  # noqa: BLE001 - validation is best-effort
                names = None
            if names is not None:
                return frozenset(str(name) for name in names)
        if callable(self._known_tools):
            try:
                names = self._known_tools()
            except Exception:  # noqa: BLE001 - validation is best-effort
                names = None
            if names is not None:
                return frozenset(str(name) for name in names)
            return None
        return self._known_tools

    @property
    def name(self) -> str:
        return "spawn_agent"

    @property
    def description(self) -> str:
        return (
            "Delegate a concrete, self-contained subtask to a fresh sub-agent "
            "that runs in the BACKGROUND (this returns immediately with an id). "
            "Spawn several to run in parallel, keep doing your own critical-path "
            "work, then call wait_agent to receive their results. Do urgent or "
            "tightly-coupled work yourself. Sub-agents run isolated and merge "
            "back by default — their files are NOT visible until they finish, so "
            "spawn each subtask ONCE and use wait_agent/list_agents to check on "
            "it; do not re-spawn the same task."
        )

    async def execute(self, **kwargs: Any) -> Any:
        task = str(kwargs.get("task") or "").strip()
        if not task:
            return "Error: 'task' is required — describe a concrete, self-contained subtask."
        name = str(kwargs.get("name") or "").strip() or None
        agent_type = str(kwargs.get("agent_type") or "").strip()
        definition = None
        if agent_type:
            if not self._workspace:
                return "Error: agent_type requires a workspace-scoped session."
            from core.harness.agents.definitions import (
                AgentDefinitionError,
                resolve_definition,
            )

            try:
                definition = resolve_definition(
                    self._workspace,
                    agent_type,
                    project_trusted=bool(
                        getattr(self._control, "project_trusted", False)
                    ),
                )
            except AgentDefinitionError as exc:
                return f"Error: {exc}"
            if definition.permission_mode == "bypass":
                return (
                    f"Error: agent type {agent_type!r} requests bypass "
                    "permissions, which a sub-agent may not inherit."
                )
        skills: tuple[str, ...] = ()
        role_mcp: tuple[str, ...] = ()
        role_required_mcp: tuple[str, ...] = ()
        if definition is not None:
            skills = tuple(definition.skills)
            role_mcp = tuple(definition.mcp_servers)
            role_required_mcp = tuple(definition.required_mcp_servers)
            if skills:
                available = _available_skill_names(str(self._workspace))
                unknown = [name for name in skills if name not in available]
                if unknown:
                    return (
                        f"Error: agent type {agent_type!r} requires unknown skill(s): "
                        f"{', '.join(unknown)}; available: "
                        f"{', '.join(sorted(available)) or 'none'}."
                    )
            wanted_mcp = tuple(dict.fromkeys((*role_mcp, *role_required_mcp)))
            if wanted_mcp:
                configured = _configured_mcp_names(
                    str(self._workspace),
                    bool(getattr(self._control, "project_trusted", False)),
                )
                missing = [
                    name
                    for name in wanted_mcp
                    if name not in configured and f"{name}-mcp" not in configured
                ]
                if missing:
                    return (
                        f"Error: agent type {agent_type!r} requires MCP server(s) "
                        f"not configured in this workspace: {', '.join(missing)}; "
                        f"configured: {', '.join(sorted(configured)) or 'none'}."
                    )
        isolate_value = kwargs.get("isolate")
        if isolate_value is None:
            isolate = definition.isolation != "shared" if definition else True
        else:
            isolate = bool(isolate_value)
        fork_value = kwargs.get("fork_turns")
        if fork_value is None and definition is not None:
            fork_value = definition.fork_turns
        fork_turns = _parse_fork_turns(fork_value)
        backend = str(kwargs.get("backend") or "native").strip().lower()
        persona = kwargs.get("persona")
        explicit_tools = kwargs.get("tools") is not None
        tools = kwargs.get("tools")
        disallowed: list[str] = []
        if definition is not None:
            if persona is None:
                persona = definition.system_prompt or None
            if tools is None and definition.tools is not None:
                tools = list(definition.tools)
            elif tools is not None and definition.tools is not None:
                tools = [tool for tool in tools if tool in definition.tools]
            if definition.disallowed_tools:
                # A deny filter, never a synthesized allowlist: building a
                # whitelist from a snapshot of tool names silently dropped
                # tools that were registered later (MCP, goals, config_read).
                disallowed = list(definition.disallowed_tools)
                if tools is not None:
                    tools = [
                        tool for tool in tools if tool not in disallowed
                    ]
        if tools is not None and not isinstance(tools, (list, tuple)):
            return "Error: 'tools' must be an array of tool names."
        known = self._known_tool_names()
        if tools:
            if not known:
                if explicit_tools:
                    return (
                        "Error: cannot validate 'tools' — the tool catalog is "
                        "unavailable; omit 'tools' to use the role/standard set."
                    )
            else:
                unknown = [str(t) for t in tools if str(t) not in known]
                if unknown:
                    return (
                        f"Error: unknown tool name(s) {', '.join(unknown)} in "
                        "'tools' — the allowlist would silently strip the "
                        "sub-agent of capabilities it needs. Available: "
                        f"{', '.join(sorted(known))}."
                    )
        if tools and "bash" not in tools:
            orphaned = sorted(NEEDS_BASH.intersection(str(t) for t in tools))
            if orphaned:
                return (
                    f"Error: 'tools' lists {', '.join(orphaned)} without bash. "
                    "Add bash to the list, or leave out what needs it."
                )
        if (
            backend != NATIVE_BACKEND
            and known is not None
            and "bash" not in known
        ):
            # An external agent is a program with a shell of its own.
            return (
                f"Error: the {backend} backend runs commands of its own, and "
                "this Session has no bash tool. Use the native backend."
            )
        if backend == NATIVE_BACKEND and tools is None and known is not None:
            tools = sorted(known)
        output_schema = kwargs.get("output_schema")
        if output_schema is not None and not isinstance(output_schema, dict):
            return "Error: 'output_schema' must be a JSON object."
        try:
            agent_id = self._control.spawn(
                task,
                name=name,
                isolate=isolate,
                fork_turns=fork_turns,
                backend=backend,
                persona=str(persona) if persona is not None else None,
                tools=tools,
                disallowed_tools=disallowed or None,
                model=definition.model if definition else None,
                reasoning_effort=definition.effort if definition else None,
                auto_compact_window=(
                    definition.auto_compact_window if definition else None
                ),
                completion_requirement=(
                    definition.completion_requirement if definition else None
                ),
                max_iterations=definition.max_turns if definition else None,
                permission_mode=(
                    definition.permission_mode if definition else None
                ),
                output_schema=output_schema,
                role=definition.name if definition else "",
                force=bool(kwargs.get("force")),
                auto_merge=(
                    True
                    if kwargs.get("auto_merge") is None
                    else bool(kwargs.get("auto_merge"))
                ),
                skills=skills,
                mcp_servers=role_mcp,
                required_mcp_servers=role_required_mcp,
            )
        except AgentLimitError as exc:
            return f"Error: {exc}"
        message = (
            f"Spawned {agent_id} (running in the background; its files are not "
            f"visible until it finishes). Continue other work, then call "
            f"wait_agent to receive its result. Do not re-spawn this same task."
        )
        getter = getattr(self._control, "get", None)
        if callable(getter):
            sub = getter(agent_id)
            if getattr(sub, "base_dirty_at_spawn", False):
                message += (
                    "\nNote: the base workspace has uncommitted changes; this "
                    "isolated worktree is branched from HEAD and does not include them."
                )
        return message


@tool_parameters(
    {
        "type": "object",
        "properties": {
            "timeout_ms": {
                "type": "integer",
                "description": "Max time to wait for a sub-agent to post a "
                "result, in milliseconds (default 300000).",
            }
        },
        "required": [],
    }
)
class WaitAgentTool(Tool):
    """Wait until a spawned sub-agent posts a result (or timeout)."""

    _DEFAULT_TIMEOUT_MS = 300_000

    def __init__(self, control: AgentControl):
        self._control = control

    @property
    def name(self) -> str:
        return "wait_agent"

    @property
    def description(self) -> str:
        return (
            "Wait for a background sub-agent (spawned with spawn_agent) to post "
            "a result. Returns when one finishes or the timeout elapses; the "
            "actual results are delivered to you as messages on your next step. "
            "Use only when no independent work remains, and avoid repeated "
            "polling — list_agents shows what is still running."
        )

    @property
    def waits(self) -> bool:
        # Only while there is work to wait for: with nothing running, a
        # repeated answer is a loop like any other.
        return self._control.active_count() > 0

    @property
    def read_only(self) -> bool:
        # Just parks on the mailbox — no workspace / security side effects.
        return True

    async def execute(self, **kwargs: Any) -> Any:
        raw = kwargs.get("timeout_ms")
        try:
            timeout_ms = int(raw) if raw is not None else self._DEFAULT_TIMEOUT_MS
        except (TypeError, ValueError):
            timeout_ms = self._DEFAULT_TIMEOUT_MS
        timeout_ms = max(1_000, timeout_ms)
        return await self._control.wait_for_activity(timeout_ms / 1000.0)


@tool_parameters({"type": "object", "properties": {}, "required": []})
class ListAgentsTool(Tool):
    """List the sub-agents spawned this session and their status."""

    def __init__(self, control: AgentControl):
        self._control = control

    @property
    def name(self) -> str:
        return "list_agents"

    @property
    def description(self) -> str:
        return (
            "List the sub-agents you have spawned this session, with each one's "
            "status (running | idle | done | failed), backend and task. Use before "
            "waiting, messaging or interrupting so you act on a still-running "
            "agent; only native agents accept send_message."
        )

    @property
    def waits(self) -> bool:
        # Only while there is work to wait for: with nothing running, a
        # repeated answer is a loop like any other.
        return self._control.active_count() > 0

    @property
    def read_only(self) -> bool:
        return True

    async def execute(self, **kwargs: Any) -> Any:
        agents = self._control.all()
        if not agents:
            return "No sub-agents have been spawned."
        # The backend is part of the row because it decides what the model may
        # do next: only native sub-agents accept send_message.
        return "\n".join(
            f"- {a.id}: {a.status}"
            + (f" [{a.backend}]" if a.backend != "native" else "")
            + f" — {a.task[:80]}"
            for a in agents
        )


@tool_parameters(
    {
        "type": "object",
        "properties": {
            "agent": {
                "type": "string",
                "description": "The id of the sub-agent to interrupt (from spawn_agent).",
            }
        },
        "required": ["agent"],
    }
)
class InterruptAgentTool(Tool):
    """Interrupt (cancel) a running sub-agent."""

    def __init__(self, control: AgentControl):
        self._control = control

    @property
    def name(self) -> str:
        return "interrupt_agent"

    @property
    def description(self) -> str:
        return (
            "Stop a running sub-agent's CURRENT work. A native sub-agent is "
            "not killed: it parks idle with its conversation intact, and "
            "send_message gives it a new direction. Use this to redirect a "
            "sub-agent heading the wrong way without losing its progress. "
            "External (codex/claude-code) sub-agents are cancelled outright."
        )

    async def execute(self, **kwargs: Any) -> Any:
        agent_id = str(kwargs.get("agent") or "").strip()
        if not agent_id:
            return "Error: 'agent' id is required."
        return self._control.interrupt(agent_id)


@tool_parameters(
    {
        "type": "object",
        "properties": {
            "agent": {
                "type": "string",
                "description": "The id of the running sub-agent (from spawn_agent).",
            },
            "message": {
                "type": "string",
                "description": "The message to deliver — extra context, a "
                "correction, or a follow-up instruction.",
            },
        },
        "required": ["agent", "message"],
    }
)
class SendMessageTool(Tool):
    """Send a message to a running sub-agent (delivered on its next step)."""

    def __init__(self, control: AgentControl):
        self._control = control

    @property
    def name(self) -> str:
        return "send_message"

    @property
    def description(self) -> str:
        return (
            "Send a message to a sub-agent you spawned. While it is RUNNING, "
            "the message is injected into its work at its next step. While it "
            "is IDLE (finished a turn, or interrupted), the message wakes it "
            "and becomes its next task — continuing the same conversation, so "
            "follow-up questions and course corrections both work."
        )

    @property
    def read_only(self) -> bool:
        return True

    async def execute(self, **kwargs: Any) -> Any:
        agent_id = str(kwargs.get("agent") or "").strip()
        message = str(kwargs.get("message") or "")
        if not agent_id:
            return "Error: 'agent' id is required."
        return self._control.send_message(agent_id, message)


@tool_parameters(
    {
        "type": "object",
        "properties": {
            "agent": {
                "type": "string",
                "description": "The id of the sub-agent to close (from spawn_agent).",
            }
        },
        "required": ["agent"],
    }
)
class CloseAgentTool(Tool):
    """Close a sub-agent and forget it, freeing its retained conversation."""

    def __init__(self, control: AgentControl):
        self._control = control

    @property
    def name(self) -> str:
        return "close_agent"

    @property
    def description(self) -> str:
        return (
            "Close a sub-agent you no longer need: cancels the running turn (if "
            "any), joins it, removes it from list_agents and frees its retained "
            "conversation. Work kept on a branch (auto_merge=false) stays on "
            "that branch."
        )

    async def execute(self, **kwargs: Any) -> Any:
        agent_id = str(kwargs.get("agent") or "").strip()
        if not agent_id:
            return "Error: 'agent' id is required."
        return await self._control.close_agent(agent_id)
