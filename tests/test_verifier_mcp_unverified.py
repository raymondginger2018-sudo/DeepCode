# -*- coding: utf-8 -*-
"""C1 acceptance: verifier-mcp 必须区分「证据不足」与「明确裁决」 (RSIAgent UNVERIFIED).

来源: arXiv:2609.15364 §4.6 — 验证未决 (evidence insufficient) 若被静默转写成
PASS/FAIL 结论, 后续经验/提案会建立在未定夺的证据上。

契约:
  * verifier_select  返回 margin / unverified / unverified_reason
  * verifier_compare 返回 margin / unverified / unverified_reason
  * 分差 < _UNVERIFIED_MARGIN (规则代理, 默认 0.05) ⇒ unverified=True
  * 分差 >= 阈值      ⇒ unverified=False
  * 调用方约定 (paper-radar SKILL.md): unverified ⇒ 不写经验、不提提案

全离线: 打桩 _get_verifier, 不调 llm_verifier / 不联网 / 不要 API key。

Run:  python -m pytest tests/test_verifier_mcp_unverified.py -q
"""

import asyncio
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "core" / "mcp_servers"))

import verifier_mcp_server as vms  # noqa: E402


class _FakeResult:
    def __init__(self, scores, index=0, ranking=None):
        self.scores = scores
        self.index = index
        self.ranking = ranking if ranking is not None else list(range(len(scores)))


class _FakeLv:
    """打桩 llm_verifier: select 返回可控 scores, compare 返回可控 rewards。"""

    def __init__(self, select_scores=None, rewards=(0.0, 0.0)):
        self._select_scores = select_scores or []
        self._rewards = rewards

    def select(self, **kw):
        return _FakeResult(self._select_scores)

    def compare(self, **kw):
        return tuple(self._rewards)

    @staticmethod
    def token_usage():
        return {"fake": 1}


def _patch(fake):
    orig = vms._get_verifier
    vms._get_verifier = lambda: fake
    return orig


def test_decide_unverified_boundary():
    assert vms._decide_unverified(0.0)[0] is True
    assert vms._decide_unverified(0.049)[0] is True
    assert vms._decide_unverified(0.05)[0] is False  # 阈值本身: 仍是明确裁决
    assert vms._decide_unverified(0.30)[0] is False
    ok, reason = vms._decide_unverified(0.01)
    assert ok and "margin" in reason  # 原因必须可读, 不是裸 True


def test_select_insufficient_evidence_marked_unverified():
    """验收案例: top1=0.512 vs top2=0.508 (证据不足) ⇒ unverified=True."""
    orig = _patch(_FakeLv(select_scores=[0.508, 0.512, 0.4]))
    try:
        out = json.loads(
            asyncio.run(
                vms.verifier_select(
                    problem="p", candidates='["a", "b", "c"]', n_evaluations=1
                )
            )
        )
    finally:
        vms._get_verifier = orig
    assert out.get("unverified") is True, out
    assert out["margin"] < vms._UNVERIFIED_MARGIN
    assert "margin" in out.get("unverified_reason", "")


def test_select_decisive_evidence_not_flagged():
    orig = _patch(_FakeLv(select_scores=[0.30, 0.90]))
    try:
        out = json.loads(
            asyncio.run(
                vms.verifier_select(
                    problem="p", candidates='["a", "b"]', n_evaluations=1
                )
            )
        )
    finally:
        vms._get_verifier = orig
    assert out.get("unverified") is False, out
    assert out["margin"] >= vms._UNVERIFIED_MARGIN


def test_compare_tie_marked_unverified():
    """验收案例: reward 完全打平 ⇒ unverified=True (winner=tie 只是暂定)."""
    orig = _patch(_FakeLv(rewards=(0.6000, 0.6001)))
    try:
        out = json.loads(
            asyncio.run(vms.verifier_compare(problem="p", trace_a="a", trace_b="b"))
        )
    finally:
        vms._get_verifier = orig
    assert out.get("unverified") is True, out
    assert out["margin"] < vms._UNVERIFIED_MARGIN


def test_compare_clear_winner_not_flagged():
    orig = _patch(_FakeLv(rewards=(0.9, 0.2)))
    try:
        out = json.loads(
            asyncio.run(vms.verifier_compare(problem="p", trace_a="a", trace_b="b"))
        )
    finally:
        vms._get_verifier = orig
    assert out.get("unverified") is False, out
    assert out.get("winner") == "A"


def test_threshold_env_override():
    """阈值必须可标定 (环境变量), 且默认是 0.05 (规则代理, 非黑箱)."""
    assert vms._UNVERIFIED_MARGIN > 0
    # 默认值来自 VERIFIER_UNVERIFIED_MARGIN; 未设环境变量时应为 0.05
    import os

    if not os.environ.get("VERIFIER_UNVERIFIED_MARGIN"):
        assert vms._UNVERIFIED_MARGIN == 0.05


if __name__ == "__main__":
    import pytest

    sys.exit(pytest.main([__file__, "-q"]))
