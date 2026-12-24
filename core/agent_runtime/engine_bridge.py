"""In-process bridge exposing selected DeepCode Engine capabilities as native tools.

Motivation
----------
The full ENGINE MCP server (``mcp_servers/deepcode_engine_server.py``) is a
separate process that eagerly constructs ~20 subsystems and exposes 55 tools.
That is heavy: a subprocess handshake, a 10s startup timeout, and 55 tool
schemas in every session's prompt. Most of its surface is redundant with the
native runner (parallel execution, sub-agents, memory, permissions).

This bridge keeps only the four capabilities that have **no** native equivalent
and exposes them as ordinary :class:`~core.agent_runtime.tools.base.Tool`
instances, dispatched in-process — no subprocess, no MCP, no schema bloat.

Design notes
------------
* **Lazy.** Importing this module costs nothing. The engine subsystems are
  imported and instantiated only when one of the bridged tools is first
  executed (see :func:`_subsystems`). Until then no engine code runs.
* **No ``asyncio.run`` conflict.** The engine's public ``handle()`` dispatcher
  internally calls ``asyncio.run(...)``, which would raise inside DEEPCODE's
  running event loop. We bypass ``handle()`` entirely and call the subsystems
  directly: the genuinely-async ones (``safe_rollback``, ``mcp_run_loop``,
  ``mcp_cascade_execute``, ``mcp_verify``) are awaited; the rest are sync.
* **Opt-in.** Nothing is registered unless the caller asks (``extra_tools``) or
  ``DEEPCODE_ENGINE_TOOLS`` names the groups to enable. Default = off, so the
  token cost is zero unless you turn it on.

The four bridged groups (everything else in the engine is redundant or unused):

============  ============================================================
Group         Tools
============  ============================================================
checkpoint    checkpoint_save / checkpoint_list / checkpoint_restore /
              checkpoint_diff / checkpoint_rollback
headroom      headroom / watchdog / compact_status / compact_reset
auto_fix      auto_fix / verify / auto_fix_stats
cascade       cascade_plan / cascade_execute
============  ============================================================
"""

from __future__ import annotations

from typing import Any, Awaitable, Callable

from core.agent_runtime.tools.base import Tool

# Groups this bridge knows how to build, mapped to their tool names.
GROUPS: dict[str, tuple[str, ...]] = {
    "checkpoint": (
        "checkpoint_save",
        "checkpoint_list",
        "checkpoint_restore",
        "checkpoint_diff",
        "checkpoint_rollback",
    ),
    "headroom": (
        "headroom",
        "watchdog",
        "compact_status",
        "compact_reset",
    ),
    "auto_fix": (
        "auto_fix",
        "verify",
        "auto_fix_stats",
    ),
    "cascade": (
        "cascade_plan",
        "cascade_execute",
    ),
}

_ENV_VAR = "DEEPCODE_ENGINE_TOOLS"

# Process-wide cache for the lazily-built engine subsystems. Populated once by
# ``_subsystems()`` on first use; ``None`` means "not built yet".
_SUBSYSTEMS: dict[str, Any] | None = None


def _subsystems() -> dict[str, Any]:
    """Import + instantiate only the four needed engine subsystems, once."""
    global _SUBSYSTEMS
    if _SUBSYSTEMS is not None:
        return _SUBSYSTEMS

    # checkpoint: session state save/restore/rollback/diff.
    from core.engine.session_checkpoint import SessionCheckpointer, RollbackStrategy

    # headroom: context/token watermark monitor + compaction.
    from core.engine.compact_engine import get_engine as get_compact_engine

    # cascade: Plan -> Execute -> Verify planner.
    from core.engine.auto_fixes.cascade_planner import CascadePlanner

    # auto_fix: verify->fix->verify loop + the async mcp_* entrypoints.
    from core.engine.auto_fix_loop import get_auto_fix_loop
    from core.engine.auto_fixes import mcp_tools as _mcp_tools

    _SUBSYSTEMS = {
        "checkpointer": SessionCheckpointer(session_id="default"),
        "RollbackStrategy": RollbackStrategy,
        "compact": get_compact_engine(),
        "cascade": CascadePlanner(),
        "auto_fix": get_auto_fix_loop(),
        "mcp_tools": _mcp_tools,
    }
    return _SUBSYSTEMS


class _EngineTool(Tool):
    """A native Tool that forwards to an engine subsystem handler.

    The handler is an ``async`` callable receiving the tool's named parameters
    and returning a JSON-serialisable result. Dispatch happens in-process.
    """

    def __init__(
        self,
        name: str,
        description: str,
        parameters: dict[str, Any],
        handler: Callable[..., Awaitable[Any]],
        read_only: bool = False,
    ) -> None:
        self._name = name
        self._description = description
        self._parameters = parameters
        self._handler = handler
        self._read_only = read_only

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return self._description

    @property
    def parameters(self) -> dict[str, Any]:
        return self._parameters

    @property
    def read_only(self) -> bool:
        return self._read_only

    async def execute(self, **kwargs: Any) -> Any:
        try:
            return await self._handler(**kwargs)
        except Exception as exc:  # noqa: BLE001 - errors-as-data, like the registry
            return f"Error in {self._name}: {exc!s}"


def _obj(props: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": "object", "properties": props}
    if required:
        schema["required"] = required
    return schema


# ---------------------------------------------------------------------------
# checkpoint group
# ---------------------------------------------------------------------------
async def _checkpoint_save(summary: str = "", cp_type: str = "auto") -> Any:
    s = _subsystems()
    cp = s["checkpointer"].save({"token_usage": 0}, summary)
    return {"checkpoint_id": cp.id, "turn_count": cp.turn_count, "summary": cp.summary}


async def _checkpoint_list(limit: int = 20) -> Any:
    s = _subsystems()
    return {"checkpoints": s["checkpointer"].list_checkpoints(limit)}


async def _checkpoint_restore(checkpoint_id: str = "") -> Any:
    s = _subsystems()
    state = s["checkpointer"].restore(checkpoint_id)
    return {"restored": state is not None}


async def _checkpoint_diff(from_id: str = "", to_id: str = "") -> Any:
    s = _subsystems()
    diff = s["checkpointer"].diff(from_id, to_id)
    return diff.__dict__ if diff else {"error": "unknown checkpoints"}


async def _checkpoint_rollback(checkpoint_id: str = "", strategy: str = "full") -> Any:
    s = _subsystems()
    strategies = {
        "full": s["RollbackStrategy"].FULL,
        "state_only": s["RollbackStrategy"].STATE_ONLY,
        "git_only": s["RollbackStrategy"].GIT_ONLY,
        "dry_run": s["RollbackStrategy"].DRY_RUN,
    }
    strat = strategies.get(strategy, s["RollbackStrategy"].FULL)
    # Genuinely async -> await directly (no asyncio.run; we are in a live loop).
    return await s["checkpointer"].safe_rollback(checkpoint_id, strat)


# ---------------------------------------------------------------------------
# headroom group
# ---------------------------------------------------------------------------
async def _headroom(mode: str = "auto") -> Any:
    s = _subsystems()
    compact = s["compact"]
    if mode == "force_compact":
        r = compact.compact("compact")
    elif mode == "force_deep":
        r = compact.compact("deep")
    elif mode == "force_micro":
        r = compact.compact("micro")
    else:
        r = compact.monitor()
    r["stats"] = compact.stats
    return r


async def _watchdog() -> Any:
    s = _subsystems()
    compact = s["compact"]
    watermark = compact.get_watermark()
    return {
        "watermark": f"{watermark:.1%}",
        "token_usage": compact.get_token_usage(),
        "context_window": compact.context_window,
        "compact_count": compact.compact_count,
        "circuit_broken": compact._circuit_broken,
        "status": compact.status(),
    }


async def _compact_status() -> Any:
    return _subsystems()["compact"].status()


async def _compact_reset() -> Any:
    _subsystems()["compact"].reset_circuit_breaker()
    return {"message": "已重置"}


# ---------------------------------------------------------------------------
# auto_fix group
# ---------------------------------------------------------------------------
async def _verify(target: str = "", verifier: str = "python_syntax") -> Any:
    if not target:
        return {"passed": True, "note": "no target specified"}
    s = _subsystems()
    # Async -> await directly.
    return await s["mcp_tools"].mcp_verify(target, verifier)


async def _auto_fix(
    error_log: str = "", file_path: str = "", verifier: str = "python_syntax"
) -> Any:
    if not error_log:
        return {"fixed": False, "error": "no error_log provided"}
    target = file_path or "."
    s = _subsystems()
    # Async -> await directly.
    return await s["mcp_tools"].mcp_run_loop(target, verifier)


async def _auto_fix_stats() -> Any:
    s = _subsystems()
    return {"cascade": s["cascade"].get_stats(), "auto_fix": s["auto_fix"].stats()}


# ---------------------------------------------------------------------------
# cascade group
# ---------------------------------------------------------------------------
async def _cascade_plan(goal: str = "") -> Any:
    if not goal:
        return {"error": "goal required"}
    s = _subsystems()
    plan = s["cascade"].create_plan(goal)
    return {
        "plan_id": plan.id,
        "goal": plan.goal,
        "steps": [step.to_dict() for step in plan.steps],
        "status": plan.status,
    }


async def _cascade_execute(goal: str = "", steps_json: str = "") -> Any:
    if not goal:
        return {"error": "goal required"}
    s = _subsystems()
    # Async -> await directly.
    return await s["mcp_tools"].mcp_cascade_execute(goal, steps_json)


# ---------------------------------------------------------------------------
# tool factory
# ---------------------------------------------------------------------------
def _spec(
    name: str,
    description: str,
    handler: Callable[..., Awaitable[Any]],
    props: dict[str, Any],
    read_only: bool = False,
) -> _EngineTool:
    return _EngineTool(name, description, _obj(props), handler, read_only=read_only)


def _build_all() -> dict[str, _EngineTool]:
    tools: list[_EngineTool] = [
        # checkpoint
        _spec(
            "checkpoint_save",
            "保存一个会话检查点 (git + 状态快照), 返回 checkpoint_id 供回滚。",
            _checkpoint_save,
            {"summary": {"type": "string"}, "cp_type": {"type": "string"}},
        ),
        _spec(
            "checkpoint_list",
            "列出最近的会话检查点。",
            _checkpoint_list,
            {"limit": {"type": "integer"}},
            read_only=True,
        ),
        _spec(
            "checkpoint_restore",
            "恢复某个检查点的状态 (不回滚 git)。",
            _checkpoint_restore,
            {"checkpoint_id": {"type": "string"}},
        ),
        _spec(
            "checkpoint_diff",
            "对比两个检查点之间的差异。",
            _checkpoint_diff,
            {"from_id": {"type": "string"}, "to_id": {"type": "string"}},
            read_only=True,
        ),
        _spec(
            "checkpoint_rollback",
            "回滚到某个检查点 (支持 full/state_only/git_only/dry_run 策略)。",
            _checkpoint_rollback,
            {
                "checkpoint_id": {"type": "string"},
                "strategy": {
                    "type": "string",
                    "enum": ["full", "state_only", "git_only", "dry_run"],
                },
            },
        ),
        # headroom
        _spec(
            "headroom",
            "监控上下文/token 余量; mode=auto 监控, force_* 触发压缩。",
            _headroom,
            {
                "mode": {
                    "type": "string",
                    "enum": ["auto", "force_compact", "force_deep", "force_micro"],
                }
            },
        ),
        _spec(
            "watchdog",
            "查看上下文水位/token 用量/压缩状态摘要。",
            _watchdog,
            {},
            read_only=True,
        ),
        _spec(
            "compact_status",
            "查看压缩引擎当前状态。",
            _compact_status,
            {},
            read_only=True,
        ),
        _spec(
            "compact_reset",
            "重置压缩引擎的熔断器。",
            _compact_reset,
            {},
        ),
        # auto_fix
        _spec(
            "auto_fix",
            "自动修复: verify->fix->verify 循环 (<=3 次), 规则失败时 LLM 生成真实 patch。",
            _auto_fix,
            {
                "error_log": {"type": "string"},
                "file_path": {"type": "string"},
                "verifier": {
                    "type": "string",
                    "enum": ["python_syntax", "python_type", "command", "typescript"],
                },
            },
        ),
        _spec(
            "verify",
            "验证代码正确性 (多语言验证器)。",
            _verify,
            {
                "target": {"type": "string"},
                "verifier": {
                    "type": "string",
                    "enum": ["python_syntax", "python_type", "command", "typescript"],
                },
            },
            read_only=True,
        ),
        _spec(
            "auto_fix_stats",
            "查看自动修复循环与 cascade 的统计。",
            _auto_fix_stats,
            {},
            read_only=True,
        ),
        # cascade
        _spec(
            "cascade_plan",
            "把复杂目标拆解为 Plan->Execute->Verify 执行计划。",
            _cascade_plan,
            {"goal": {"type": "string"}},
            read_only=True,
        ),
        _spec(
            "cascade_execute",
            "执行 Plan->Execute->Verify 完整循环 (含 LLM 闭环)。",
            _cascade_execute,
            {"goal": {"type": "string"}, "steps_json": {"type": "string"}},
        ),
    ]
    return {tool.name: tool for tool in tools}


def build_engine_bridge_tools(
    names: tuple[str, ...] | list[str] | None = None,
) -> tuple[Tool, ...]:
    """Return native Tools for the requested engine groups (default: all four).

    ``names`` accepts group names ("checkpoint", "headroom", "auto_fix",
    "cascade"), individual tool names, or ``None``/``"all"`` for everything.
    Tool instances are cheap to build; the engine subsystems load lazily on
    first ``execute()``, so calling this does not import the engine.
    """
    catalog = _build_all()
    if names is None:
        wanted = set(catalog)
    else:
        requested = [n.strip() for n in names if n and n.strip()]
        if not requested or "all" in requested:
            wanted = set(catalog)
        else:
            wanted = set()
            for item in requested:
                if item in GROUPS:
                    wanted.update(GROUPS[item])
                elif item in catalog:
                    wanted.add(item)
    return tuple(catalog[n] for n in catalog if n in wanted)
