"""Harness-independent tool taxonomy (borrowed from xai-org/grok-build).

A tool's *name* is a model-facing label that varies by frontend and MCP
server (``read`` vs ``read_file`` vs ``mcp__fs__read_file``); its *kind* is
the semantic capability behind it. Permission checks, read-only detection,
prompt sections and result presentation all want the kind, not the spelling.

Every built-in name maps to one :class:`ToolKind`. A new tool that does not
map falls to ``OTHER`` — which is deliberately *not* read-only — and the
registry-consistency test fails until the mapping is added, mirroring Grok
Build's exhaustive ``match`` on ``ToolKind``.

Naming follows MCP conventions: a wrapped MCP tool (``mcp_<server>_<tool>``)
resolves by the same ``_<name>`` suffix match the permission engine uses.
"""

from __future__ import annotations

from enum import Enum


class ToolKind(str, Enum):
    READ = "read"
    EDIT = "edit"
    WRITE = "write"
    DELETE = "delete"
    MOVE = "move"
    LIST = "list"
    SEARCH = "search"
    LSP = "lsp"
    EXECUTE = "execute"
    PLAN = "plan"
    WEB_SEARCH = "web_search"
    WEB_FETCH = "web_fetch"
    SKILL = "skill"
    MEMORY = "memory"
    TASK = "task"
    AGENT = "agent"
    ASK_USER = "ask_user"
    GOAL = "goal"
    MONITOR = "monitor"
    FEEDBACK = "feedback"
    WORKFLOW = "workflow"
    OTHER = "other"


_PRESENTATION: dict[ToolKind, str] = {
    ToolKind.READ: "Read",
    ToolKind.EDIT: "Edit",
    ToolKind.WRITE: "Write",
    ToolKind.DELETE: "Delete",
    ToolKind.MOVE: "Move",
    ToolKind.LIST: "List Files",
    ToolKind.SEARCH: "Search",
    ToolKind.LSP: "Code Intelligence",
    ToolKind.EXECUTE: "Run Command",
    ToolKind.PLAN: "Plan",
    ToolKind.WEB_SEARCH: "Web Search",
    ToolKind.WEB_FETCH: "Web Fetch",
    ToolKind.SKILL: "Skill",
    ToolKind.MEMORY: "Memory",
    ToolKind.TASK: "Task",
    ToolKind.AGENT: "Subagent",
    ToolKind.ASK_USER: "Ask User",
    ToolKind.GOAL: "Goal",
    ToolKind.MONITOR: "Monitor",
    ToolKind.FEEDBACK: "Feedback",
    ToolKind.WORKFLOW: "Workflow",
    ToolKind.OTHER: "Tool",
}

# Kinds that never mutate the workspace or external state by themselves.
READ_ONLY_KINDS: frozenset[ToolKind] = frozenset(
    {
        ToolKind.READ,
        ToolKind.LIST,
        ToolKind.SEARCH,
        ToolKind.LSP,
        ToolKind.WEB_SEARCH,
        ToolKind.WEB_FETCH,
        ToolKind.PLAN,
        ToolKind.SKILL,
    }
)

# Kinds that change files in the workspace (what accept_edits auto-allows).
FILE_EDIT_KINDS: frozenset[ToolKind] = frozenset(
    {ToolKind.EDIT, ToolKind.WRITE, ToolKind.DELETE, ToolKind.MOVE}
)

# Kinds that run arbitrary commands.
SHELL_KINDS: frozenset[ToolKind] = frozenset({ToolKind.EXECUTE})

_NAME_TO_KIND: dict[str, ToolKind] = {
    # Read
    "read": ToolKind.READ,
    "read_file": ToolKind.READ,
    "read_multiple_files": ToolKind.READ,
    "read_code_mem": ToolKind.READ,
    "get_file_structure": ToolKind.READ,
    "recall_tool_result": ToolKind.READ,
    "memory_search": ToolKind.READ,
    "memory_get": ToolKind.READ,
    # List
    "ls": ToolKind.LIST,
    "list_dir": ToolKind.LIST,
    # Search
    "grep": ToolKind.SEARCH,
    "glob": ToolKind.SEARCH,
    "grep_files": ToolKind.SEARCH,
    "search_code": ToolKind.SEARCH,
    "search_code_references": ToolKind.SEARCH,
    "get_indexes_overview": ToolKind.SEARCH,
    "get_operation_history": ToolKind.SEARCH,
    # LSP
    "lsp": ToolKind.LSP,
    # Edit / write family
    "edit": ToolKind.EDIT,
    "edit_file": ToolKind.EDIT,
    "hashline_edit": ToolKind.EDIT,
    "multi_edit": ToolKind.EDIT,
    "replace": ToolKind.EDIT,
    "write": ToolKind.WRITE,
    "write_file": ToolKind.WRITE,
    "create_file": ToolKind.WRITE,
    "apply_patch": ToolKind.WRITE,
    "notebook_edit": ToolKind.WRITE,
    "delete_file": ToolKind.DELETE,
    "move_file": ToolKind.MOVE,
    # Execute
    "bash": ToolKind.EXECUTE,
    "powershell": ToolKind.EXECUTE,
    "run_steps": ToolKind.EXECUTE,
    "exec": ToolKind.EXECUTE,
    "execute_bash": ToolKind.EXECUTE,
    "execute_commands": ToolKind.EXECUTE,
    # Plan
    "update_plan": ToolKind.PLAN,
    "enter_plan_mode": ToolKind.PLAN,
    "exit_plan_mode": ToolKind.PLAN,
    "sleep": ToolKind.PLAN,
    # Web
    "web_search": ToolKind.WEB_SEARCH,
    "web_fetch": ToolKind.WEB_FETCH,
    # Skill / memory
    "skill": ToolKind.SKILL,
    "memory": ToolKind.MEMORY,
    "memory_write": ToolKind.MEMORY,
    # Tasks and background shells
    "task_create": ToolKind.TASK,
    "task_get": ToolKind.TASK,
    "task_list": ToolKind.TASK,
    "task_update": ToolKind.TASK,
    "task_output": ToolKind.TASK,
    "task_stop": ToolKind.TASK,
    "bash_output": ToolKind.TASK,
    "bash_kill": ToolKind.TASK,
    # Delegation / agent messaging
    "spawn_agent": ToolKind.AGENT,
    "wait_agent": ToolKind.AGENT,
    "list_agents": ToolKind.AGENT,
    "interrupt_agent": ToolKind.AGENT,
    "close_agent": ToolKind.AGENT,
    "send_message": ToolKind.AGENT,
    "send_subagent_message": ToolKind.AGENT,
    # Interaction / goals / observability
    "request_user_input": ToolKind.ASK_USER,
    "ask_user_question": ToolKind.ASK_USER,
    "get_goal": ToolKind.GOAL,
    "update_goal": ToolKind.GOAL,
    "propose_goal_checks": ToolKind.GOAL,
    "monitor": ToolKind.MONITOR,
    "config_read": ToolKind.READ,
    "session_summary": ToolKind.READ,
    "tool_search": ToolKind.SEARCH,
    "send_feedback": ToolKind.FEEDBACK,
    "workflow": ToolKind.WORKFLOW,
}

READ_ONLY_TOOL_NAMES: frozenset[str] = frozenset(
    name for name, kind in _NAME_TO_KIND.items() if kind in READ_ONLY_KINDS
)
FILE_EDIT_TOOL_NAMES: frozenset[str] = frozenset(
    name for name, kind in _NAME_TO_KIND.items() if kind in FILE_EDIT_KINDS
)
SHELL_TOOL_NAMES: frozenset[str] = frozenset(
    name for name, kind in _NAME_TO_KIND.items() if kind in SHELL_KINDS
)


def presentation_name(kind: ToolKind) -> str:
    """Unified display label for the kind (display only, never an API name)."""
    return _PRESENTATION.get(kind, "Tool")


def is_read_only(kind: ToolKind) -> bool:
    return kind in READ_ONLY_KINDS


def resolve_tool_kind(tool_name: str) -> ToolKind:
    """Map a model-facing tool name (including ``mcp_*`` wrappers) to its kind."""
    name = str(tool_name or "").strip()
    if name in _NAME_TO_KIND:
        return _NAME_TO_KIND[name]
    if name.startswith("mcp_"):
        # Longest suffix first so ``read_file`` wins over ``read``.
        for suffix in sorted(_NAME_TO_KIND, key=len, reverse=True):
            if name.endswith(f"_{suffix}"):
                return _NAME_TO_KIND[suffix]
    return ToolKind.OTHER


__all__ = [
    "FILE_EDIT_KINDS",
    "FILE_EDIT_TOOL_NAMES",
    "READ_ONLY_KINDS",
    "READ_ONLY_TOOL_NAMES",
    "SHELL_KINDS",
    "SHELL_TOOL_NAMES",
    "ToolKind",
    "is_read_only",
    "presentation_name",
    "resolve_tool_kind",
]
