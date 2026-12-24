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

from .agent_setup_common import _DELEGATION_PROMPT, _build_harness_audit_logger, _build_harness_write_scope, _completion_verifier, _compose_tool_filters, _env_value, _legacy_execution_profile, _register_engine_bridge, _wire_code_mode, _wire_tool_permissions, _CODE_MODE_TOOLS, _reviewer_execution_profile, _split_path_list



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


# Tools callable from inside code mode (C5b): file / shell / search — the ones
# worth batching in a loop. Meta tools (plan, delegation, hooks, memory) are
# intentionally not exposed to the code.

























from .agent_setup_part import SYSTEM_PROMPT, build_agent_session


from core.harness.agents.session_contract import register_session_builder as _register_session_builder

_register_session_builder(build_agent_session)
