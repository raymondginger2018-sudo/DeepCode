"""Agent runtime: stateless tool-using LLM loop ported from nanobot.

Public surface:
- :class:`AgentRunner`, :class:`AgentRunSpec`, :class:`AgentRunResult`
  (:mod:`core.agent_runtime.runner`)
- :class:`AgentHook`, :class:`AgentHookContext`, :class:`CompositeHook`
  (:mod:`core.agent_runtime.hook`)
- :class:`Tool`, :class:`ToolRegistry`, ``connect_mcp_servers``
  (:mod:`core.agent_runtime.tools`)

Names resolve lazily so importing a light submodule (``core.agent_runtime.tools.mcp``
from config) does not pull the runner, the MCP SDK and its OAuth stack into the
CLI startup path. ``from core.agent_runtime import AgentRunner`` keeps working
through PEP 562 ``__getattr__``.
"""

from __future__ import annotations

import importlib

_EXPORTS: dict[str, tuple[str, str]] = {
    "AgentHook": ("core.agent_runtime.hook", "AgentHook"),
    "AgentHookContext": ("core.agent_runtime.hook", "AgentHookContext"),
    "CompositeHook": ("core.agent_runtime.hook", "CompositeHook"),
    "GoalObjectiveUpdated": (
        "core.agent_runtime.injections",
        "GoalObjectiveUpdated",
    ),
    "MailboxState": ("core.agent_runtime.injections", "MailboxState"),
    "SubagentMessage": ("core.agent_runtime.injections", "SubagentMessage"),
    "TurnInputMailbox": ("core.agent_runtime.injections", "TurnInputMailbox"),
    "TurnInputSink": ("core.agent_runtime.injections", "TurnInputSink"),
    "UserSteer": ("core.agent_runtime.injections", "UserSteer"),
    "compose_injection_callbacks": (
        "core.agent_runtime.injections",
        "compose_injection_callbacks",
    ),
    "run_parallel_llm": ("core.agent_runtime.parallel", "run_parallel_llm"),
    "AgentRunner": ("core.agent_runtime.runner", "AgentRunner"),
    "AgentRunResult": ("core.agent_runtime.runner", "AgentRunResult"),
    "AgentRunSpec": ("core.agent_runtime.runner", "AgentRunSpec"),
    "Tool": ("core.agent_runtime.tools.base", "Tool"),
    "MCPPromptWrapper": (
        "core.agent_runtime.tools.mcp",
        "MCPPromptWrapper",
    ),
    "MCPResourceWrapper": (
        "core.agent_runtime.tools.mcp",
        "MCPResourceWrapper",
    ),
    "MCPToolWrapper": ("core.agent_runtime.tools.mcp", "MCPToolWrapper"),
    "connect_mcp_servers": (
        "core.agent_runtime.tools.mcp",
        "connect_mcp_servers",
    ),
    "ToolRegistry": ("core.agent_runtime.tools.registry", "ToolRegistry"),
}

__all__ = list(_EXPORTS)


def __getattr__(name: str):
    target = _EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attribute = target
    value = getattr(importlib.import_module(module_name), attribute)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted({*globals(), *__all__})
