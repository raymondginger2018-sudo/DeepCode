#!/usr/bin/env python3
"""Analyze DeepCode logs for the ~120s 'pre-model' stall.

The agent runner logs the exact stall metric only when
``DEEPCODE_PERF_LOG=1``:

    perf-phase pre-model elapsed_s=<seconds>      # session/turn start -> first
                                                  # model request (the stall)
    perf-breakdown n_tools=... latency_s=<s>      # per-request prompt makeup
    perf prompt=... latency_s=<s>                 # per-response usage/cache

This tool:
  1. Parses ``logs/llm.jsonl`` (always written) into a request timeline and
     reports slow requests and long gaps *between* model calls.
  2. Scans log dirs for persisted ``perf-phase pre-model`` lines (requires a
     run with ``DEEPCODE_PERF_LOG=1`` and a file/console transport) and lists
     the largest pre-model elapsed values.

Usage:
    python scripts/analyze_stall.py                # analyze default log dirs
    python scripts/analyze_stall.py --llm PATH     # custom llm.jsonl
    python scripts/analyze_stall.py --grep PATH    # scan one file for perf lines
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime
from itertools import pairwise
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_LLM = ROOT / "logs" / "llm.jsonl"
DEFAULT_LOGDIRS = [
    ROOT / "logs",
    ROOT / "log",
    Path.home() / ".deepcode" / "logs",
]
PERF_PHASE_RE = re.compile(r"perf-phase pre-model elapsed_s=([\d.]+)")
PERF_BREAKDOWN_RE = re.compile(
    r"perf-breakdown n_tools=(\d+) tool_est=(\d+) sys_est=(\d+) msgs_est=(\d+) "
    r"prompt_tok=(\d+|None) cache_hit=(\d+|None) latency_s=([\d.]+)"
)
PERF_HOOK_RE = re.compile(
    r"perf-hook event=(\S+) order=(\d+) command=(.*?) duration_ms=(\d+)"
)
PERF_HOOK_EVENT_RE = re.compile(
    r"perf-hook-event event=(\S+) handlers=(\d+) total_s=([\d.]+)"
)


def _parse_ts(value: str) -> datetime:
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    return datetime.fromisoformat(raw)


def analyze_llm(path: Path, top: int = 15) -> None:
    if not path.is_file():
        print(f"[skip] {path} not found")
        return
    rows = []
    for lineno, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        ts = obj.get("timestamp")
        if not ts:
            continue
        try:
            rows.append(
                {
                    "line": lineno,
                    "ts": _parse_ts(ts),
                    "dur_ms": obj.get("duration_ms") or 0,
                    "status": obj.get("status"),
                    "model": obj.get("model"),
                    "tokens": obj.get("total_tokens"),
                }
            )
        except ValueError:
            continue
    if not rows:
        print(f"[info] {path}: no parseable rows")
        return
    rows.sort(key=lambda r: r["ts"])
    print(f"llm.jsonl requests: {len(rows)}  span {rows[0]['ts']} -> {rows[-1]['ts']}")

    slow = sorted(rows, key=lambda r: r["dur_ms"], reverse=True)[:top]
    print(f"\n-- {top} slowest model calls (duration_ms) --")
    for r in slow:
        print(
            f"  {r['ts']}  {r['dur_ms']:>8,} ms  {r['status']:6s} "
            f"tok={r['tokens']}  {r['model']}"
        )

    gaps = []
    for prev, nxt in pairwise(rows):
        gap = (nxt["ts"] - prev["ts"]).total_seconds() - (prev["dur_ms"] / 1000.0)
        if gap > 5:
            gaps.append((gap, prev, nxt))
    gaps.sort(reverse=True)
    print("\n-- largest inter-request gaps >5s (stall BETWEEN model calls) --")
    for gap, prev, nxt in gaps[:top]:
        print(
            f"  {gap:>7.1f} s  after {prev['ts']} ({prev['status']}) -> "
            f"{nxt['ts']}"
        )
    if not gaps:
        print("  none")


def grep_perf(paths: list[Path]) -> None:
    found_phase = []
    found_breakdown = []
    found_hooks = []
    found_hook_events = []
    for path in paths:
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            m = PERF_HOOK_RE.search(line)
            if m:
                found_hooks.append(
                    (int(m.group(4)), m.group(1), m.group(3), path.name)
                )
                continue
            m = PERF_HOOK_EVENT_RE.search(line)
            if m:
                found_hook_events.append(
                    (float(m.group(3)), m.group(1), int(m.group(2)), path.name)
                )
                continue
            m = PERF_PHASE_RE.search(line)
            if m:
                found_phase.append((float(m.group(1)), path, line.strip()[:200]))
                continue
            m = PERF_BREAKDOWN_RE.search(line)
            if m:
                found_breakdown.append((float(m.group(7)), path, line.strip()[:200]))
    found_phase.sort(reverse=True)
    found_breakdown.sort(reverse=True)
    print(f"\nperf-phase pre-model lines found: {len(found_phase)}")
    for elapsed, path, line in found_phase[:15]:
        print(f"  pre-model {elapsed:>7.2f} s  {path.name}: {line}")
    print(f"perf-breakdown latency lines found: {len(found_breakdown)}")
    for latency, path, line in found_breakdown[:10]:
        print(f"  latency  {latency:>7.2f} s  {path.name}: {line}")
    found_hooks.sort(reverse=True)
    print(f"perf-hook command lines found: {len(found_hooks)}")
    for dur_ms, event, command, name in found_hooks[:10]:
        print(f"  hook {dur_ms:>7} ms  event={event}  {name}: {command}")
    found_hook_events.sort(reverse=True)
    print(f"perf-hook-event totals found: {len(found_hook_events)}")
    for total_s, event, count, name in found_hook_events[:10]:
        print(f"  event {total_s:>7.2f} s  handlers={count}  {name}: {event}")
    if not found_phase and not found_breakdown:
        print(
            "  none persisted. Re-run the slow session with DEEPCODE_PERF_LOG=1 "
            "(and a file transport) so the runner writes `perf-phase pre-model "
            "elapsed_s=` lines, then re-run this tool."
        )


def collect_log_files() -> list[Path]:
    out: list[Path] = []
    for d in DEFAULT_LOGDIRS:
        if d.is_dir():
            out.extend(
                p
                for p in d.rglob("*")
                if p.is_file() and p.stat().st_size < 50 * 1024 * 1024
            )
    return out


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--llm", type=Path, default=DEFAULT_LLM)
    parser.add_argument("--grep", type=Path, default=None, help="scan one file")
    args = parser.parse_args()

    analyze_llm(args.llm)
    if args.grep:
        grep_perf([args.grep])
    else:
        grep_perf(collect_log_files())
    return 0


if __name__ == "__main__":
    sys.exit(main())
