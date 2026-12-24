# -*- coding: utf-8 -*-
"""P0-A acceptance: verifier unverified ⇒ scope_note 必填 (openai/math 转化).

来源: openai/math 逐篇 lean/docs/*.md scope note —— Lean 只保证「被形式化的
那条陈述」, 不保证正文主张; ComparatorChallenges 自列 5 个只验证 supporting
results 的配置。对应到 verifier: 裁决只评估 criteria 覆盖的部分, unverified
(证据不足) 时必须把「覆盖什么 / 不覆盖什么」显式写进 scope_note 并进台账,
防调用方把暂定裁决外推成整体正确性结论。

契约:
  * unverified=True  + 空 scope_note ⇒ 结构化 error, 不静默放行, 不落台账
  * unverified=True  + 有 scope_note ⇒ 通过, scope_note 进 predict 台账行 + 响应
  * unverified=False + 空 scope_note ⇒ 通过 (向后兼容老调用方)
  * scope_note 超长 ⇒ 截断到 _SCOPE_NOTE_MAX
  * select/compare 两工具行为一致

全离线: 打桩 _get_verifier, 台账落 tmp_path, 不联网。

Run:  py -3 -m pytest tests/test_verifier_scope_note.py -q
"""

import asyncio
import json
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "core" / "mcp_servers"))

import verifier_mcp_server as vms  # noqa: E402


class _FakeResult:
    def __init__(self, scores, index=0, ranking=None):
        self.scores = scores
        self.index = index
        self.ranking = ranking if ranking is not None else list(range(len(scores)))


class _FakeLv:
    def __init__(self, select_scores=None, index=0, rewards=(0.0, 0.0)):
        self._select_scores = select_scores or []
        self._index = index
        self._rewards = rewards

    def select(self, **kw):
        return _FakeResult(self._select_scores, index=self._index)

    def compare(self, **kw):
        return tuple(self._rewards)

    @staticmethod
    def token_usage():
        return {"fake": 1}


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    path = tmp_path / "verifier_pairs.jsonl"
    monkeypatch.setenv("VERIFIER_PAIR_LEDGER", str(path))
    monkeypatch.setenv("DEEPCODE_SESSION_ID", "scope-test")
    return path


def _patch(fake):
    orig = vms._get_verifier
    vms._get_verifier = lambda: fake
    return orig


def _run_select(**kw):
    kw.setdefault("problem", "p")
    kw.setdefault("candidates", '["a", "b"]')
    kw.setdefault("n_evaluations", 1)
    return json.loads(asyncio.run(vms.verifier_select(**kw)))


def _run_compare(**kw):
    kw.setdefault("problem", "p")
    kw.setdefault("trace_a", "a")
    kw.setdefault("trace_b", "b")
    return json.loads(asyncio.run(vms.verifier_compare(**kw)))


def _ledger_rows(ledger):
    if not ledger.exists():
        return []
    return [
        json.loads(line)
        for line in ledger.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


# ── 校验助手 ───────────────────────────────────────────────────


def test_check_scope_note_helper():
    assert vms._check_scope_note("", True) is not None  # unverified 缺 note ⇒ 报错
    assert vms._check_scope_note("   ", True) is not None  # 全空白同缺失
    assert vms._check_scope_note("covers X; not Y", True) is None
    assert vms._check_scope_note("", False) is None  # 明确裁决时可选
    # 超长截断
    long = "x" * (vms._SCOPE_NOTE_MAX + 500)
    assert len(long[: vms._SCOPE_NOTE_MAX]) == vms._SCOPE_NOTE_MAX


# ── select ─────────────────────────────────────────────────────


def test_select_unverified_missing_scope_note_errors(ledger):
    """证据不足 + 无 scope_note ⇒ 结构化 error, 且不落台账。"""
    orig = _patch(_FakeLv(select_scores=[0.508, 0.512]))
    try:
        out = _run_select()
    finally:
        vms._get_verifier = orig
    assert out.get("error"), out
    assert out["unverified"] is True
    assert "scope_note" in out["error"]
    assert "ledger" not in out, "错误分支不该产生 predict 记录"
    assert _ledger_rows(ledger) == [], "unverified 缺 scope_note 不得落台账"


def test_select_unverified_with_scope_note_passes(ledger):
    orig = _patch(_FakeLv(select_scores=[0.508, 0.512]))
    try:
        out = _run_select(
            scope_note="covers: score tie-break only; NOT: end-to-end task success"
        )
    finally:
        vms._get_verifier = orig
    assert out.get("error") is None, out
    assert out["unverified"] is True
    assert "tie-break" in out["scope_note"]
    rows = _ledger_rows(ledger)
    assert len(rows) == 1
    assert rows[0]["scope_note"] == out["scope_note"]
    assert rows[0]["unverified"] is True


def test_select_verified_without_scope_note_backward_compat(ledger):
    """明确裁决时 scope_note 可选 — 保护老调用方 (不破 23 项回归)。"""
    orig = _patch(_FakeLv(select_scores=[0.30, 0.90]))
    try:
        out = _run_select()
    finally:
        vms._get_verifier = orig
    assert out.get("error") is None, out
    assert out["unverified"] is False
    assert out["scope_note"] == ""
    rows = _ledger_rows(ledger)
    assert len(rows) == 1 and rows[0]["scope_note"] == ""


# ── compare ────────────────────────────────────────────────────


def test_compare_unverified_missing_scope_note_errors(ledger):
    orig = _patch(_FakeLv(rewards=(0.6000, 0.6001)))
    try:
        out = _run_compare()
    finally:
        vms._get_verifier = orig
    assert out.get("error"), out
    assert out["unverified"] is True
    assert "scope_note" in out["error"]


def test_compare_unverified_with_scope_note_passes(ledger):
    orig = _patch(_FakeLv(rewards=(0.6000, 0.6001)))
    try:
        out = _run_compare(scope_note="covers: pairwise correctness; NOT: performance")
    finally:
        vms._get_verifier = orig
    assert out.get("error") is None, out
    assert out["unverified"] is True
    assert "pairwise" in out["scope_note"]


def test_compare_verified_without_scope_note_backward_compat(ledger):
    orig = _patch(_FakeLv(rewards=(0.9, 0.2)))
    try:
        out = _run_compare()
    finally:
        vms._get_verifier = orig
    assert out.get("error") is None, out
    assert out["unverified"] is False
    assert out["scope_note"] == ""


# ── 截断 ───────────────────────────────────────────────────────


def test_scope_note_truncated_in_ledger(ledger):
    orig = _patch(_FakeLv(select_scores=[0.508, 0.512]))
    try:
        out = _run_select(scope_note="y" * (vms._SCOPE_NOTE_MAX + 1000))
    finally:
        vms._get_verifier = orig
    assert len(out["scope_note"]) == vms._SCOPE_NOTE_MAX
    rows = _ledger_rows(ledger)
    assert len(rows[0]["scope_note"]) == vms._SCOPE_NOTE_MAX


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
