"""Router MCP tool handlers split out of ``router_mcp_server.py``."""

from __future__ import annotations

import sys

_PARENT_MODULE = None


def register(mcp, ns):
    global _PARENT_MODULE
    _PARENT_MODULE = sys.modules.get(ns.get("__name__", ""))
    g = globals()
    for key, value in ns.items():
        if key not in g:
            g[key] = value
    for name in _TOOLS:
        mcp.tool()(g[name])


_TOOLS = (
    "router_status",
    "router_analyze_breakdown",
    "router_recommend_mcp",
    "router_quick_calc",
    "router_deepseek_status",
    "router_provider_switch",
    "router_provider_list",
    "router_provider_status",
    "router_provider_chat",
    "router_provider_recommend",
    "router_tier_query",
    "router_tier_status",
)


def _force_route(route: str, query: str) -> dict:
    """强制指定路由"""
    routes = {
        "simple": {
            "route": "simple",
            "model": "deepseek-v4-flash",
            "system_prompt": "请简洁回答。",
            "local": False,
            "reason": "用户强制指定: 简单问答模式",
        },
        "complex": {
            "route": "complex",
            "model": "deepseek-v4-pro",
            "system_prompt": "你是一位资深分析师，请进行深入分析。",
            "local": False,
            "reason": "用户强制指定: 复杂分析模式",
        },
        "chan_theory": {
            "route": "chan_theory",
            "model": "deepseek-v4-pro",
            "system_prompt": _get_chan_system_prompt(),
            "local": False,
            "reason": "用户强制指定: 缠论推演模式",
        },
        "data_query": {
            "route": "data_query",
            "model": None,
            "system_prompt": "",
            "local": True,
            "reason": "用户强制指定: 本地计算模式",
        },
    }
    return routes.get(route, routes["simple"])


async def router_status() -> str:
    """
    🩺 Router MCP 状态面板 — 查看路由策略、成本、统计。

    Returns:
        完整状态报告
    """
    out = "═" * 60 + "\n"
    out += "🎯 Router MCP · 通用智能路由引擎\n"
    out += "═" * 60 + "\n\n"

    out += "📋 路由策略:\n"
    out += f"  {'💻 日常数据':<20} → 本地计算（akshare/pandas/httpx）  ¥0.0000\n"
    out += f"  {'⚡ 简单问答':<20} → V4 Flash 快速响应              ¥0.001~0.01\n"
    out += f"  {'🧠 复杂分析':<20} → V4 Pro 深度推理                ¥0.01~0.03\n"
    out += f"  {'📐 缠论推演':<20} → V4 Pro + 缠论系统提示          ¥0.01~0.03\n"
    out += f"  {'🔴 深度推理':<20} → R1 超长CoT（兼容保留）         ¥0.004~0.02\n\n"

    out += "─" * 60 + "\n"
    out += "📋 可用模型:\n"
    for key, info in MODEL_COSTS.items():
        out += f"  {info['emoji']} {info['label']} (ID: {MODEL_ID_MAP.get(key, '?')})\n"
        out += f"     成本: ¥{info['in']}/¥{info['out']} per 1M tokens {info.get('note', '')}\n\n"

    out += "─" * 60 + "\n"
    out += "📊 运行统计:\n"
    out += f"  总请求数: {_stats['total_queries']}\n"
    out += f"  总花费:   ¥{_stats['total_cost_yuan']:.4f}\n"
    if _tier_stats["total"] > 0:
        out += f"\n  🪜 分层策略: 调用 {_tier_stats['total']} 次"
        out += (
            f"（免费 {_tier_stats['free_calls']} / 付费 {_tier_stats['paid_calls']}）"
        )
        out += f" · 成本 ¥{_tier_stats['cost_yuan']:.4f} · 降级 {_tier_stats['fallbacks']} 次\n"
        out += "  → router_tier_status() 查看分层详情\n"
    hit_tokens = _stats.get("prompt_cache_hit_tokens", 0)
    miss_tokens = _stats.get("prompt_cache_miss_tokens", 0)
    total_prompt = hit_tokens + miss_tokens
    if total_prompt > 0:
        hit_rate = hit_tokens / total_prompt * 100
        out += f"  ⚡ DeepSeek 前缀缓存: 命中 {hit_tokens} / 未命中 {miss_tokens} tokens (命中率 {hit_rate:.1f}%)\n"
        saved_yuan = _stats.get("cache_saved_yuan", 0.0)
        if saved_yuan > 0:
            out += f"  💸 缓存累计省钱: ¥{saved_yuan:.4f}\n"
    for route, count in _stats["routes"].items():
        emoji = {
            "simple": "⚡",
            "complex": "🧠",
            "chan_theory": "📐",
            "data_query": "💻",
        }
        out += f"  {emoji.get(route, '❓')} {route}: {count} 次\n"

    if _stats["last_query"]:
        out += f'\n  最近查询: "{_stats["last_query"]}"\n'

    # 级联 + 语义缓存状态（模块缺失时跳过）
    if cascade is not None:
        try:
            cs = cascade.cascade_stats()
            out += "\n  🧠 本地小脑级联:\n"
            out += f"    本地回答(信任通过): {cs.get('local_answers', 0)} 次\n"
            out += f"    升级云端:           {cs.get('local_escalated', 0)} 次\n"
            out += "  ⚡ 语义缓存 (bge-m3):\n"
            out += f"    命中: {cs.get('cache_hits', 0)} 次 | 存储: {cs.get('cache_stored', 0)} 条\n"
        except Exception:  # noqa: BLE001 — 统计异常不影响状态面板
            out += "\n  🧠 本地小脑级联: 状态读取失败\n"
    else:
        out += "\n  🧠 本地小脑级联: 未启用（router_cascade 缺失）\n"

    # ── Provider 抽象层状态（合并自 provider-router）──
    out += "\n" + "─" * 60 + "\n"
    out += "🔌 Provider 抽象层（多 Provider 路由）:\n"
    out += f"  当前活跃: {provider_router.active_name}\n"
    for name, prov in provider_router.providers.items():
        marker = "◀ 活跃" if name == provider_router.active_name else ""
        out += f"  - {name} [{prov.type.value}]  model={prov.model}  {marker}\n"
    out += "  切换: router_provider_switch(name) | 列表: router_provider_list()\n"
    out += "  推荐: router_provider_recommend(effort) | 直聊: router_provider_chat()\n"

    out += "\n" + "─" * 60 + "\n"
    out += "🔧 使用:\n"
    out += "  router_query(query)                              → 自动路由（推荐）\n"
    out += "  router_query(query, force_route='complex')       → 强制复杂分析\n"
    out += "  router_query(query, force_route='data_query')    → 强制本地计算\n"
    out += "  router_query(query, force_model='deepseek-v4-pro')   → 强制 V4 Pro\n"
    out += "  router_query(query, force_model='deepseek-r1')       → 强制 R1 推理\n"
    out += "  router_query(query, effort='high')               → 按思考深度选模型\n"
    out += (
        "  router_provider_recommend('xhigh')               → 推荐模型 + max_tokens\n"
    )
    out += "  router_deepseek_status()                         → API 健康检查\n"
    out += "  router_analyze_breakdown()                       → 成本分析\n"
    out += "  router_tier_query(query, tier='auto')            → 分层路由（纯付费）\n"
    out += "  router_tier_status()                             → 分层策略面板\n"

    return out


async def router_analyze_breakdown() -> str:
    """
    💰 Router MCP 成本分析 — 详细的花费明细和节省估算。

    Returns:
        成本分析报告
    """

    out = "═" * 60 + "\n"
    out += "💰 Router MCP · 成本分析报告\n"
    out += "═" * 60 + "\n\n"

    total = _stats["total_queries"]
    if total == 0:
        out += "暂无数据，先使用 router_query 后再来查看。\n"
        return out

    routes = _stats["routes"]
    total_cost = _stats["total_cost_yuan"]

    # 估算：如果全部用 Pro 会花多少
    hypothetical_all_pro = total * 0.015  # 假设平均每次 ¥0.015
    # 全部用 Flash
    hypothetical_all_flash = total * 0.003

    saved_vs_pro = hypothetical_all_pro - total_cost

    out += f"📊 总查询: {total} 次\n"
    out += f"💰 实际总花费: ¥{total_cost:.4f}\n\n"

    # DeepSeek 前缀缓存省钱估算（命中价 vs 输入价的精确差价，v4-flash 高峰命中 ¥0.04 比输入 ¥2 省 98%）
    hit_tokens = _stats.get("prompt_cache_hit_tokens", 0)
    miss_tokens = _stats.get("prompt_cache_miss_tokens", 0)
    if hit_tokens > 0:
        total_prompt = hit_tokens + miss_tokens
        hit_rate = hit_tokens / total_prompt * 100 if total_prompt > 0 else 0.0
        ref = MODEL_COSTS.get("deepseek-v4-flash", {"in": 1})
        ref_cache = ref.get(
            "cache_hit", ref["in"] * 0.1
        )  # 参考模型 V4 Flash 的缓存命中价
        cache_saved = (
            hit_tokens * (ref["in"] - ref_cache) / 1_000_000
        )  # 精确差价 = 输入价 - 命中价
        out += "⚡ DeepSeek 前缀缓存:\n"
        out += f"  命中 {hit_tokens} / 未命中 {miss_tokens} tokens (命中率 {hit_rate:.1f}%)\n"
        out += f"  缓存省钱 ≈ ¥{cache_saved:.4f}（V4 Flash 精确差价 ¥{ref['in'] - ref_cache}/M）\n\n"

    out += "📈 节省对比:\n"
    out += "  方案               总花费        对比实际\n"
    out += f"  {'─' * 55}\n"
    out += f"  ✅ Router MCP（智能路由） ¥{total_cost:.4f}     —\n"
    out += f"  ❌ 全部用 V4 Pro       ¥{hypothetical_all_pro:.4f}     +¥{saved_vs_pro:.4f}\n"
    out += f"  ⚡ 全部用 V4 Flash     ¥{hypothetical_all_flash:.4f}     -¥{total_cost - hypothetical_all_flash:.4f}\n\n"

    out += "🏆 路由分配:\n"
    route_pct = {k: v / total * 100 for k, v in routes.items() if v > 0}
    for route, pct in sorted(route_pct.items(), key=lambda x: -x[1]):
        emoji = {
            "simple": "⚡",
            "complex": "🧠",
            "chan_theory": "📐",
            "data_query": "💻",
        }
        bar = "█" * int(pct / 5) + "░" * (20 - int(pct / 5))
        out += f"  {emoji.get(route, '❓')} {route:<12} {bar} {pct:.0f}% ({routes[route]}次)\n"

    out += f"\n💡 路由引擎已经为您节省 ¥{saved_vs_pro:.2f}（对比全用 Pro）\n"

    return out


async def router_recommend_mcp(task: str) -> str:
    """
    🧩 MCP 工具推荐 — 根据任务描述推荐最佳 MCP 工具。

    例如：
      "读取一个文件"        → filesystem
      "操作 SQLite 数据库"  → sqlite
      "分析股票行情"        → china-stock / akshare
      "打开浏览器搜索"      → playwright

    Args:
        task: 任务描述（自然语言）

    Returns:
        推荐的 MCP 工具列表 + 用法
    """
    task_lower = task.lower()
    recs = []

    # 文件操作
    if any(
        k in task_lower
        for k in [
            "文件",
            "读取",
            "写入",
            "创建",
            "目录",
            "路径",
            "file",
            "read",
            "write",
            "directory",
        ]
    ):
        recs.append(
            (
                "📁 filesystem",
                "read_file / write_file / edit_file / search_files",
                "所有文件操作",
            )
        )

    # 浏览器
    if any(
        k in task_lower
        for k in [
            "浏览器",
            "网页",
            "打开网址",
            "截图",
            "搜索",
            "browser",
            "web",
            "page",
            "url",
            "http",
        ]
    ):
        recs.append(
            (
                "🌐 playwright (browser)",
                "browser_navigate / browser_click / browser_snapshot",
                "浏览器自动化",
            )
        )

    # 数据库
    if any(
        k in task_lower
        for k in [
            "数据库",
            "sql",
            "查询",
            "表",
            "数据",
            "database",
            "query",
            "select",
            "sqlite",
        ]
    ):
        recs.append(
            (
                "🗄️ sqlite",
                "query / execute / describe-table / list-tables",
                "SQLite 数据库操作",
            )
        )
        recs.append(
            (
                "🐤 duckdb",
                "execute_query / import_csv / export_csv",
                "DuckDB 分析引擎（适合 CSV/数据分析）",
            )
        )

    # 金融
    if any(
        k in task_lower
        for k in [
            "股票",
            "行情",
            "k线",
            "A股",
            "交易",
            "stock",
            "finance",
            "market",
            "trading",
        ]
    ):
        recs.append(("📈 china-stock / akshare", "股市数据查询", "A股/港股实时行情"))
        recs.append(("📊 tradingview", "技术图表分析"))

    # Git
    if any(
        k in task_lower
        for k in ["git", "提交", "仓库", "推送", "commit", "push", "pull", "branch"]
    ):
        recs.append(
            (
                "🔧 github",
                "create_or_update_file / search_repositories / list_commits",
                "GitHub API 操作",
            )
        )

    # AI / LLM
    if any(
        k in task_lower
        for k in ["ai", "llm", "deepseek", "模型", "分析", "chat", "gpt", "推理"]
    ):
        recs.append(
            (
                "🧠 deepseek-direct",
                "deepseek_direct_analyze / deepseek_reasoner_analyze",
                "DeepSeek 直连 API",
            )
        )
        recs.append(("🎯 router-mcp", "router_query（自动路由）", "通用智能路由"))

    # 压缩/优化
    if any(
        k in task_lower
        for k in ["压缩", "优化", "token", "节省", "compress", "optimize"]
    ):
        recs.append(
            (
                "🔧 headroom",
                "headroom_compress / headroom_status",
                "HEADROOM Token 压缩代理",
            )
        )

    # AutoCAD
    if any(k in task_lower for k in ["cad", "autocad", "绘图", "图纸", "draw", "dwg"]):
        recs.append(
            (
                "📐 autocad",
                "draw_entities / manage_layers / manage_files",
                "AutoCAD 自动绘图",
            )
        )

    # Windows 应用
    if any(
        k in task_lower for k in ["windows", "win", "桌面", "窗口", "桌面应用", "uia"]
    ):
        recs.append(
            (
                "🪟 winapp",
                "click_element / get_snapshot / type_text",
                "Windows 桌面应用自动化",
            )
        )

    # Office
    if any(k in task_lower for k in ["word", "docx", "文档", "office", "表格", "报告"]):
        recs.append(
            (
                "📝 office-pro",
                "create_document / insert_paragraph / add_table",
                "Office 文档生成",
            )
        )

    # Notion
    if any(k in task_lower for k in ["notion", "笔记"]):
        recs.append(
            (
                "📓 notion",
                "API-post-search / API-retrieve-a-page / API-patch-page",
                "Notion API",
            )
        )

    if not recs:
        return "🤷 未匹配到特定 MCP 工具，建议使用 router_query 通用路由。"

    result = f"## 🧩 推荐 MCP 工具\n\n根据任务「{task}」，推荐以下工具：\n\n"
    for i, (name, usage, desc) in enumerate(recs, 1):
        result += f"{i}. **{name}**\n   - {usage}\n   - {desc}\n\n"
    result += "---\n💡 在 Deep Code 中直接描述任务，系统会自动选择合适的工具。"
    return result


async def router_quick_calc(expression: str) -> str:
    """
    🧮 快速本地计算 — 纯本地执行，零成本、零延迟。

    Args:
        expression: 数学表达式，例如 "2+2", "sqrt(144)", "pi*3^2"

    Returns:
        计算结果
    """
    return _handle_math(expression)


async def router_deepseek_status() -> str:
    """
    🩺 DeepSeek API 健康检查 — 测试直连连通性 + 显示所有可用模型。

    Returns:
        API 连接状态 + 可用模型 + 路由规则
    """
    # 用 Flash 做健康检查（最便宜）
    result = await call_deepseek(
        "deepseek-v4-flash",
        "回复'OK'即可",
        max_tokens=5,
        temperature=0.0,
    )

    out = "═" * 60 + "\n"
    out += "🩺 DeepSeek API · 智能路由引擎\n"
    out += "═" * 60 + "\n\n"

    if "error" in result:
        out += f"❌ 连接失败: {result['error']}\n"
        out += f"   详情: {result.get('detail', '')[:200]}\n"
        out += "\n💡 建议:\n"
        out += "   1. 检查 DEEPSEEK_API_KEY\n"
        out += "   2. 登录 platform.deepseek.com 查看余额\n"
    else:
        out += "✅ API 连通正常\n"
        out += f"   检测模型: {result.get('model', '?')}\n\n"

    out += "─" * 60 + "\n"
    out += "📋 可用模型:\n"
    for key, info in MODEL_COSTS.items():
        out += f"  {info['emoji']} {info['label']}\n"
        out += f"     API ID: {MODEL_ID_MAP.get(key, '?')}\n"
        out += (
            f"     成本: ¥{info['in']}/¥{info['out']} per 1M {info.get('note', '')}\n"
        )
        strength_map = {
            "deepseek-v4-pro": "复杂推理 · CoT · 缠论 · 策略 · 多步逻辑",
            "deepseek-v4-flash": "日常问答 · 数据整理 · 快速响应 · 低价",
            "deepseek-r1": "超长CoT · 复杂数学 · 已被V4 Pro覆盖",
        }
        out += f"     擅长: {strength_map.get(key, '—')}\n\n"

    out += "─" * 60 + "\n"
    out += "🧠 自动路由规则:\n"
    out += "  → 本地计算: 日期/数学/汇率/简单行情（零成本）\n"
    out += "  → V4 Flash: 日常问答/数据整理/翻译（默认）\n"
    out += "  → V4 Pro:   缠论/策略/基本面/多步推理/风险评估\n"
    out += "  → R1:       超长CoT深度推理（force_model 强制指定）\n\n"

    out += "─" * 60 + "\n"
    out += "🔧 使用:\n"
    out += (
        "  router_query(query)                                   → 自动路由（推荐）\n"
    )
    out += "  router_query(query, force_model='deepseek-v4-pro')    → 强制 Pro\n"
    out += "  router_query(query, force_model='deepseek-v4-flash')  → 强制 Flash\n"
    out += "  router_query(query, force_model='deepseek-r1')        → 强制 R1\n"
    out += "  router_deepseek_status()                              → 本健康检查\n"
    return out


# ════════════════════════════════════════════════════════════════
# 🔌 Provider 工具集（合并自 deepcode-telemetry/provider_router.py）
# 原 provider-router MCP 服务器的 5 个工具，在此统一收编
# ════════════════════════════════════════════════════════════════


async def router_provider_switch(name: str) -> str:
    """🔌 切换活跃 Provider — 热切换多 Provider 抽象层的当前生效 Provider。

    Args:
        name: Provider 名称，如 "deepseek" | "anthropic"（需已注册且 API Key 可用）

    Returns:
        切换结果
    """
    try:
        result = provider_router.switch(name)
        if not result.get("ok"):
            return f"❌ 切换失败: {result.get('error', '未知错误')}"
        cfg = provider_router.active_config
        return (
            f"✅ 已切换到 Provider: {result['active']}\n"
            f"  类型: {cfg.type.value} | 模型: {cfg.model} | API: {cfg.api_base}"
        )
    except Exception as e:  # noqa: BLE001
        return f"❌ 切换异常: {e}"


async def router_provider_list() -> str:
    """🔌 列出所有已注册 Provider — 含类型、模型、活跃标记、API 地址。

    Returns:
        Provider 列表
    """
    providers = provider_router.list_providers()
    if not providers:
        return "📭 暂无已注册 Provider"
    lines = ["🔌 已注册 Provider:"]
    for p in providers:
        marker = "◀ 活跃" if p["active"] else ""
        lines.append(
            f"  - {p['name']} [{p['type']}]  model={p['model']}  {marker}\n"
            f"    api_base: {p['api_base']}"
        )
    lines.append("\n切换: router_provider_switch(name)")
    return "\n".join(lines)


async def router_provider_status() -> str:
    """🔌 Provider 抽象层状态 — 当前活跃 Provider + 全部注册 Provider。

    Returns:
        状态报告
    """
    st = provider_router.status()
    lines = [f"🔌 Provider 抽象层状态\n当前活跃: {st['active']}"]
    for p in st["providers"]:
        marker = "◀ 活跃" if p["active"] else ""
        lines.append(f"  - {p['name']} [{p['type']}]  model={p['model']}  {marker}")
    return "\n".join(lines)


async def router_provider_chat(
    messages: list,
    model: str = "",
    max_tokens: int = 0,
) -> str:
    """🔌 使用活跃 Provider 发送 LLM 请求 — 直连当前 Provider，不经过自动路由。

    适合明确指定 Provider 直聊的场景（如 Anthropic 对比测试）。

    Args:
        messages: OpenAI 格式消息数组，如 [{"role": "user", "content": "你好"}]
        model:    覆盖模型名（可选，默认用 Provider 配置的模型）
        max_tokens: 最大输出 Token（0=用 Provider 配置的默认值）

    Returns:
        LLM 回复 + 用量 + 延迟
    """
    if not messages:
        return "❌ messages 不能为空"
    resp = provider_router.chat(messages, model=model, max_tokens=max_tokens)
    if not resp.ok:
        return f"❌ Provider 请求失败: {resp.error}"
    out = [f"🤖 {resp.model} 回复:"]
    out.append(resp.content)
    out.append(
        f"\n──\n⚡ 延迟 {resp.latency_ms}ms | 用量: {json.dumps(resp.usage, ensure_ascii=False)}"
    )
    return "\n".join(out)


async def router_provider_recommend(effort: str = "high") -> str:
    """🔌 根据 effort 推荐模型 — 统一事实来源 EFFORT_MODEL_MAP。

    Args:
        effort: 思考深度: "low" | "medium" | "high" | "xhigh" | "max"（默认 high）

    Returns:
        推荐模型 + max_tokens + 成本
    """
    rec = effort_to_model(effort)
    return (
        f"🎚️ effort={rec['effort']} → 推荐 {rec['emoji']} {rec['label']}\n"
        f"  模型: {rec['model']} (API: {rec['model_id']})\n"
        f"  max_tokens: {rec['max_tokens']}\n"
        f"  成本: ¥{rec['cost_in']}/百万输入 · ¥{rec['cost_out']}/百万输出\n"
        f"  说明: {rec['note']}"
    )


# ════════════════════════════════════════════════════════════════
# 🪜 分层策略工具集（纯付费 · 自动降级）
# ════════════════════════════════════════════════════════════════

# ── 缓存热身前缀 (2026-08-19, DSH 前缀稳定性第4层移植; 2026-08-20 提取为单一真相源) ──
# 定义在 cache_prewarm.py (平级模块, 与 router_cascade 同款导入惯例)。router 与
# compact_governance.structured_summarize 共享同一前缀 → 全局缓存前缀不分叉。
# DeepSeek 前缀缓存块粒度 ~2048 tokens。短查询(system ~20 tokens)永远够不到门槛
# → cache_hit=0 → 缓存省钱失效。方案: 固定、静态、业务无关的长前缀注入 system,
# 使每次请求达到缓存块粒度。前缀内容永不变化 → 全局会话共享同一缓存前缀。
# ⚠️ 这是"热身"块: 永远不要在此块内放任何会随请求变化的内容, 否则缓存前缀分叉。
from deepcode_security.mcp_servers import cache_prewarm  # noqa: E402

CACHE_PREWARM_PREFIX = cache_prewarm.CACHE_PREWARM_PREFIX

TIER_DEFAULT_MAX_TOKENS = {
    "grunt": 2048,
    "code": 8192,
    "main": 4096,
    "deep": 8192,
    "local": 4096,
}

# 通道冷却注册表: key = f"{tier}::{provider}::{model}" → 允许重试的 epoch 秒
# 429 带 Retry-After 时记录，期间直接跳过，避免每次浪费一次无效请求
_channel_cooldown: dict[str, float] = {}


def _channel_in_cooldown(key: str) -> float:
    """返回剩余冷却秒数（0 = 不在冷却）。"""
    until = _channel_cooldown.get(key, 0.0)
    remain = until - datetime.now().timestamp()
    return remain if remain > 0 else 0.0


def _tier_channel_key(tier: str, ch: dict) -> str:
    return f"{tier}::{ch['provider']}::{ch['model']}"


def _tier_record_channel(tier: str, ch: dict, ok: bool) -> None:
    key = _tier_channel_key(tier, ch)
    rec = _tier_stats["per_channel"].setdefault(key, {"ok": 0, "fail": 0})
    rec["ok" if ok else "fail"] += 1


def _estimate_deepseek_cost(model_key: str, usage: dict) -> float:
    """按 DeepSeek 官方牌价 + 前缀缓存命中价估算成本（¥）。"""
    costs = MODEL_COSTS.get(model_key, {"in": 1, "out": 2})
    prompt_tokens = usage.get("prompt_tokens", 0)
    completion_tokens = usage.get("completion_tokens", 0)
    cache_hit = usage.get("prompt_cache_hit_tokens", 0)
    cache_miss = max(prompt_tokens - cache_hit, 0)
    cache_price = costs.get("cache_hit", costs["in"] * 0.1)
    return (
        cache_miss * costs["in"]
        + cache_hit * cache_price
        + completion_tokens * costs["out"]
    ) / 1_000_000


async def _tier_dispatch(
    query: str,
    tier: str = "auto",
    system: str = "",
    max_tokens: int = 0,
    temperature: float = 0.4,
) -> dict:
    """分层分发核心：按 tier 顺序尝试通道，失败/缺Key/限流自动降级。

    Returns: {"ok": bool, "tier", "reason", "channel", "content",
              "cost_yuan", "latency_ms", "usage", "fallbacks", "detail"}
    """
    # ── 解析层 ──
    if tier in TIER_POLICY:
        tier_name = tier
        reason = "用户指定层"
    elif tier in ("auto", ""):
        cls = classify_tier(query)
        tier_name = cls["tier"]
        reason = cls["reason"]
    else:
        tier_name = "main"
        reason = f"未知层 '{tier}'，回退主力层"

    policy = TIER_POLICY[tier_name]

    # ── 缓存热身前缀注入 (2026-08-19) ──
    # 固定静态前缀拼在 system 最前面, 让短查询也达到 DeepSeek 2048-token 缓存门槛。
    # 若调用方传了自定义 system, 前缀仍加在最前(前缀必须固定, 追加内容不影响命中)。
    _system = system or ""

    # code 层默认 system prompt：调用方未指定时注入 DEEPCODE 编程环境提示词，
    # 让 V4 Flash 明确任务边界，减少结构漂移
    if tier_name == "code" and not _system:
        _system = (
            "你是 DEEPCODE 的编程引擎，负责生成高质量代码。\n"
            "规则：\n"
            "1. 只输出代码和必要说明，不要闲聊。\n"
            "2. 复杂嵌套结构先输出完整骨架（带注释占位），再逐层填充；禁止先建空壳再补内容。\n"
            "3. 一次性输出完整结构，不要先输出顶层再回头修改；修结构用整体重写，不打补丁。\n"
            "4. 嵌套超过 3 层拆成中间变量或辅助函数。\n"
            "5. 保证括号/缩进/层级完全闭合后再输出；输出前自检一遍。\n"
            "6. 代码要可直接运行：补全 import、处理边界条件、避免空实现。"
        )

    if _system:
        system = CACHE_PREWARM_PREFIX + _system
    else:
        system = CACHE_PREWARM_PREFIX

    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": query})
    max_tokens = max_tokens or TIER_DEFAULT_MAX_TOKENS[tier_name]

    fallbacks = 0
    tried = []
    channel_errors = []
    for ch in policy["channels"]:
        # 缺 Key → Provider 未注册 → 跳过
        if ch["provider"] not in provider_router.providers:
            tried.append(f"{ch['provider']}/{ch['model']}(无Key)")
            continue
        key = _tier_channel_key(tier_name, ch)
        # 429 冷却中 → 跳过
        cd = _channel_in_cooldown(key)
        if cd > 0:
            tried.append(f"{ch['provider']}/{ch['model']}(限流冷却{int(cd)}s)")
            continue
        tried.append(f"{ch['provider']}/{ch['model']}")
        resp = await asyncio.to_thread(
            provider_router.chat_via,
            ch["provider"],
            messages,
            ch["model"],
            max_tokens,
            temperature,
        )
        if resp.ok:
            cost = (
                _estimate_deepseek_cost(ch["model"], resp.usage)
                if ch["provider"] == "deepseek"
                else 0.0
            )
            _tier_record_channel(tier_name, ch, ok=True)
            if fallbacks > 0:
                _tier_stats["fallbacks"] += 1
            return {
                "ok": True,
                "tier": tier_name,
                "reason": reason,
                "channel": ch,
                "content": resp.content,
                "cost_yuan": cost,
                "latency_ms": resp.latency_ms,
                "usage": resp.usage,
                "fallbacks": fallbacks,
                "tried": tried,
                "channel_errors": channel_errors,
                "detail": "",
            }
        _tier_record_channel(tier_name, ch, ok=False)
        # 429 限流 → 记录冷却，避免窗口期内反复无效尝试
        if resp.retry_after > 0:
            _channel_cooldown[key] = datetime.now().timestamp() + resp.retry_after
            channel_errors.append(
                f"{ch['provider']}/{ch['model']}: 限流 {resp.error[:100]}"
                f"（冷却 {resp.retry_after}s）"
            )
        else:
            channel_errors.append(f"{ch['provider']}/{ch['model']}: {resp.error[:120]}")
        fallbacks += 1

    return {
        "ok": False,
        "tier": tier_name,
        "reason": reason,
        "channel": None,
        "content": "",
        "cost_yuan": 0.0,
        "latency_ms": 0,
        "usage": {},
        "fallbacks": fallbacks,
        "tried": tried,
        "channel_errors": channel_errors,
        "detail": f"所有通道均失败，尝试过: {', '.join(tried) or '（无可用通道，请检查 .env 中 DEEPSEEK_API_KEY 或 SILICONFLOW_API_KEY）'}",
    }


def _format_tier_output(result: dict) -> str:
    tier = result["tier"]
    policy = TIER_POLICY[tier]
    if not result["ok"]:
        return (
            f"❌ [{policy['emoji']} {policy['label']} · 分层路由]\n"
            f"🔄 层: {tier}（{result['reason']}）\n"
            f"⚠️ {result['detail']}"
        )
    ch = result["channel"]
    emoji = policy["emoji"]
    if ch["cost"] == 0:
        # 只有本机 Ollama 才是真「0 元不出网」；套餐额度类云通道（小米 MiMo 等）边际 0 元，
        # 但必须标出来源，免得读成"本地跑的"。
        cost_flag = (
            "本地"
            if ch["provider"] in ("local", "gpt-oss")
            else f"套餐额度 · {ch['provider']}"
        )
    else:
        cost_flag = f"¥{ch['cost']}/¥{ch.get('cost_out', ch['cost'] * 2)}"
    out = f"【{emoji} {policy['label']} · 分层路由】\n"
    out += f"🔄 层: {tier} → {result['reason']}\n"
    out += f"✅ 通道: {ch['provider']}/{ch['model']}（{ch.get('note', '')}）\n"
    if result["fallbacks"] > 0:
        out += f"⬇️ 已降级 {result['fallbacks']} 次: {' → '.join(result['tried'])}\n"
        errs = result.get("channel_errors") or []
        if errs:
            out += "  失败原因:\n"
            for e in errs:
                out += f"    ❌ {e}\n"
    out += f"\n{result['content']}\n\n"
    out += "─" * 50 + "\n"
    usage = result.get("usage", {})
    out += f"📊 模型: {ch['provider']}/{ch['model']}\n"
    out += f"📊 Token: 入{usage.get('prompt_tokens', 0)} + 出{usage.get('completion_tokens', 0)}"
    out += f" = {usage.get('total_tokens', 0)} | 延迟: {result['latency_ms']}ms\n"
    out += f"💰 成本: ¥{result['cost_yuan']:.4f}（{cost_flag}）"
    return out


async def router_tier_query(
    query: str,
    tier: str = "auto",
    system: str = "",
    max_tokens: int = 0,
    temperature: float = 0.4,
) -> str:
    """
    🪜 分层路由查询 — 纯付费策略：按内容分层选模型，失败自动降级兜底。

    五层策略:
    - grunt 打杂 🧹: 翻译/格式化/抽取/摘要 → V4 Flash(¥2)
    - code  代码活 🔧: 代码审查/PoC/模式匹配 → V4 Flash(¥2)
    - main  主力   ⚡: 复杂分析/多轮迭代 → V4 Flash(¥2)
    - deep  攻坚   🔴: 利用链/深度推理/报告评审 → V4 Pro(¥9)
    - local 本地   🖥️: NDA/敏感任务(数据不出网) → FreeToken Qwen3.6-35B-A3B(本机1919) → Ollama Qwen3.8-27B(11434)兜底

    （括号内 = 官方**高峰**输入价，¥/百万 tokens；官方空闲时段 = 高峰 ×0.5）

    Args:
        query:      任务内容
        tier:       强制指定层: "auto"(默认,按内容分类) | "grunt" | "code" | "main" | "deep" | "local"
        system:     可选系统提示词
        max_tokens: 最大输出 Token（0=按层默认）
        temperature: 温度 (0.0-1.0，默认 0.4，官方 0.7 与低采样防结构漂移的折中)

    Returns:
        处理结果 + 命中通道 + 成本 + 降级记录
    """
    _tier_stats["total"] += 1
    result = await _tier_dispatch(
        query, tier=tier, system=system, max_tokens=max_tokens, temperature=temperature
    )

    # 统计累计
    per = _tier_stats["per_tier"].setdefault(
        result["tier"], {"calls": 0, "cost_yuan": 0.0}
    )
    per["calls"] += 1
    per["cost_yuan"] += result["cost_yuan"]
    _tier_stats["cost_yuan"] += result["cost_yuan"]
    if result["cost_yuan"] == 0 and result["ok"]:
        _tier_stats["free_calls"] += 1
    elif result["ok"]:
        _tier_stats["paid_calls"] += 1
    _tier_stats["last"] = {"tier": result["tier"], "query": query[:80]}

    return _format_tier_output(result)


async def router_tier_status() -> str:
    """
    🪜 分层策略状态面板 — 查看 4 层策略、通道可用性、统计与降级情况。

    Returns:
        分层策略完整状态
    """
    out = "═" * 60 + "\n"
    out += "🪜 Router MCP · 分层策略（纯付费 · 已移除免费外部模型）\n"
    out += "═" * 60 + "\n\n"

    # 通道可用性
    out += "🔑 Provider Key 状态:\n"
    key_state = {
        "deepseek": bool(API_KEY),
        "zhipu": bool(ZHIPU_API_KEY),
        "siliconflow": bool(SILICONFLOW_API_KEY),
        "xiaomi": bool(
            XIAOMI_TOKEN_PLAN_CN_API_KEY
        ),  # 小米官网 MiMo Token Plan（tp- 密钥）
        "local": True,  # 本机 Ollama，常驻；11434 在线
    }
    for name, ok in key_state.items():
        out += f"  {'✅' if ok else '❌'} {name:<12} {'已配置' if ok else '未配置（对应 Provider 自动跳过）'}\n"

    out += "\n🧪 实验性通道: 已移除（所有免费外部 API 模型已于 2026-08-21 清除）\n\n"

    # 各层通道链
    out += "─" * 60 + "\n"
    out += "📋 分层策略:\n"
    for t, p in TIER_POLICY.items():
        out += f"\n  {p['emoji']} {t} · {p['label']}\n"
        for ch in p["channels"]:
            avail = "✅" if ch["provider"] in provider_router.providers else "❌"
            cost_txt = (
                (
                    "免费(本地)"
                    if ch["provider"] in ("local", "gpt-oss")
                    else "¥0(套餐额度)"
                )
                if ch["cost"] == 0
                else f"¥{ch['cost']}"
            )
            out += f"    {avail} {ch['provider']:<11} {ch['model']:<42} {cost_txt}\n"
            out += f"       ↳ {ch.get('note', '')}\n"

    # 运行统计
    out += "\n" + "─" * 60 + "\n"
    out += "📊 分层运行统计:\n"
    out += f"  总调用: {_tier_stats['total']} | 免费: {_tier_stats['free_calls']} | 付费: {_tier_stats['paid_calls']} | 降级: {_tier_stats['fallbacks']}\n"
    out += f"  总成本: ¥{_tier_stats['cost_yuan']:.4f}\n"
    for t, st in _tier_stats["per_tier"].items():
        emoji = TIER_POLICY.get(t, {}).get("emoji", "❓")
        out += f"    {emoji} {t}: {st['calls']} 次 · ¥{st['cost_yuan']:.4f}\n"
    channels = _tier_stats["per_channel"]
    if channels:
        out += "  通道明细:\n"
        for key, rec in sorted(channels.items()):
            out += f"    {key}: ✅{rec['ok']} ❌{rec['fail']}\n"

    # 冷却中的通道
    now = datetime.now().timestamp()
    cooling = {k: v - now for k, v in _channel_cooldown.items() if v - now > 0}
    if cooling:
        out += "\n  🧊 限流冷却中:\n"
        for key, remain in sorted(cooling.items()):
            out += f"    {key}: 剩余 {int(remain)}s\n"
    if _tier_stats["last"]:
        out += f'\n  最近: [{_tier_stats["last"]["tier"]}] "{_tier_stats["last"]["query"]}"\n'

    out += "\n🔧 使用:\n"
    out += "  router_tier_query(query)                    → 自动分层（推荐）\n"
    out += "  router_tier_query(query, tier='grunt')      → 强制打杂层\n"
    out += "  router_tier_query(query, tier='code')       → 强制代码层\n"
    out += "  router_tier_query(query, tier='deep')       → 强制攻坚层\n"
    out += "  router_tier_status()                        → 本状态面板\n"
    return out


# ════════════════════════════════════════════════════════════════
# 入口
# ════════════════════════════════════════════════════════════════
