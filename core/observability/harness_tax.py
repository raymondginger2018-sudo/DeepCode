"""Single-harness cost attribution over ``llm.jsonl`` records.

HarnessTax (arXiv:2612.05657) compares two harnesses at similar success rates
and reports the cost ratio. This module implements the half that can be
computed from one harness's logs: calls, tokens, cost, attribution by model /
phase / task, and cost per successful task. It deliberately does *not* invent a
tax ratio without a second harness.

The input is the same JSONL shape written by
:mod:`core.observability.records` and read by :mod:`core.observability.llmops`.
Outcomes are optional and supplied separately, because the LLM log does not know
whether a task succeeded::

    {"task_id": "t1", "success": true}
    {"task_id": "t2", "passed": false}
    {"task_id": "t3", "status": "pass"}

A task counts as successful only when an outcome says so; tasks without an
outcome are reported as ``unknown`` and never silently treated as failures.
Cost-per-success is withheld when any attributed call has no catalog price,
rather than understating the numerator.

Usage::

    python -m core.observability.harness_tax ~/.deepcode/logs/llm.jsonl \
        --outcomes outcomes.jsonl --json
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from core.observability.llmops import load_llm_records
from core.providers.catalog import resolve_model_info

__all__ = [
    "HarnessCostSummary",
    "load_outcomes",
    "main",
    "summarize_harness_cost",
]

UNATTRIBUTED = "<unattributed>"
UNPHASED = "<unphased>"
UNKNOWN_MODEL = "<unknown>"

_TRUE = {"1", "true", "yes", "pass", "passed", "success", "ok", "completed"}
_FALSE = {"0", "false", "no", "fail", "failed", "failure", "error", "cancelled"}


@dataclass
class _Bucket:
    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0
    usd: float | None = 0.0
    unpriced_calls: int = 0
    success: bool | None = None


@dataclass
class HarnessCostSummary:
    """Aggregated single-harness cost and task outcomes."""

    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0
    usd: float | None = None
    unpriced_calls: int = 0
    attributed_usd: float | None = None
    unattributed_calls: int = 0
    unattributed_usd: float | None = None
    tasks: int = 0
    successful_tasks: int = 0
    failed_tasks: int = 0
    tasks_with_outcome: int = 0
    tasks_without_outcome: int = 0
    outcomes_unmatched: int = 0
    cost_per_success_usd: float | None = None
    cache_hit_rate: float | None = None
    by_model: dict[str, dict[str, Any]] = field(default_factory=dict)
    by_phase: dict[str, dict[str, Any]] = field(default_factory=dict)
    by_task: dict[str, dict[str, Any]] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "calls": self.calls,
            "tasks": self.tasks,
            "tokens": {
                "prompt": self.prompt_tokens,
                "completion": self.completion_tokens,
                "cached": self.cached_tokens,
                "total": self.prompt_tokens + self.completion_tokens,
            },
            "cache_hit_rate": self.cache_hit_rate,
            "cost": {"usd": self.usd, "unpriced_calls": self.unpriced_calls},
            "attribution": {
                "attributed_usd": self.attributed_usd,
                "unattributed_calls": self.unattributed_calls,
                "unattributed_usd": self.unattributed_usd,
            },
            "outcomes": {
                "successful_tasks": self.successful_tasks,
                "failed_tasks": self.failed_tasks,
                "tasks_with_outcome": self.tasks_with_outcome,
                "tasks_without_outcome": self.tasks_without_outcome,
                "unmatched": self.outcomes_unmatched,
            },
            "cost_per_success_usd": self.cost_per_success_usd,
            "by_model": self.by_model,
            "by_phase": self.by_phase,
            "by_task": self.by_task,
            "notes": self.notes,
        }


def _int(value: Any) -> int:
    try:
        return max(int(value), 0)
    except (TypeError, ValueError):
        return 0


def _bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip().lower()
        if text in _TRUE:
            return True
        if text in _FALSE:
            return False
    return None


def _outcome(record: dict[str, Any]) -> bool | None:
    if "success" in record:
        parsed = _bool(record.get("success"))
        if parsed is not None:
            return parsed
    if "passed" in record:
        parsed = _bool(record.get("passed"))
        if parsed is not None:
            return parsed
    return _bool(record.get("status"))


def load_outcomes(path: str | Path) -> dict[str, bool]:
    """Read ``{task_id, success|passed|status}`` JSONL; bad lines are skipped."""
    outcomes: dict[str, bool] = {}
    with Path(path).open("r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
            except ValueError:
                continue
            if not isinstance(parsed, dict):
                continue
            task_id = parsed.get("task_id")
            if not isinstance(task_id, str) or not task_id:
                continue
            value = _outcome(parsed)
            if value is not None:
                outcomes[task_id] = value
    return outcomes


def _add(
    bucket: _Bucket,
    prompt: int,
    completion: int,
    cached: int,
    cost: float | None,
) -> None:
    bucket.calls += 1
    bucket.prompt_tokens += prompt
    bucket.completion_tokens += completion
    bucket.cached_tokens += cached
    if cost is None:
        bucket.unpriced_calls += 1
        bucket.usd = None
    elif bucket.usd is not None:
        bucket.usd += cost


def _bucket_dict(bucket: _Bucket, total_usd: float | None) -> dict[str, Any]:
    share = None
    if total_usd and bucket.usd is not None:
        share = round(bucket.usd / total_usd, 4)
    return {
        "calls": bucket.calls,
        "prompt_tokens": bucket.prompt_tokens,
        "completion_tokens": bucket.completion_tokens,
        "cached_tokens": bucket.cached_tokens,
        "usd": None if bucket.usd is None else round(bucket.usd, 6),
        "unpriced_calls": bucket.unpriced_calls,
        "cost_share": share,
    }


def summarize_harness_cost(
    records: list[dict[str, Any]] | tuple[dict[str, Any], ...],
    outcomes: dict[str, bool] | None = None,
) -> HarnessCostSummary:
    """Attribute recorded LLM calls by model, phase and task.

    A task is a distinct ``task_id``; calls without one are counted separately
    and excluded from cost-per-success. Success comes only from *outcomes*.
    """
    outcomes = outcomes or {}
    summary = HarnessCostSummary()
    by_model: dict[str, _Bucket] = {}
    by_phase: dict[str, _Bucket] = {}
    by_task: dict[str, _Bucket] = {}
    unattributed = _Bucket()

    priced_any = False
    usd_total = 0.0
    price_cache: dict[str, tuple[float | None, float | None]] = {}

    for record in records:
        if not isinstance(record, dict):
            continue
        summary.calls += 1
        model = str(record.get("model") or UNKNOWN_MODEL)
        phase = str(record.get("phase") or UNPHASED)
        raw_task = record.get("task_id")
        task_id = str(raw_task) if raw_task else UNATTRIBUTED
        prompt = _int(record.get("prompt_tokens"))
        completion = _int(record.get("completion_tokens"))
        cached = _int(record.get("cached_tokens"))
        summary.prompt_tokens += prompt
        summary.completion_tokens += completion
        summary.cached_tokens += cached

        if model not in price_cache:
            info = resolve_model_info(model)
            price_cache[model] = (info.input_cost_per_1m, info.output_cost_per_1m)
        price_in, price_out = price_cache[model]
        if price_in is None or price_out is None:
            cost = None
            summary.unpriced_calls += 1
        else:
            cost = prompt / 1_000_000 * price_in + completion / 1_000_000 * price_out
            priced_any = True
            usd_total += cost

        _add(by_model.setdefault(model, _Bucket()), prompt, completion, cached, cost)
        _add(by_phase.setdefault(phase, _Bucket()), prompt, completion, cached, cost)
        if task_id == UNATTRIBUTED:
            _add(unattributed, prompt, completion, cached, cost)
            summary.unattributed_calls += 1
        else:
            _add(
                by_task.setdefault(task_id, _Bucket()), prompt, completion, cached, cost
            )

    summary.tasks = len(by_task)
    for task_id, bucket in by_task.items():
        outcome = outcomes.get(task_id)
        bucket.success = outcome
        if outcome is None:
            summary.tasks_without_outcome += 1
        else:
            summary.tasks_with_outcome += 1
            if outcome:
                summary.successful_tasks += 1
            else:
                summary.failed_tasks += 1
    summary.outcomes_unmatched = len(set(outcomes) - set(by_task))

    summary.usd = round(usd_total, 6) if priced_any else None
    if by_task and all(bucket.usd is not None for bucket in by_task.values()):
        summary.attributed_usd = round(
            sum(bucket.usd or 0.0 for bucket in by_task.values()), 6
        )
    elif not by_task and priced_any:
        summary.attributed_usd = 0.0
    summary.unattributed_usd = (
        None if unattributed.usd is None else round(unattributed.usd, 6)
    )

    attributed_unpriced = sum(bucket.unpriced_calls for bucket in by_task.values())
    if (
        summary.successful_tasks > 0
        and attributed_unpriced == 0
        and summary.attributed_usd is not None
    ):
        summary.cost_per_success_usd = round(
            summary.attributed_usd / summary.successful_tasks, 6
        )

    if summary.prompt_tokens > 0:
        summary.cache_hit_rate = round(summary.cached_tokens / summary.prompt_tokens, 4)

    summary.by_model = {
        name: _bucket_dict(bucket, summary.usd)
        for name, bucket in sorted(by_model.items())
    }
    summary.by_phase = {
        name: _bucket_dict(bucket, summary.usd)
        for name, bucket in sorted(by_phase.items())
    }
    summary.by_task = {
        task_id: {
            **_bucket_dict(bucket, summary.usd),
            "success": bucket.success,
        }
        for task_id, bucket in sorted(by_task.items())
    }

    summary.notes = [
        (
            "A harness tax ratio needs two harness runs; this is single-harness "
            "cost attribution."
        ),
    ]
    if summary.unpriced_calls:
        summary.notes.append(
            f"{summary.unpriced_calls} call(s) had no catalog price; USD totals "
            "are partial or absent and cost-per-success may be withheld."
        )
    if attributed_unpriced:
        summary.notes.append(
            f"Cost-per-success is withheld: {attributed_unpriced} attributed "
            "task call(s) had no catalog price."
        )
    if summary.tasks_without_outcome:
        summary.notes.append(
            f"{summary.tasks_without_outcome} task(s) have no outcome and are "
            "reported as unknown, not as failures."
        )
    if not outcomes:
        summary.notes.append("No outcomes supplied; cost-per-success is n/a.")
    elif summary.successful_tasks == 0:
        summary.notes.append(
            "No successful tasks in the outcome file; cost-per-success is n/a."
        )
    if summary.unattributed_calls:
        summary.notes.append(
            f"{summary.unattributed_calls} call(s) had no task_id and are "
            "excluded from cost-per-success."
        )
    return summary


def _money(value: float | None) -> str:
    return "n/a" if value is None else f"${value:.4f}"


def _format_text(summary: HarnessCostSummary, top: int = 10) -> str:
    outcome_text = (
        f"success={summary.successful_tasks} fail={summary.failed_tasks} "
        f"unknown={summary.tasks_without_outcome}"
    )
    cache = "n/a" if summary.cache_hit_rate is None else f"{summary.cache_hit_rate:.1%}"
    tokens_line = (
        "tokens: prompt="
        + str(summary.prompt_tokens)
        + " completion="
        + str(summary.completion_tokens)
        + " cached="
        + str(summary.cached_tokens)
        + f" (cache hit: {cache})"
    )
    lines = [
        f"calls: {summary.calls}   tasks: {summary.tasks} ({outcome_text})",
        tokens_line,
        f"cost: {_money(summary.usd)} (unpriced calls: {summary.unpriced_calls})",
        (
            f"attributed: {_money(summary.attributed_usd)}   "
            f"unattributed: {_money(summary.unattributed_usd)} "
            f"({summary.unattributed_calls} calls)"
        ),
        (
            f"cost per successful task: {_money(summary.cost_per_success_usd)} "
            f"({summary.successful_tasks} successful)"
        ),
    ]
    for label, buckets in (("phase", summary.by_phase), ("model", summary.by_model)):
        lines.append(f"by {label}:")
        for name, bucket in buckets.items():
            lines.append(
                f"  {name}: calls={bucket['calls']} "
                f"prompt={bucket['prompt_tokens']} completion={bucket['completion_tokens']} "
                f"usd={_money(bucket['usd'])}"
            )
    if summary.by_task:
        lines.append(f"top tasks by cost (limit {top}):")
        ranked = sorted(
            summary.by_task.items(),
            key=lambda item: (
                item[1]["usd"] is None,
                -(item[1]["usd"] or 0.0),
                item[0],
            ),
        )
        for task_id, bucket in ranked[: max(top, 0)]:
            outcome = "unknown" if bucket["success"] is None else str(bucket["success"])
            lines.append(
                f"  {task_id}: usd={_money(bucket['usd'])} "
                f"calls={bucket['calls']} success={outcome}"
            )
    if summary.notes:
        lines.append("notes:")
        lines.extend(f"  - {note}" for note in summary.notes)
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m core.observability.harness_tax",
        description="Attribute LLM cost by model, phase and task; optional cost per success.",
    )
    parser.add_argument("path", help="Path to an llm.jsonl file")
    parser.add_argument(
        "--outcomes",
        help="Optional JSONL with {task_id, success|passed|status} per line",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON")
    parser.add_argument(
        "--top",
        type=int,
        default=10,
        help="How many tasks to show in text output (default: 10)",
    )
    args = parser.parse_args(argv)
    try:
        records = load_llm_records(args.path)
    except OSError as exc:
        print(f"error: cannot read {args.path}: {exc}", file=sys.stderr)
        return 1
    outcomes: dict[str, bool] | None = None
    if args.outcomes:
        try:
            outcomes = load_outcomes(args.outcomes)
        except OSError as exc:
            print(f"error: cannot read {args.outcomes}: {exc}", file=sys.stderr)
            return 1
    summary = summarize_harness_cost(records, outcomes)
    if args.json:
        print(json.dumps(summary.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(_format_text(summary, top=args.top))
    return 0


if __name__ == "__main__":
    sys.exit(main())
