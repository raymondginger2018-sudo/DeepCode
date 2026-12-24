"""Offline eval harness + coupling map + sub-agent folding metrics."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.harness.agents.journal import AgentRecord
from core.eval.offline_eval import (
    EvalOutcome,
    EvalScenario,
    SuiteResult,
    build_coupling_map,
    chain_coverage,
    compare_suites,
    estimate_scenario,
    evaluate_subagent_folding,
    fold_session_children,
    is_subsequence,
    load_scenarios,
    run_scenario,
)


def _write_read_scenario() -> EvalScenario:
    return EvalScenario.from_dict(
        {
            "name": "write-then-read",
            "objective": "Write app.py then read it back.",
            "model": "deepseek-v4-flash",
            "workspace_files": {},
            "steps": [
                {
                    "tool_calls": [
                        {"name": "eval_write", "arguments": {"path": "app.py", "content": "hello"}}
                    ]
                },
                {
                    "tool_calls": [
                        {"name": "eval_read", "arguments": {"path": "app.py"}}
                    ]
                },
                {"content": "all done", "finish_reason": "stop"},
            ],
            "expect_stop_reason": "completed",
            "expect_tools": ["eval_write", "eval_read"],
            "expect_final_contains": "done",
            "expect_workspace_files": {"app.py": "hello"},
            "expected_chains": [["eval_write", "eval_read"]],
            "require_full_chain": True,
        }
    )


def test_offline_scenario_runs_through_real_runner(tmp_path: Path) -> None:
    outcome = asyncio.run(run_scenario(_write_read_scenario(), workspace=tmp_path))
    assert outcome.passed, outcome.reasons
    assert outcome.stop_reason == "completed"
    assert outcome.calls == 3
    assert outcome.tools_used == ["eval_write", "eval_read"]
    assert (tmp_path / "app.py").read_text(encoding="utf-8") == "hello"
    assert outcome.chain_coverage["coverage"] == 1.0
    assert outcome.chain_coverage["edge_coverage"] == 1.0
    payload = outcome.as_dict()
    assert payload["scenario"] == "write-then-read"
    assert payload["passed"] is True


def test_offline_scenario_reports_failures(tmp_path: Path) -> None:
    scenario = EvalScenario.from_dict(
        {
            "name": "expected-failure",
            "steps": [
                {"tool_calls": [{"name": "eval_echo", "arguments": {"message": "hi"}}]},
                {"content": "nope"},
            ],
            "expect_stop_reason": "cancelled",
            "expect_tools": ["eval_read"],
            "forbid_tools": ["eval_echo"],
            "expect_final_contains": "MISSING",
            "expect_workspace_files": {"absent.txt": "x"},
            "expected_chains": [["eval_write", "eval_read"]],
            "require_full_chain": True,
        }
    )
    outcome = asyncio.run(run_scenario(scenario, workspace=tmp_path))
    assert not outcome.passed
    joined = " | ".join(outcome.reasons)
    assert "stop_reason" in joined
    assert "expected tool 'eval_read'" in joined
    assert "forbidden tool 'eval_echo'" in joined
    assert "final content missing" in joined
    assert "absent.txt" in joined
    assert "tool chain coverage incomplete" in joined


def test_offline_scenario_budget_stop(tmp_path: Path) -> None:
    scenario = EvalScenario.from_dict(
        {
            "name": "over-budget",
            "model": "deepseek-v4-flash",
            "max_budget_usd": 0.00001,
            "steps": [
                {
                    "tool_calls": [{"name": "eval_echo", "arguments": {"message": "x"}}],
                    "usage": {"prompt_tokens": 100000, "completion_tokens": 100000},
                },
                {"content": "should not reach"},
            ],
            "expect_stop_reason": "budget_usd",
        }
    )
    outcome = asyncio.run(run_scenario(scenario, workspace=tmp_path))
    assert outcome.passed, outcome.reasons
    assert outcome.stop_reason == "budget_usd"
    assert outcome.spent_usd > 0.00001


def test_offline_tool_error_policy(tmp_path: Path) -> None:
    base = {
        "name": "tool-fail",
        "steps": [
            {"tool_calls": [{"name": "eval_fail", "arguments": {"reason": "boom"}}]},
            {"content": "recovered"},
        ],
    }
    tolerant = asyncio.run(
        run_scenario(EvalScenario.from_dict(base), workspace=tmp_path / "a")
    )
    assert tolerant.passed, tolerant.reasons
    assert tolerant.stop_reason == "completed"

    strict = asyncio.run(
        run_scenario(
            EvalScenario.from_dict({**base, "fail_on_tool_error": True}),
            workspace=tmp_path / "b",
        )
    )
    assert strict.stop_reason != "completed" or strict.reasons


def test_load_scenarios_and_estimate(tmp_path: Path) -> None:
    path = tmp_path / "scenarios.json"
    path.write_text(
        json.dumps(
            {
                "scenarios": [
                    {
                        "name": "est",
                        "model": "deepseek-v4-flash",
                        "max_budget_usd": 1.0,
                        "steps": [
                            {"tool_calls": [{"name": "eval_echo", "arguments": {"message": "x"}}]},
                            {"content": "done"},
                        ],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    scenarios = load_scenarios(path)
    assert len(scenarios) == 1 and scenarios[0].name == "est"
    estimate = estimate_scenario(scenarios[0])
    payload = estimate.as_dict()
    assert payload["calls"] == 2
    assert payload["input_tokens"] > 0 and payload["output_tokens"] > 0
    assert payload["cost_usd"] is not None
    assert payload["within_budget"] is True

    unknown = estimate_scenario(
        EvalScenario(name="unknown", steps=(), model="definitely-not-a-model")
    )
    assert unknown.cost_usd is None
    assert unknown.within_budget is None


def test_chain_coverage_subsequences_and_edges() -> None:
    assert is_subsequence(["a", "c"], ["a", "b", "c"])
    assert not is_subsequence(["c", "a"], ["a", "b", "c"])
    report = chain_coverage(
        ["read", "grep", "read", "edit"],
        [["read", "edit"], ["grep", "bash"], ["read", "edit"]],
    )
    assert report.covered_chains == 2 and report.total_chains == 3
    assert report.missing_chains == [["grep", "bash"]]
    assert report.missing_edges == [["grep", "bash"]]
    assert report.covered_edges == 1 and report.expected_edges == 2
    assert report.as_dict()["coverage"] == round(2 / 3, 4)
    empty = chain_coverage(["x"], [])
    assert empty.coverage == 1.0 and empty.edge_coverage == 1.0


def test_coupling_map_detects_cycles_and_external(tmp_path: Path) -> None:
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "a.py").write_text(
        "from pkg import b\nimport os\n", encoding="utf-8"
    )
    (pkg / "b.py").write_text(
        "import requests\nfrom . import a\n", encoding="utf-8"
    )
    (pkg / "c.py").write_text("from pkg.a import x\n", encoding="utf-8")

    both = build_coupling_map(tmp_path, package="pkg")
    assert both.modules == ["pkg", "pkg.a", "pkg.b", "pkg.c"]
    assert ["pkg.a", "pkg.b"] in both.cycles
    assert "requests" in both.external and "os" in both.external
    assert ("pkg.a", "pkg.b") in both.internal_edges
    assert ("pkg.b", "pkg.a") in both.internal_edges
    assert ("pkg.c", "pkg.a") in both.internal_edges
    assert both.fan_in["pkg.a"] == 2
    assert both.fan_out["pkg.b"] == 2  # pkg.b -> pkg (package init) + pkg.a
    assert both.as_dict()["cycles"]

    scoped = build_coupling_map(pkg, package="pkg")
    assert any("pkg.a" in cycle for cycle in scoped.cycles)


def test_compare_suites_regressions_and_cost_delta() -> None:
    def outcome(name: str, passed: bool, cost: float) -> EvalOutcome:
        return EvalOutcome(
            scenario=name,
            passed=passed,
            reasons=[],
            stop_reason="completed",
            final_content="",
            tools_used=[],
            calls=1,
            spent_usd=cost,
        )

    baseline = SuiteResult("base", [outcome("a", True, 0.01), outcome("b", False, 0.02)])
    candidate = SuiteResult("cand", [outcome("a", False, 0.01), outcome("b", True, 0.05)])
    comparison = compare_suites(baseline, candidate)
    assert comparison.regressions == ["a"]
    assert comparison.improvements == ["b"]
    assert comparison.unchanged == []
    assert comparison.pass_rate_delta == 0.0
    assert abs(comparison.cost_delta_usd - 0.03) < 1e-9
    assert comparison.as_dict()["regressions"] == ["a"]

    same = compare_suites(baseline.as_dict(), baseline.as_dict())
    assert same.regressions == [] and same.improvements == []
    assert sorted(same.unchanged) == ["a", "b"]


def test_subagent_folding_metrics_from_records() -> None:
    records = [
        AgentRecord(
            agent_id="c1",
            task="scan routes",
            status="completed",
            backend="python",
            isolate=False,
            result="found 2 routes",
            completed_turns=4,
            created_at="2026-12-20T00:00:00Z",
            updated_at="2026-12-20T00:10:00Z",
            history=({"role": "assistant", "content": "x" * 500},),
            parent_session_id="p1",
        ),
        AgentRecord(
            agent_id="c2",
            task="run tests",
            status="failed",
            backend="python",
            isolate=True,
            result="tests timed out",
            completed_turns=2,
            created_at="2026-12-20T00:00:00Z",
            updated_at="2026-12-20T00:10:00Z",
            history=({"role": "assistant", "content": "y" * 300},),
            parent_session_id="p1",
        ).as_json(),
        {
            "agentId": "c3",
            "task": "root agent",
            "status": "running",
            "parentSessionId": "",
            "history": [{"content": "z" * 1000}],
        },
    ]

    summary = fold_session_children(records, "p1", max_chars=40)
    assert "[completed] scan routes" in summary
    assert "[failed] run tests" in summary
    assert "found 2 routes" in summary

    metrics = evaluate_subagent_folding(records, max_chars=40)
    assert len(metrics) == 1
    item = metrics[0]
    assert item.parent_session_id == "p1"
    assert item.child_count == 2
    assert item.completed == 1 and item.failed == 1 and item.other == 0
    assert item.total_child_turns == 6
    assert item.raw_history_chars == 800
    assert item.folded_chars == len(summary)
    assert 0 < item.compression_ratio < 1
    payload = item.as_dict()
    assert payload["compression_ratio"] == round(item.compression_ratio, 4)
