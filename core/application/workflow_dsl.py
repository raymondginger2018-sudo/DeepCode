"""Deterministic workflow DSL: parse, validate, and run ordered stages.

A workflow file is JSON. Version 2 adds parallel groups, per-step retries,
structured JSON outputs and persisted run state::

    {
      "version": 2,
      "name": "plan-review",
      "inputs": {"task": {"required": true}},
      "steps": [
        {"id": "plan", "prompt": "Draft a plan: {{task}}", "output": "plan"},
        {"parallel": [
          {"id": "risk", "prompt": "List risks in:\\n{{plan}}", "output": "risk"},
          {"id": "test", "prompt": "List tests for:\\n{{plan}}", "output": "test"}
        ]},
        {"id": "summary",
         "prompt": "Summarize {{risk}} and {{test}}",
         "output": "summary",
         "format": "json",
         "schema": {"type": "object", "required": ["summary"]},
         "retries": 1}
      ]
    }

Steps run stage by stage. A ``{"parallel": [...]}`` item runs its members
concurrently; members may only use values produced by earlier stages, never a
sibling's output. ``{{ name }}`` interpolates inputs and earlier outputs;
dotted paths (``{{ review.verdict }}``) read structured JSON outputs. Unknown
references fail at parse time. The runner takes an injectable async executor,
which keeps execution order deterministic and testable.

Version 1 files (a flat list of steps) remain valid. Run state is written by
the CLI under ``<workspace>/.deepcode/workflows/runs`` so ``/workflows`` can
show progress and a failed run can resume without repeating finished stages.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

DSL_VERSION = 2
SUPPORTED_VERSIONS = (1, 2)
MAX_STEPS = 64
MAX_RETRIES = 5
MAX_PARALLEL = 8
MAX_SCHEMA_CHARS = 8_000
_STATE_SCHEMA_VERSION = 1
_MAX_STATE_TEXT = 200_000
_IDENTIFIER = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_VARIABLE = re.compile(
    r"\{\{\s*([A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*)\s*\}\}"
)
_JSON_TYPES = {"object", "array", "string", "number", "integer", "boolean", "null"}

StepExecutor = Callable[[str, str], Awaitable[str]]
ProgressCallback = Callable[[int, int, "WorkflowStep"], None]
CheckpointCallback = Callable[
    [tuple["StepResult", ...], Mapping[str, Any]], None
]


class WorkflowDslError(ValueError):
    """A workflow file is malformed or references a value it cannot have."""


@dataclass(frozen=True, slots=True)
class WorkflowStep:
    id: str
    prompt: str
    output: str
    depends_on: tuple[str, ...] = ()
    stage: int = 0
    retries: int = 0
    json_output: bool = False
    json_schema: Mapping[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class WorkflowDefinition:
    name: str
    steps: tuple[WorkflowStep, ...]
    description: str = ""
    inputs: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    version: int = DSL_VERSION

    def to_dict(self) -> dict[str, Any]:
        items: list[dict[str, Any]] = []
        index = 0
        while index < len(self.steps):
            stage = self.steps[index].stage
            group: list[WorkflowStep] = []
            while index < len(self.steps) and self.steps[index].stage == stage:
                group.append(self.steps[index])
                index += 1
            rendered = [_step_dict(step, self.version) for step in group]
            items.append(
                rendered[0] if len(rendered) == 1 else {"parallel": rendered}
            )
        return {
            "version": self.version,
            "name": self.name,
            "description": self.description,
            "inputs": {name: dict(spec) for name, spec in self.inputs.items()},
            "steps": items,
        }


@dataclass(frozen=True, slots=True)
class StepResult:
    id: str
    output: str
    text: str
    data: Any = None


@dataclass(frozen=True, slots=True)
class DslRunResult:
    status: Literal["completed", "failed"]
    outputs: Mapping[str, Any]
    steps: tuple[StepResult, ...]
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.status == "completed"


def _step_dict(step: WorkflowStep, version: int) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": step.id,
        "prompt": step.prompt,
        "output": step.output,
        "depends_on": list(step.depends_on),
    }
    if version >= 2:
        if step.retries:
            data["retries"] = step.retries
        if step.json_output:
            data["format"] = "json"
            if step.json_schema is not None:
                data["schema"] = dict(step.json_schema)
    return data


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise WorkflowDslError(message)


def _identifier(value: Any, label: str) -> str:
    _require(isinstance(value, str), f"{label} must be a string")
    text = value.strip()
    _require(
        bool(_IDENTIFIER.match(text)),
        f"{label} is not a valid identifier: {value!r}",
    )
    return text


def _unknown_keys(
    value: Mapping[str, Any], allowed: set[str], label: str
) -> None:
    extra = sorted(set(value) - allowed)
    _require(not extra, f"{label} has unsupported keys: {', '.join(extra)}")


def _parse_schema(schema: Any, label: str) -> dict[str, Any]:
    _require(isinstance(schema, Mapping), f"{label} must be an object")
    declared = schema.get("type")
    if declared is not None:
        _require(
            isinstance(declared, str) and declared in _JSON_TYPES,
            f"{label}.type must be one of {', '.join(sorted(_JSON_TYPES))}",
        )
    required = schema.get("required")
    if required is not None:
        _require(
            isinstance(required, list)
            and all(isinstance(item, str) for item in required),
            f"{label}.required must be an array of strings",
        )
    properties = schema.get("properties")
    if properties is not None:
        _require(
            isinstance(properties, Mapping),
            f"{label}.properties must be an object",
        )
        for name, child in properties.items():
            _parse_schema(child, f"{label}.properties.{name}")
    items = schema.get("items")
    if items is not None:
        _parse_schema(items, f"{label}.items")
    enum = schema.get("enum")
    if enum is not None:
        _require(isinstance(enum, list), f"{label}.enum must be an array")
    return dict(schema)


def _parse_step(
    raw: Any,
    label: str,
    *,
    stage: int,
    version: int,
    inputs: Mapping[str, Mapping[str, Any]],
    seen_ids: set[str],
    used_outputs: set[str],
    available: set[str],
) -> WorkflowStep:
    _require(isinstance(raw, Mapping), f"{label} must be an object")
    allowed = {"id", "prompt", "output", "depends_on"}
    if version >= 2:
        allowed |= {"retries", "format", "schema"}
    _unknown_keys(raw, allowed, label)
    step_id = _identifier(raw.get("id"), f"{label}.id")
    _require(step_id not in seen_ids, f"duplicate step id: {step_id}")
    prompt = raw.get("prompt")
    _require(
        isinstance(prompt, str) and prompt.strip(),
        f"{label}.prompt must not be empty",
    )
    output = _identifier(raw.get("output", step_id), f"{label}.output")
    _require(
        output not in inputs and output not in used_outputs,
        f"output name is already in use: {output}",
    )
    raw_deps = raw.get("depends_on", [])
    _require(isinstance(raw_deps, list), f"{label}.depends_on must be a list")
    depends_on: list[str] = []
    for dependency in raw_deps:
        dep = _identifier(dependency, f"{label}.depends_on")
        _require(
            dep in seen_ids,
            f"{label} depends on an earlier step that does not exist: {dep}",
        )
        if dep not in depends_on:
            depends_on.append(dep)

    retries = 0
    if version >= 2 and "retries" in raw:
        value = raw["retries"]
        _require(
            isinstance(value, int) and not isinstance(value, bool),
            f"{label}.retries must be an integer",
        )
        _require(
            0 <= value <= MAX_RETRIES,
            f"{label}.retries must be between 0 and {MAX_RETRIES}",
        )
        retries = value

    json_output = False
    json_schema: dict[str, Any] | None = None
    if version >= 2:
        format_value = raw.get("format")
        if format_value is not None:
            _require(
                format_value in {"text", "json"},
                f"{label}.format must be text or json",
            )
            json_output = format_value == "json"
        if "schema" in raw:
            _require(json_output, f"{label}.schema requires format json")
            json_schema = _parse_schema(raw["schema"], f"{label}.schema")
            _require(
                len(json.dumps(json_schema, ensure_ascii=False))
                <= MAX_SCHEMA_CHARS,
                f"{label}.schema is too large",
            )

    for variable in _VARIABLE.findall(prompt):
        root = variable.split(".", 1)[0]
        _require(
            root in available,
            f"{label} references unknown variable {variable!r}",
        )

    return WorkflowStep(
        id=step_id,
        prompt=prompt,
        output=output,
        depends_on=tuple(depends_on),
        stage=stage,
        retries=retries,
        json_output=json_output,
        json_schema=json_schema,
    )


def parse_workflow(source: Mapping[str, Any]) -> WorkflowDefinition:
    """Validate a decoded workflow document and return its definition."""

    _require(isinstance(source, Mapping), "workflow must be an object")
    _unknown_keys(
        source,
        {"version", "name", "description", "inputs", "steps"},
        "workflow",
    )
    version = source.get("version", 1)
    _require(
        version in SUPPORTED_VERSIONS,
        f"unsupported workflow version: {version!r}",
    )
    name = source.get("name")
    _require(isinstance(name, str) and name.strip(), "name must not be empty")
    description = source.get("description", "")
    _require(isinstance(description, str), "description must be a string")

    raw_inputs = source.get("inputs", {})
    _require(isinstance(raw_inputs, Mapping), "inputs must be an object")
    inputs: dict[str, dict[str, Any]] = {}
    for input_name, spec in raw_inputs.items():
        key = _identifier(input_name, "input name")
        _require(isinstance(spec, Mapping), f"input {key} must be an object")
        _unknown_keys(
            spec, {"required", "default", "description"}, f"input {key}"
        )
        required = spec.get("required", False)
        _require(
            isinstance(required, bool),
            f"input {key}.required must be a boolean",
        )
        default = spec.get("default")
        _require(
            default is None or isinstance(default, str),
            f"input {key}.default must be a string",
        )
        detail = spec.get("description", "")
        _require(
            isinstance(detail, str),
            f"input {key}.description must be a string",
        )
        cleaned: dict[str, Any] = {"required": required}
        if default is not None:
            cleaned["default"] = default
        if detail:
            cleaned["description"] = detail
        inputs[key] = cleaned

    raw_steps = source.get("steps")
    _require(
        isinstance(raw_steps, list) and raw_steps,
        "steps must be a non-empty list",
    )

    steps: list[WorkflowStep] = []
    seen_ids: set[str] = set()
    used_outputs: set[str] = set()
    available = set(inputs)
    for stage, item in enumerate(raw_steps):
        label = f"steps[{stage}]"
        if isinstance(item, Mapping) and "parallel" in item:
            _require(version >= 2, f"{label}.parallel requires version 2")
            _unknown_keys(item, {"parallel"}, label)
            members = item["parallel"]
            _require(
                isinstance(members, list) and members,
                f"{label}.parallel must be a non-empty list",
            )
            _require(
                len(members) <= MAX_PARALLEL,
                f"{label}.parallel has more than {MAX_PARALLEL} steps",
            )
        else:
            members = [item]
        stage_outputs: set[str] = set()
        for member_index, member in enumerate(members):
            member_label = (
                label
                if len(members) == 1
                else f"{label}.parallel[{member_index}]"
            )
            step = _parse_step(
                member,
                member_label,
                stage=stage,
                version=version,
                inputs=inputs,
                seen_ids=seen_ids,
                used_outputs=used_outputs,
                available=set(available),
            )
            _require(
                step.output not in stage_outputs,
                f"duplicate output in parallel group: {step.output}",
            )
            stage_outputs.add(step.output)
            used_outputs.add(step.output)
            steps.append(step)
        _require(
            len(steps) <= MAX_STEPS,
            f"workflow has more than {MAX_STEPS} steps",
        )
        seen_ids.update(step.id for step in steps if step.stage == stage)
        available.update(stage_outputs)

    return WorkflowDefinition(
        name=name.strip(),
        description=description.strip(),
        inputs=inputs,
        steps=tuple(steps),
        version=version,
    )


def load_workflow(path: str | Path) -> WorkflowDefinition:
    """Read and validate one JSON workflow file."""

    file_path = Path(path).expanduser()
    try:
        text = file_path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise WorkflowDslError(f"cannot read workflow file: {file_path}") from exc
    try:
        document = json.loads(text)
    except json.JSONDecodeError as exc:
        raise WorkflowDslError(
            f"workflow is not valid JSON ({exc.lineno}:{exc.colno}): {exc.msg}"
        ) from exc
    return parse_workflow(document)


def _lookup(path: str, variables: Mapping[str, Any]) -> Any:
    parts = path.split(".")
    if parts[0] not in variables:
        raise WorkflowDslError(f"missing value for variable {path!r}")
    value: Any = variables[parts[0]]
    for part in parts[1:]:
        if isinstance(value, Mapping) and part in value:
            value = value[part]
        elif isinstance(value, list) and part.isdigit():
            index = int(part)
            if index >= len(value):
                raise WorkflowDslError(
                    f"missing value for variable {path!r}"
                )
            value = value[index]
        else:
            raise WorkflowDslError(f"missing value for variable {path!r}")
    return value


def render_template(template: str, variables: Mapping[str, Any]) -> str:
    """Replace ``{{ name }}`` with values, refusing a missing variable."""

    def replace(match: re.Match[str]) -> str:
        value = _lookup(match.group(1), variables)
        if isinstance(value, str):
            return value
        return json.dumps(value, ensure_ascii=False)

    return _VARIABLE.sub(replace, template)


def resolve_inputs(
    definition: WorkflowDefinition,
    supplied: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Merge supplied inputs with defaults; reject missing/unknown names."""

    values = {str(key): str(value) for key, value in (supplied or {}).items()}
    unknown = sorted(set(values) - set(definition.inputs))
    if unknown:
        raise WorkflowDslError(
            f"unknown workflow inputs: {', '.join(unknown)}"
        )
    resolved: dict[str, str] = {}
    for name, spec in definition.inputs.items():
        if name in values:
            resolved[name] = values[name]
        elif "default" in spec:
            resolved[name] = str(spec["default"])
        elif spec.get("required"):
            raise WorkflowDslError(f"missing required input: {name}")
        else:
            resolved[name] = ""
    return resolved


def _matches_type(value: Any, expected: str) -> bool:
    if expected == "object":
        return isinstance(value, Mapping)
    if expected == "array":
        return isinstance(value, list)
    if expected == "string":
        return isinstance(value, str)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "null":
        return value is None
    return True


def _validate_value(value: Any, schema: Mapping[str, Any], path: str) -> None:
    expected = schema.get("type")
    if isinstance(expected, str) and not _matches_type(value, expected):
        raise WorkflowDslError(
            f"{path} must be {expected}, got {type(value).__name__}"
        )
    enum = schema.get("enum")
    if isinstance(enum, list) and value not in enum:
        raise WorkflowDslError(f"{path} is not one of the allowed values")
    if isinstance(value, Mapping):
        required = schema.get("required")
        if isinstance(required, list):
            for name in required:
                _require(name in value, f"{path} is missing required key {name!r}")
        properties = schema.get("properties")
        if isinstance(properties, Mapping):
            for name, child in properties.items():
                if name in value and isinstance(child, Mapping):
                    _validate_value(value[name], child, f"{path}.{name}")
    if isinstance(value, list):
        items = schema.get("items")
        if isinstance(items, Mapping):
            for index, item in enumerate(value):
                _validate_value(item, items, f"{path}[{index}]")


def _json_instruction(
    prompt: str, schema: Mapping[str, Any] | None
) -> str:
    if schema is None:
        return prompt + (
            "\n\nRespond with a single valid JSON value and no other text."
        )
    encoded = json.dumps(schema, ensure_ascii=False, sort_keys=True)
    return prompt + (
        "\n\nRespond with a single valid JSON value and no other text. "
        "It must satisfy this JSON Schema:\n" + encoded
    )


def _parse_json_output(
    text: str, step: WorkflowStep
) -> Any:
    try:
        value = json.loads(text)
    except json.JSONDecodeError as exc:
        raise WorkflowDslError(
            f"invalid JSON output ({exc.lineno}:{exc.colno}): {exc.msg}"
        ) from exc
    if step.json_schema is not None:
        _validate_value(value, step.json_schema, "$")
    return value


class DslRunner:
    """Run a definition stage by stage with an injected async executor."""

    def __init__(self, executor: StepExecutor) -> None:
        self._executor = executor

    async def run(
        self,
        definition: WorkflowDefinition,
        supplied: Mapping[str, str] | None = None,
        *,
        progress: ProgressCallback | None = None,
        checkpoint: CheckpointCallback | None = None,
        resume_outputs: Mapping[str, Any] | None = None,
        resume_steps: tuple[StepResult, ...] = (),
        max_parallel: int = 4,
    ) -> DslRunResult:
        values: dict[str, Any] = dict(resolve_inputs(definition, supplied))
        for result in resume_steps:
            values[result.output] = (
                result.data if result.data is not None else result.text
            )
        if resume_outputs:
            values.update(resume_outputs)
        result_map: dict[str, StepResult] = {
            result.id: result for result in resume_steps
        }
        completed_outputs = set(resume_outputs or ())
        total = len(definition.steps)
        stage_indexes = sorted({step.stage for step in definition.steps})
        semaphore = asyncio.Semaphore(
            max(1, min(max_parallel, MAX_PARALLEL))
        )

        async def execute(
            step: WorkflowStep, snapshot: Mapping[str, Any]
        ) -> StepResult:
            async with semaphore:
                return await self._execute_step(step, snapshot)

        for stage in stage_indexes:
            pending = [
                step
                for step in definition.steps
                if step.stage == stage
                and step.id not in result_map
                and step.output not in completed_outputs
            ]
            if not pending:
                continue
            for step in pending:
                if progress is not None:
                    progress(definition.steps.index(step) + 1, total, step)
            outcomes = await asyncio.gather(
                *(execute(step, dict(values)) for step in pending),
                return_exceptions=True,
            )
            failures: list[str] = []
            for step, outcome in zip(pending, outcomes):
                if isinstance(outcome, BaseException):
                    failures.append(f"{step.id}: {outcome}")
                    continue
                result_map[step.id] = outcome
                values[step.output] = (
                    outcome.data if outcome.data is not None else outcome.text
                )
                completed_outputs.add(step.output)
            ordered = tuple(
                result_map[step.id]
                for step in definition.steps
                if step.id in result_map
            )
            if checkpoint is not None:
                checkpoint(ordered, dict(values))
            if failures:
                return DslRunResult(
                    status="failed",
                    outputs=dict(values),
                    steps=ordered,
                    error="; ".join(failures),
                )

        ordered = tuple(
            result_map[step.id]
            for step in definition.steps
            if step.id in result_map
        )
        return DslRunResult(
            status="completed", outputs=dict(values), steps=ordered
        )

    async def _execute_step(
        self, step: WorkflowStep, values: Mapping[str, Any]
    ) -> StepResult:
        last_error = ""
        attempts = step.retries + 1
        for _ in range(attempts):
            try:
                prompt = render_template(step.prompt, values)
                if step.json_output:
                    prompt = _json_instruction(prompt, step.json_schema)
                text = await self._executor(prompt, step.id)
                if not isinstance(text, str):
                    raise WorkflowDslError(
                        f"executor returned {type(text).__name__}, not str"
                    )
                if step.json_output:
                    data = _parse_json_output(text, step)
                    return StepResult(
                        id=step.id,
                        output=step.output,
                        text=text.strip(),
                        data=data,
                    )
                return StepResult(
                    id=step.id, output=step.output, text=text
                )
            except Exception as exc:  # noqa: BLE001 - reported as data
                last_error = f"{type(exc).__name__}: {exc}"
        raise WorkflowDslError(
            f"step {step.id!r} failed after {attempts} attempt(s): "
            f"{last_error}"
        )


# ---------------------------------------------------------------------------
# Persisted run state: the CLI writes it, ``/workflows`` reads it.
# ---------------------------------------------------------------------------

RUNS_SUBDIR = Path(".deepcode") / "workflows" / "runs"


def runs_dir(workspace: str | Path) -> Path:
    return Path(workspace) / RUNS_SUBDIR


def new_run_id() -> str:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    return f"{stamp}-{os.urandom(3).hex()}"


def definition_digest(definition: WorkflowDefinition) -> str:
    encoded = json.dumps(
        definition.to_dict(), ensure_ascii=False, sort_keys=True
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def run_state_path(
    workspace: str | Path, name: str, run_id: str | None = None
) -> Path:
    slug = re.sub(r"[^a-z0-9]+", "-", name.casefold()).strip("-") or "workflow"
    return runs_dir(workspace) / f"{slug}-{run_id or new_run_id()}.json"


def write_run_state(path: str | Path, payload: Mapping[str, Any]) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    temporary = target.with_name(target.name + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    os.replace(temporary, target)


def read_run_state(path: str | Path) -> dict[str, Any]:
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise WorkflowDslError(f"cannot read run state: {path}") from exc
    except json.JSONDecodeError as exc:
        raise WorkflowDslError(f"run state is not valid JSON: {path}") from exc
    if not isinstance(payload, dict):
        raise WorkflowDslError(f"run state must be an object: {path}")
    return payload


def step_state(result: StepResult) -> dict[str, Any]:
    return {
        "id": result.id,
        "output": result.output,
        "text": result.text[:_MAX_STATE_TEXT],
        "data": result.data,
    }


def states_from_payload(
    payload: Mapping[str, Any],
) -> tuple[StepResult, ...]:
    results: list[StepResult] = []
    raw_steps = payload.get("steps")
    if not isinstance(raw_steps, list):
        return ()
    for item in raw_steps:
        if not isinstance(item, Mapping):
            continue
        step_id = item.get("id")
        output = item.get("output")
        text = item.get("text")
        if not all(isinstance(value, str) for value in (step_id, output, text)):
            continue
        results.append(
            StepResult(
                id=str(step_id),
                output=str(output),
                text=str(text),
                data=item.get("data"),
            )
        )
    return tuple(results)


def run_state_payload(
    *,
    definition: WorkflowDefinition,
    run_id: str,
    workspace: str,
    status: str,
    started_at: str,
    inputs: Mapping[str, Any],
    outputs: Mapping[str, Any],
    steps: tuple[StepResult, ...],
    error: str | None = None,
) -> dict[str, Any]:
    return {
        "schemaVersion": _STATE_SCHEMA_VERSION,
        "runId": run_id,
        "name": definition.name,
        "workspace": workspace,
        "definitionDigest": definition_digest(definition),
        "status": status,
        "startedAt": started_at,
        "updatedAt": datetime.now(UTC).isoformat(),
        "inputs": dict(inputs),
        "outputs": dict(outputs),
        "steps": [step_state(result) for result in steps],
        "error": error,
    }


def list_run_states(
    workspace: str | Path, *, limit: int = 20
) -> list[dict[str, Any]]:
    directory = runs_dir(workspace)
    if not directory.is_dir():
        return []
    states: list[dict[str, Any]] = []
    try:
        candidates = sorted(
            directory.glob("*.json"), key=lambda path: path.stat().st_mtime
        )
    except OSError:
        return []
    for path in reversed(candidates):
        try:
            payload = read_run_state(path)
        except WorkflowDslError:
            continue
        payload["path"] = str(path)
        states.append(payload)
        if len(states) >= limit:
            break
    return states


__all__ = [
    "DSL_VERSION",
    "MAX_PARALLEL",
    "MAX_RETRIES",
    "MAX_STEPS",
    "RUNS_SUBDIR",
    "SUPPORTED_VERSIONS",
    "CheckpointCallback",
    "DslRunResult",
    "DslRunner",
    "StepExecutor",
    "StepResult",
    "WorkflowDefinition",
    "WorkflowDslError",
    "WorkflowStep",
    "definition_digest",
    "list_run_states",
    "load_workflow",
    "new_run_id",
    "parse_workflow",
    "read_run_state",
    "render_template",
    "resolve_inputs",
    "run_state_path",
    "run_state_payload",
    "runs_dir",
    "states_from_payload",
    "step_state",
    "write_run_state",
]
