"""Composable module descriptors (oss-crs ``crs.yaml`` / patchwork patchflow model).

A module spec says what a capability takes, what it produces, which
environment or LLM budget it needs, and whether it is deterministic. The
validator checks the contract so an ensemble runner (or a human) can compose
modules without discovering missing inputs at runtime.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,63}$")
_TYPES = frozenset(
    {
        "bug-finding",
        "bug-fixing",
        "verification",
        "triage",
        "recon",
        "ranking",
        "reporting",
    }
)

# Inputs a pipeline may declare as supplied by the operator / environment.
TOP_LEVEL_INPUTS = frozenset(
    {
        "workspace",
        "files",
        "cases_dir",
        "predictions",
        "path",
        "finding",
        "finding_id",
        "baseline_reproduced",
        "patched_reproduced",
        "tests_passed",
        "changed_files",
    }
)

BUILTIN_SPECS: tuple[dict[str, Any], ...] = (
    {
        "name": "audit-rank",
        "type": "ranking",
        "version": "1.0.0",
        "deterministic": True,
        "inputs": ["workspace"],
        "outputs": ["slices", "coverage"],
        "llm": False,
    },
    {
        "name": "audit-sinks",
        "type": "ranking",
        "version": "1.0.0",
        "deterministic": True,
        "inputs": ["workspace"],
        "outputs": ["sink_inventory"],
        "llm": False,
    },
    {
        "name": "audit-prune",
        "type": "recon",
        "version": "1.0.0",
        "deterministic": True,
        "inputs": ["files"],
        "outputs": ["kept", "pruned"],
        "llm": False,
    },
    {
        "name": "audit-bench",
        "type": "verification",
        "version": "1.0.0",
        "deterministic": True,
        "inputs": ["cases_dir", "predictions"],
        "outputs": ["detection_rate", "false_positive_rate", "f1"],
        "llm": False,
    },
    {
        "name": "poc-verify",
        "type": "verification",
        "version": "1.0.0",
        "deterministic": False,
        "inputs": ["workspace", "finding"],
        "outputs": ["verdict", "verification_level"],
        "llm": False,
    },
    {
        "name": "patch-gate",
        "type": "bug-fixing",
        "version": "1.0.0",
        "deterministic": True,
        "inputs": ["baseline_reproduced", "patched_reproduced", "tests_passed"],
        "outputs": ["patch_status"],
        "llm": False,
    },
    {
        "name": "bounty-reportability",
        "type": "reporting",
        "version": "1.0.0",
        "deterministic": True,
        "inputs": ["finding_id"],
        "outputs": ["readiness", "blocked_by"],
        "llm": False,
    },
    {
        "name": "threat-model",
        "type": "recon",
        "version": "1.0.0",
        "deterministic": True,
        "inputs": ["path"],
        "outputs": ["principals", "not_wanted", "validation"],
        "llm": False,
    },
)


@dataclass
class ModuleSpec:
    name: str
    type: str
    version: str = "1.0.0"
    deterministic: bool = True
    inputs: list[str] = field(default_factory=list)
    outputs: list[str] = field(default_factory=list)
    llm: bool = False
    llm_budget_tokens: int = 0
    required_env: list[str] = field(default_factory=list)
    depends_on: list[str] = field(default_factory=list)
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def valid_module_name(name: Any) -> bool:
    return bool(_NAME_RE.match(str(name or "")))


def parse_spec(raw: Mapping[str, Any]) -> tuple[ModuleSpec | None, list[str]]:
    errors: list[str] = []
    name = str(raw.get("name") or "")
    if not valid_module_name(name):
        errors.append(f"invalid module name {name!r}")
    module_type = str(raw.get("type") or "")
    if module_type not in _TYPES:
        errors.append(f"invalid module type {module_type!r} (want one of {sorted(_TYPES)})")
    inputs = raw.get("inputs") or []
    outputs = raw.get("outputs") or []
    if not isinstance(inputs, list) or not isinstance(outputs, list):
        errors.append("inputs/outputs must be arrays")
        inputs, outputs = [], []
    if not inputs:
        errors.append("inputs must not be empty")
    if not outputs:
        errors.append("outputs must not be empty")
    llm = bool(raw.get("llm", False))
    budget = int(raw.get("llm_budget_tokens") or 0)
    if llm and budget <= 0:
        errors.append("an LLM module requires llm_budget_tokens > 0")
    if errors:
        return None, errors
    return (
        ModuleSpec(
            name=name,
            type=module_type,
            version=str(raw.get("version") or "1.0.0"),
            deterministic=bool(raw.get("deterministic", True)),
            inputs=[str(item) for item in inputs],
            outputs=[str(item) for item in outputs],
            llm=llm,
            llm_budget_tokens=budget,
            required_env=[str(item) for item in raw.get("required_env") or []],
            depends_on=[str(item) for item in raw.get("depends_on") or []],
            description=str(raw.get("description") or ""),
        ),
        [],
    )


def load_specs(path: str | Path) -> list[ModuleSpec]:
    """Load a JSON document of module specs (list or ``{"modules": [...]}``)."""

    import json

    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(raw, Mapping):
        raw = raw.get("modules") or []
    specs: list[ModuleSpec] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        spec, _errors = parse_spec(item)
        if spec is not None:
            specs.append(spec)
    return specs


def validate_pipeline(specs: Iterable[ModuleSpec | Mapping[str, Any]]) -> list[str]:
    """Check a pipeline: unique names, known dependencies, wired outputs.

    Every input of a module must be produced by an earlier module (or be a
    top-level ``inputs`` declaration in the pipeline).
    """

    resolved: list[ModuleSpec] = []
    errors: list[str] = []
    for item in specs:
        if isinstance(item, ModuleSpec):
            resolved.append(item)
        elif isinstance(item, Mapping):
            spec, item_errors = parse_spec(item)
            errors.extend(item_errors)
            if spec is not None:
                resolved.append(spec)
    names = [spec.name for spec in resolved]
    seen: set[str] = set()
    for name in names:
        if name in seen:
            errors.append(f"duplicate module name {name!r}")
        seen.add(name)
    for spec in resolved:
        for dep in spec.depends_on:
            if dep not in seen:
                errors.append(f"{spec.name}: unknown dependency {dep!r}")
    # R2 step_contracts: the input/output wiring is validated by the shared
    # static step-contract walker; messages keep the module-spec wording.
    from core.step_contracts import (
        StepContract,
        StepTypeConfig,
        validate_steps_with_inputs,
    )

    contracts = [
        StepContract(
            name=spec.name,
            input_config=StepTypeConfig(required=tuple(spec.inputs)),
            outputs=tuple(spec.outputs),
        )
        for spec in resolved
    ]
    report = validate_steps_with_inputs(contracts, {key: True for key in TOP_LEVEL_INPUTS})
    for step_name, step_errors in report["errors"].items():
        for message in step_errors:
            if message.startswith("Missing required input data: "):
                required = message.split(": ", 1)[1]
                errors.append(
                    f"{step_name}: input {required!r} is not produced by an earlier module"
                )
            else:
                errors.append(f"{step_name}: {message}")
    return errors


def builtin_specs() -> list[ModuleSpec]:
    specs: list[ModuleSpec] = []
    for item in BUILTIN_SPECS:
        spec, _ = parse_spec(item)
        if spec is not None:
            specs.append(spec)
    return specs


__all__ = [
    "BUILTIN_SPECS",
    "TOP_LEVEL_INPUTS",
    "ModuleSpec",
    "builtin_specs",
    "load_specs",
    "parse_spec",
    "valid_module_name",
    "validate_pipeline",
]
