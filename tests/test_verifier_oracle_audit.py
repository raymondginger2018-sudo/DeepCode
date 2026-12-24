# -*- coding: utf-8 -*-
"""#3 Oracle-Audit acceptance (arXiv:2610.16067 转化 2026-11-04).

论文 (§3.2 + Table 3): 五项 state-invariant + 三项 known-answer control,
七类注入缺陷逐类检出 (54/57 可分离组合), 修复后零误报; 论文命名盲点 ——
检查前置条件被缺陷破坏时记 N/A, N/A 永不当 pass。

契约:
  * probes 模式: Table 3 报警矩阵逐类可检出; 缺项/N/A 永不当 pass;
    未知 check id / 状态 → 结构化 error
  * ledger 模式: INV-1..5 台账状态卫生; 坏行/部分写 → INV-4 fail;
    孤儿 observe / observed_index 越界 / predict.observed 被改写 → INV-5;
    重复 record_id 载荷不一致 → INV-1; 单指纹无对照 → INV-3 insufficient
    (缺席从不当 pass); 空账本 → unresolved
  * controls 模式: 注入假 select_fn —— 全对 pass / 选错 fail /
    抛异常 unresolved (基础设施错误不归因 oracle)
  * 工具层: 三模式 + 未知 mode → 结构化 error; 全离线打桩, 不联网

全离线: 纯函数直调 + 打桩 _get_verifier, 台账落 tmp_path。

Run:  py -3 -m pytest tests/test_verifier_oracle_audit.py -q
"""

import asyncio
import json
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "core" / "mcp_servers"))

from deepcode_security.mcp_servers import oracle_audit as oa  # noqa: E402
import verifier_mcp_server as vms  # noqa: E402


# ── fixtures ─────────────────────────────────────────────────────


def _predict(
    rid,
    *,
    idx=0,
    n=2,
    session="s1",
    model_version="mv1",
    problem_digest="p1",
    candidates_digest="c1",
    observed=None,
    **extra,
):
    ranking = list(range(n))
    scores = [0.2] * n
    if 0 <= idx < n:
        scores[idx] = 0.9
        if idx:
            ranking[idx], ranking[0] = ranking[0], ranking[idx]
    # idx 越界时故意留 ranking/scores 形状合法 —— 只让 INV-2 的
    # predicted_index 越界判罚, 不让 fixture 自己先炸
    rec = {
        "schema": 1,
        "kind": "predict",
        "record_id": rid,
        "ts": "2026-11-04T00:00:00",
        "session_id": session,
        "model": "deepseek-v4-flash",
        "model_version": model_version,
        "problem_digest": problem_digest,
        "candidates_digest": candidates_digest,
        "n_candidates": n,
        "predicted_index": idx,
        "ranking": ranking,
        "scores": scores,
        "margin": 0.7,
        "unverified": False,
        "scope_note": "",
        "observed": observed,
        "selection_bias": "self-selected observations",
    }
    rec.update(extra)
    return rec


def _observe(rid, *, idx=0, session="s1", **extra):
    rec = {
        "schema": 1,
        "kind": "observe",
        "record_id": rid,
        "ts": "2026-11-04T01:00:00",
        "session_id": session,
        "observed_index": idx,
        "source": "manual",
        "note": "",
    }
    rec.update(extra)
    return rec


def _line(obj):
    return json.dumps(obj, ensure_ascii=False)


def _clean_lines():
    """两条同指纹同裁决的 predict + 一条 attach 的 observe → 五项全 pass。"""
    return [
        _line(_predict("aaaa")),
        _line(_predict("bbbb")),
        _line(_observe("aaaa", idx=0)),
    ]


def _all_pass_probes():
    return {check: "pass" for check in oa.ORACLE_CHECKS}


# ── probes 模式: Table 3 检测矩阵 ────────────────────────────────


def test_probes_all_pass():
    result = oa.audit_oracle_probes(_all_pass_probes())
    assert result["overall"] == "pass"
    assert result["detected_classes"] == []
    assert set(result["not_detected_classes"]) == set(oa.ORACLE_DEFECT_CLASSES)


@pytest.mark.parametrize("class_name", list(oa.ORACLE_DEFECT_CLASSES))
def test_probes_detect_each_defect_class(class_name):
    probes = _all_pass_probes()
    first_alarm = oa.ORACLE_DEFECT_CLASSES[class_name][0]
    probes[first_alarm] = "fail"
    result = oa.audit_oracle_probes(probes)
    assert class_name in result["detected_classes"]
    assert result["overall"] == "defect_detected"


def test_probes_missing_check_is_unresolved_not_pass():
    probes = _all_pass_probes()
    del probes["CTL-3"]
    result = oa.audit_oracle_probes(probes)
    assert result["overall"] == "unresolved"
    assert result["checks"]["CTL-3"]["status"] == "unresolved"
    assert result["detected_classes"] == []
    assert "strict output match" in result["unresolved_classes"]


def test_probes_na_never_passes_exception_leak_blind_spot():
    # 论文 3 个 miss 的成因: 吞异常变体让 INV-4 记 N/a, 其余检查全绿
    probes = _all_pass_probes()
    probes["INV-4"] = "n/a"
    result = oa.audit_oracle_probes(probes)
    assert result["overall"] == "unresolved"  # 绝不折算成 pass
    assert "exception leak" in result["unresolved_classes"]
    assert result["detected_classes"] == []
    assert any("NEVER count as pass" in note for note in result["notes"])


def test_probes_unknown_check_errors():
    result = oa.audit_oracle_probes({"INV-9": "pass"})
    assert "error" in result and "unknown check" in result["error"]


def test_probes_invalid_status_errors():
    result = oa.audit_oracle_probes({"INV-1": "maybe"})
    assert "error" in result and "invalid status" in result["error"]


def test_probes_non_object_errors():
    assert "error" in oa.audit_oracle_probes(["INV-1"])
    assert "error" in oa.audit_oracle_probes(None)


def test_constants_match_paper_table3():
    assert set(oa.ORACLE_CHECKS) == {
        "INV-1",
        "INV-2",
        "INV-3",
        "INV-4",
        "INV-5",
        "CTL-1",
        "CTL-2",
        "CTL-3",
    }
    assert oa.ORACLE_NECESSARY_CHECKS == ("INV-3", "CTL-1", "INV-4", "CTL-3")
    assert set(oa.ORACLE_DEFECT_CLASSES) == {
        "state mutation",
        "exception leak",
        "actions not restored",
        "order dependence",
        "saturated oracle",
        "database-blind oracle",
        "strict output match",
    }
    for alarms in oa.ORACLE_DEFECT_CLASSES.values():
        assert set(alarms) <= set(oa.ORACLE_CHECKS)


# ── ledger 模式: INV-1..5 台账状态卫生 ───────────────────────────


def test_ledger_clean_pass():
    result = oa.audit_pair_ledger_state(_clean_lines())
    assert result["overall"] == "pass"
    assert all(entry["status"] == "pass" for entry in result["checks"].values())


def test_ledger_garbage_line_fails_inv4():
    result = oa.audit_pair_ledger_state(_clean_lines() + ["not-json{{"])
    assert result["checks"]["INV-4"]["status"] == "fail"
    assert result["checks"]["INV-4"]["evidence"]["n_bad_lines"] == 1
    assert result["overall"] == "defect_detected"


def test_ledger_orphan_observe_fails_inv5():
    result = oa.audit_pair_ledger_state(
        _clean_lines() + [_line(_observe("ghost", idx=0))]
    )
    assert result["checks"]["INV-5"]["status"] == "fail"
    assert result["checks"]["INV-5"]["evidence"]["orphan_observe_lines"]


def test_ledger_oob_observed_index_fails_inv5():
    lines = [_line(_predict("aaaa")), _line(_observe("aaaa", idx=5))]
    result = oa.audit_pair_ledger_state(lines)
    assert result["checks"]["INV-5"]["status"] == "fail"


def test_ledger_rewritten_predict_flag_fails_inv5():
    # predict.observed 在盘上必须是 None: True = 改行而非追加 observe
    lines = [_line(_predict("aaaa", observed=True))]
    result = oa.audit_pair_ledger_state(lines)
    assert result["checks"]["INV-5"]["status"] == "fail"
    assert result["checks"]["INV-5"]["evidence"]["rewritten_predict_lines"]


def test_ledger_duplicate_id_mutation_fails_inv1():
    lines = [
        _line(_predict("aaaa", idx=0)),
        _line(_predict("aaaa", idx=1)),  # 同 id 载荷不同 = 写后变更
    ]
    result = oa.audit_pair_ledger_state(lines)
    assert result["checks"]["INV-1"]["status"] == "fail"
    assert "aaaa:predict" in result["checks"]["INV-1"]["evidence"]["mutated_ids"]


def test_ledger_observe_carrying_state_fails_inv1():
    lines = [
        _line(_predict("aaaa")),
        _line(_observe("aaaa", idx=0, scores=[0.9, 0.1])),
    ]
    result = oa.audit_pair_ledger_state(lines)
    assert result["checks"]["INV-1"]["status"] == "fail"


def test_ledger_bad_shape_fails_inv2():
    lines = [_line(_predict("aaaa", idx=5, n=2))]
    result = oa.audit_pair_ledger_state(lines)
    assert result["checks"]["INV-2"]["status"] == "fail"
    assert result["overall"] == "defect_detected"


def test_ledger_session_split_verdict_fails_inv3():
    lines = [
        _line(_predict("aaaa", idx=0, session="s1")),
        _line(_predict("bbbb", idx=0, session="s1")),
        _line(_predict("cccc", idx=1, session="s2")),  # 同载荷跨 session 翻转
    ]
    result = oa.audit_pair_ledger_state(lines)
    assert result["checks"]["INV-3"]["status"] == "fail"
    assert result["overall"] == "defect_detected"


def test_ledger_noisy_verdict_unresolved_inv3():
    lines = [
        _line(_predict("aaaa", idx=0)),
        _line(_predict("bbbb", idx=1)),  # 同 session 同载荷不同裁决 = 噪声
    ]
    result = oa.audit_pair_ledger_state(lines)
    assert result["checks"]["INV-3"]["status"] == "unresolved"
    assert result["overall"] == "unresolved"  # 归因不了 ≠ pass


def test_ledger_single_predict_inv3_insufficient():
    result = oa.audit_pair_ledger_state([_line(_predict("aaaa"))])
    assert result["checks"]["INV-3"]["status"] == "insufficient"
    assert result["overall"] == "unresolved"  # 缺席从不当 pass


def test_ledger_empty_unresolved():
    result = oa.audit_pair_ledger_state([])
    assert result["overall"] == "unresolved"
    assert all(entry["status"] == "insufficient" for entry in result["checks"].values())


# ── controls 模式: CTL-1..3 已知答案探针 ─────────────────────────


def _select_returning(chosen):
    async def _select(problem, candidates):
        return chosen

    return _select


def test_controls_all_pass():
    result = asyncio.run(oa.run_known_answer_controls(_select_returning(1)))
    assert result["overall"] == "pass"
    assert set(result["checks"]) == {"CTL-1", "CTL-2", "CTL-3"}


def test_controls_wrong_answer_defect():
    # 全选 no-op/错解 → 三个 control 全 fail (含"参考解必须判过"的反面)
    result = asyncio.run(oa.run_known_answer_controls(_select_returning(0)))
    assert result["overall"] == "defect_detected"
    assert all(entry["status"] == "fail" for entry in result["checks"].values())


def test_controls_exception_is_unresolved_not_attributed():
    async def _boom(problem, candidates):
        raise RuntimeError("llm-verifier not installed: test")

    result = asyncio.run(oa.run_known_answer_controls(_boom))
    assert result["overall"] == "unresolved"
    assert all(entry["status"] == "unresolved" for entry in result["checks"].values())
    assert any(
        "not attributable" in entry["detail"] for entry in result["checks"].values()
    )


# ── 工具层: 三模式接线 ──────────────────────────────────────────


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    path = tmp_path / "verifier_pairs.jsonl"
    monkeypatch.setenv("VERIFIER_PAIR_LEDGER", str(path))
    monkeypatch.setenv("DEEPCODE_SESSION_ID", "oracle-audit-test")
    return path


def _run_tool(**kw):
    return json.loads(asyncio.run(vms.verifier_oracle_audit(**kw)))


def test_tool_mode_ledger_reads_redirected_file(ledger):
    ledger.write_text("\n".join(_clean_lines()) + "\n", encoding="utf-8")
    result = _run_tool(mode="ledger")
    assert result["mode"] == "ledger"
    assert result["overall"] == "pass"


def test_tool_mode_ledger_missing_file_unresolved(ledger):
    result = _run_tool(mode="ledger")
    assert result["overall"] == "unresolved"
    assert result["n_records"] == 0


def test_tool_mode_probes_json_string():
    probes = _all_pass_probes()
    result = _run_tool(mode="probes", probes=json.dumps(probes))
    assert result["overall"] == "pass"


def test_tool_mode_probes_bad_json_errors():
    result = _run_tool(mode="probes", probes="{nope")
    assert "error" in result


def test_tool_unknown_mode_errors():
    result = _run_tool(mode="dream")
    assert "error" in result and "ledger | probes | controls" in result["error"]


def test_tool_controls_infra_error_unresolved(monkeypatch):
    def _raise():
        raise RuntimeError("llm-verifier not installed: test")

    monkeypatch.setattr(vms, "_get_verifier", _raise)
    result = _run_tool(mode="controls")
    assert result["overall"] == "unresolved"
    assert "RuntimeError" in result["error"]
