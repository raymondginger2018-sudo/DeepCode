# -*- coding: utf-8 -*-
"""compact_governance 回归: _run_provider_chat 在已运行事件循环内不得抛 RuntimeError。

背景 (2026-10-30 审计): 旧实现先 asyncio.run, 捕 RuntimeError 后改用
get_event_loop().run_until_complete — 调用方已在事件循环中 (AgentSession
内部) 时两者都会抛 "Cannot run the event loop while another loop is
running", 再被 structured_summarize 的 except Exception 吞掉 → 压缩摘要
静默丢失。修复: 检测到运行中 loop 时桥接到 worker 线程的新 loop 执行。
"""

from __future__ import annotations

import asyncio
import json

import pytest

from core.compaction.governance import _run_provider_chat, structured_summarize

_STRUCTURED = json.dumps(
    {
        "summary": "压缩完成",
        "facts": ["fact-1"],
        "decisions": [],
        "files": [],
        "tasks": [],
    },
    ensure_ascii=False,
)


class _FakeResponse:
    def __init__(self, content: str) -> None:
        self.content = content


class _FakeProvider:
    """最小 provider 桩: 记录 kwargs, 返回固定 content。"""

    def __init__(self, content: str = _STRUCTURED) -> None:
        self.content = content
        self.seen_kwargs: dict = {}

    async def chat_with_retry(self, **kwargs):
        self.seen_kwargs = kwargs
        return _FakeResponse(self.content)


def test_run_provider_chat_no_running_loop():
    """无运行中事件循环 — 走 asyncio.run 主路径 (行为不变)。"""
    provider = _FakeProvider()
    resp = _run_provider_chat(provider, {"messages": []}, asyncio)
    assert resp.content == _STRUCTURED


@pytest.mark.asyncio
async def test_run_provider_chat_inside_running_loop():
    """调用方已在事件循环内 — 桥接到 worker 线程, 不得抛 RuntimeError。"""
    provider = _FakeProvider()
    # 直接在 async 测试体内同步调用, 复现 AgentSession 内部的调用形态
    resp = _run_provider_chat(provider, {"messages": [], "model": "m"}, asyncio)
    assert resp.content == _STRUCTURED
    assert provider.seen_kwargs["model"] == "m"


@pytest.mark.asyncio
async def test_structured_summarize_inside_running_loop():
    """端到端: 事件循环内结构化摘要返回解析结果, 而非静默降级为空。"""
    provider = _FakeProvider()
    result = structured_summarize(provider, "deepseek-chat", "测试文本")
    assert result["summary"] == "压缩完成"
    assert result["facts"] == ["fact-1"]


@pytest.mark.asyncio
async def test_structured_summarize_inside_loop_bad_json_degrades():
    """循环内解析失败仍按旧契约降级 (不回归降级语义)。"""
    provider = _FakeProvider(content="not-json")
    result = structured_summarize(provider, "deepseek-chat", "测试文本")
    assert result["summary"] == "not-json"
    assert result["facts"] == []
