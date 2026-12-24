"""Inspect durable sub-agent run records (`deepcode agents`)."""

from __future__ import annotations

import argparse
import json
import sys
import time

from core.harness.agents.journal import AgentJournal, AgentRecord, JournalRun

_DEFAULT_LIMIT = 50
_DEFAULT_WATCH_INTERVAL = 2.0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="deepcode agents",
        description=(
            "Inspect sub-agent runs recorded under ~/.deepcode/agents/runs. "
            "Each parent session writes one file as its children start, "
            "finish, idle or fail; records survive the process."
        ),
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    commands = parser.add_subparsers(dest="command")
    listing = commands.add_parser("list", help="List recorded sub-agent runs.")
    listing.add_argument(
        "--workspace", default=None, help="Only runs for this workspace."
    )
    listing.add_argument("--run", default=None, help="Only this run id prefix.")
    listing.add_argument("--limit", type=int, default=_DEFAULT_LIMIT)
    show = commands.add_parser("show", help="Show one recorded sub-agent.")
    show.add_argument("agent", help="Sub-agent id, e.g. explore-1.")
    show.add_argument("--workspace", default=None)
    show.add_argument("--run", default=None, help="Disambiguate by run id prefix.")
    resume = commands.add_parser(
        "resume",
        help="Continue a recorded native sub-agent in a new process.",
    )
    resume.add_argument("agent", help="Sub-agent id, e.g. explore-1.")
    resume.add_argument(
        "--message",
        default="Continue the task from where you stopped.",
        help="The continuation turn's input.",
    )
    resume.add_argument("--workspace", default=None)
    resume.add_argument("--run", default=None, help="Disambiguate by run id prefix.")
    resume.add_argument("--model", default=None, help="Override the recorded model.")
    resume.add_argument(
        "--trust",
        action="store_true",
        help=(
            "Required: resume runs with full-auto permissions in the recorded "
            "workspace (there is no interactive approval prompt here)."
        ),
    )
    watch = commands.add_parser(
        "watch",
        help="Live panel of recorded runs (refreshes until Ctrl+C).",
    )
    watch.add_argument("--workspace", default=None)
    watch.add_argument("--run", default=None, help="Only this run id prefix.")
    watch.add_argument("--limit", type=int, default=_DEFAULT_LIMIT)
    watch.add_argument(
        "--interval",
        type=float,
        default=_DEFAULT_WATCH_INTERVAL,
        help="Seconds between refreshes.",
    )
    watch.add_argument(
        "--once",
        action="store_true",
        help="Print one frame and exit (also implied when stdout is not a TTY).",
    )
    return parser


def run(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    command = args.command or "list"
    if command == "list":
        return _list(args)
    if command == "show":
        return _show(args)
    if command == "resume":
        return _resume(args)
    if command == "watch":
        return _watch(args)
    return 2


def _runs(args, *, limit: int | None = None) -> tuple[JournalRun, ...]:
    runs = AgentJournal.list_runs(workspace=args.workspace)
    if getattr(args, "run", None):
        prefix = args.run.strip()
        runs = tuple(item for item in runs if item.run_id.startswith(prefix))
    if limit is not None:
        runs = runs[: max(1, limit)]
    return runs


def _list(args) -> int:
    runs = _runs(args, limit=max(1, args.limit))
    if args.json:
        print(
            json.dumps(
                {"runs": [_run_view(item) for item in runs]}, ensure_ascii=False
            )
        )
        return 0
    if not runs:
        print("No sub-agent runs recorded.")
        return 0
    print(
        f"{'RUN':<18} {'LIVE':<6} {'UPDATED':<21} {'AGENT':<20} "
        f"{'STATUS':<9} {'BACKEND':<12} TASK"
    )
    for item in runs:
        live = "yes" if item.live() else "-"
        for record in item.records:
            print(
                f"{item.run_id[:16]:<18} {live:<6} {record.updated_at:<21} "
                f"{record.agent_id[:20]:<20} {record.status:<9} "
                f"{record.backend:<12} {record.task.splitlines()[0][:60] if record.task else ''}"
            )
        if not item.records:
            print(
                f"{item.run_id[:16]:<18} {live:<6} {item.updated_at:<21} "
                "(no sub-agents recorded)"
            )
    return 0


def _show(args) -> int:
    found = AgentJournal.find_agent(
        args.agent,
        workspace=args.workspace,
        run_id=getattr(args, "run", None),
    )
    if found is None:
        message = f"No recorded sub-agent named {args.agent!r}."
        print(message, file=sys.stderr if not args.json else sys.stdout)
        if args.json:
            print(json.dumps({"error": message}, ensure_ascii=False))
        return 1
    item, record = found
    if args.json:
        payload = {**_run_view(item), "agent": _record_view(record)}
        print(json.dumps(payload, ensure_ascii=False))
        return 0
    print(f"agent:   {record.agent_id}")
    print(f"run:     {item.run_id} ({'live' if item.live() else 'exited'})")
    print(f"workspace: {item.workspace}")
    print(f"status:  {record.status} [{record.backend}]")
    print(f"isolate: {record.isolate}")
    print(f"model:   {record.model or '(default)'}")
    print(f"turns:   {record.completed_turns}")
    print(f"history: {len(record.history)} message(s), resumable: "
          f"{'yes' if record.backend == 'native' and not item.live() else 'no'}")
    print(f"updated: {record.updated_at}")
    print("\ntask:\n" + (record.task or "(none)"))
    print("\nresult:\n" + (record.result or "(none)"))
    return 0


def _resume(args) -> int:
    from core.harness.agents.resume import ResumeError, resume

    if not args.trust:
        message = (
            "refusing to resume without --trust: the continuation runs with "
            "full-auto permissions in the recorded workspace and this CLI has "
            "no interactive approval prompt."
        )
        print(message, file=sys.stderr)
        if args.json:
            print(json.dumps({"error": message}, ensure_ascii=False))
        return 2
    try:
        result = resume(
            args.agent,
            args.message,
            run_id=getattr(args, "run", None),
            workspace=args.workspace,
            model=args.model,
            trust=True,
        )
    except ResumeError as exc:
        print(str(exc), file=sys.stderr)
        if args.json:
            print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 1
    if args.json:
        print(
            json.dumps(
                {
                    "agentId": result.agent_id,
                    "runId": result.run_id,
                    "workspace": result.workspace,
                    "reply": result.reply,
                    "turns": result.turns,
                },
                ensure_ascii=False,
            )
        )
        return 0
    print(
        f"resumed {result.agent_id} in {result.workspace} "
        f"(run {result.run_id}, turn {result.turns})"
    )
    print()
    print(result.reply or "(no final answer)")
    return 0


def _watch(args) -> int:
    interval = max(0.2, float(args.interval))
    once = bool(args.once) or not sys.stdout.isatty()
    try:
        while True:
            runs = _runs(args, limit=max(1, args.limit))
            if args.json:
                frame = json.dumps(
                    {"runs": [_run_view(item) for item in runs]},
                    ensure_ascii=False,
                )
            else:
                frame = _watch_frame(runs)
            if not once:
                # Repaint in place; the cursor stays put between refreshes.
                print("\x1b[2J\x1b[H", end="")
            print(frame, flush=True)
            if once:
                return 0
            time.sleep(interval)
    except KeyboardInterrupt:
        return 0


def _watch_frame(runs: tuple[JournalRun, ...]) -> str:
    live_runs = sum(1 for item in runs if item.live())
    running = sum(
        1
        for item in runs
        for record in item.records
        if record.status in {"running", "idle"}
    )
    lines = [
        (
            f"sub-agent runs: {len(runs)} | live processes: {live_runs} | "
            f"running/idle agents: {running} | updated {time.strftime('%H:%M:%S')}"
        ),
        (
            f"{'RUN':<18} {'LIVE':<6} {'UPDATED':<21} {'AGENT':<20} "
            f"{'STATUS':<9} {'BACKEND':<12} TASK"
        ),
    ]
    for item in runs:
        live = "yes" if item.live() else "-"
        if not item.records:
            lines.append(
                f"{item.run_id[:16]:<18} {live:<6} {item.updated_at:<21} "
                "(no sub-agents recorded)"
            )
        for record in item.records:
            task = record.task.splitlines()[0][:60] if record.task else ""
            lines.append(
                f"{item.run_id[:16]:<18} {live:<6} {record.updated_at:<21} "
                f"{record.agent_id[:20]:<20} {record.status:<9} "
                f"{record.backend:<12} {task}"
            )
    return "\n".join(lines)


def _run_view(item: JournalRun) -> dict:
    return {
        "runId": item.run_id,
        "workspace": item.workspace,
        "pid": item.pid,
        "host": item.host,
        "live": item.live(),
        "createdAt": item.created_at,
        "updatedAt": item.updated_at,
        "agents": [_record_view(record) for record in item.records],
    }


def _record_view(record: AgentRecord) -> dict:
    return {
        "agentId": record.agent_id,
        "task": record.task,
        "status": record.status,
        "backend": record.backend,
        "isolate": record.isolate,
        "result": record.result,
        "completedTurns": record.completed_turns,
        "createdAt": record.created_at,
        "updatedAt": record.updated_at,
        "model": record.model,
        "historyMessages": len(record.history),
    }


if __name__ == "__main__":
    raise SystemExit(run())
