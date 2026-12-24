from .router_mcp_server_common import cascade  # noqa: E402
from .router_mcp_tools import _force_route  # noqa: E402

try:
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
    )
except ImportError:
    from router_mcp_server import (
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
    )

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
import httpx
from mcp.server.fastmcp import FastMCP
import urllib.request  # noqa: E402 — 标准库，与 httpx 并存用于 Provider 层
import ssl  # noqa: E402
from dataclasses import dataclass, field as dc_field  # noqa: E402
from enum import Enum  # noqa: E402
from deepcode_security.mcp_servers.router_mcp_tools import (
    _TOOLS as _ROUTER_TOOLS,
    register as _register_router_tools,
)
import deepcode_security.mcp_servers.router_mcp_tools as _router_mcp_tools_module


def classify(query: str) -> dict:
    """
    智能分类请求 → 返回路由决策。

    Returns:
        {
            "route": "data_query" | "chan_theory" | "complex" | "simple",
            "reason": str,          # 中文原因
            "model": str | None,    # 使用的模型名
            "system_prompt": str,   # 系统提示词（LLM 路由用）
            "local": bool,          # 是否本地计算
        }
    """
    combined = query

    # ── Step 1: 优先检查缠论（最专业领域 → 不能被数据查询覆盖）──
    for pattern in CHAN_THEORY_PATTERNS:
        if re.search(pattern, combined, re.IGNORECASE):
            return {
                "route": "chan_theory",
                "reason": "检测到缠论分析需求，使用 V4 Pro 进行深度推演",
                "model": "deepseek-v4-pro",
                "system_prompt": _get_chan_system_prompt(),
                "local": False,
            }

    # ── Step 2: 检查是否为纯数据查询（本地计算，0 成本）──
    for pattern in DATA_QUERY_PATTERNS:
        if re.search(pattern, combined, re.IGNORECASE):
            return {
                "route": "data_query",
                "reason": "检测到数据/计算类请求，走本地计算（零成本）",
                "model": None,
                "system_prompt": "",
                "local": True,
            }

    # ── Step 3: 检查复杂任务特征 → V4 Pro ──
    trigger_hits = []
    for pattern in COMPLEX_PATTERNS:
        if re.search(pattern, combined, re.IGNORECASE):
            trigger_hits.append(pattern)

    signal_score = 0
    for pattern, weight in PRO_SIGNALS:
        if re.search(pattern, combined, re.IGNORECASE):
            signal_score += weight

    if trigger_hits or signal_score >= 2:
        tags = (
            _summarize_complex_triggers(trigger_hits)
            if trigger_hits
            else "综合复杂任务"
        )
        return {
            "route": "complex",
            "reason": f"检测到复杂任务特征: {tags}（使用 V4 Pro 保障质量）",
            "model": "deepseek-v4-pro",
            "system_prompt": "你是一位资深金融分析师和量化研究员。请进行深入、系统、多角度的分析。",
            "local": False,
        }

    # ── Step 4: 兜底 → 简单任务 → V4 Flash ──
    return {
        "route": "simple",
        "reason": "日常问答，使用 V4 Flash 快速响应（省钱）",
        "model": "deepseek-v4-flash",
        "system_prompt": "你是一位有用的助手。请简洁、准确地回答问题。",
        "local": False,
    }


def classify_tier(query: str) -> dict:
    """安全/赏金任务 → 分层路由决策（grunt/code/main/deep）。

    与 classify() 互补：classify() 管通用 DeepSeek 路由（保持原语义），
    本函数管「分层策略」选层。优先级: deep > code > grunt > main。
    """
    q = query
    for pat in DEEP_PATTERNS:
        if re.search(pat, q, re.IGNORECASE):
            return {"tier": "deep", "reason": f"检测到攻坚特征: {pat[:40]}…"}
    for pat in CODE_PATTERNS:
        if re.search(pat, q, re.IGNORECASE):
            return {"tier": "code", "reason": f"检测到代码活特征: {pat[:40]}…"}
    for pat in GRUNT_PATTERNS:
        if re.search(pat, q, re.IGNORECASE):
            return {"tier": "grunt", "reason": f"检测到打杂特征: {pat[:40]}…"}
    return {"tier": "main", "reason": "未匹配安全特征，走主力层 V4 Flash"}


def _summarize_complex_triggers(hits: list[str]) -> str:
    tags = []
    for p in hits:
        if any(kw in p for kw in ["策略", "backtest", "sharpe", "因子", "量化"]):
            tags.append("策略/回测")
        elif any(kw in p for kw in ["杜邦", "ROE", "财务", "估值", "DCF", "PE"]):
            tags.append("基本面深度")
        elif any(
            kw in p for kw in ["威科夫", "波浪", "elliott", "江恩", "主力", "资金流向"]
        ):
            tags.append("技术/资金分析")
        elif any(kw in p for kw in ["宏观", "GDP", "CPI", "PPI", "PMI", "M2"]):
            tags.append("宏观经济")
        elif any(kw in p for kw in ["综合", "对比"]):
            tags.append("综合/对比分析")
        elif any(kw in p for kw in ["资产配置", "组合", "风险", "VaR"]):
            tags.append("资产配置/风控")
        elif any(kw in p for kw in ["编写", "实现"]):
            tags.append("代码实现")
        elif any(kw in p for kw in ["作为"]):
            tags.append("专业分析模式")
    return " + ".join(dict.fromkeys(tags)) if tags else "综合复杂任务"


def _get_chan_system_prompt() -> str:
    return """你是一位精通缠论（缠中说禅技术理论）的资深交易员。
请严格基于缠论框架进行分析，包括但不限于：

1. **级别定位**：明确当前分析所属的级别（周线/日线/30分/5分/1分）
2. **笔与线段**：识别并标记关键笔、线段（包含顶底分型确认）
3. **中枢**：标注中枢区间（ZG、ZD、DD、GG），说明中枢级别
4. **背驰判断**：比较前后两段力度（MACD面积/高度），判断是否背驰
5. **买卖点**：识别三类买卖点，给出具体价格区间和依据
6. **区间套**：是否可用区间套精确定位转折点
7. **走势分类**：盘整/趋势，上升/下降/横盘
8. **策略建议**：基于当前缠论结构给出操作建议

输出格式：
```
📐 缠论分析报告
═══════════════
【级别】...
【笔/线段】...
【中枢】...
【背驰判断】...
【买卖点】...
【区间套】...
【走势分类】...
【策略建议】...
```"""


async def local_compute(query: str) -> str:
    """
    本地计算入口：根据查询类型分发到对应的处理器。
    所有计算在本地完成，不调用任何 LLM API。
    """
    q = query.strip()

    # ── 日期 / 时间 ──
    if any(kw in q for kw in ["今天", "当前", "现在"]):
        return _handle_date_time(q)

    # ── 纯数学计算 ──
    if _is_math_query(q):
        return _handle_math(q)

    # ── 金融数据查询 ──
    if any(
        kw in q
        for kw in [
            "股票",
            "指数",
            "行情",
            "股价",
            "价格",
            "走势",
            "上证",
            "深证",
            "创业板",
            "沪深300",
            "涨跌幅",
            "基金",
            "ETF",
            "板块",
        ]
    ):
        return await _handle_finance_query(q)

    # ── 汇率 ──
    if any(
        kw in q for kw in ["汇率", "兑", "牌价", "美元", "欧元", "英镑", "日元", "港币"]
    ):
        return await _handle_exchange_rate(q)

    # ── 单位换算 ──
    if any(kw in q for kw in ["换算", "转换", "等于多少"]):
        return _handle_conversion(q)

    # ── 文本处理 ──
    if any(kw in q for kw in ["大写", "小写", "统计", "字符数", "字数"]):
        return _handle_text_process(q)

    return f"⚠️ 检测到数据查询，但无法本地处理: {q}\n💡 请明确查询类型（如 '计算 2+2'、'今天日期'、'茅台股价'）"


def _handle_date_time(q: str) -> str:
    now = datetime.now()
    weekday_names = [
        "星期一",
        "星期二",
        "星期三",
        "星期四",
        "星期五",
        "星期六",
        "星期日",
    ]
    weekday = weekday_names[now.weekday()]

    if "星期" in q or "周" in q:
        return f"📅 {now.strftime('%Y年%m月%d日')} {weekday}"
    if "时间" in q or "几点" in q:
        return f"🕐 {now.strftime('%H:%M:%S')}"
    return f"📅 {now.strftime('%Y年%m月%d日')} {weekday}  {now.strftime('%H:%M:%S')}"


def _is_math_query(q: str) -> bool:
    """判断是否为纯数学计算请求"""
    # 移除中文描述后检测数学表达式
    cleaned = re.sub(r"[计算结果等于得：: ]", "", q)
    # 简单的算术表达式
    if re.match(r"^[\d\s+\-*/().,%^e]+$", cleaned):
        return True
    # 包含"计算"关键词 + 数字和运算符
    if "计算" in q and re.search(r"\d\s*[+\-*/%^]\s*\d", q):
        return True
    # 数学函数
    if re.search(r"(?:sqrt|sin|cos|tan|log|ln|abs|pow|pi|e)\s*\(", q, re.IGNORECASE):
        return True
    return False


def _handle_math(q: str) -> str:
    """本地执行数学计算"""
    # 提取表达式
    expr = q
    if "计算" in expr:
        expr = expr.split("计算", 1)[-1].strip("：: ")
    # 清理：移除中文字符（除了小数点、正负号、运算符）
    expr = re.sub(r"[^\d\s+\-*/().,%^e]", "", expr).strip()
    expr = expr.rstrip("=").strip()

    if not expr:
        return "⚠️ 无法识别数学表达式"

    try:
        # 安全评估（仅允许数学运算）
        # 使用 ast.literal_eval 替代 eval，避免代码注入风险
        import ast
        import operator as op

        # 支持的数学运算符
        ops = {
            ast.Add: op.add,
            ast.Sub: op.sub,
            ast.Mult: op.mul,
            ast.Div: op.truediv,
            ast.Pow: op.pow,
            ast.BitXor: op.xor,
            ast.USub: op.neg,
        }

        def eval_expr(node):
            if isinstance(node, ast.Expression):
                return eval_expr(node.body)
            elif isinstance(node, ast.Constant):
                return node.value
            elif isinstance(node, ast.BinOp):
                return ops[type(node.op)](eval_expr(node.left), eval_expr(node.right))
            elif isinstance(node, ast.UnaryOp):
                return ops[type(node.op)](eval_expr(node.operand))
            elif isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name):
                    func_name = node.func.id
                    if func_name in allowed_names:
                        args = [eval_expr(arg) for arg in node.args]
                        return allowed_names[func_name](*args)
                raise ValueError(f"不支持的函数调用: {ast.dump(node.func)}")
            else:
                raise ValueError(f"不支持的表达式类型: {ast.dump(node)}")

        # 解析表达式
        tree = ast.parse(expr, mode="eval")

        # 允许的函数和常量
        allowed_names = {
            "sqrt": math.sqrt,
            "sin": math.sin,
            "cos": math.cos,
            "tan": math.tan,
            "log": math.log,
            "ln": math.log,
            "abs": abs,
            "pow": pow,
            "pi": math.pi,
            "e": math.e,
            "ceil": math.ceil,
            "floor": math.floor,
            "round": round,
        }

        result = eval_expr(tree)

        # 格式化输出
        if isinstance(result, float):
            if abs(result) > 1e12 or (abs(result) < 1e-4 and result != 0):
                formatted = f"{result:.6e}"
            else:
                formatted = f"{result:,.6f}".rstrip("0").rstrip(".")
        else:
            formatted = str(result)
        return f"📐 计算结果\n\n  {expr} = **{formatted}**"
    except Exception as e:
        return f"⚠️ 计算错误: {str(e)}"


async def _handle_finance_query(q: str) -> str:
    """使用 akshare 本地获取金融数据"""
    try:
        import akshare as ak
    except ImportError:
        return "⚠️ akshare 未安装，无法获取金融数据。\n💡 安装: pip install akshare"

    try:
        # 识别查询的指数/股票
        index_map = {
            "上证指数": "sh000001",
            "上证": "sh000001",
            "深证成指": "sz399001",
            "深证": "sz399001",
            "创业板指": "sz399006",
            "创业板": "sz399006",
            "沪深300": "sh000300",
            "中证500": "sh000905",
            "科创50": "sh000688",
            "恒生指数": "hkHSI",
            "恒生": "hkHSI",
            "标普500": "sp500",
            "纳斯达克": "nasdaq",
            "道琼斯": "dowjones",
            "道指": "dowjones",
        }
        target_index = None
        for name, code in index_map.items():
            if name in q:
                target_index = code
                break

        if target_index:
            # 获取实时行情
            if target_index in [
                "sh000001",
                "sz399001",
                "sz399006",
                "sh000300",
                "sh000905",
                "sh000688",
            ]:
                df = await asyncio.to_thread(
                    ak.stock_zh_index_daily,
                    symbol=f"sh{target_index[2:]}"
                    if target_index.startswith("sh")
                    else target_index,
                )
                if not df.empty:
                    latest = df.iloc[-1]
                    prev = df.iloc[-2] if len(df) > 1 else None
                    change = latest["close"] - prev["close"] if prev is not None else 0
                    change_pct = (
                        (change / prev["close"] * 100)
                        if prev is not None and prev["close"] != 0
                        else 0
                    )
                    name = [k for k, v in index_map.items() if v == target_index][0]
                    return (
                        f"📊 {name} 实时行情\n"
                        f"{'─' * 40}\n"
                        f"  最新价: {latest['close']:.2f}\n"
                        f"  涨跌额: {change:+.2f}\n"
                        f"  涨跌幅: {change_pct:+.2f}%\n"
                        f"  最高:   {latest['high']:.2f}\n"
                        f"  最低:   {latest['low']:.2f}\n"
                        f"  日期:   {latest.name}\n"
                    )
            elif target_index == "hkHSI":
                # 尝试获取港股行情
                df = await asyncio.to_thread(ak.stock_hk_index_daily, symbol="HSI")
                if not df.empty:
                    latest = df.iloc[-1]
                    return f"📊 恒生指数\n{'─' * 40}\n  最新: {latest['close']}\n  日期: {latest.name}"

            return f"⚠️ 暂不支持该指数实时查询（{target_index}）"

        # 如果是具体股票代码
        stock_codes = re.findall(r"\b\d{6}\b", q)
        if stock_codes:
            code = stock_codes[0]
            df = await asyncio.to_thread(ak.stock_zh_a_spot_em)
            match = df[df["代码"] == code]
            if not match.empty:
                row = match.iloc[0]
                return (
                    f"📊 {row.get('名称', code)} ({code}) 实时行情\n"
                    f"{'─' * 40}\n"
                    f"  最新价: {row.get('最新价', 'N/A')}\n"
                    f"  涨跌幅: {row.get('涨跌幅', 'N/A')}%\n"
                    f"  涨跌额: {row.get('涨跌额', 'N/A')}\n"
                    f"  今开:   {row.get('今开', 'N/A')}\n"
                    f"  昨收:   {row.get('昨收', 'N/A')}\n"
                    f"  最高:   {row.get('最高', 'N/A')}\n"
                    f"  最低:   {row.get('最低', 'N/A')}\n"
                    f"  成交量: {row.get('成交量', 'N/A')}\n"
                    f"  成交额: {row.get('成交额', 'N/A')}\n"
                )

        # 股票名称查询
        stock_names = re.findall(r"[茅台|平安|腾讯|阿里|比亚迪|宁德|招行|五粮液]", q)
        if stock_names:
            df = await asyncio.to_thread(ak.stock_zh_a_spot_em)
            for _, row in df.iterrows():
                name = str(row.get("名称", ""))
                for sn in stock_names:
                    if sn in name:
                        return (
                            f"📊 {name} ({row.get('代码', '')}) 实时行情\n"
                            f"{'─' * 40}\n"
                            f"  最新价: {row.get('最新价', 'N/A')}\n"
                            f"  涨跌幅: {row.get('涨跌幅', 'N/A')}%\n"
                            f"  涨跌额: {row.get('涨跌额', 'N/A')}\n"
                            f"  今开:   {row.get('今开', 'N/A')}\n"
                            f"  昨收:   {row.get('昨收', 'N/A')}\n"
                            f"  最高:   {row.get('最高', 'N/A')}\n"
                            f"  最低:   {row.get('最低', 'N/A')}\n"
                        )

        return "⚠️ 未找到相关股票数据，请提供正确的股票代码或名称"

    except Exception as e:
        return f"⚠️ 获取金融数据失败: {str(e)[:200]}"


async def _handle_exchange_rate(q: str) -> str:
    """通过免费 API 获取实时汇率"""
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get("https://api.exchangerate-api.com/v4/latest/CNY")
            if resp.status_code == 200:
                data = resp.json()
                rates = data.get("rates", {})
                # 常用汇率
                result = "💱 实时汇率（基于 CNY）\n"
                result += f"{'─' * 40}\n"
                pairs = [
                    ("USD", "美元"),
                    ("EUR", "欧元"),
                    ("GBP", "英镑"),
                    ("JPY", "日元(100)"),
                    ("HKD", "港币"),
                    ("KRW", "韩元(100)"),
                    ("AUD", "澳元"),
                    ("CAD", "加元"),
                    ("CHF", "瑞郎"),
                    ("SGD", "新元"),
                    ("THB", "泰铢"),
                ]
                for code, name in pairs:
                    if code in rates:
                        rate = rates[code]
                        if code in ("JPY", "KRW"):
                            rate = rate * 100
                            result += f"  {name}: {rate:.2f}\n"
                        else:
                            result += f"  {name}: {rate:.4f}\n"
                result += f"\n📅 {data.get('date', '')}"
                return result
            else:
                return "⚠️ 汇率服务暂时不可用"
    except Exception as e:
        return f"⚠️ 获取汇率失败: {str(e)[:100]}"


def _handle_conversion(q: str) -> str:
    """单位换算"""
    # 人民币 ↔ 美元（使用最近汇率 ~7.25）
    usd_cny = 7.25
    m = re.search(r"(\d+\.?\d*)\s*元.*?美元", q)
    if m:
        amount = float(m.group(1))
        return f"💱 {amount} 元 = {amount / usd_cny:.4f} 美元（参考汇率 1 USD = {usd_cny} CNY）"
    m = re.search(r"(\d+\.?\d*)\s*美元.*?元", q)
    if m:
        amount = float(m.group(1))
        return f"💱 {amount} 美元 = {amount * usd_cny:.2f} 元（参考汇率 1 USD = {usd_cny} CNY）"

    return "⚠️ 暂不支持该换算类型"


def _handle_text_process(q: str) -> str:
    """文本处理"""
    return "📝 文本处理功能\n\n将文本粘贴到 prompt 中即可统计字数、大小写转换等。\n示例: '统计: 这是一段文本' → 返回字数"


async def call_deepseek(
    model_key: str,
    prompt: str,
    system: str = "",
    max_tokens: int = 4096,
    temperature: float = 0.6,
) -> dict:
    """调用 DeepSeek API (OpenAI-compatible)"""
    model_id = MODEL_ID_MAP.get(model_key, model_key)

    headers = {
        "Authorization": f"Bearer {API_KEY}",
        "Content-Type": "application/json",
    }
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})

    async with httpx.AsyncClient(timeout=180) as client:
        try:
            resp = await client.post(
                f"{DEEPSEEK_BASE}/chat/completions",
                headers=headers,
                json={
                    "model": model_id,
                    "messages": messages,
                    "max_tokens": max_tokens,
                    "temperature": temperature,
                    "top_p": 0.95,
                },
            )
        except httpx.RequestError as e:
            return {"error": "网络连接失败", "detail": str(e)[:300]}

        if resp.status_code != 200:
            detail = resp.text[:500]
            if resp.status_code == 401:
                hint = "API Key 无效或已过期"
            elif resp.status_code == 402:
                hint = "余额不足"
            elif resp.status_code == 429:
                hint = "请求频率超限"
            else:
                hint = f"HTTP {resp.status_code}"
            return {"error": hint, "detail": detail}

        data = resp.json()
        choice = data["choices"][0]
        msg = choice.get("message", {})
        reasoning = msg.get("reasoning_content", "")
        content = msg.get("content") or reasoning or "(empty)"
        usage = data.get("usage", {})

        # 计算成本（DeepSeek 前缀缓存命中部分按 cache_hit 价计费，未命中按 in 价）
        costs = MODEL_COSTS.get(model_key, {"in": 1, "out": 2})
        prompt_tokens = usage.get("prompt_tokens", 0)
        completion_tokens = usage.get("completion_tokens", 0)
        cache_hit = usage.get("prompt_cache_hit_tokens", 0)
        cache_miss = max(prompt_tokens - cache_hit, 0)
        cache_price = costs.get(
            "cache_hit", costs["in"] * 0.1
        )  # 无精确 cache 价的模型按 1/10 近似
        cost = (
            cache_miss * costs["in"]
            + cache_hit * cache_price
            + completion_tokens * costs["out"]
        ) / 1_000_000
        # 缓存省钱量化 (DSH 借鉴): 假设全部未命中需付的全价 vs 实际花费
        full_cost = (
            prompt_tokens * costs["in"] + completion_tokens * costs["out"]
        ) / 1_000_000
        cache_saved = max(full_cost - cost, 0.0)

        return {
            "content": content,
            "reasoning": reasoning,
            "model": data.get("model", model_id),
            "usage": usage,
            "cost_yuan": cost,
            "cache_hit_tokens": cache_hit,
            "cache_miss_tokens": cache_miss,
            "cache_saved_yuan": cache_saved,
            "finish_reason": choice.get("finish_reason", ""),
        }


def format_llm_output(result: dict, route_info: dict) -> str:
    """格式化 LLM 输出 — 合并自 deepseek-direct 的格式化风格"""
    model_key = route_info["model"]
    costs = MODEL_COSTS.get(model_key, {"emoji": "🤖", "label": model_key, "note": ""})
    emoji = costs["emoji"]
    label = costs["label"]
    note = costs.get("note", "")

    out = f"【{emoji} {label} · 智能路由】\n"
    out += f"🔄 {route_info['reason']}\n"

    reasoning = result.get("reasoning", "")
    if reasoning:
        if len(reasoning) > 800:
            reasoning = reasoning[:800] + "\n... (推理链截断，完整版需增加 max_tokens)"
        out += f"\n🧠 推理链:\n{reasoning}\n\n{'─' * 50}\n\n📝 结论:\n"

    out += f"{result['content']}\n\n"
    out += f"{'─' * 50}\n"

    usage = result.get("usage", {})
    cost = result.get("cost_yuan", 0)
    out += f"📊 模型: {result.get('model', '?')}\n"
    out += f"📊 Token: 入{usage.get('prompt_tokens', 0)} + 出{usage.get('completion_tokens', 0)}"
    out += f" = {usage.get('total_tokens', 0)}\n"
    # DeepSeek 前缀缓存命中信息（免费羊毛：命中部分价格大幅降低）
    hit_t = result.get("cache_hit_tokens", 0)
    if hit_t:
        miss_t = result.get("cache_miss_tokens", 0)
        total_prompt = hit_t + miss_t
        hit_rate = hit_t / total_prompt * 100 if total_prompt > 0 else 0.0
        saved_yuan = result.get("cache_saved_yuan", 0.0)
        out += f"⚡ 前缀缓存: 命中 {hit_t} / 未命中 {miss_t} tokens (命中率 {hit_rate:.1f}%)\n"
        if saved_yuan > 0:
            out += f"💸 缓存省钱: ¥{saved_yuan:.4f} (全价 ¥{saved_yuan + cost:.4f} → 实付 ¥{cost:.4f})\n"
    out += f"💰 成本: ¥{cost:.4f} {note}\n"
    out += f"🎯 路由: {emoji} {route_info['route']}"

    return out


try:
    from .router_mcp_server_common import mcp
except ImportError:
    from router_mcp_server import mcp

@mcp.tool()
async def router_query(
    query: str,
    max_tokens: int = 0,
    temperature: float = 0.6,
    force_route: str = "",
    force_model: str = "",
    effort: str = "",
) -> str:
    """
    🎯 通用智能路由 — 自动选择最优处理路径。

    根据输入内容自动判断:
    - 简单问答 → V4 Flash (¥2)    ⚡
    - 复杂分析 → V4 Pro   (¥9)    🧠
    - 缠论推演 → V4 Pro   (¥9)    📐
    - 日常数据 → 本地计算 (¥0)    💻
    - 深度推理 → R1       (¥9)    🔴  ← R1 已下线，实际落到 V4 Pro 计价

    Args:
        query:       用户输入的问题或指令
        max_tokens:  最大输出 Token（0=自动）
        temperature: 温度参数 (0.0-1.0，默认 0.6)
        force_route: 强制指定路由: "simple" | "complex" | "chan_theory" | "data_query" | ""
        force_model: 强制指定模型: "deepseek-v4-pro" | "deepseek-v4-flash" | "deepseek-r1" | ""
                     优先级最高（> effort > 自动路由）
        effort:      期望思考深度: "low" | "medium" | "high" | "xhigh" | "max"
                     （合并自 provider-router 的 effort→模型 映射；优先级低于 force_model，高于自动分类）

    Returns:
        处理结果 + 路由信息 + 成本
    """
    _stats["total_queries"] += 1
    _stats["last_query"] = query[:100]

    # 路由决策
    if force_route:
        route_info = _force_route(force_route, query)
    else:
        route_info = classify(query)

    # force_model 优先级最高 — 覆盖路由决策的模型选择
    if force_model and force_model in MODEL_COSTS:
        costs = MODEL_COSTS[force_model]
        route_info["model"] = force_model
        route_info["reason"] = f"🔧 用户强制指定: {costs['emoji']} {costs['label']}"
        # 如果不走本地计算且没有 system_prompt，给个默认
        if not route_info["local"] and not route_info.get("system_prompt"):
            route_info["system_prompt"] = "你是一位有用的助手。"

    # effort 优先级第二 — 由调用方指定期望思考深度（合并自 provider-router）
    elif effort:
        mapped = effort_to_model(effort)
        if mapped:
            route_info["model"] = mapped["model"]
            route_info["reason"] = (
                f"🎚️ effort={effort} → {MODEL_COSTS[mapped['model']]['emoji']} {MODEL_COSTS[mapped['model']]['label']}"
            )
            if not route_info["local"] and not route_info.get("system_prompt"):
                route_info["system_prompt"] = "你是一位有用的助手。"

    # 更新统计
    _stats["routes"][route_info["route"]] += 1

    # ── 本地计算 ──
    if route_info["local"]:
        result = await local_compute(query)
        _stats["total_cost_yuan"] += 0.0
        header = f"💻 [本地计算 · 零成本]\n🔄 {route_info['reason']}\n\n"
        return header + result

    # ── 语义缓存 + 本地小脑级联（仅自动路由 + simple，force 时跳过）──
    if (
        cascade
        and not force_route
        and not force_model
        and route_info["route"] == "simple"
    ):
        cached = cascade.cache_lookup(query, route=route_info["route"])
        if cached:
            _stats["total_cost_yuan"] += 0.0
            header = (
                f"⚡ [语义缓存命中 · 零成本]\n"
                f"🔄 相似度 {cached['similarity']:.2f} 直接返回历史答案\n\n"
            )
            return header + cached["response"]

        local = cascade.cascade_answer(query, temperature=min(temperature, 0.5))
        if local:
            _stats["total_cost_yuan"] += 0.0
            cascade.cache_store(query, local["response"], route=route_info["route"])
            header = (
                f"🧠 [本地小脑 · 零成本]\n"
                f"🔄 qwen3:4b 本地回答通过信任评估 (评分 {local['score']:.2f})\n\n"
            )
            return header + local["response"]

    # ── LLM 调用 ──
    if max_tokens == 0:
        max_tokens = 8192 if route_info["route"] in ("complex", "chan_theory") else 2048

    # 进云端前的长输入压缩（仅自动路由; 确定性规则, 不破坏 DeepSeek 前缀缓存）
    # 用独立变量, 不覆盖 query (缓存 key 保持原始用户问题)
    prompt_to_send = query
    if cascade and not force_route and not force_model:
        compressed = cascade.compress_prompt(query)
        if compressed != query:
            prompt_to_send = compressed
            route_info["reason"] = (route_info.get("reason") or "") + " + 输入已压缩"

    result = await call_deepseek(
        model_key=route_info["model"],
        prompt=prompt_to_send,
        system=route_info.get("system_prompt", ""),
        max_tokens=max_tokens,
        temperature=temperature,
    )

    if "error" in result:
        _stats["total_cost_yuan"] += 0.0
        return (
            f"❌ [Router · {route_info['model']}] {result['error']}\n"
            f"详情: {result.get('detail', '')}\n"
            f"路由: {route_info['route']} → {route_info['reason']}"
        )

    cost = result.get("cost_yuan", 0)
    _stats["total_cost_yuan"] += cost

    # DeepSeek 前缀缓存统计累计（免费羊毛：命中部分价格大幅降低）
    _stats["prompt_cache_hit_tokens"] += result.get("cache_hit_tokens", 0)
    _stats["prompt_cache_miss_tokens"] += result.get("cache_miss_tokens", 0)
    # 缓存省钱累计 (DSH 借鉴: 全价 vs 实付差价, 在 chat() 已按模型单价精确计算)
    _stats["cache_saved_yuan"] += result.get("cache_saved_yuan", 0.0)

    # 云端输出去水 + 写入语义缓存（仅 simple 自动路由；去水失败自动降级返回原文）
    if (
        cascade
        and not force_route
        and not force_model
        and route_info["route"] == "simple"
    ):
        content = result.get("content", "")
        dewatered = cascade.dewater_response(content)
        if dewatered and dewatered != content:
            result["content"] = dewatered
        cascade.cache_store(query, result.get("content", ""), route=route_info["route"])

    return format_llm_output(result, route_info)
