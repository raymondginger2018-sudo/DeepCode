"""Deterministic JSON workflow DSL: validation, interpolation and execution."""

import asyncio
import json

import pytest

from core.application.workflow_dsl import (
    DslRunner,
    StepResult,
    WorkflowDslError,
    definition_digest,
    list_run_states,
    load_workflow,
    parse_workflow,
    read_run_state,
    render_template,
    resolve_inputs,
    run_state_path,
    run_state_payload,
    states_from_payload,
    write_run_state,
)


def _workflow() -> dict:
    return {
        "version": 1,
        "name": "plan-review",
        "description": "Draft, review, summarize.",
        "inputs": {"task": {"required": True}},
        "steps": [
            {"id": "plan", "prompt": "Plan: {{task}}", "output": "plan"},
            {
                "id": "review",
                "prompt": "Review:\n{{plan}}",
                "output": "review",
                "depends_on": ["plan"],
            },
            {"id": "summary", "prompt": "Summarize {{review}}", "output": "summary"},
        ],
    }


def test_parse_workflow_keeps_order_and_dependencies():
    definition = parse_workflow(_workflow())

    assert definition.name == "plan-review"
    assert [step.id for step in definition.steps] == ["plan", "review", "summary"]
    assert definition.steps[1].depends_on == ("plan",)
    assert definition.inputs["task"]["required"] is True
    assert definition.to_dict()["steps"][1]["depends_on"] == ["plan"]


def test_unknown_variable_is_rejected_at_parse_time():
    document = _workflow()
    document["steps"][0]["prompt"] = "Plan: {{missing}}"

    with pytest.raises(WorkflowDslError, match="unknown variable"):
        parse_workflow(document)


def test_duplicate_ids_outputs_and_forward_dependencies_are_rejected():
    document = _workflow()
    document["steps"][1]["id"] = "plan"
    with pytest.raises(WorkflowDslError, match="duplicate step id"):
        parse_workflow(document)

    document = _workflow()
    document["steps"][2]["output"] = "plan"
    with pytest.raises(WorkflowDslError, match="already in use"):
        parse_workflow(document)

    document = _workflow()
    document["steps"][0]["depends_on"] = ["summary"]
    with pytest.raises(WorkflowDslError, match="earlier step"):
        parse_workflow(document)


def test_unsupported_version_and_unknown_keys_are_rejected():
    with pytest.raises(WorkflowDslError, match="version"):
        parse_workflow({**_workflow(), "version": 99})

    document = _workflow()
    document["steps"][0]["loop"] = True
    with pytest.raises(WorkflowDslError, match="unsupported keys"):
        parse_workflow(document)


def test_resolve_inputs_applies_defaults_and_requires_marked_values():
    document = _workflow()
    document["inputs"]["style"] = {"default": "terse"}
    document["inputs"]["owner"] = {"required": True}
    definition = parse_workflow(document)

    with pytest.raises(WorkflowDslError, match="required input: task"):
        resolve_inputs(definition, {"owner": "me"})
    resolved = resolve_inputs(definition, {"task": "ship", "owner": "me"})
    assert resolved == {"task": "ship", "owner": "me", "style": "terse"}

    with pytest.raises(WorkflowDslError, match="unknown workflow inputs"):
        resolve_inputs(definition, {"task": "x", "owner": "y", "nope": "1"})


def test_render_template_replaces_whitespace_and_refuses_missing_values():
    assert render_template("A {{ task }} B", {"task": "x"}) == "A x B"
    assert render_template("A {{task}}", {"task": "x"}) == "A x"
    with pytest.raises(WorkflowDslError, match="missing value"):
        render_template("{{task}}", {})


def test_runner_is_sequential_and_interpolates_earlier_outputs():
    definition = parse_workflow(_workflow())
    seen: list[tuple[str, str]] = []

    async def executor(prompt: str, step_id: str) -> str:
        seen.append((step_id, prompt))
        return f"{step_id}-out"

    result = asyncio.run(
        DslRunner(executor).run(definition, {"task": "ship it"})
    )

    assert result.ok is True
    assert seen == [
        ("plan", "Plan: ship it"),
        ("review", "Review:\nplan-out"),
        ("summary", "Summarize review-out"),
    ]
    assert result.outputs["summary"] == "summary-out"
    assert [step.id for step in result.steps] == ["plan", "review", "summary"]


def test_runner_reports_a_failed_step_without_running_later_steps():
    definition = parse_workflow(_workflow())
    calls: list[str] = []

    async def executor(prompt: str, step_id: str) -> str:
        calls.append(step_id)
        if step_id == "review":
            raise RuntimeError("model unavailable")
        return f"{step_id}-out"

    result = asyncio.run(
        DslRunner(executor).run(definition, {"task": "x"})
    )

    assert result.ok is False
    assert calls == ["plan", "review"]
    assert result.outputs["plan"] == "plan-out"
    assert "review" not in result.outputs
    assert result.error is not None and "model unavailable" in result.error
    assert [step.id for step in result.steps] == ["plan"]


def _v2_workflow() -> dict:
    return {
        "version": 2,
        "name": "parallel-review",
        "inputs": {"task": {"required": True}},
        "steps": [
            {"id": "plan", "prompt": "Plan: {{task}}", "output": "plan"},
            {
                "parallel": [
                    {
                        "id": "risk",
                        "prompt": "Risks in {{plan}}",
                        "output": "risk",
                    },
                    {
                        "id": "tests",
                        "prompt": "Tests for {{plan}}",
                        "output": "tests",
                    },
                ]
            },
            {
                "id": "summary",
                "prompt": "Summary {{risk}} / {{tests}}",
                "output": "summary",
            },
        ],
    }


def test_parse_v2_parallel_groups_and_round_trip():
    definition = parse_workflow(_v2_workflow())

    assert [step.id for step in definition.steps] == [
        "plan",
        "risk",
        "tests",
        "summary",
    ]
    assert [step.stage for step in definition.steps] == [0, 1, 1, 2]
    rendered = definition.to_dict()
    assert rendered["version"] == 2
    assert "parallel" not in rendered["steps"][0]
    assert [item["id"] for item in rendered["steps"][1]["parallel"]] == [
        "risk",
        "tests",
    ]


def test_parallel_siblings_may_not_reference_each_other():
    document = _v2_workflow()
    document["steps"][1]["parallel"][0]["prompt"] = "Use {{tests}}"
    with pytest.raises(WorkflowDslError, match="unknown variable"):
        parse_workflow(document)

    document = _v2_workflow()
    document["steps"][1]["parallel"][0]["depends_on"] = ["tests"]
    with pytest.raises(WorkflowDslError, match="earlier step"):
        parse_workflow(document)


def test_parallel_members_run_concurrently():
    definition = parse_workflow(_v2_workflow())

    async def scenario():
        active = 0
        peak = 0
        both_started = asyncio.Event()

        async def executor(prompt: str, step_id: str) -> str:
            nonlocal active, peak
            if step_id in {"risk", "tests"}:
                active += 1
                peak = max(peak, active)
                if active == 2:
                    both_started.set()
                await asyncio.wait_for(both_started.wait(), timeout=2)
                active -= 1
            return f"{step_id}-out"

        result = await DslRunner(executor).run(
            definition, {"task": "x"}, max_parallel=2
        )
        return result, peak

    result, peak = asyncio.run(scenario())
    assert result.ok is True
    assert peak == 2


def test_retries_rerun_a_failed_step():
    document = _v2_workflow()
    document["steps"][0]["retries"] = 2
    definition = parse_workflow(document)
    calls: list[str] = []

    async def executor(prompt: str, step_id: str) -> str:
        calls.append(step_id)
        if step_id == "plan" and calls.count("plan") < 3:
            raise RuntimeError("flaky")
        return f"{step_id}-out"

    result = asyncio.run(
        DslRunner(executor).run(definition, {"task": "x"})
    )

    assert result.ok is True
    assert calls.count("plan") == 3


def test_retry_budget_is_bounded_and_reported():
    document = _v2_workflow()
    document["steps"][0]["retries"] = 1
    definition = parse_workflow(document)

    async def executor(prompt: str, step_id: str) -> str:
        raise RuntimeError("always down")

    result = asyncio.run(
        DslRunner(executor).run(definition, {"task": "x"})
    )

    assert result.ok is False
    assert result.error is not None
    assert "after 2 attempt(s)" in result.error
    assert "always down" in result.error


def test_json_outputs_are_parsed_and_usable_via_dotted_paths():
    document = {
        "version": 2,
        "name": "structured",
        "inputs": {"task": {"required": True}},
        "steps": [
            {
                "id": "review",
                "prompt": "Review {{task}}",
                "output": "review",
                "format": "json",
                "schema": {
                    "type": "object",
                    "required": ["verdict"],
                    "properties": {"verdict": {"type": "string"}},
                },
            },
            {
                "id": "fix",
                "prompt": "Verdict: {{review.verdict}}",
                "output": "fix",
            },
        ],
    }
    definition = parse_workflow(document)
    prompts: dict[str, str] = {}

    async def executor(prompt: str, step_id: str) -> str:
        prompts[step_id] = prompt
        if step_id == "review":
            return '{"verdict": "ok"}'
        return "fixed"

    result = asyncio.run(
        DslRunner(executor).run(definition, {"task": "ship"})
    )

    assert result.ok is True
    assert result.steps[0].data == {"verdict": "ok"}
    assert "JSON Schema" in prompts["review"]
    assert prompts["fix"] == "Verdict: ok"


def test_json_schema_violation_fails_the_step():
    document = {
        "version": 2,
        "name": "structured",
        "steps": [
            {
                "id": "review",
                "prompt": "Review",
                "output": "review",
                "format": "json",
                "schema": {"type": "object", "required": ["verdict"]},
            }
        ],
    }
    definition = parse_workflow(document)

    async def executor(prompt: str, step_id: str) -> str:
        return '{"other": 1}'

    result = asyncio.run(DslRunner(executor).run(definition, {}))

    assert result.ok is False
    assert result.error is not None
    assert "missing required key" in result.error


def test_run_state_round_trip_and_resume_skips_finished_steps(tmp_path):
    definition = parse_workflow(_v2_workflow())
    state = tmp_path / "state.json"
    write_run_state(
        state,
        run_state_payload(
            definition=definition,
            run_id="r1",
            workspace=str(tmp_path),
            status="failed",
            started_at="2026-01-01T00:00:00+00:00",
            inputs={"task": "x"},
            outputs={"plan": "plan-out"},
            steps=(StepResult(id="plan", output="plan", text="plan-out"),),
            error="risk: boom",
        ),
    )

    stored = read_run_state(state)
    assert stored["definitionDigest"] == definition_digest(definition)
    resume_steps = states_from_payload(stored)
    assert [result.id for result in resume_steps] == ["plan"]
    calls: list[str] = []

    async def executor(prompt: str, step_id: str) -> str:
        calls.append(step_id)
        return f"{step_id}-new"

    result = asyncio.run(
        DslRunner(executor).run(
            definition,
            {"task": "x"},
            resume_outputs=stored["outputs"],
            resume_steps=resume_steps,
        )
    )

    assert result.ok is True
    assert calls == ["risk", "tests", "summary"]
    assert result.outputs["plan"] == "plan-out"
    assert result.outputs["summary"] == "summary-new"


def test_list_run_states_reads_newest_first(tmp_path):
    definition = parse_workflow(_workflow())
    for run_id in ("a", "b"):
        write_run_state(
            run_state_path(tmp_path, definition.name, run_id),
            run_state_payload(
                definition=definition,
                run_id=run_id,
                workspace=str(tmp_path),
                status="completed",
                started_at="2026-01-01T00:00:00+00:00",
                inputs={"task": "x"},
                outputs={},
                steps=(),
            ),
        )

    runs = list_run_states(tmp_path, limit=5)

    assert [run["runId"] for run in runs] == ["b", "a"]
    assert runs[0]["path"].endswith("b.json")


def test_cli_run_persists_state_and_resumes(tmp_path, monkeypatch, capsys):
    import cli.workflow_dsl_cli as workflow_cli

    path = tmp_path / "flow.json"
    path.write_text(json.dumps(_v2_workflow()), encoding="utf-8")
    state = tmp_path / "run.json"
    fail = {"armed": True}
    calls: list[str] = []

    class FakeExecutor:
        def __init__(self, **kwargs) -> None:
            self.kwargs = kwargs

        async def __call__(self, prompt: str, step_id: str) -> str:
            calls.append(step_id)
            if step_id == "plan" and fail["armed"]:
                raise RuntimeError("model down")
            return f"{step_id}-out"

    monkeypatch.setattr(workflow_cli, "_HeadlessExecutor", FakeExecutor)

    code = workflow_cli.run(
        [
            "run",
            str(path),
            "--workspace",
            str(tmp_path),
            "--input",
            "task=x",
            "--state",
            str(state),
            "--json",
        ]
    )
    assert code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "failed"
    assert payload["statePath"] == str(state)
    assert read_run_state(state)["status"] == "failed"

    fail["armed"] = False
    calls.clear()
    code = workflow_cli.run(
        [
            "run",
            str(path),
            "--workspace",
            str(tmp_path),
            "--resume",
            str(state),
            "--json",
        ]
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "completed"
    assert calls == ["plan", "risk", "tests", "summary"]
    assert read_run_state(state)["status"] == "completed"


def test_cli_no_state_and_already_completed_resume(tmp_path, monkeypatch, capsys):
    import cli.workflow_dsl_cli as workflow_cli

    path = tmp_path / "flow.json"
    path.write_text(json.dumps(_v2_workflow()), encoding="utf-8")

    class FakeExecutor:
        def __init__(self, **kwargs) -> None:
            self.kwargs = kwargs

        async def __call__(self, prompt: str, step_id: str) -> str:
            return f"{step_id}-out"

    monkeypatch.setattr(workflow_cli, "_HeadlessExecutor", FakeExecutor)

    code = workflow_cli.run(
        [
            "run",
            str(path),
            "--workspace",
            str(tmp_path),
            "--input",
            "task=x",
            "--no-state",
            "--json",
        ]
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["statePath"] is None
    assert list((tmp_path / ".deepcode").glob("workflows/runs/*.json")) == []

    state = tmp_path / "done.json"
    code = workflow_cli.run(
        [
            "run",
            str(path),
            "--workspace",
            str(tmp_path),
            "--input",
            "task=x",
            "--state",
            str(state),
            "--json",
        ]
    )
    assert code == 0
    capsys.readouterr()
    code = workflow_cli.run(
        [
            "run",
            str(path),
            "--workspace",
            str(tmp_path),
            "--resume",
            str(state),
            "--json",
        ]
    )
    assert code == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["status"] == "completed"
    assert "already completed" in captured.err


def test_load_workflow_reads_utf8_json_and_cli_inspect(tmp_path, capsys):
    from cli.workflow_dsl_cli import run as cli_run

    path = tmp_path / "flow.json"
    path.write_text(json.dumps(_workflow()), encoding="utf-8")
    definition = load_workflow(path)
    assert definition.name == "plan-review"

    assert cli_run(["inspect", str(path), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["name"] == "plan-review"
    assert [step["id"] for step in payload["steps"]] == [
        "plan",
        "review",
        "summary",
    ]

    assert cli_run(["validate", str(path)]) == 0
    assert "is valid" in capsys.readouterr().out
