import sys as _sys
from pathlib import Path as _Path

if __package__ in {None, ""}:
    _root = str(_Path(__file__).resolve().parents[2])
    if _root not in _sys.path:
        _sys.path.insert(0, _root)
    __package__ = "deepcode_security.mcp_servers"

from .router_mcp_server_common import (
    API_KEY,
    CHAN_THEORY_PATTERNS,
    CODE_PATTERNS,
    COMPLEX_PATTERNS,
    DATA_QUERY_PATTERNS,
    DEEPSEEK_BASE,
    DEEP_PATTERNS,
    GRUNT_PATTERNS,
    MODEL_COSTS,
    MODEL_ID_MAP,
    PRO_SIGNALS,
    _stats,
    effort_to_model,
    mcp,
    EFFORT_LABELS,
    EFFORT_MAX_TOKENS,
    EFFORT_MODEL_MAP,
)

# -*- coding: utf-8 -*-
"""
█▀█ █░█ █▀█ █▄▄ █▀█ █▀▀
█▀▄ █▄█ █▀▀ █▄█ █▄█ ██▄

Router MCP · 通用智能路由引擎（纯付费 · 已移除所有免费模型）
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
  轻量问答   → V4 Flash   (¥2)   ⚡   ← ¥/百万 tokens 输入价，官方**高峰**价（闲时×0.5）
  复杂分析   → V4 Pro     (¥9)   🧠
  缠论推演   → V4 Pro     (¥9)   📐
  日常数据   → 本地计算   (¥0)   💻

注意：所有免费外部 API 模型已于 2026-08-21 移除（用户要求）。
分层路由中 grunt/code/deep 层不再有免费通道，直接走付费兜底。
local 层保留（本机 FreeToken 35B-A3B 优先，Ollama 系列兜底，隐私任务数据不出网）。
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""

import os
import re
import json
import math
import asyncio
import sys
from datetime import datetime
from pathlib import Path
from typing import Optional

if __package__ in (None, ""):
    _ROOT = Path(__file__).resolve().parents[2]
    if str(_ROOT) not in sys.path:
        sys.path.insert(0, str(_ROOT))

import httpx
from mcp.server.fastmcp import FastMCP

# 本地小脑级联 + 语义缓存（自包含模块，缺失/出错时自动降级为纯路由模式）
try:
    from deepcode_security.mcp_servers import router_cascade as cascade
except Exception:  # noqa: BLE001 — 任何异常都不影响主服务
    cascade = None


# ════════════════════════════════════════════════════════════════
# 配置
# ════════════════════════════════════════════════════════════════


def _load_env_key(name: str) -> str:
    """解析 API Key：环境变量优先 → 向上逐级搜索 .env（兼容 core 与 .dsh 两种部署路径）。

    与 router_mcp_gateway._load_api_key 同一套约定：MCP 服务器进程由 Harness
    spawn，只注入 DEEPSEEK_API_KEY；其余 Provider Key 由本函数自 .env 补齐。
    .env 可能是 GBK/ANSI 编码（Windows 中文环境），需编码回退。

    安全改进：
    1. 限制向上遍历的目录层数（从6层减少到3层）
    2. 只允许加载特定的环境变量（白名单）
    """
    key = os.environ.get(name, "").strip()
    if key:
        return key

    # 安全的环境变量白名单 - 只允许加载这些变量
    ALLOWED_ENV_VARS = {
        "DEEPSEEK_API_KEY",
        "DEEPSEEK_BASE_URL",
        "TUSHARE_TOKEN",
        "GITHUB_PERSONAL_ACCESS_TOKEN",
        "NVIDIA_API_KEY",
        "ZHIPU_API_KEY",
        "SILICONFLOW_API_KEY",
        "SCNET_TP_API_KEY",
        "AGNES_API_KEY",
        "XIAOMI_TOKEN_PLAN_CN_API_KEY",
    }

    # 只允许加载白名单中的环境变量
    if name not in ALLOWED_ENV_VARS:
        return ""

    # 向上逐级找 .env：core 部署在 C:/DEEPCODE/core/mcp_servers（3 级上），
    # .dsh 部署在 C:/DEEPCODE/.dsh/mcp-servers/router（4 级上），都收敛到 C:/DEEPCODE/.env
    candidates = []
    p = Path(__file__).resolve().parent
    # 限制最多向上遍历3层目录（而不是6层）
    for _ in range(3):
        p = p.parent
        candidates.append(p / ".env")
    seen = set()
    for env_file in candidates:
        if env_file in seen or not env_file.exists():
            continue
        seen.add(env_file)
        try:
            raw = env_file.read_bytes()
            text = None
            for enc in ("utf-8", "gbk", "latin-1"):
                try:
                    text = raw.decode(enc)
                    break
                except (UnicodeDecodeError, LookupError):
                    continue
            if text is None:
                text = raw.decode("utf-8", errors="replace")
            for line in text.splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    if k.strip() == name:
                        key = v.strip().strip('"').strip("'")
                        if key:
                            return key
        except OSError:
            continue
    return ""


# DEEPSEEK_API_KEY 兜底：环境变量缺失时自 .env 读取（DEEPCODE 等客户端
# 若未注入该变量，服务器也能从项目 .env 自举，避免 import 期崩溃）
if not API_KEY:
    API_KEY = _load_env_key("DEEPSEEK_API_KEY")
if not API_KEY:
    raise RuntimeError(
        "DEEPSEEK_API_KEY 未设置。请创建 .env 文件并添加 DEEPSEEK_API_KEY=your_key"
    )

# ── Provider API Key（仅保留付费 Key；免费模型已全部移除）──
ZHIPU_API_KEY = _load_env_key("ZHIPU_API_KEY")
SILICONFLOW_API_KEY = _load_env_key("SILICONFLOW_API_KEY")
SCNET_TP_API_KEY = _load_env_key("SCNET_TP_API_KEY")
# 小米官网 MiMo Token Plan（tp- 专属密钥）。⚠ 与 SCNET 的 MIMO-V2.5-PRO 无关：
# 那是另一渠道的模型名，实测已 422 Model Not Exist；本变量供「小米官网直连」用。
XIAOMI_TOKEN_PLAN_CN_API_KEY = _load_env_key("XIAOMI_TOKEN_PLAN_CN_API_KEY")

# Provider API Base
ZHIPU_BASE = "https://open.bigmodel.cn/api/paas/v4"
SILICONFLOW_BASE = "https://api.siliconflow.cn/v1"
SCNET_BASE = "https://api.scnet.cn/api/llm/v1"
XIAOMI_BASE = "https://token-plan-cn.xiaomimimo.com/v1"

# 本地 Ollama server（隐私/NDA 兜底；Ollama OpenAI 兼容端点 11434 常驻，无需手动起 llama-server）
LOCAL_LLAMA_BASE = "http://127.0.0.1:11434/v1"

# 本地 FreeToken（MoE 推理引擎，OpenAI 兼容端点 1919；需手动 `freetoken serve` 拉起，
# 未启动时 local 层自动回落到 Ollama —— 2026-09-27 接入）
FREETOKEN_BASE = "http://127.0.0.1:1919/v1"
FREETOKEN_MODEL = "Qwen3.6-35B-A3B-NVFP4"

# 成本表（¥/百万 tokens）— 与 deepseek-direct 合并后统一口径
# 数据来源 = 厂商官方页 https://api-docs.deepseek.com/zh-cn/quick_start/pricing（2026-09-27 读取）。
# 官方为**分时定价**：空闲时段 = 高峰时段 ×0.5；高峰 = 北京时间周一至周五 9:00-12:00、14:00-18:00
# （不含中国法定节假日）。一行只能写一个数 ⇒ 本表取**高峰价（上界）**，对预算守卫是安全方向，
# 与 core/providers/catalog.py 的 deepseek-v4 行**同一口径**。
# ⚠️ 旧值（flash ¥1/¥2、pro ¥3/¥6，注释自称"逆向恢复官方 CNY 牌价"）与官方页对不上：
#   真值比价 命中:输入:输出 = flash 1:50:200、pro 1:30:90 ⇒ 已改正。仓内的表/注释都不构成价格证据。

# 模型 ID 映射（API 实际使用的模型名）
# 注意：DeepSeek 已迁移 v4 系列，官方仅支持 deepseek-v4-pro / deepseek-v4-flash；
#       deepseek-reasoner 别名已废弃（实际返回 v4-flash），故 deepseek-r1 映射到 v4-pro。

# ── effort→模型 统一映射（单一事实来源，合并自 deepcode-telemetry/provider_router.py）──
# effort 表达「用户期望的思考深度」；classify() 表达「内容复杂度」。
# 优先级: force_model > effort > force_route/classify 自动分类

# ════════════════════════════════════════════════════════════════
# 🪜 分层策略（纯付费 · 已移除所有免费外部 API 模型）
# ════════════════════════════════════════════════════════════════
# 所有免费外部模型已于 2026-08-21 移除（用户要求「没鸟用」）。
# 各层仅保留付费兜底通道，不再有免费重试链。
#   grunt 打杂   → V4 Flash (¥2)  直接付费    ← 括号内 = 官方**高峰**输入价（¥/百万 tokens）
#   code  代码活 → V4 Flash (¥2)  直接付费
#   main  主力   → 硅基 V4-Flash → V4 Flash (¥2)  双付费通道
#   deep  攻坚   → V4 Pro   (¥9)  直接付费
#   local 本地   → FreeToken Qwen3.6-35B-A3B (1919) → Ollama 系列 (11434) 兜底
TIER_POLICY = {
    "grunt": {
        "label": "打杂（翻译/格式化/抽取/摘要/整理）",
        "emoji": "🧹",
        "channels": [
            {
                "provider": "deepseek",
                "model": "deepseek-v4-flash",
                "cost": 2,
                "cost_out": 8,
                "timeout": 90,
                "note": "付费兜底 ¥2/¥8",
            },
        ],
    },
    "code": {
        "label": "代码活（代码审查/PoC 起草/模式匹配）",
        "emoji": "🔧",
        "channels": [
            {
                "provider": "deepseek",
                "model": "deepseek-v4-flash",
                "cost": 2,
                "cost_out": 8,
                "timeout": 90,
                "note": "付费兜底 ¥2/¥8",
            },
        ],
    },
    "main": {
        "label": "主力（复杂分析/多轮迭代/长文档）",
        "emoji": "⚡",
        "channels": [
            {
                "provider": "scnet",
                "model": "DeepSeek-V4-Flash",
                "cost": 1,
                "timeout": 90,
                "note": "SCNet Token Plan · V4-Flash · 套餐额度抵扣（缓存命中更省）",
            },
            {
                "provider": "xiaomi",
                "model": "mimo-v2.6-flash",
                "cost": 0,
                "timeout": 180,
                "note": "小米官网 MiMo Token Plan · V2.6-Flash · 套餐额度（tp- 密钥直连，非 SCNET）",
            },
            {
                "provider": "siliconflow-dsv4flash",
                "model": "deepseek-ai/DeepSeek-V4-Flash",
                "cost": 1,
                "timeout": 90,
                "note": "硅基流动 V4-Flash · 同模型国内直连 · 余额不足(30001)自动降级官方",
            },
            {
                "provider": "deepseek",
                "model": "deepseek-v4-flash",
                "cost": 2,
                "cost_out": 8,
                "timeout": 90,
                "note": "V4 Flash · ¥2/¥8 · 快且稳",
            },
        ],
    },
    "deep": {
        "label": "攻坚（利用链推演/深度推理/报告评审）",
        "emoji": "🔴",
        "channels": [
            {
                "provider": "scnet",
                "model": "GLM-5.2",
                "cost": 6,
                "timeout": 180,
                "note": "SCNet Token Plan · GLM-5.2 · 1M ctx 攻坚（套餐额度）",
            },
            {
                "provider": "scnet",
                "model": "MIMO-V2.5-PRO",
                "cost": 6,
                "timeout": 180,
                "note": "SCNet · MiMo-V2.5-Pro · 1.1M ctx 推理旗舰（套餐额度）",
            },
            {
                "provider": "xiaomi",
                "model": "mimo-v2.6-pro",
                "cost": 0,
                "timeout": 180,
                "note": "小米官网 MiMo Token Plan · V2.6-Pro · 1M ctx 推理旗舰（tp- 密钥直连，非 SCNET）",
            },
            {
                "provider": "deepseek",
                "model": "deepseek-v4-pro",
                "cost": 9,
                "cost_out": 27,
                "timeout": 120,
                "note": "付费兜底 ¥9/¥27",
            },
        ],
    },
    "local": {
        "label": "本地隐私（NDA/敏感任务，数据不出网）",
        "emoji": "🖥️",
        "channels": [
            {
                "provider": "freetoken",
                "model": FREETOKEN_MODEL,
                "cost": 0,
                "timeout": 600,
                "note": "FreeToken Qwen3.6-35B-A3B MoE · 本机1919 · 更强且隐私（数据不出网）",
            },
            {
                "provider": "local",
                "model": "qwen3.8:27b",
                "cost": 0,
                "timeout": 600,
                "note": "Ollama Qwen3.8-27B · 本机11434 · 27B参数 · 高质量推理（数据不出网）",
            },
            {
                "provider": "gpt-oss",
                "model": "gpt-oss:20b",
                "cost": 0,
                "timeout": 600,
                "note": "Ollama GPT-OSS-20B · 本机11434 · 20B参数 · 中等复杂度（数据不出网）",
            },
            {
                "provider": "local",
                "model": "qwen2.5:3b",
                "cost": 0,
                "timeout": 600,
                "note": "Ollama Qwen2.5-3B · 本机11434常驻 · 快且隐私（数据不出网）",
            },
        ],
    },
}

# 实验性通道：已移除（所有免费外部 API 模型已于 2026-08-21 清除）

TIER_LABELS = {t: f"{v['emoji']} {v['label']}" for t, v in TIER_POLICY.items()}

# 分层运行统计
_tier_stats = {
    "total": 0,
    "cost_yuan": 0.0,
    "free_calls": 0,
    "paid_calls": 0,
    "fallbacks": 0,
    "per_tier": {},
    "per_channel": {},  # f"{tier}::{provider}::{model}" → {"ok": n, "fail": n}
    "last": None,
}


try:
    import tier_aliases  # noqa: E402 — 平级导入 (与 cache_prewarm 同惯例)
except ImportError:  # pragma: no cover — 包形式导入回退
    from deepcode_security.mcp_servers import tier_aliases  # noqa: E402


# ════════════════════════════════════════════════════════════════
# 🏭 Provider 抽象层（合并自 deepcode-telemetry/provider_router.py）
# ════════════════════════════════════════════════════════════════
import urllib.request  # noqa: E402 — 标准库，与 httpx 并存用于 Provider 层
import ssl  # noqa: E402
from dataclasses import dataclass, field as dc_field  # noqa: E402
from enum import Enum  # noqa: E402

# Windows 上 Python 自带证书库经常过期（曾致外部 Provider CA 链校验失败）。
# 优先使用 certifi 的 CA bundle，缺失时回退系统默认。
try:
    import certifi  # noqa: E402

    _PROVIDER_SSL_CTX = ssl.create_default_context(cafile=certifi.where())
except Exception:  # noqa: BLE001 — certifi 缺失/损坏时回退默认
    _PROVIDER_SSL_CTX = None


class ProviderType(str, Enum):
    OPENAI = "openai"
    ANTHROPIC = "anthropic"
    DEEPSEEK = "deepseek"


class AuthType(str, Enum):
    API_KEY = "api_key"
    BEARER = "bearer"


@dataclass
class ProviderConfig:
    name: str
    type: ProviderType
    api_base: str
    api_key: str = ""
    model: str = "deepseek-chat"
    max_tokens: int = 8192
    temperature: float = 0.6
    timeout: int = 60
    headers: dict = dc_field(default_factory=dict)


@dataclass
class ProviderResponse:
    ok: bool
    content: str = ""
    model: str = ""
    usage: dict = dc_field(default_factory=dict)
    error: str = ""
    latency_ms: int = 0
    retry_after: int = 0  # 429 限流窗口秒数（0=无）


class BaseProvider:
    """Provider 基类 — chat() 返回 ProviderResponse，不抛异常。"""

    def __init__(self, config: ProviderConfig):
        self.config = config

    def chat(
        self,
        messages: list,
        model: str = "",
        max_tokens: int = 0,
        temperature: float = 0.0,
    ) -> ProviderResponse:
        raise NotImplementedError

    def health_check(self) -> bool:
        return bool(self.config.api_key)


class OpenAICompatibleProvider(BaseProvider):
    """OpenAI 兼容协议（DeepSeek / Zhipu / SiliconFlow / NVIDIA NIM / OpenRouter / 本地 vLLM 等）"""

    def chat(
        self,
        messages: list,
        model: str = "",
        max_tokens: int = 0,
        temperature: float = 0.0,
    ) -> ProviderResponse:
        cfg = self.config
        model = model or cfg.model
        max_tokens = max_tokens or cfg.max_tokens
        temp = temperature if temperature > 0 else cfg.temperature
        url = cfg.api_base.rstrip("/") + "/chat/completions"
        # Kimi-K3 是"永远思考"模型（moonshot 直连协议）：只接受
        # max_completion_tokens + 顶层 reasoning_effort，不接受
        # temperature/top_p/top_k/repetition_penalty（实测这些字段导致 400/断连）
        is_kimi = "kimi" in cfg.name.lower() or "kimi" in str(model).lower()
        payload = {"model": model, "messages": messages}
        if is_kimi:
            payload["max_completion_tokens"] = max_tokens
            payload["reasoning_effort"] = "high"
        else:
            payload["max_tokens"] = max_tokens
            payload["temperature"] = temp
            payload["top_p"] = 0.8
            # Qwen3-Coder 官方推荐采样参数: top_k=20, repetition_penalty=1.05
            # 仅附加到支持这些字段的 OpenAI 兼容平台（硅基/智谱/NIM 等）；
            # DeepSeek 官方 API 不支持 top_k/repetition_penalty，传了会 400，故跳过
            if cfg.name != "deepseek":
                payload["top_k"] = 20
                payload["repetition_penalty"] = 1.05
        headers = {"Content-Type": "application/json", **cfg.headers}
        if cfg.api_key:
            headers["Authorization"] = f"Bearer {cfg.api_key}"
        t0 = datetime.now()
        try:
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            if _PROVIDER_SSL_CTX is not None:
                with urllib.request.urlopen(
                    req, timeout=cfg.timeout, context=_PROVIDER_SSL_CTX
                ) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
            else:
                with urllib.request.urlopen(req, timeout=cfg.timeout) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
            usage = data.get("usage", {})
            msg = (data.get("choices") or [{}])[0].get("message", {})
            # 推理型模型（gpt-oss / deepseek think 等）把回复放 reasoning_content/reasoning
            content = (
                msg.get("content")
                or msg.get("reasoning_content")
                or msg.get("reasoning")
                or ""
            )
            return ProviderResponse(
                ok=True,
                content=content,
                model=model,
                usage=usage,
                latency_ms=int((datetime.now() - t0).total_seconds() * 1000),
            )
        except urllib.error.HTTPError as e:  # 4xx/5xx — 单独捕获以读取 Retry-After
            retry_after = 0
            ra = e.headers.get("Retry-After") if e.headers else None
            if ra and ra.isdigit():
                retry_after = int(ra)
            detail = ""
            try:
                detail = e.read().decode("utf-8", errors="replace")[:200]
            except Exception:  # noqa: BLE001
                pass
            return ProviderResponse(
                ok=False,
                error=f"HTTP {e.code}: {detail or e.reason}",
                latency_ms=int((datetime.now() - t0).total_seconds() * 1000),
                retry_after=retry_after,
            )
        except Exception as e:  # noqa: BLE001 — 统一吞异常返回错误响应
            return ProviderResponse(
                ok=False,
                error=str(e),
                latency_ms=int((datetime.now() - t0).total_seconds() * 1000),
            )


class AnthropicProvider(BaseProvider):
    """Anthropic Messages API（OpenAI 格式消息入参 → 自动转换）"""

    def chat(
        self,
        messages: list,
        model: str = "",
        max_tokens: int = 0,
        temperature: float = 0.0,
    ) -> ProviderResponse:
        cfg = self.config
        model = model or cfg.model
        max_tokens = max_tokens or cfg.max_tokens
        temp = temperature if temperature > 0 else cfg.temperature
        url = cfg.api_base.rstrip("/") + "/v1/messages"
        system = ""
        msgs = []
        for m in messages:
            role = m.get("role", "user")
            content = m.get("content", "")
            if role == "system":
                system = (system + "\n" + content).strip()
            elif role == "assistant":
                msgs.append({"role": "assistant", "content": content})
            else:
                msgs.append({"role": "user", "content": content})
        payload = {"model": model, "max_tokens": max_tokens, "messages": msgs}
        if temp > 0:
            payload["temperature"] = temp
        if system:
            payload["system"] = system
        headers = {
            "Content-Type": "application/json",
            "x-api-key": cfg.api_key,
            "anthropic-version": "2023-06-01",
            **cfg.headers,
        }
        t0 = datetime.now()
        try:
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            content = "".join(
                b.get("text", "")
                for b in data.get("content", [])
                if b.get("type") == "text"
            )
            usage = data.get("usage", {})
            return ProviderResponse(
                ok=True,
                content=content,
                model=model,
                usage=usage,
                latency_ms=int((datetime.now() - t0).total_seconds() * 1000),
            )
        except Exception as e:  # noqa: BLE001
            return ProviderResponse(
                ok=False,
                error=str(e),
                latency_ms=int((datetime.now() - t0).total_seconds() * 1000),
            )


class ProviderRouter:
    """多 Provider 注册表 + 热切换（合并自 provider_router.py）"""

    def __init__(self):
        self._providers: dict[str, ProviderConfig] = {}
        self._active = "deepseek"
        self._build_defaults()

    def _build_defaults(self) -> None:
        # DeepSeek — 复用主服务 API_KEY（唯一事实来源，不再重复硬编码）
        self.register(
            ProviderConfig(
                name="deepseek",
                type=ProviderType.DEEPSEEK,
                api_base=DEEPSEEK_BASE,
                api_key=API_KEY,
                model="deepseek-chat",
                timeout=90,
            )
        )
        # Anthropic — 环境变量存在才自动注册（修复原 provider-router 硬编码/占位符失效问题）
        anth_key = os.environ.get("ANTHROPIC_API_KEY")
        if anth_key:
            self.register(
                ProviderConfig(
                    name="anthropic",
                    type=ProviderType.ANTHROPIC,
                    api_base="https://api.anthropic.com",
                    api_key=anth_key,
                    model="claude-sonnet-4-20250514",
                )
            )
        if ZHIPU_API_KEY:
            # 智谱官方 · GLM-5.2 付费旗舰（1M ctx / 128K out；深度思考默认开，
            # 用 thinking={"type":"enabled"} + reasoning_effort high|max；冷启动慢，timeout 放宽）
            self.register(
                ProviderConfig(
                    name="zhipu-glm52",
                    type=ProviderType.OPENAI,
                    api_base=ZHIPU_BASE,
                    api_key=ZHIPU_API_KEY,
                    model="glm-5.2",
                    timeout=180,
                )
            )
        # 硅基流动 — 国内直连快（移除免费 Qwen2.5-7B，仅保留付费模型）
        if SILICONFLOW_API_KEY:
            # 硅基流动 · GLM-5.2 付费旗舰（消费代金券用；推理型模型冷启动慢，timeout 放宽）
            self.register(
                ProviderConfig(
                    name="siliconflow-glm52",
                    type=ProviderType.OPENAI,
                    api_base=SILICONFLOW_BASE,
                    api_key=SILICONFLOW_API_KEY,
                    model="zai-org/GLM-5.2",
                    timeout=180,
                )
            )
            # 硅基流动 · DeepSeek V4 Flash（settings.json 已声明 deepseek-ai/DeepSeek-V4-Flash；
            # 账户余额不足时 API 返回 30001，分层路由自动降级官方通道）
            self.register(
                ProviderConfig(
                    name="siliconflow-dsv4flash",
                    type=ProviderType.OPENAI,
                    api_base=SILICONFLOW_BASE,
                    api_key=SILICONFLOW_API_KEY,
                    model="deepseek-ai/DeepSeek-V4-Flash",
                    timeout=90,
                )
            )
        # 国家超算互联网 SCNet · Token Plan 套餐（sk-tp- 专属密钥，套餐额度抵扣；
        # GLM-5.2 等套餐内模型有折扣；K3/Qwen3.8-Max 不在套餐抵扣表，勿走本通道）
        if SCNET_TP_API_KEY:
            self.register(
                ProviderConfig(
                    name="scnet",
                    type=ProviderType.OPENAI,
                    api_base=SCNET_BASE,
                    api_key=SCNET_TP_API_KEY,
                    model="GLM-5.2",
                    timeout=180,
                )
            )
        # 小米官网 MiMo Token Plan（tp- 密钥 + token-plan-cn 端点；套餐额度抵扣，cost 记 0）。
        # ⚠ 勿与上面 SCNET 的 MIMO-V2.5-PRO 混淆：那是另一渠道且实测 422 Model Not Exist。
        # 推理型模型（会先出 reasoning_content），tier 层已给足 max_tokens。
        if XIAOMI_TOKEN_PLAN_CN_API_KEY:
            self.register(
                ProviderConfig(
                    name="xiaomi",
                    type=ProviderType.OPENAI,
                    api_base=XIAOMI_BASE,
                    api_key=XIAOMI_TOKEN_PLAN_CN_API_KEY,
                    model="mimo-v2.6-pro",
                    timeout=180,
                )
            )
        # 本地 Ollama（隐私/NDA 层；11434 常驻，无需手动启动）
        self.register(
            ProviderConfig(
                name="local",
                type=ProviderType.OPENAI,
                api_base=LOCAL_LLAMA_BASE,
                api_key="ollama",
                model="qwen3.8:27b",
                timeout=600,
                temperature=0.4,
            )
        )
        # 本地 FreeToken（35B-A3B MoE · 1919 端口 · 未启动时 chat_via 连接拒绝 → 回落 local）
        self.register(
            ProviderConfig(
                name="freetoken",
                type=ProviderType.OPENAI,
                api_base=FREETOKEN_BASE,
                api_key="freetoken",
                model=FREETOKEN_MODEL,
                timeout=600,
                temperature=0.4,
            )
        )
        # 本地 GPT-OSS-20B（更大更强的本地模型，适合中等复杂度任务）
        self.register(
            ProviderConfig(
                name="gpt-oss",
                type=ProviderType.OPENAI,
                api_base=LOCAL_LLAMA_BASE,
                api_key="ollama",
                model="gpt-oss:20b",
                timeout=600,
                temperature=0.4,
            )
        )

    def register(self, cfg: ProviderConfig) -> None:
        self._providers[cfg.name] = cfg

    def switch(self, name: str) -> dict:
        if name not in self._providers:
            return {
                "ok": False,
                "error": f"未注册 Provider: {name}，可用: {list(self._providers)}",
            }
        self._active = name
        return {"ok": True, "active": name}

    @property
    def active_config(self) -> Optional[ProviderConfig]:
        return self._providers.get(self._active)

    @property
    def active_name(self) -> str:
        """当前活跃 Provider 名（status 面板用）"""
        return self._active

    @property
    def providers(self) -> dict:
        """全部已注册 Provider（status 面板用）"""
        return self._providers

    def list_providers(self) -> list[dict]:
        out = []
        for name, cfg in self._providers.items():
            out.append(
                {
                    "name": name,
                    "type": cfg.type.value,
                    "model": cfg.model,
                    "active": name == self._active,
                    "api_base": cfg.api_base,
                }
            )
        return out

    def status(self) -> dict:
        return {"active": self._active, "providers": self.list_providers()}

    def chat(
        self, messages: list, model: str = "", max_tokens: int = 0
    ) -> ProviderResponse:
        cfg = self.active_config
        if not cfg:
            return ProviderResponse(ok=False, error="无活跃 Provider")
        provider = (
            AnthropicProvider(cfg)
            if cfg.type == ProviderType.ANTHROPIC
            else OpenAICompatibleProvider(cfg)
        )
        return provider.chat(messages, model=model, max_tokens=max_tokens)

    def chat_via(
        self,
        name: str,
        messages: list,
        model: str = "",
        max_tokens: int = 0,
        temperature: float = 0.0,
    ) -> ProviderResponse:
        """按名称直连指定 Provider（分层策略用），不切换活跃 Provider。"""
        cfg = self._providers.get(name)
        if not cfg:
            return ProviderResponse(ok=False, error=f"未注册 Provider: {name}")
        provider = (
            AnthropicProvider(cfg)
            if cfg.type == ProviderType.ANTHROPIC
            else OpenAICompatibleProvider(cfg)
        )
        return provider.chat(
            messages, model=model, max_tokens=max_tokens, temperature=temperature
        )

    def recommend_model(self, effort: str = "high") -> dict:
        """effort → 模型推荐（单一事实来源: EFFORT_MODEL_MAP）"""
        return effort_to_model(effort)


provider_router = ProviderRouter()

# ── 运行时统计 ──


def get_cost_stats() -> dict:
    """返回当前成本统计，供 deepcode-engine CostTracker 调用。"""
    return dict(_stats)


# ════════════════════════════════════════════════════════════════
# 🧠 智能分类器（Classifier）
# ════════════════════════════════════════════════════════════════

# ── Route 1: 日常数据（本地计算，不走 LLM）──

# ── Route 2: 缠论推演（强制 Pro + 缠论系统提示）──

# ── Route 3: 复杂分析（V4 Pro）──

# ── 权重信号（额外加分）──


# ── 任务特征（安全/漏洞赏金 + 通用任务，分层路由用）──
# 命中 grunt 特征 → 打杂层（翻译/格式化/抽取/摘要/整理/文案）

# 命中 code 特征 → 代码层（代码审查/PoC/模式匹配）

# 命中 deep 特征 → 攻坚层（利用链/深度推理/逆向）


# ════════════════════════════════════════════════════════════════
# 💻 本地计算引擎（Local Computation Engine）
# ════════════════════════════════════════════════════════════════
# 处理日常数据查询，不走 LLM，零成本。
# ════════════════════════════════════════════════════════════════


# ════════════════════════════════════════════════════════════════
# 🤖 DeepSeek LLM 调用层
# ════════════════════════════════════════════════════════════════


# ════════════════════════════════════════════════════════════════
# 🛠️ MCP 工具
# ════════════════════════════════════════════════════════════════


from deepcode_security.mcp_servers.router_mcp_tools import (
    _TOOLS as _ROUTER_TOOLS,
    register as _register_router_tools,
)
import deepcode_security.mcp_servers.router_mcp_tools as _router_mcp_tools_module

_register_router_tools(mcp, globals())
for _name in _ROUTER_TOOLS:
    globals()[_name] = getattr(_router_mcp_tools_module, _name)


try:
    from .router_mcp_server_part import (
        classify,
        classify_tier,
        _summarize_complex_triggers,
        _get_chan_system_prompt,
        local_compute,
        _handle_date_time,
        _is_math_query,
        _handle_math,
        _handle_finance_query,
        _handle_exchange_rate,
        _handle_conversion,
        _handle_text_process,
        call_deepseek,
        format_llm_output,
        router_query,
    )
except ImportError:
    from router_mcp_server_part import (
        classify,
        classify_tier,
        _summarize_complex_triggers,
        _get_chan_system_prompt,
        local_compute,
        _handle_date_time,
        _is_math_query,
        _handle_math,
        _handle_finance_query,
        _handle_exchange_rate,
        _handle_conversion,
        _handle_text_process,
        call_deepseek,
        format_llm_output,
        router_query,
    )

if __name__ == "__main__":
    mcp.run()
