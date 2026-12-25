"""``deepcode exec`` — one headless Turn on the shared Session runtime."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from uuid import uuid4

from cli.config_errors import format_config_error
from cli.exec_contract import ExecEventProjection
from cli.execution_options import (
    add_access_preset_argument,
    add_additional_directory_argument,
    add_autocompact_argument,
    add_permission_mode_argument,
    add_profile_argument,
    add_reasoning_effort_argument,
    add_workspace_trust_argument,
    parse_access_preset,
    parse_autocompact_argument,
    parse_permission_mode,
)
from cli.thread_client import HeadlessTurnOptions
from cli.transcript import TranscriptMode
from cli.tui import custom_commands
from cli.tui.text import effort_label
from core.application.errors import ApplicationError
from core.config import ConfigError
from core.domain.approval import Approval, ApprovalStatus
from core.domain.turn import TurnStatus
from core.events import serialize_event
from core.harness.approval_scope import requested_session_target
from core.skills.models import MAX_SELECTED_SKILLS


def _reasoning_preview(text: str, limit: int = 240) -> str:
    first = next((line.strip() for line in text.splitlines() if line.strip()), "")
    return first[:limit] + ("…" if len(first) > limit else "")


def _final_message_text(event) -> str | None:
    """Return the Turn's final answer text, or ``None`` for any other event."""
    msg = event.msg
    if getattr(msg, "type", None) != "agent_message":
        return None
    phase = getattr(msg, "phase", None)
    if phase is not None and getattr(phase, "value", phase) != "final_answer":
        return None
    return msg.text


def _emit_human(event, transcript_mode: TranscriptMode, *, out=None, err=None) -> str | None:
    """Print one event in human mode; return the final answer text.

    Progress belongs on stderr and the answer on stdout, so
    ``deepcode exec "..." > answer.txt`` captures only the answer. Commentary
    assistant messages are progress, not the result.
    """
    out = sys.stdout if out is None else out
    err = sys.stderr if err is None else err
    msg = event.msg
    event_type = msg.type
    if event_type == "turn_started":
        print("· Turn started", file=err, flush=True)
    elif event_type == "tool_started":
        if transcript_mode is not TranscriptMode.SUMMARY:
            print(f"  → {msg.name}", file=err, flush=True)
    elif event_type == "tool_completed":
        if transcript_mode is not TranscriptMode.SUMMARY:
            mark = "⊘" if msg.denied else "✗" if msg.is_error else "✓"
            print(f"  {mark} {msg.name}", file=err, flush=True)
    elif event_type == "skill_loaded":
        if transcript_mode is not TranscriptMode.SUMMARY:
            print(
                f"  ◇ skill {msg.invocation.name} ({msg.invocation.kind.value})",
                file=err,
                flush=True,
            )
    elif event_type == "skill_load_failed":
        print(f"! skill error: {msg.message}", file=err, flush=True)
    elif event_type == "agent_message":
        final = _final_message_text(event)
        print(msg.text, file=out if final is not None else err, flush=True)
        return final
    elif event_type == "agent_reasoning_started":
        if transcript_mode is not TranscriptMode.SUMMARY:
            print(f"  ◇ thinking · {effort_label(msg.effort)}", file=err, flush=True)
    elif event_type == "agent_reasoning_completed":
        if transcript_mode is TranscriptMode.SUMMARY:
            return None
        if msg.availability.value == "opaque":
            print("    details unavailable from this model", file=err, flush=True)
            return None
        if transcript_mode is TranscriptMode.NORMAL:
            text = _reasoning_preview(msg.summary_text or msg.trace_text)
            if text:
                print(f"    {text}", file=err, flush=True)
            return None
        if msg.summary_text:
            print(f"    {msg.summary_text}", file=err, flush=True)
        if msg.trace_text and msg.trace_text != msg.summary_text:
            if msg.summary_text:
                print("    provider reasoning details", file=err, flush=True)
            print(f"    {msg.trace_text}", file=err, flush=True)
    elif event_type == "error":
        label = "warning" if msg.warning else "error"
        print(f"! {label}: {msg.message}", file=err, flush=True)
    elif event_type == "task_complete":
        print(f"· done ({msg.stop_reason})", file=err, flush=True)
    return None


def _write_last_message(path: str, text: str) -> None:
    """Write the final answer to ``path`` exactly as printed, plus a newline."""
    target = Path(path)
    if target.parent and not target.parent.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text + ("" if text.endswith("\n") else "\n"), encoding="utf-8")


def _approval_decider(approval: Approval) -> ApprovalStatus:
    request = approval.request
    tool = str(request.get("toolName") or "tool")
    reason = str(request.get("reason") or "sensitive operation")
    if not sys.stdin.isatty():
        print(
            f"! denied approval for {tool}: non-interactive Ask mode; use "
            "--access full-access only if unrestricted execution is intended",
            file=sys.stderr,
            flush=True,
        )
        return ApprovalStatus.DENIED
    target = requested_session_target(request)
    print(
        f"\nApproval required for {tool}: {reason}\n"
        f"  y = allow once · a = always allow {target} this Session · "
        "anything else = deny\n> ",
        end="",
        file=sys.stderr,
        flush=True,
    )
    answer = sys.stdin.readline().strip().casefold()
    if answer in {"y", "yes"}:
        return ApprovalStatus.APPROVED_ONCE
    if answer in {"a", "always"}:
        return ApprovalStatus.APPROVED_SESSION
    return ApprovalStatus.DENIED


def _apply_profile(args: argparse.Namespace) -> None:
    """Map an explicit/env profile onto options carried to service or local runs."""
    raw = (getattr(args, "profile", None) or os.environ.get("DEEPCODE_PROFILE", "")).strip()
    if not raw:
        return
    from core.extension_api.profiles import resolve_profile
    from core.extension_api.runtime_bridge import profile_permission_mode

    profile = resolve_profile(raw)
    if getattr(args, "profile", None):
        os.environ["DEEPCODE_PROFILE"] = raw
    if args.max_iterations is None:
        args.max_iterations = profile.max_iterations
    if args.permission_mode is None and args.access is None:
        args.permission_mode = profile_permission_mode(profile)


def _result_payload(result, final_message, final_text, exit_code: int) -> dict:
    profile = result.turn.execution_profile
    return {
        "type": "result",
        "status": result.turn.status.value,
        "stopReason": getattr(final_message, "stop_reason", None),
        "finalText": final_text,
        "sessionId": result.session_id,
        "turnId": result.turn.id,
        "model": profile.model_id if profile else None,
        "effort": profile.reasoning_effort if profile else None,
        "workspace": result.workspace,
        "exitCode": exit_code,
    }


def _run(args: argparse.Namespace, *, shared_service: bool = True) -> int:
    _apply_profile(args)
    transcript_mode = TranscriptMode.parse(
        "verbose" if args.verbose else args.transcript
    )
    workspace = os.path.abspath(args.workspace) if args.workspace is not None else None
    prompt = args.prompt
    if prompt and prompt.startswith("/"):
        # Claude-Code-compatible custom prompt command (`/name args`). Built-in
        # slash commands are interactive-TUI only; headless treats them as
        # unknown and leaves them for the model, as before.
        expanded = custom_commands.expand_command(
            prompt, workspace, trusted=bool(args.trust)
        )
        if expanded is not None:
            prompt = expanded
    reasoning_effort = args.reasoning_effort
    if reasoning_effort is None or str(reasoning_effort).strip().lower() == "auto":
        from core.providers.effort_router import route_task_effort

        routed = route_task_effort(
            prompt,
            requested=reasoning_effort,
            model_id=args.model or os.environ.get("DEEPCODE_MODEL"),
        )
        if routed is not None:
            reasoning_effort = routed
    if not args.json:
        print(
            f"deepcode exec · workspace={workspace or '(stored Session workspace)'} "
            f"· access={args.access or 'inherit'}",
            file=sys.stderr,
            flush=True,
        )

    final_messages: list[str] = []
    final_message = None
    final_text = None
    projection: ExecEventProjection | None = None

    def emit_v2(payloads) -> None:
        for payload in payloads:
            print(json.dumps(payload, ensure_ascii=False), flush=True)

    if getattr(args, "json_events", None) == "v2":
        projection = ExecEventProjection(
            thread_id=args.resume or f"thr_{uuid4().hex[:12]}",
            turn_id=f"turn_{uuid4().hex[:12]}",
        )
        emit_v2(projection.start())

    def on_event(event) -> None:
        nonlocal final_message, final_text
        event_type = getattr(event.msg, "type", None)
        if event_type == "agent_message":
            final_text = event.msg.text
        elif event_type == "task_complete":
            final_message = event.msg
            if event.msg.final_text:
                final_text = event.msg.final_text
        if projection is not None:
            emit_v2(projection.project(event))
            final = _final_message_text(event)
            if final is not None:
                final_messages.append(final)
        elif args.json or getattr(args, "json_events", None) == "v1":
            print(json.dumps(serialize_event(event), ensure_ascii=False), flush=True)
            final = _final_message_text(event)
            if final is not None:
                final_messages.append(final)
        elif not args.json_result:
            final = _emit_human(event, transcript_mode)
            if final is not None:
                final_messages.append(final)

    def emit_result(payload: dict) -> None:
        if args.json_result:
            print(json.dumps(payload, ensure_ascii=False), flush=True)

    try:
        runner_options = {}
        if shared_service:
            from cli.service_turn import run_service_turn

            runner = run_service_turn
            runner_options["detach"] = args.detach
        else:
            from cli.headless_turn import run_headless_turn

            runner = run_headless_turn
        result = runner(
            HeadlessTurnOptions(
                prompt=prompt,
                workspace=workspace,
                resume_id=args.resume,
                connection_id=args.connection,
                model=args.model,
                reasoning_effort=reasoning_effort,
                skill_identifiers=tuple(args.skill),
                max_iterations=args.max_iterations,
                trust_workspace=args.trust,
                access_preset=parse_access_preset(args.access),
                agent_preset=args.preset,
                permission_mode=parse_permission_mode(args.permission_mode),
                additional_directories=tuple(args.additional_directories),
                auto_compact_window=getattr(args, "autocompact_normalized", None),
            ),
            on_event=on_event,
            decide_approval=_approval_decider,
            **runner_options,
        )
    except ConfigError as exc:
        message = format_config_error(exc)
        print(message, file=sys.stderr, flush=True)
        if projection is not None:
            emit_v2(projection.failure(message))
        emit_result(
            {
                "type": "result",
                "status": "error",
                "error": message,
                "exitCode": 1,
            }
        )
        return 1
    except (ApplicationError, OSError, ValueError) as exc:
        message = exc.user_message if isinstance(exc, ApplicationError) else str(exc)
        print(f"error: {message}", file=sys.stderr, flush=True)
        if projection is not None:
            emit_v2(projection.failure(message))
        emit_result(
            {
                "type": "result",
                "status": "error",
                "error": message,
                "exitCode": 1,
            }
        )
        return 1
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr, flush=True)
        if projection is not None:
            emit_v2(projection.failure("interrupted"))
        emit_result(
            {
                "type": "result",
                "status": "interrupted",
                "exitCode": 130,
            }
        )
        return 130

    if projection is not None and not projection.completed:
        emit_v2(
            projection.finish(
                stop_reason=result.turn.status.value,
                final_text=final_messages[-1] if final_messages else None,
            )
        )

    if args.last_message_file:
        if final_messages:
            _write_last_message(args.last_message_file, final_messages[-1])
        else:
            print(
                "! no final assistant message was produced; "
                f"{args.last_message_file} was not written",
                file=sys.stderr,
                flush=True,
            )

    print(
        f"session={result.session_id} · status={result.turn.status.value} "
        f"· model={result.turn.execution_profile.model_id if result.turn.execution_profile else 'unknown'} "
        f"· effort={result.turn.execution_profile.reasoning_effort if result.turn.execution_profile else 'auto'} "
        f"· workspace={result.workspace}",
        file=sys.stderr,
        flush=True,
    )
    if args.detach:
        print(
            json.dumps(
                {
                    "threadId": result.session_id,
                    "turnId": result.turn.id,
                    "status": result.turn.status.value,
                    "detached": True,
                }
            ),
            flush=True,
        )
        return 0
    exit_code = 0 if result.turn.status is TurnStatus.COMPLETED else 1
    emit_result(_result_payload(result, final_message, final_text, exit_code))
    return exit_code


def build_parser(*, shared_service: bool = True) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="deepcode exec",
        description="Run one durable coding Turn headlessly.",
    )
    parser.add_argument(
        "--detach",
        action="store_true",
        help="Submit to the service and return its task identity without waiting",
    )
    parser.add_argument("prompt", help="The coding task to perform.")
    parser.add_argument(
        "--workspace",
        "-w",
        default=None,
        help=(
            "Workspace for a new Session (default: current directory), or an "
            "explicit process-local override with --resume."
        ),
    )
    parser.add_argument(
        "--resume",
        metavar="SESSION_ID",
        help="Run this Turn in an existing canonical Session.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit one JSON event per line (NDJSON) instead of a transcript.",
    )
    parser.add_argument(
        "--json-events",
        choices=("v1", "v2"),
        default=None,
        help=(
            "Machine event contract. 'v2' adds thread/turn/item lifecycle, "
            "usage totals and willRetry; 'v1' keeps the legacy {id,msg} shape."
        ),
    )
    parser.add_argument(
        "--last-message-file",
        metavar="PATH",
        default=None,
        help=(
            "Write the final assistant answer to PATH. Progress still goes to "
            "stderr, so stdout stays answer-only in human mode."
        ),
    )
    parser.add_argument(
        "--json-result",
        action="store_true",
        help=(
            "Print one final result object on stdout after the run. With "
            "--json it follows the event stream; alone it is the only stdout "
            "line. Not used with --detach."
        ),
    )
    transcript = parser.add_mutually_exclusive_group()
    transcript.add_argument(
        "--transcript",
        choices=[mode.value for mode in TranscriptMode],
        default=TranscriptMode.NORMAL.value,
        help="Choose how much reasoning and tool detail to print.",
    )
    transcript.add_argument(
        "--verbose",
        action="store_true",
        help="Alias for --transcript verbose.",
    )
    parser.add_argument("--model", "-m", default=None, help="Override the model id.")
    parser.add_argument(
        "--connection",
        "-c",
        default=None,
        help="Use a named LLM connection from `deepcode provider list`.",
    )
    add_reasoning_effort_argument(parser)
    add_autocompact_argument(parser)
    add_access_preset_argument(parser)
    add_permission_mode_argument(parser)
    add_profile_argument(parser)
    add_workspace_trust_argument(parser)
    add_additional_directory_argument(parser)
    parser.add_argument(
        "--preset",
        default=None,
        metavar="ID",
        help=(
            "Agent preset for a new Session (persona + tool face); "
            "see `deepcode exec` docs or the TUI /preset list."
        ),
    )
    parser.add_argument(
        "--skill",
        action="append",
        default=[],
        metavar="ID_OR_NAME",
        help="Select a Skill for this Turn (repeatable, maximum 8).",
    )
    parser.set_defaults(max_iterations=None)
    if not shared_service:
        parser.add_argument(
            "--max-iterations", type=int, help="Optional model-sampling limit."
        )
    return parser


def main(argv: list[str] | None = None, *, shared_service: bool = True) -> int:
    parser = build_parser(shared_service=shared_service)
    args = parser.parse_args(argv)
    if args.detach and not shared_service:
        parser.error("--detach requires the shared service")
    if args.detach and args.last_message_file:
        parser.error("--last-message-file cannot be combined with --detach")
    if args.json and args.json_events:
        parser.error("--json and --json-events are mutually exclusive")
    if len(args.skill) > MAX_SELECTED_SKILLS:
        parser.error(f"--skill may be specified at most {MAX_SELECTED_SKILLS} times")
    try:
        args.autocompact_normalized = parse_autocompact_argument(args.autocompact)
    except ValueError as exc:
        parser.error(str(exc))
    return _run(args, shared_service=shared_service)


if __name__ == "__main__":
    raise SystemExit(main())
