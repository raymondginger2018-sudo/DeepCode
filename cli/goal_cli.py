"""``deepcode goal`` — inspect and replay completion evidence pins.

Two read-only commands:

    deepcode goal pins [--json]
    deepcode goal replay <goalId> [--run-checks --workspace DIR] [--json]

A pin is written when a Goal's completion claim was judged by a verifier
(``goal.completion_verifier``). Replay answers whether the stored review still
matches the pin; ``--run-checks`` additionally re-runs the checks that are on
the Goal's user-confirmed checklist, in the workspace you name.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from core.agent_runtime.evidence_pin import PinLedger, default_pin_path

__all__ = ["main", "run"]


def _ledger(arg: str | None) -> Path:
    return Path(arg).expanduser() if arg else default_pin_path()


def _cmd_pins(args: argparse.Namespace) -> int:
    ledger = PinLedger(_ledger(args.ledger))
    try:
        pins = ledger.read_all(strict=False)
    except OSError as exc:
        print(f"error: cannot read {ledger.path}: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps([pin.to_dict() for pin in pins], indent=2))
        return 0
    if not pins:
        print(f"no pins recorded ({ledger.path})")
        return 0
    print(f"{ledger.path}  ({len(pins)} pin(s))")
    for pin in pins:
        mark = "pass" if pin.confirmed else "fail"
        print(
            f"{pin.created_at}  {pin.goal_id}  {mark:<4} "
            f"stage={pin.stage or '-'}  digest={pin.subject_digest[:12]}  "
            f"thread={pin.thread_id or '-'}"
        )
    return 0


def _cmd_replay(args: argparse.Namespace) -> int:
    from core.application.goal_pin_replay import replay_goal_pin

    result = replay_goal_pin(
        args.goal_id,
        ledger_path=_ledger(args.ledger),
        run_checks=args.run_checks,
        workspace=args.workspace,
        timeout_seconds=args.timeout,
    )
    if args.json:
        print(json.dumps(result.to_dict(), indent=2))
    else:
        print(f"goal     {result.goal_id}")
        if result.thread_id:
            print(f"session  {result.thread_id}")
        if result.pin is not None:
            print(f"digest   {result.pin.subject_digest}")
        print(f"status   {result.status}")
        print(f"detail   {result.detail}")
        if result.executed and args.run_checks:
            print("checks:")
            for command, exit_code in result.executed:
                print(f"  exit={exit_code!r}  {' '.join(command)}")
    return 0 if result.ok else 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="deepcode goal",
        description="Inspect and replay Goal completion evidence pins.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    pins = sub.add_parser("pins", help="List recorded pins")
    pins.add_argument(
        "--ledger", help="Pin ledger path (default: $DEEPCODE_HOME/goals)"
    )
    pins.add_argument("--json", action="store_true")
    pins.set_defaults(handler=_cmd_pins)

    replay = sub.add_parser("replay", help="Replay the latest pin of one Goal")
    replay.add_argument("goal_id", help="Goal id, e.g. goal_abc123")
    replay.add_argument(
        "--ledger", help="Pin ledger path (default: $DEEPCODE_HOME/goals)"
    )
    replay.add_argument(
        "--run-checks",
        action="store_true",
        help="Re-run the Goal's confirmed checks (requires --workspace)",
    )
    replay.add_argument(
        "--workspace",
        help="Directory the checks run in; required with --run-checks",
    )
    replay.add_argument("--timeout", type=float, default=600.0)
    replay.add_argument("--json", action="store_true")
    replay.set_defaults(handler=_cmd_replay)

    args = parser.parse_args(argv)
    if getattr(args, "timeout", 600.0) <= 0:
        parser.error("--timeout must be positive")
    return args.handler(args)


def run(argv: list[str] | None = None) -> int:
    return main(argv)


if __name__ == "__main__":
    sys.exit(main())
