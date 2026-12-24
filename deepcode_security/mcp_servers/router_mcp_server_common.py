"""Shared constants/types for router_mcp_server and its split modules."""
from __future__ import annotations

try:
    from deepcode_security.mcp_servers import router_cascade as cascade
except Exception:  # noqa: BLE001
    cascade = None
try:
    from deepcode_security.mcp_servers import tier_aliases
except Exception:  # noqa: BLE001
    tier_aliases = None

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


API_KEY = os.environ.get("DEEPSEEK_API_KEY")


CHAN_THEORY_PATTERNS = [
    r"缠论|chan\s*theory|chanlun|禅师",
    r"中枢|背驰|买卖点",
    r"笔[^记]|线段[^性]|级别[^:：]",
    r"区间套|三买|三卖|一买|一卖|二买|二卖",
    r"类[一二三]买|类[一二三]卖",
    r"走势终完美|中枢震荡|中枢延伸|中枢扩张|中枢新生",
    r"盘整背驰|趋势背驰|线段背驰",
    r"区间套[^:]|多级别联立|级别生长",
    r"周线.*日线.*[中枢背驰]|日线.*30分.*[中枢背驰]",
    r"缠中说禅",
]


CODE_PATTERNS = [
    r"(?:代码|源码|code).{0,10}(?:审查|审计|review|分析|检查)",
    r"(?:审计|审查).{0,10}(?:代码|源码|函数|文件)",
    r"(?:PoC|poc|exploit|利用).{0,10}(?:起草|编写|生成|脚本|python|curl)",
    r"(?:漏洞|vuln).{0,10}(?:模式|特征|匹配|扫描结果)",
    r"(?:SQL注入|XSS|SSRF|CSRF|命令注入|文件上传|越权|IDOR|RCE|路径穿越|XXE|反序列化)",
    r"(?:数据流|污点|sink|source).{0,10}(?:分析|追踪)",
    r"(?:分析|review).{0,10}(?:补丁|diff|commit)",
    r"(?:waf|过滤器|bypass).{0,10}(?:绕过|方案|思路)",
    r"(?:写|编写|生成).{0,10}(?:脚本|工具|fuzzer|扫描器|爆破器)",
    r"(?:正则|regex).{0,10}(?:编写|生成|调试)",
    r"http.{0,30}(?:请求|payload|fuzz|参数)",
    # ── 通用特征（编程任务，与安全无关也走 code 层）──
    r"(?:写|编写|实现|开发|构建|封装).{0,10}(?:代码|程序|函数|接口|API|模块|组件|功能|脚本|类)",
    r"(?:修复|修一下|修好|修|解决).{0,10}(?:bug|缺陷|报错|错误|异常|问题)",
    r"(?:调试|排查|定位).{0,10}(?:代码|bug|报错|错误|异常|问题)",
    r"(?:写|编写|生成).{0,10}(?:测试|单元测试|测试用例|用例)",
    r"(?:重构|优化).{0,10}(?:代码|函数|模块|性能)",
    r"(?:SQL|查询|数据库).{0,10}(?:编写|优化|设计|调优)",
    r"(?:数据结构|算法).{0,10}(?:实现|编写|设计)",
    r"(?:部署|配置).{0,10}(?:Docker|脚本|yaml|yml|配置|CI|流水线|环境)",
    r"(?:代码|程序|工程).{0,10}(?:生成|编写|实现|补全|续写)",
]


COMPLEX_PATTERNS = [
    # 策略 / 回测
    r"策略.*(?:推导|设计|优化|评估|回测|构建)",
    r"backtest|sharpe|最大回撤|夏普|胜率|盈亏比|卡尔玛",
    r"多因子|因子.*(?:筛选|组合|加权|暴露|IC|IR)",
    r"量化.*(?:策略|模型|交易|框架|系统)",
    # 基本面深度
    r"杜邦|ROE|ROA|ROIC|毛利率|净利率|杠杆",
    r"财务.*(?:分析|建模|预测|报表|三表)",
    r"估值|DCF|贴现|FCFF|FCFE|WACC|CAPM",
    r"PE.*PB|PEG|EV/EBITDA|市净率|市盈率|市销率",
    # 技术分析深度
    r"威科夫|wyckoff|波浪|elliott|江恩|gann",
    r"吸筹|派发|拉升|出货|洗盘|试盘",
    r"主力|控盘|资金流向|北向|南向|龙虎榜",
    # 宏观经济
    r"宏观.*(?:分析|展望|预测|政策|周期)",
    r"GDP|CPI|PPI|PMI|社融|M2|LPR|MLF|逆回购",
    # 多步 / 综合推理
    r"综合.*(?:分析|判断|评估|结论|报告)",
    r"(?:首先|然后|最后|步骤).{10,}(?:首先|然后|最后)",
    r"对比.{2,}(?:股票|基金|公司|走势|基本面|技术|估值|和.{2,8})",
    # 专业身份
    r"作为.*(?:分析师|基金经理|量化研究员|交易员|首席)",
    # 组合建议
    r"资产配置|组合.*(?:优化|构建|调整|再平衡)",
    r"风险.*(?:评估|控制|敞口|对冲|VaR|压力测试)",
    # 代码生成（复杂）
    r"编写.{10,}(?:策略|回测|系统|程序|脚本)",
    r"实现.*(?:算法|模型|框架|系统)",
]


DATA_QUERY_PATTERNS = [
    # 日期 / 时间
    r"今天\s*(?:日期|星期|几号|周[一二三四五六日])",
    r"现在\s*(?:时间|几点)",
    r"当前\s*(?:时间|日期|时刻)",
    # 数学计算（含函数）
    r"^\s*[\d\s+\-*/().,%^]+\s*=\s*$",
    r"计算[：:]?\s*[\d\s+\-*/().,%^]+",
    r"\d+\s*[+\-*/%^]\s*\d+",
    r"(?:sqrt|sin|cos|tan|log|ln|abs|pow|ceil|floor|round)\s*\(",
    # 单位换算
    r"(?:换算|转换).*(?:元.*美元|美元.*元|公里.*英里|英里.*公里|千克.*磅|磅.*千克|摄氏.*华氏|华氏.*摄氏|斤.*公斤|公斤.*斤)",
    r"\d+\s*(?:元|美元|公里|英里|千克|磅|斤|公斤|厘米|英寸|摄氏度|华氏度)\s*(?:=|=|=|=|=)\s*\d+",
    # 简单格式化 / 转换
    r"大写[：:]?\s*\d+",
    r"\d+\s*(?:转|换)?\s*(?:大写|小写|罗马|二进制|十六进制|八进制)",
    # 统计 / 聚合（本地 pandas 就能算）
    r"(?:求和|平均|最大值|最小值|中位数|标准差|方差|累计|排序|去重|计数)[：:]?\s*[\d,\s]+",
    # 数据查询（实时市场数据走本地 akshare / yfinance）
    r"(?:股票|指数|基金|ETF|板块)\s*(?:行情|价格|代码|走势|涨幅|跌幅|成交量|成交额)",
    r"(?:上证|深证|创业板|科创板|沪深300|中证500|恒生|标普|纳斯达克|道指)\s*(?:指数|行情|涨跌|点数)?",
    r"(?:茅台|平安|腾讯|阿里|比亚迪|宁德|招行|五粮液)\s*(?:股价|行情|价格)",
    r"\d{6}\s*(?:行情|股价|价格|走势)",
    # 汇率
    r"(?:美元|欧元|英镑|日元|港币)\s*(?:兑|对|汇率|牌价)",
    r"汇率\s*(?:美元|欧元|英镑|日元|港币)",
    # 天气（如果有接口）
    r"(?:天气|温度|气温|湿度|空气质量)\s*(?:北京|上海|广州|深圳|杭州|成都)?",
    # 纯数字处理
    r"^\d{16,19}$",  # 可能是个卡号或ID
]


DEEPSEEK_BASE = "https://api.deepseek.com/v1"


DEEP_PATTERNS = [
    r"(?:利用链|攻击链|攻击路径|exploit chain)",  # 独立出现即攻坚（不限位置）
    r"(?:推演|构造|设计|梳理|规划).{0,10}(?:利用|攻击|打|绕过)",
    r"(?:SSRF|反序列化|XXE|RCE|命令注入|文件上传).{0,20}(?:利用|攻击链|绕过|打内网|提权|getshell)",
    r"(?:利用链|exploit chain|攻击链|攻击路径).{0,20}(?:推演|分析|设计|构造)",
    r"(?:多步|复杂).{0,10}(?:逻辑|漏洞|推理|利用)",
    r"(?:逆向|反编译|decompile|反汇编|IDA|Ghidra|符号执行)",
    r"(?:密码学|加密|解密|哈希|签名|JWT|token).{0,20}(?:分析|破解|绕过|伪造)",
    r"(?:内存|堆|栈|格式化字符串|缓冲区溢出|堆溢出|UAF|double.?free)",
    r"(?:内核|驱动|KASLR|提权|权限提升|sandbox|沙箱).{0,20}(?:绕过|分析|利用)",
    r"(?:深度|全面|系统).{0,10}(?:推理|分析|评审).{0,10}(?:漏洞|报告|利用)",
    r"(?:研判|定级|评审|复现方案).{0,10}(?:漏洞|报告|发现)",
    r"(?:审计|review).{0,10}(?:智能合约|合约|solidity|二进制|固件)",
    r"(?:威胁建模|threat model|攻击面|attack surface).{0,20}(?:分析|评估)",
    # ── 通用特征（非安全的高难度推理也走 deep 攻坚层）──
    r"(?:算法|数学).{0,10}(?:推导|证明|分析|设计|复杂度)",
    r"(?:证明|推导|求证).{0,10}(?:定理|公式|命题|猜想)",
    r"数学.{0,10}(?:问题|难题|题)",
    r"(?:架构|系统).{0,10}(?:设计|方案|权衡|选型|评审|对比)",
    r"(?:设计|方案|权衡|选型|评审).{0,10}(?:架构|系统|框架)",
    r"(?:复杂|深度).{0,10}(?:推理|分析|论证|讨论).{0,10}(?:问题|方案|课题|议题)",
    r"(?:多步|嵌套|递推).{0,10}(?:逻辑|推理|计算|推演)",
    r"(?:严谨|严格).{0,10}(?:证明|论证|推导|分析)",
]


GRUNT_PATTERNS = [
    r"(?:翻译|英译中|中译英|translate)",
    r"(?:格式化|排版|美化|整理成|转成|转换为?)(?:表格|JSON|Markdown|格式|报告)",
    r"(?:提取|抽取|解析).{0,10}(?:实体|字段|版本|参数|URL|链接|邮箱|IP)",
    r"(?:摘要|总结|概括|要点|标题化)",
    r"(?:去重|分类|归类|打标签|标签化|排序)",
    r"(?:改写|润色|措辞|措辞优化|报告模板|模板化)",
    r"(?:CVE|公告|披露).{0,10}(?:翻译|摘要|整理|总结)",
    r"(?:recon|侦察).{0,10}(?:整理|汇总|归类|去重|总结)",
    r"recon.{0,20}(?:notes?|整理|汇总)",
    r"(?:报告|report).{0,10}(?:排版|模板|格式)",
    # ── 通用特征（非安全任务也走 grunt 层）──
    r"(?:写|起草|撰写).{0,10}(?:邮件|通知|公告|文案|标语|标题|简介|新闻稿|会议纪要|演讲稿|讲稿)",
    r"(?:校对|纠错|简化|扩写|缩写).{0,10}(?:文本|文字|文章|内容|段落|句子)",
    r"(?:起名|命名|取名)",
    r"(?:生成|制作).{0,10}(?:表格|清单|列表|目录|大纲)",
    r"(?:把|将).{0,10}(?:内容|文本|笔记|资料|信息).{0,10}(?:整理|汇总|结构化|格式化|列成)",
    r"(?:朗读稿|讲稿|纪要)",
]


MODEL_COSTS = {
    "deepseek-v4-flash": {
        "in": 2,
        "out": 8,
        "cache_hit": 0.04,
        "emoji": "⚡",
        "label": "V4 Flash",
        "note": "官方高峰价 ¥2/¥8，缓存命中 ¥0.04（闲时×0.5；退役别名 deepseek-v4-flash 同价）",
    },
    "deepseek-v4-pro": {
        "in": 9,
        "out": 27,
        "cache_hit": 0.30,
        "emoji": "🧠",
        "label": "V4 Pro",
        "note": "官方高峰价 ¥9/¥27，缓存命中 ¥0.30（闲时×0.5）",
    },
    "deepseek-r1": {
        "in": 9,
        "out": 27,
        "cache_hit": 0.30,
        "emoji": "🔴",
        "label": "R1→V4 Pro",
        "note": "R1 已下线，深度推理/极限推理自动落到 V4 Pro（成本按 V4 Pro 计 ⇒ 取 Pro 高峰价）",
    },
}


MODEL_ID_MAP = {
    "deepseek-v4-pro": "deepseek-v4-pro",
    "deepseek-v4-flash": "deepseek-v4-flash",
    "deepseek-r1": "deepseek-v4-pro",
}


PRO_SIGNALS = [
    (r"[一-鿿]{800,}", 2),  # 中文 >800字
    (r"[a-zA-Z]{600,}", 1),  # 英文 >600字符
    (r"(?:报告|研报|分析[报告]|论文|白皮书)", 1),
    (r"请.*(?:详细|深入|全面|系统).{0,10}(?:分析|阐述|解释|说明)", 1),
]


_stats = {
    "total_queries": 0,
    "routes": {"simple": 0, "complex": 0, "chan_theory": 0, "data_query": 0},
    "total_cost_yuan": 0.0,
    "prompt_cache_hit_tokens": 0,  # DeepSeek 前缀缓存命中 tokens（免费羊毛）
    "prompt_cache_miss_tokens": 0,  # 前缀缓存未命中 tokens
    "cache_saved_yuan": 0.0,  # 缓存命中累计省钱金额 (DSH 借鉴)
    "last_query": None,
}


def effort_to_model(effort: str = "high") -> dict:
    """effort → (模型, max_tokens) 推荐。非法 effort 回退 high。

    接线 (2026-10-12, 借鉴 Cursor maxMode 档位抽象): 旧 effort 5 名
    (low/medium/high/xhigh/max) 走 EFFORT_* 原表，行为零变化 (max=32768
    不被 tier reasoning=16384 覆盖)；其余输入 (fast/standard/deep/reasoning/
    maxMode/quick/r1/垃圾值) 经 tier_aliases.resolve() 归一到档位。
    """
    effort = (effort or "high").lower().strip()
    if effort in EFFORT_MODEL_MAP:
        # legacy effort: 原路径，逐字不变
        model = EFFORT_MODEL_MAP[effort]
        costs = MODEL_COSTS[model]
        return {
            "effort": effort,
            "model": model,
            "model_id": MODEL_ID_MAP.get(model, model),
            "max_tokens": EFFORT_MAX_TOKENS[effort],
            "label": costs["label"],
            "emoji": costs["emoji"],
            "cost_in": costs["in"],
            "cost_out": costs["out"],
            "note": EFFORT_LABELS[effort],
        }
    # 新档位别名 → tier_aliases (同目录平级模块, 与 cache_prewarm 同惯例)
    res = tier_aliases.resolve(effort)
    model = res.model
    costs = MODEL_COSTS[model]
    return {
        "effort": res.tier,
        "model": model,
        "model_id": MODEL_ID_MAP.get(model, model),
        "max_tokens": res.max_tokens,
        "label": costs["label"],
        "emoji": costs["emoji"],
        "cost_in": costs["in"],
        "cost_out": costs["out"],
        "note": res.label,
    }


mcp = FastMCP("router-mcp")


EFFORT_LABELS = {
    "low": "⚡ 快速（Flash）",
    "medium": "⚡ 标准（Flash）",
    "high": "🧠 深度（Pro）",
    "xhigh": "🔴 推理（R1）",
    "max": "🔴 极限推理（R1）",
}


EFFORT_MAX_TOKENS = {
    "low": 2048,
    "medium": 4096,
    "high": 8192,
    "xhigh": 16384,
    "max": 32768,
}


EFFORT_MODEL_MAP = {
    "low": "deepseek-v4-flash",
    "medium": "deepseek-v4-flash",
    "high": "deepseek-v4-pro",
    "xhigh": "deepseek-r1",
    "max": "deepseek-r1",
}
