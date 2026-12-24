"""Task-aware automatic reasoning-effort routing.

When a caller leaves ``--effort`` unset (or ``auto``), the lightest effort
level that still fits the task shape is selected: retrieval, explanation and
log diagnosis turns run at ``low``; ordinary code changes at ``medium``;
design, architecture and security work at ``high``. Explicit effort levels
always win. Set ``DEEPCODE_AUTO_EFFORT=0`` to keep the provider default.
"""

from __future__ import annotations

import os
import re

from core.providers.reasoning import (
    ModelReasoningCapabilities,
    infer_reasoning_capabilities,
    normalize_reasoning_effort,
)

ENV_AUTO_EFFORT = "DEEPCODE_AUTO_EFFORT"

_EFFORT_TIERS: dict[str, tuple[str, ...]] = {
    "low": ("minimal", "low"),
    "medium": ("medium",),
    "high": ("high", "max"),
}

_HIGH_RE = re.compile(
    r"\b(design|architect(?:ure|ing)?|refactor|security|audit|threat\s*model|"
    r"migrate|migration|plan\b|review\b|redesign|overhaul|strategy|"
    r"root[- ]cause)\b|设计|架构|重构|安全审计|威胁建模|迁移|评审|方案",
    re.IGNORECASE,
)
_MEDIUM_RE = re.compile(
    r"\b(fix|bug|implement|feature|add|change|update|edit|write|create|"
    r"patch|test|tests|compile|build|run)\b|修复|实现|新增|修改|改写|补丁|测试|构建",
    re.IGNORECASE,
)
_LOW_RE = re.compile(
    r"\b(read|reply|show|print|list|find|locate|where|what|which|why|how|"
    r"explain|summari[sz]e|describe|search|grep|inspect|diagnos\w*|"
    r"investigate|log|logs)\b|读取|查看|列出|查找|定位|解释|总结|搜索|诊断|日志|告诉我",
    re.IGNORECASE,
)


def auto_effort_enabled(env: dict[str, str] | None = None) -> bool:
    """True unless explicitly disabled through ``DEEPCODE_AUTO_EFFORT``."""

    source = os.environ if env is None else env
    raw = str(source.get(ENV_AUTO_EFFORT, "")).strip().lower()
    return raw not in {"0", "false", "off", "no"}


def classify_task_effort(prompt: str) -> str:
    """Heuristic task tier: ``low``, ``medium`` or ``high``."""

    text = (prompt or "").strip()
    if not text:
        return "medium"
    if _HIGH_RE.search(text):
        return "high"
    if _MEDIUM_RE.search(text):
        return "medium"
    if _LOW_RE.search(text):
        return "low"
    return "medium"


def choose_supported_effort(
    ideal: str,
    capabilities: ModelReasoningCapabilities | None,
) -> str | None:
    """Map an ideal tier onto a level the model advertises.

    Returns ``None`` when the model publishes no ladder (Auto/Off surface) or
    the tier cannot be represented without guessing, so the provider default
    stands.
    """

    supported = tuple(
        level
        for level in (
            capabilities.supported_efforts if capabilities is not None else ()
        )
        if level not in {"auto", "none"}
    )
    if not supported:
        return None
    tier = _EFFORT_TIERS.get(ideal, _EFFORT_TIERS["medium"])
    for candidate in tier:
        if candidate in supported:
            return candidate
    # No exact tier on the ladder: pick the nearest advertised level, biased
    # downward so an auto-routed turn never silently costs more than asked.
    order = ("minimal", "low", "medium", "high", "max")
    target = tier[0]
    try:
        target_index = order.index(target)
    except ValueError:
        return supported[0]
    ranked = sorted(
        supported,
        key=lambda level: (
            abs(order.index(level) - target_index) if level in order else 99,
            order.index(level) if level in order else 99,
        ),
    )
    return ranked[0] if ranked else None


def route_task_effort(
    prompt: str,
    *,
    requested: str | None = None,
    capabilities: ModelReasoningCapabilities | None = None,
    model_id: str | None = None,
    enabled: bool | None = None,
) -> str | None:
    """Resolve the effort for one prompt, or ``None`` to keep the caller's value.

    Routing applies only when ``requested`` is unset or ``auto`` and automatic
    effort is enabled. Explicit levels pass through untouched.
    """

    if enabled is None:
        enabled = auto_effort_enabled()
    if not enabled:
        return None
    explicit = normalize_reasoning_effort(requested)
    if explicit not in {None, "auto"}:
        return None
    caps = capabilities
    if caps is None and model_id:
        caps = infer_reasoning_capabilities(model_id)
    if caps is None:
        env_model = os.environ.get("DEEPCODE_MODEL", "").strip()
        caps = infer_reasoning_capabilities(env_model) if env_model else None
    if caps is None:
        return None
    return choose_supported_effort(classify_task_effort(prompt), caps)


__all__ = [
    "ENV_AUTO_EFFORT",
    "auto_effort_enabled",
    "choose_supported_effort",
    "classify_task_effort",
    "route_task_effort",
]
