"""Swarm 团队预设（E10 探索项 · ClawTeam/Vibe-Trading 对标，additive）。

对标：
- ClawTeam ``templates/*.toml``（团队 = 数据：leader/agents/tasks 可版本化、可分享）；
- Vibe-Trading ``swarm/presets.py``（30 个 swarm 预设）。

DEEPCODE 的确定性 team 管线已退役（见 ``core/team/__init__.py`` docstring），
委派改为模型驱动 ``spawn_agent``。因此本模块**只提供预设数据**（additive），
不实现编排器：预设描述"一个团队由哪些角色的 worker 组成、各自提示词、隔离
与结果收集方式"，供未来 spawn 编排 / DSH workflow 引用，或人工按预设手动
批量 spawn。默认不产生任何副作用。
"""

from __future__ import annotations

from dataclasses import dataclass, field

# 结果收集模式：merge（合并到主线）/ summary（汇总为摘要）/ all（保留全部）
COLLECT_MERGE = "merge"
COLLECT_SUMMARY = "summary"
COLLECT_ALL = "all"


@dataclass(frozen=True)
class SwarmPreset:
    """一个命名团队预设（纯数据，可序列化）。"""

    name: str
    description: str
    worker_count: int
    worker_role: str  # 每个 worker 的公共角色提示词
    worker_model: str | None = None  # None = 沿用主模型
    isolate: bool = True  # 是否用 WorktreeManager 隔离（git worktree）
    collect_mode: str = COLLECT_MERGE
    initial_task: str = ""  # 团队初始任务（可选）
    per_worker_roles: tuple[str, ...] = field(
        default_factory=tuple
    )  # 逐个 worker 差异化角色


SWARM_PRESETS: dict[str, SwarmPreset] = {
    "software-dev": SwarmPreset(
        name="software-dev",
        description="软件研发三人组：实现 / 测试 / 评审（对标 ClawTeam software-dev 模板）",
        worker_count=3,
        worker_role="你是团队 worker，专注完成分配的子任务并汇报结果。",
        per_worker_roles=(
            "你是实现者：负责编写功能代码，产出可运行的变更。",
            "你是测试者：负责补充与运行测试，验证实现正确性。",
            "你是评审者：负责代码审查，找出缺陷与改进点。",
        ),
        collect_mode=COLLECT_MERGE,
    ),
    "research": SwarmPreset(
        name="research",
        description="研究二人组：资料检索 + 综合成稿（对标 ClawTeam research-paper 模板）",
        worker_count=2,
        worker_role="你是研究 worker，按任务要求检索与整理资料。",
        per_worker_roles=(
            "你是检索员：负责收集证据并给出带来源的要点。",
            "你是写手：负责把要点综合成结构化报告。",
        ),
        collect_mode=COLLECT_SUMMARY,
    ),
    "review": SwarmPreset(
        name="review",
        description="独立评审二人组：两个视角互不干扰（对标 Vibe-Trading swarm 产物隔离）",
        worker_count=2,
        worker_role="你是独立评审员，从自己视角评审输入并输出结论。",
        per_worker_roles=(
            "你是正确性视角评审：关注逻辑错误、边界条件与回归风险。",
            "你是质量视角评审：关注可维护性、安全与性能。",
        ),
        collect_mode=COLLECT_ALL,
    ),
    "bug-hunt": SwarmPreset(
        name="bug-hunt",
        description="漏洞排查三人组：分模块并行排查（worker 隔离 + 汇总）",
        worker_count=3,
        worker_role="你是排查 worker，只负责自己分到的模块，输出证据化发现。",
        collect_mode=COLLECT_SUMMARY,
        isolate=True,
    ),
}


def resolve_preset(name: str) -> SwarmPreset:
    """按名解析预设；不存在时抛 ``KeyError``。"""
    try:
        return SWARM_PRESETS[name]
    except KeyError:
        raise KeyError(
            f"unknown swarm preset: {name!r} (available: {', '.join(list_presets())})"
        ) from None


def list_presets() -> list[str]:
    """已注册预设名（排序输出，稳定）。"""
    return sorted(SWARM_PRESETS)


__all__ = [
    "COLLECT_ALL",
    "COLLECT_MERGE",
    "COLLECT_SUMMARY",
    "SWARM_PRESETS",
    "SwarmPreset",
    "list_presets",
    "resolve_preset",
]
