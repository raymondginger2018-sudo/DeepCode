"""Single construction path for the shared AgentRunner kernel.

Kernel consumers (AgentSession, the compat agent shim, workflows, offline
evaluation) all construct the same :class:`AgentRunner`. Routing construction
through this module keeps the execution stack single and gives tests one seam.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from core.agent_runtime.runner import AgentRunner
from core.providers.base import LLMProvider

if TYPE_CHECKING:
    from core.agent_runtime.runner import AgentRunResult, AgentRunSpec


def new_agent_runner(provider: LLMProvider) -> AgentRunner:
    """Create the shared tool-using agent loop for ``provider``."""

    return AgentRunner(provider)


async def run_agent_spec(provider: LLMProvider, spec: AgentRunSpec) -> AgentRunResult:
    """Run one :class:`AgentRunSpec` through the shared kernel."""

    return await new_agent_runner(provider).run(spec)
