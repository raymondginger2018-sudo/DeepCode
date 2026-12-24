"""``deepcode workflow validate|inspect|run`` for the deterministic DSL."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from core.application.workflow_dsl import (
    MAX_PARALLEL,
    DslRunner,
    DslRunResult,
    StepResult,
    WorkflowDefinition,
    WorkflowDslError,
    WorkflowStep,
    definition_digest,
    load_workflow,
    new_run_id,
    read_run_state,
    resolve_inputs,
    run_state_path,
    run_state_payload,
    states_from_payload,
    write_run_state,
)


def _parse_inputs(values: list[str]) -> dict[str, str]:
    inputs: dict[str, str] = {}
    for value in values:
        name, separator, text = value.partition("=")
        if not separator or not name.strip():
            raise WorkflowDslError(f"--input expects name=value, got {value!r}")
        inputs[name.strip()] = text
    return inputs


class _HeadlessExecutor:
    """One fresh headless Turn per step; returns the final answer text."""

    def __init__(
        self,
        *,
        workspace: str,
        trust: bool,
        model: str | None,
        max_iterations: int | None,
    ) -> None:
        self.workspace = workspace
        self.trust = trust
        self.model = model
        self.max_iterations = max_iterations

    async def __call__(self, prompt: str, step_id: str) -> str:
        return await asyncio.to_thread(self._run, prompt, step_id)

    def _run(self, prompt: str, step_id: str) -> str:
        from cli.headless_turn import run_headless_turn
        from cli.thread_client import HeadlessTurnOptions

        answer = ""

        def on_event(event) -> None:
            nonlocal answer
            msg = event.msg
            if getattr(msg, "type", None) == "task_complete":
                answer = getattr(msg, "final_text", None) or answer
            elif getattr(msg, "type", None) == "agent_message":
                phase = getattr(msg, "phase", None)
                value = getattr(phase, "value", phase)
                if value == "final_answer":
                    answer = msg.text

        run_headless_turn(
            HeadlessTurnOptions(
                prompt=prompt,
                workspace=self.workspace,
                trust_workspace=self.trust,
                model=self.model,
                max_iterations=self.max_iterations,
            ),
            on_event=on_event,
        )
        if not answer.strip():
            raise WorkflowDslError(
                f"step {step_id!r} failed: the model returned no final answer"
            )
        return answer


def _definition_summary(definition: WorkflowDefinition) -> dict[str, Any]:
    return {
        "version": definition.version,
        "name": definition.name,
        "description": definition.description,
        "inputs": {
            name: dict(spec) for name, spec in definition.inputs.items()
        },
        "steps": [
            {
                "index": index,
                "id": step.id,
                "output": step.output,
                "depends_on": list(step.depends_on),
                "stage": step.stage,
                "retries": step.retries,
                "format": "json" if step.json_output else "text",
                "schema": dict(step.json_schema)
                if step.json_schema is not None
                else None,
            }
            for index, step in enumerate(definition.steps, start=1)
        ],
    }


def _run_result_payload(
    result: DslRunResult, *, state_path: str | None, warning: str | None
) -> dict[str, Any]:
    return {
        "status": result.status,
        "error": result.error,
        "outputs": dict(result.outputs),
        "steps": [
            {
                "id": step.id,
                "output": step.output,
                "text": step.text,
                "data": step.data,
            }
            for step in result.steps
        ],
        "statePath": state_path,
        "stateWarning": warning,
    }


def _progress_printer(index: int, total: int, step: WorkflowStep) -> None:
    print(f"[{index}/{total}] {step.id}", file=sys.stderr, flush=True)


def _state_writer(path: Path | None, warnings: list[str]):
    def write(payload: dict[str, Any]) -> None:
        if path is None:
            return
        try:
            write_run_state(path, payload)
        except OSError as exc:
            message = f"cannot write run state: {exc}"
            if message not in warnings:
                warnings.append(message)
                print(f"warning: {message}", file=sys.stderr)

    return write


def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="deepcode workflow",
        description="Validate, inspect, and run deterministic JSON workflows.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (
        ("validate", "Check a workflow file without running it."),
        ("inspect", "Show a workflow's inputs and ordered steps."),
    ):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("file", type=Path)
        command.add_argument("--json", action="store_true")
    runner = commands.add_parser("run", help="Run a workflow sequentially.")
    runner.add_argument("file", type=Path)
    runner.add_argument(
        "--input",
        action="append",
        default=[],
        metavar="NAME=VALUE",
        help="Supply a workflow input (repeatable).",
    )
    runner.add_argument("--workspace", type=Path, default=Path.cwd())
    runner.add_argument(
        "--trust",
        action="store_true",
        help="Trust the workspace so the agent may run tools there.",
    )
    runner.add_argument("--model")
    runner.add_argument("--max-iterations", type=int)
    runner.add_argument(
        "--max-parallel",
        type=int,
        default=4,
        choices=range(1, MAX_PARALLEL + 1),
        metavar="N",
        help=f"Run at most N steps of a parallel group at once (1-{MAX_PARALLEL}).",
    )
    runner.add_argument(
        "--state",
        type=Path,
        help="Where to write run state (default: <workspace>/.deepcode/workflows/runs).",
    )
    runner.add_argument(
        "--resume",
        type=Path,
        metavar="STATE",
        help="Resume a previous run from its state file.",
    )
    runner.add_argument(
        "--no-state",
        action="store_true",
        help="Do not persist run state.",
    )
    runner.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    try:
        definition = load_workflow(args.file)
    except WorkflowDslError as exc:
        print(f"invalid workflow: {exc}", file=sys.stderr)
        return 2

    if args.command == "validate":
        if args.json:
            print(
                json.dumps(
                    {"valid": True, **_definition_summary(definition)},
                    ensure_ascii=False,
                )
            )
        else:
            print(
                f"Workflow {definition.name!r} is valid: "
                f"{len(definition.steps)} step(s), "
                f"{len(definition.inputs)} input(s)."
            )
        return 0

    if args.command == "inspect":
        if args.json:
            print(
                json.dumps(
                    _definition_summary(definition),
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0
        print(f"Workflow: {definition.name}")
        if definition.description:
            print(f"  {definition.description}")
        if definition.inputs:
            print("Inputs:")
            for name, spec in definition.inputs.items():
                flags = "required" if spec.get("required") else "optional"
                default = (
                    f", default={spec['default']!r}"
                    if "default" in spec
                    else ""
                )
                print(f"  {name}: {flags}{default}")
        print("Steps:")
        stages = sorted({step.stage for step in definition.steps})
        for stage in stages:
            group = [
                step for step in definition.steps if step.stage == stage
            ]
            suffix = " (parallel)" if len(group) > 1 else ""
            print(f"  stage {stage + 1}{suffix}:")
            for step in group:
                deps = (
                    f" after {', '.join(step.depends_on)}"
                    if step.depends_on
                    else ""
                )
                extra = f", retries={step.retries}" if step.retries else ""
                fmt = ", json" if step.json_output else ""
                print(
                    f"    {step.id} -> {step.output}{deps}{extra}{fmt}"
                )
        return 0

    try:
        supplied = _parse_inputs(args.input)
    except WorkflowDslError as exc:
        parser.error(str(exc))
    try:
        workspace = args.workspace.expanduser().resolve(strict=True)
    except OSError as exc:
        print(f"invalid workspace: {exc}", file=sys.stderr)
        return 2

    resume_payload: dict[str, Any] | None = None
    resume_steps: tuple[StepResult, ...] = ()
    resume_outputs: dict[str, Any] = {}
    state_path: Path | None = None
    if args.resume is not None:
        try:
            resume_payload = read_run_state(args.resume)
        except WorkflowDslError as exc:
            print(f"cannot resume: {exc}", file=sys.stderr)
            return 2
        stored_digest = resume_payload.get("definitionDigest")
        if stored_digest and stored_digest != definition_digest(definition):
            print(
                "cannot resume: this state file belongs to a different "
                "workflow definition",
                file=sys.stderr,
            )
            return 2
        resume_steps = states_from_payload(resume_payload)
        raw_outputs = resume_payload.get("outputs")
        if isinstance(raw_outputs, dict):
            resume_outputs = dict(raw_outputs)
        raw_inputs = resume_payload.get("inputs")
        if isinstance(raw_inputs, dict) and not args.input:
            supplied = {
                str(key): str(value) for key, value in raw_inputs.items()
            }
        state_path = args.resume
        status = resume_payload.get("status")
        if status == "completed":
            print(
                f"Run {resume_payload.get('runId', '')} is already "
                "completed; nothing to do.",
                file=sys.stderr,
            )
            if args.json:
                print(
                    json.dumps(
                        _run_result_payload(
                            DslRunResult(
                                status="completed",
                                outputs=resume_outputs,
                                steps=resume_steps,
                            ),
                            state_path=str(state_path),
                            warning=None,
                        ),
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            return 0
    elif args.state is not None:
        state_path = args.state
    elif not args.no_state:
        state_path = run_state_path(workspace, definition.name, new_run_id())

    warnings: list[str] = []
    writer = _state_writer(state_path, warnings)
    run_id = (
        str(resume_payload.get("runId"))
        if isinstance(resume_payload, dict)
        and resume_payload.get("runId")
        else (state_path.stem if state_path else new_run_id())
    )
    started_at = (
        str(resume_payload.get("startedAt"))
        if isinstance(resume_payload, dict)
        and resume_payload.get("startedAt")
        else datetime.now(UTC).isoformat()
    )

    def build_payload(
        status: str,
        *,
        inputs: dict[str, Any],
        outputs: dict[str, Any],
        steps: tuple[StepResult, ...],
        error: str | None,
    ) -> dict[str, Any]:
        return run_state_payload(
            definition=definition,
            run_id=run_id,
            workspace=str(workspace),
            status=status,
            started_at=started_at,
            inputs=inputs,
            outputs=outputs,
            steps=steps,
            error=error,
        )

    try:
        resolved_inputs = dict(resolve_inputs(definition, supplied))
    except WorkflowDslError as exc:
        print(f"invalid inputs: {exc}", file=sys.stderr)
        return 2

    def checkpoint(
        steps: tuple[StepResult, ...], outputs: dict[str, Any]
    ) -> None:
        writer(
            build_payload(
                "running",
                inputs=resolved_inputs,
                outputs=outputs,
                steps=steps,
                error=None,
            )
        )

    writer(
        build_payload(
            "running",
            inputs=resolved_inputs,
            outputs=resume_outputs,
            steps=resume_steps,
            error=None,
        )
    )

    executor = _HeadlessExecutor(
        workspace=str(workspace),
        trust=args.trust,
        model=args.model,
        max_iterations=args.max_iterations,
    )
    runner_impl = DslRunner(executor)
    try:
        result = asyncio.run(
            runner_impl.run(
                definition,
                supplied,
                progress=None if args.json else _progress_printer,
                checkpoint=checkpoint,
                resume_outputs=resume_outputs,
                resume_steps=resume_steps,
                max_parallel=args.max_parallel,
            )
        )
    except WorkflowDslError as exc:
        print(f"invalid workflow run: {exc}", file=sys.stderr)
        return 2

    writer(
        build_payload(
            result.status,
            inputs=resolved_inputs,
            outputs=dict(result.outputs),
            steps=result.steps,
            error=result.error,
        )
    )

    if args.json:
        print(
            json.dumps(
                _run_result_payload(
                    result,
                    state_path=str(state_path) if state_path else None,
                    warning=warnings[0] if warnings else None,
                ),
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        for step in result.steps:
            print(f"== {step.id} ({step.output}) ==")
            print(step.text)
        if result.error:
            print(f"failed: {result.error}", file=sys.stderr)
        if state_path is not None:
            print(f"state: {state_path}", file=sys.stderr)
    return 0 if result.ok else 1


__all__ = ["run"]
