"""Tier Alias Registry — 借鉴 Cursor maxMode 档位抽象 (2026-10-12 逆向).

背景 (Cursor 3.24.12 证据):
  Cursor 的模型选择不是模型名而是**档位**: maxMode 1004 处引用, fast/high 档位
  + maxModeOverride/maxModeControlPolicy。模型矩阵 (composer-2.x/grok/gpt/claude/gemini)
  挂在档位后面, 换供应商不动业务层。

落地 (DEEPCODE):
  1. 档位别名统一登记: fast/standard/deep/reasoning ↔ 旧 effort 名 (low/medium/high/xhigh/max)
     ↔ Cursor 式 maxMode 名 (fast/high/high-fast/reasoning)
  2. 模型矩阵按「供应商 → 档位」登记, resolve() 一步拿最终 (model, max_tokens)
  3. 换供应商只改 MODEL_MATRIX, 业务层只认档位

引用方:
- router_mcp_server.py (effort_to_model 兼容层)
- 任何需要按档位选模型的新模块

⚠️ 单一真相源: 模型名/价格类常量以 router_mcp_server 的 MODEL_COSTS 为准,
   本模块只做「别名 → effort 档位 → 首选模型」的路由, 不复制价格表。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

# ════════════════════════════════════════════════════════════════
# 档位定义 (canonical tier)
# ════════════════════════════════════════════════════════════════
CANONICAL_TIERS = ("fast", "standard", "deep", "reasoning")

# 别名 → canonical tier (含旧 effort 名 + Cursor maxMode 名)
TIER_ALIASES: dict[str, str] = {
    # canonical
    "fast": "fast",
    "standard": "standard",
    "deep": "deep",
    "reasoning": "reasoning",
    # 旧 effort 名 (router_mcp_server 兼容)
    "low": "fast",
    "medium": "standard",
    "high": "deep",
    "xhigh": "reasoning",
    "max": "reasoning",
    # Cursor maxMode 档位名
    "high-fast": "standard",
    "maxMode": "deep",
    "maxmode": "deep",
    # 语义别名
    "quick": "fast",
    "normal": "standard",
    "deep-think": "deep",
    "r1": "reasoning",
}

# canonical tier → 默认 max_tokens (与 EFFORT_MAX_TOKENS 对齐: fast=2048 标准=4096 深度=8192 推理=16384)
TIER_MAX_TOKENS: dict[str, int] = {
    "fast": 2048,
    "standard": 4096,
    "deep": 8192,
    "reasoning": 16384,
}

TIER_LABELS: dict[str, str] = {
    "fast": "⚡ 快速",
    "standard": "⚡ 标准",
    "deep": "🧠 深度",
    "reasoning": "🔴 推理",
}

# ════════════════════════════════════════════════════════════════
# 模型矩阵: 供应商 → canonical tier → 模型名
# 换供应商/换模型只改这里, 业务层不动
# ════════════════════════════════════════════════════════════════
MODEL_MATRIX: dict[str, dict[str, str]] = {
    "deepseek": {
        "fast": "deepseek-v4-flash",
        "standard": "deepseek-v4-flash",
        "deep": "deepseek-v4-pro",
        "reasoning": "deepseek-r1",
    },
    # 未来扩展示例 (未启用, 展示档位抽象的换供应商能力):
    # "qwen": {"fast": "qwen3.8:27b", "standard": "qwen3.8:27b", "deep": "qwen3.8:27b", "reasoning": "qwen3.8:27b"},
}

DEFAULT_PROVIDER = "deepseek"

# 旧 effort→model 硬编码映射的等价视图 (仅文档/校验用)
_LEGACY_EFFORT_TO_TIER = {
    "low": "fast",
    "medium": "standard",
    "high": "deep",
    "xhigh": "reasoning",
    "max": "reasoning",
}


@dataclass(frozen=True)
class TierResolution:
    """档位解析结果."""

    requested: str
    tier: str
    provider: str
    model: str
    max_tokens: int
    label: str
    via_alias: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "requested": self.requested,
            "tier": self.tier,
            "provider": self.provider,
            "model": self.model,
            "max_tokens": self.max_tokens,
            "label": self.label,
            "via_alias": self.via_alias,
        }


def normalize_tier(name: str) -> str:
    """别名 → canonical tier. 未知档位回退 'deep' (与旧 effort_to_model 行为一致)."""
    key = (name or "deep").lower().strip()
    return TIER_ALIASES.get(key, "deep")


def resolve(
    name: str,
    provider: str = "",
    max_tokens_override: int | None = None,
) -> TierResolution:
    """档位/别名 → 最终 (model, max_tokens). 一行完成路由.

    优先级: max_tokens_override > tier 表
    """
    raw = (name or "deep").strip()
    tier = normalize_tier(raw)
    prov = (provider or DEFAULT_PROVIDER).lower().strip()
    matrix = MODEL_MATRIX.get(prov)
    if matrix is None:
        prov = DEFAULT_PROVIDER
        matrix = MODEL_MATRIX[prov]
    model = matrix[tier]
    tokens = (
        max_tokens_override
        if max_tokens_override is not None
        else TIER_MAX_TOKENS[tier]
    )
    return TierResolution(
        requested=raw,
        tier=tier,
        provider=prov,
        model=model,
        max_tokens=tokens,
        label=TIER_LABELS[tier],
        via_alias=(raw.lower().strip() != tier),
    )


def legacy_effort_resolve(effort: str) -> TierResolution:
    """兼容旧 EFFORT_MODEL_MAP 调用习惯: effort(low/medium/high/xhigh/max) → TierResolution."""
    return resolve(effort or "high")


def matrix_summary() -> dict[str, Any]:
    """内省: 当前档位/别名/矩阵全貌."""
    return {
        "canonical_tiers": list(CANONICAL_TIERS),
        "tier_aliases": dict(TIER_ALIASES),
        "tier_max_tokens": dict(TIER_MAX_TOKENS),
        "default_provider": DEFAULT_PROVIDER,
        "model_matrix": {p: dict(m) for p, m in MODEL_MATRIX.items()},
    }
