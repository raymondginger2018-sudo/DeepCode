"""Cost attribution and cost-per-success over llm.jsonl records."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from core.observability.harness_tax import (
    load_outcomes,
    main,
    summarize_harness_cost,
)
from core.providers.catalog import resolve_model_info

PRICED = "deepseek-chat"  # priced in the seed catalog
UNPRICED = "totally-unknown-model-xyz"


def _record(
    task_id: str | None = "t1",
    phase: str | None = "main",
    model: str = PRICED,
    prompt: int = 0,
    completion: int = 0,
    cached: int = 0,
):
    return {
        "task_id": task_id,
        "phase": phase,
        "model": model,
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "cached_tokens": cached,
    }


def _prices() -> tuple[float, float]:
    info = resolve_model_info(PRICED)
    assert info.input_cost_per_1m is not None
    assert info.output_cost_per_1m is not None
    return info.input_cost_per_1m, info.output_cost_per_1m


def test_empty_logs_are_na():
    summary = summarize_harness_cost([])
    assert summary.calls == 0
    assert summary.tasks == 0
    assert summary.usd is None
    assert summary.cost_per_success_usd is None
    assert summary.by_model == {} and summary.by_task == {}
    assert any("single-harness" in note for note in summary.notes)


def test_cost_is_attributed_by_phase_and_task():
    price_in, price_out = _prices()
    records = [
        _record("t1", "main", PRICED, 1_000_000, 0),
        _record("t1", "subagent", PRICED, 0, 1_000_000),
        _record("t2", "main", PRICED, 500_000, 0),
    ]
    summary = summarize_harness_cost(records)
    assert summary.calls == 3
    assert summary.tasks == 2
    assert summary.usd == pytest.approx(price_in + price_out + 0.5 * price_in)
    assert summary.by_task["t1"]["usd"] == pytest.approx(price_in + price_out)
    assert summary.by_phase["subagent"]["usd"] == pytest.approx(price_out)
    assert summary.by_phase["main"]["calls"] == 2
    assert summary.by_phase["main"]["prompt_tokens"] == 1_500_000
    assert summary.by_task["t1"]["success"] is None


def test_cost_per_success_includes_failed_task_cost():
    price_in, _ = _prices()
    records = [
        _record("ok", prompt=1_000_000),
        _record("bad", prompt=1_000_000),
    ]
    summary = summarize_harness_cost(records, {"ok": True, "bad": False})
    assert summary.successful_tasks == 1
    assert summary.failed_tasks == 1
    assert summary.tasks_with_outcome == 2
    assert summary.tasks_without_outcome == 0
    assert summary.cost_per_success_usd == pytest.approx(2 * price_in)


def test_tasks_without_outcomes_are_unknown_not_failures():
    summary = summarize_harness_cost([_record("t1", prompt=1000)])
    assert summary.successful_tasks == 0
    assert summary.failed_tasks == 0
    assert summary.tasks_without_outcome == 1
    assert summary.cost_per_success_usd is None
    assert any("unknown, not as failures" in note for note in summary.notes)


def test_unpriced_attributed_call_withholds_cost_per_success():
    summary = summarize_harness_cost(
        [_record("t1", model=UNPRICED, prompt=10, completion=5)], {"t1": True}
    )
    assert summary.unpriced_calls == 1
    assert summary.usd is None
    assert summary.cost_per_success_usd is None
    assert any("withheld" in note for note in summary.notes)


def test_mixed_priced_and_unpriced_keeps_partial_total():
    summary = summarize_harness_cost(
        [
            _record("t1", model=PRICED, prompt=1000),
            _record("t2", model=UNPRICED, prompt=1000),
        ],
        {"t1": True, "t2": True},
    )
    assert summary.usd is not None and summary.usd > 0
    assert summary.unpriced_calls == 1
    assert summary.cost_per_success_usd is None


def test_cache_hit_rate_uses_cached_over_prompt():
    summary = summarize_harness_cost([_record("t1", prompt=1000, cached=250)])
    assert summary.cache_hit_rate == 0.25
    assert summarize_harness_cost([]).cache_hit_rate is None


def test_unattributed_calls_are_excluded_from_cost_per_success():
    price_in, _ = _prices()
    records = [
        _record("t1", prompt=1_000_000),
        _record(None, prompt=1_000_000),
    ]
    summary = summarize_harness_cost(records, {"t1": True})
    assert summary.tasks == 1
    assert summary.unattributed_calls == 1
    assert summary.unattributed_usd == pytest.approx(price_in)
    assert summary.cost_per_success_usd == pytest.approx(price_in)
    assert any("no task_id" in note for note in summary.notes)


def test_malformed_records_are_ignored():
    summary = summarize_harness_cost(
        [None, "x", {"model": PRICED, "prompt_tokens": "bad"}]
    )
    assert summary.calls == 1
    assert summary.prompt_tokens == 0
    assert summary.completion_tokens == 0


def test_outcome_parser_accepts_bool_and_status_variants(tmp_path: Path):
    path = tmp_path / "outcomes.jsonl"
    path.write_text(
        "\n".join(
            [
                json.dumps({"task_id": "a", "success": True}),
                json.dumps({"task_id": "b", "passed": False}),
                json.dumps({"task_id": "c", "status": "pass"}),
                json.dumps({"task_id": "d", "status": "error"}),
                json.dumps({"task_id": "e", "status": "maybe"}),
                json.dumps({"task_id": "", "success": True}),
                "not json",
                json.dumps({"no_task": True}),
                json.dumps({"task_id": "a", "success": False}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert load_outcomes(path) == {"a": False, "b": False, "c": True, "d": False}


def test_unmatched_outcomes_are_counted():
    summary = summarize_harness_cost([_record("t1")], {"t1": True, "ghost": True})
    assert summary.outcomes_unmatched == 1


def test_cli_json_and_text(tmp_path: Path, capsys):
    log = tmp_path / "llm.jsonl"
    log.write_text(
        "\n".join(
            [
                json.dumps(_record("t1", prompt=1_000_000)),
                json.dumps(_record("t2", prompt=1_000_000)),
                "not json",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    outcomes = tmp_path / "outcomes.jsonl"
    outcomes.write_text(
        json.dumps({"task_id": "t1", "success": True}) + "\n",
        encoding="utf-8",
    )

    assert main([str(log), "--outcomes", str(outcomes), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["calls"] == 2
    assert payload["tasks"] == 2
    assert payload["outcomes"]["successful_tasks"] == 1
    assert payload["outcomes"]["tasks_without_outcome"] == 1
    assert payload["cost_per_success_usd"] is not None

    assert main([str(log), "--outcomes", str(outcomes), "--top", "1"]) == 0
    text = capsys.readouterr().out
    assert "cost per successful task:" in text
    assert "top tasks by cost" in text


def test_cli_reports_missing_files(tmp_path: Path, capsys):
    assert main([str(tmp_path / "nope.jsonl")]) == 1
    assert "cannot read" in capsys.readouterr().err

    log = tmp_path / "llm.jsonl"
    log.write_text(json.dumps(_record()) + "\n", encoding="utf-8")
    assert main([str(log), "--outcomes", str(tmp_path / "nope.jsonl")]) == 1
    assert "cannot read" in capsys.readouterr().err
