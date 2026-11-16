"""T1/T2 acceptance: verifier (预测,观察) 对版本归属账本 (RSI-Anything arXiv:2606.10051).

T1 (:144): verifier_select 裁决后落盘 predict 记录 (版本=CLI/模型配置指纹,
非 JEPA 权重版本), verifier_observe 事后回填 observed; 覆盖率必然是部分的,
每条记录与响应都带 selection_bias 自报偏差 (:162)。

T2 (:146-161): assess_reliability 三态 —— reliable / unreliable /
insufficient; insufficient **不触发**适配 (小样本反例)。

全离线: 打桩 _get_verifier, 账本/审计全部落在 tmp_path, 不碰真实缓存。

Run:  python -m pytest tests/test_verifier_pair_ledger.py -q
"""

import asyncio
import json
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "core" / "mcp_servers"))

import verifier_mcp_server as vms


class _FakeResult:
    def __init__(self, scores, index=0, ranking=None):
        self.scores = scores
        self.index = index
        self.ranking = ranking if ranking is not None else list(range(len(scores)))


class _FakeLv:
    def __init__(self, select_scores=None, index=0):
        self._select_scores = select_scores or []
        self._index = index

    def select(self, **kw):
        return _FakeResult(self._select_scores, index=self._index)

    @staticmethod
    def token_usage():
        return {"fake": 1}


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    """账本与审计事件都重定向到 tmp_path, 测试互不污染。"""
    path = tmp_path / "verifier_pairs.jsonl"
    monkeypatch.setenv("VERIFIER_PAIR_LEDGER", str(path))
    monkeypatch.setenv("DEEPCODE_SESSION_ID", "test-session")
    # 阈值显式化, 防宿主机环境变量渗入
    for var in (
        "VERIFIER_RELIABILITY_MIN_OBSERVED",
        "VERIFIER_RELIABILITY_MIN_COVERAGE",
        "VERIFIER_RELIABILITY_HIT_RATE",
        "VERIFIER_RELIABILITY_WINDOW",
        "VERIFIER_RELIABILITY_PASSK_K",
    ):
        monkeypatch.delenv(var, raising=False)
    return path


def _patch(fake):
    orig = vms._get_verifier
    vms._get_verifier = lambda: fake
    return orig


def _select(scores, index=0):
    orig = _patch(_FakeLv(select_scores=scores, index=index))
    try:
        return json.loads(
            asyncio.run(
                vms.verifier_select(
                    problem="p", candidates='["a", "b", "c"]', n_evaluations=1
                )
            )
        )
    finally:
        vms._get_verifier = orig


# ── T1: 预测落盘 + 观察回填 + 版本字段非空 ─────────────────────


def test_predict_persisted_with_version_fields(ledger):
    out = _select([0.30, 0.90, 0.20], index=1)

    assert out["ledger"]["ok"] is True, out
    assert out["record_id"], out
    assert out["model_version"], "model_version (CLI/模型配置指纹) 必须非空"

    lines = ledger.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    rec = json.loads(lines[0])
    assert rec["kind"] == "predict"
    assert rec["record_id"] == out["record_id"]
    assert rec["model_version"] == out["model_version"]
    assert rec["predicted_index"] == 1
    assert rec["observed"] is None
    assert rec["session_id"] == "test-session"
    assert rec["selection_bias"], "自报偏差必须随行 (:162)"
    for field in ("ts", "candidates_digest", "margin", "unverified"):
        assert field in rec, field


def test_observe_backfills_and_reports_coverage(ledger):
    out = _select([0.30, 0.90, 0.20], index=1)
    rid = out["record_id"]

    res = json.loads(asyncio.run(vms.verifier_observe(record_id=rid, observed_index=1)))
    assert res["ok"] is True
    assert res["dedup"] is False
    assert res["n_predict"] == 1
    assert res["n_observed"] == 1
    assert res["coverage"] == 1.0
    assert res["selection_bias"], "coverage 必须与自报偏差一起返回"

    joined = vms._joined_pairs()
    assert len(joined) == 1
    assert joined[0]["observed"] is True
    assert joined[0]["observed_index"] == 1

    # 幂等: 重复回填不覆盖首值, 不产生第二条 observe
    res2 = json.loads(
        asyncio.run(vms.verifier_observe(record_id=rid, observed_index=2))
    )
    assert res2["ok"] is True and res2["dedup"] is True
    assert res2["observed_index"] == 1
    observes = [
        r
        for r in vms._load_pair_records()
        if r.get("kind") == "observe" and r.get("record_id") == rid
    ]
    assert len(observes) == 1


def test_observe_unknown_record_id(ledger):
    res = json.loads(
        asyncio.run(vms.verifier_observe(record_id="nope", observed_index=0))
    )
    assert res["ok"] is False
    assert "nope" in res["error"]


def test_audit_event_emitted_alongside_predict(ledger):
    """tool_call_audit 接线: select 成功须落 ToolCallEvent (同目录分片)."""
    _select([0.30, 0.90, 0.20], index=1)

    events = sorted(ledger.parent.glob("tool_call_events.*.jsonl"))
    assert events, "select 调用必须产生审计事件文件"
    rows = [
        json.loads(line)
        for f in events
        for line in f.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    mine = [r for r in rows if r.get("tool_name") == "verifier.select"]
    assert mine, rows
    assert mine[-1]["result_code"] == "ok"
    assert mine[-1]["session_id"] == "test-session"


# ── T2: 三态可靠性 (含 insufficient 不触发反例) ─────────────────


def _write_pairs(path, n_predict, hits, total_observed, version="vA"):
    """构造账本: 前 total_observed 条有回填, 其中前 hits 条命中。"""
    rows = []
    for i in range(n_predict):
        predicted = 1 if i < hits else 0
        rec = {
            "schema": 1,
            "kind": "predict",
            "record_id": f"r{i:03d}",
            "ts": f"2026-10-12T00:{i:02d}:00",
            "model_version": version,
            "n_candidates": 3,
            "predicted_index": predicted,
            "scores": [0.1, 0.8, 0.1] if predicted == 1 else [0.8, 0.1, 0.1],
            "margin": 0.7,
            "unverified": False,
            "observed": None,
        }
        rows.append(rec)
        if i < total_observed:
            # 命中 (i < hits) ⇒ observed == predicted; 否则记一个不同下标
            observed = predicted if i < hits else (predicted + 1) % 3
            rows.append(
                {
                    "schema": 1,
                    "kind": "observe",
                    "record_id": f"r{i:03d}",
                    "ts": f"2026-10-12T01:{i:02d}:00",
                    "observed_index": observed,
                    "source": "manual",
                }
            )
    path.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
        encoding="utf-8",
    )


def test_reliability_reliable(ledger):
    _write_pairs(ledger, n_predict=10, hits=8, total_observed=10)
    res = json.loads(asyncio.run(vms.verifier_reliability()))
    assert res["state"] == "reliable", res
    assert res["trigger_adapt"] is False
    assert res["hit_rate"] == 0.8
    assert res["coverage"] == 1.0
    assert res["model_version"] == "vA"
    assert res["selection_bias"]


def test_reliability_unreliable_triggers(ledger):
    _write_pairs(ledger, n_predict=10, hits=2, total_observed=10)
    res = json.loads(asyncio.run(vms.verifier_reliability()))
    assert res["state"] == "unreliable", res
    assert res["trigger_adapt"] is True
    assert res["hit_rate"] == 0.2


def test_reliability_insufficient_never_triggers(ledger):
    """反例: 观测数不足 (2 < 默认 10) 即使命中率高也不得判 unreliable/可靠。"""
    _write_pairs(ledger, n_predict=2, hits=2, total_observed=2)
    res = json.loads(asyncio.run(vms.verifier_reliability()))
    assert res["state"] == "insufficient", res
    assert res["trigger_adapt"] is False


# ── T2b: pass^k (Anthropic evals 2026-01, 辅报不参与三态) ────────


def _write_grouped_pairs(path, groups, version="vA"):
    """按 problem_digest 分组构造账本: groups = [(digest, hits, n_obs), ...]。"""
    rows = []
    idx = 0
    for digest, hits, n_obs in groups:
        for i in range(n_obs):
            predicted = 1 if i < hits else 0
            rows.append(
                {
                    "schema": 1,
                    "kind": "predict",
                    "record_id": f"g{idx:03d}",
                    "ts": f"2026-10-12T00:{idx:02d}:00",
                    "model_version": version,
                    "problem_digest": digest,
                    "n_candidates": 3,
                    "predicted_index": predicted,
                    "scores": [0.1, 0.8, 0.1] if predicted == 1 else [0.8, 0.1, 0.1],
                    "margin": 0.7,
                    "unverified": False,
                    "observed": None,
                }
            )
            observed = predicted if i < hits else (predicted + 1) % 3
            rows.append(
                {
                    "schema": 1,
                    "kind": "observe",
                    "record_id": f"g{idx:03d}",
                    "ts": f"2026-10-12T01:{idx:02d}:00",
                    "observed_index": observed,
                    "source": "manual",
                }
            )
            idx += 1
    path.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
        encoding="utf-8",
    )


def test_reliability_passk_all_hit(ledger):
    """pass^k: 4 个任务组 × 3 观测全中 ⇒ pass_k=1.0; 三态仍由 hit_rate 主判。"""
    _write_grouped_pairs(
        ledger, [("pA", 3, 3), ("pB", 3, 3), ("pC", 3, 3), ("pD", 3, 3)]
    )
    res = json.loads(asyncio.run(vms.verifier_reliability()))
    assert res["pass_k"] == 1.0, res
    assert res["pass_k_groups"] == 4
    assert res["pass_k_k"] == 3
    assert res["state"] == "reliable"  # 12 观测全中
    assert res["trigger_adapt"] is False


def test_reliability_passk_mixed(ledger):
    """混合: 一组全中 + 一组有失手 ⇒ pass_k=0.5 (任务级全中率, 严于逐条 hit_rate)。"""
    _write_grouped_pairs(ledger, [("pA", 3, 3), ("pB", 2, 3)])
    res = json.loads(asyncio.run(vms.verifier_reliability()))
    assert res["pass_k"] == 0.5, res
    assert res["pass_k_groups"] == 2


def test_reliability_passk_no_eligible_group_reports_none(ledger):
    """反例: 所有任务组观测 < k ⇒ pass_k=None (证据不足**不报 0**), 即便 hit_rate=1.0。"""
    _write_grouped_pairs(ledger, [(f"p{i}", 1, 1) for i in range(10)])
    res = json.loads(asyncio.run(vms.verifier_reliability()))
    assert res["pass_k"] is None, res
    assert res["pass_k_groups"] == 0
    assert res["hit_rate"] == 1.0  # 高命中率不得掩盖 pass^k 证据缺失
    assert res["state"] == "reliable"


def test_reliability_low_coverage_insufficient(ledger):
    """反例: 覆盖率 1/10 < 0.5 ⇒ insufficient, 哪怕已有观测全命中。"""
    _write_pairs(ledger, n_predict=10, hits=1, total_observed=1)
    res = json.loads(asyncio.run(vms.verifier_reliability()))
    assert res["state"] == "insufficient", res
    assert res["trigger_adapt"] is False
    assert res["coverage"] == 0.1


def test_reliability_version_scoped(ledger):
    """版本归属: 旧版本命中率 100%, 新版本未观测 ⇒ 新版本 insufficient。"""
    _write_pairs(ledger, n_predict=10, hits=10, total_observed=10, version="vOld")
    # 追加 vNew 的 predict (无观测)
    rows = [
        json.loads(line)
        for line in ledger.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    for i in range(5):
        rows.append(
            {
                "schema": 1,
                "kind": "predict",
                "record_id": f"n{i:03d}",
                "ts": f"2026-10-12T02:{i:02d}:00",
                "model_version": "vNew",
                "n_candidates": 3,
                "predicted_index": 1,
                "scores": [0.1, 0.8, 0.1],
                "margin": 0.7,
                "unverified": False,
                "observed": None,
            }
        )
    ledger.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
        encoding="utf-8",
    )

    res = json.loads(asyncio.run(vms.verifier_reliability()))
    assert res["model_version"] == "vNew", "默认取最新版本"
    assert res["state"] == "insufficient", res
    assert res["trigger_adapt"] is False

    res_old = json.loads(asyncio.run(vms.verifier_reliability(model_version="vOld")))
    assert res_old["state"] == "reliable", res_old
    assert res_old["trigger_adapt"] is False


def test_ledger_failure_does_not_break_select(tmp_path, monkeypatch):
    """落盘失败 (路径是目录) 不得阻断裁决主流程 — 状态在响应里可见。"""
    blocker = tmp_path / "as_dir"
    blocker.mkdir()
    monkeypatch.setenv("VERIFIER_PAIR_LEDGER", str(blocker))  # 作为文件打开必失败

    out = _select([0.30, 0.90, 0.20], index=1)
    assert out["best_index"] == 1, "裁决不受账本写入失败影响"
    assert out["ledger"]["ok"] is False
    assert out["ledger"]["error"]


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
