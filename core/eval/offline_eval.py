"""Offline evaluation harness and sub-agent folding metrics.

Borrowed in design from Anthropic's ``single-agent-loop-kit`` (Apache-2.0):

- scripted fake-model eval runner (the ``KIT_MODEL=fake`` idea): scenarios are
  JSON/objects whose model steps are replayed offline through the real
  ``AgentRunner`` loop, including budgets, tool execution and stop reasons;
- ``coupling_map``: static Python import coupling map with cycle detection;
- ``chain_coverage``: expected tool-chain and edge coverage of observed calls;
- ``compare``: pass-rate/cost comparison between two suite results;
- ``estimate``: pre-run token/cost estimate for a scenario or suite.

It also adds sub-agent folding metrics: given ``AgentRecord``-shaped journal
data, summarize each parent session's children, and measure how much context
the compact fold saves versus raw child histories.
"""

from __future__ import annotations

import argparse
import ast
import asyncio
import json
import math
import os
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from itertools import pairwise
from pathlib import Path
from typing import Any

from core.agent_runtime.compaction_policy import CompactionClock
from core.agent_runtime.cost_budget import CostBudget
from core.agent_runtime.runner import AgentRunSpec
from core.agent_runtime.runner_factory import run_agent_spec
from core.agent_runtime.tools.base import Tool, tool_parameters
from core.agent_runtime.tools.registry import ToolRegistry
from core.providers.base import LLMResponse, ToolCallRequest
from core.providers.catalog import resolve_model_info

OFFLINE_MODEL_ENV = "DEEPCODE_EVAL_MODEL"
DEFAULT_SIMULATED_MODEL = "deepseek-v4-flash"


def _estimate_tokens(text: str) -> int:
    return max(1, math.ceil(len(text) / 4.0))


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


# ---------------------------------------------------------------------------
# Scenario model + fake provider
# ---------------------------------------------------------------------------


@dataclass
class ScenarioStep:
    content: str = ""
    tool_calls: tuple[dict[str, Any], ...] = ()
    finish_reason: str = "stop"
    usage: dict[str, int] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ScenarioStep:
        calls = tuple(dict(call) for call in raw.get("tool_calls") or ())
        usage = {str(k): int(v) for k, v in (raw.get("usage") or {}).items()}
        return cls(
            content=str(raw.get("content") or ""),
            tool_calls=calls,
            finish_reason=str(raw.get("finish_reason") or ("tool_calls" if calls else "stop")),
            usage=usage,
        )


@dataclass
class EvalScenario:
    name: str
    steps: tuple[ScenarioStep, ...]
    objective: str = ""
    model: str = DEFAULT_SIMULATED_MODEL
    system_prompt: str = "You are an offline evaluation agent."
    max_iterations: int = 20
    max_budget_usd: float | None = None
    workspace_files: dict[str, str] = field(default_factory=dict)
    expect_stop_reason: str | None = None
    expect_tools: tuple[str, ...] = ()
    forbid_tools: tuple[str, ...] = ()
    expect_final_contains: str = ""
    expect_workspace_files: dict[str, str] = field(default_factory=dict)
    expected_chains: tuple[tuple[str, ...], ...] = ()
    require_full_chain: bool = False
    fail_on_tool_error: bool = False

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> EvalScenario:
        return cls(
            name=str(raw.get("name") or "scenario"),
            steps=tuple(ScenarioStep.from_dict(step) for step in raw.get("steps") or ()),
            objective=str(raw.get("objective") or ""),
            model=str(raw.get("model") or DEFAULT_SIMULATED_MODEL),
            system_prompt=str(raw.get("system_prompt") or "You are an offline evaluation agent."),
            max_iterations=int(raw.get("max_iterations") or 20),
            max_budget_usd=(
                float(raw["max_budget_usd"])
                if raw.get("max_budget_usd") is not None
                else None
            ),
            workspace_files={str(k): str(v) for k, v in (raw.get("workspace_files") or {}).items()},
            expect_stop_reason=raw.get("expect_stop_reason"),
            expect_tools=tuple(raw.get("expect_tools") or ()),
            forbid_tools=tuple(raw.get("forbid_tools") or ()),
            expect_final_contains=str(raw.get("expect_final_contains") or ""),
            expect_workspace_files={
                str(k): str(v) for k, v in (raw.get("expect_workspace_files") or {}).items()
            },
            expected_chains=tuple(
                tuple(str(tool) for tool in chain)
                for chain in (raw.get("expected_chains") or ())
            ),
            require_full_chain=bool(raw.get("require_full_chain", False)),
            fail_on_tool_error=bool(raw.get("fail_on_tool_error", False)),
        )


def load_scenarios(path: str | Path) -> list[EvalScenario]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    entries = raw.get("scenarios") if isinstance(raw, dict) else raw
    if not isinstance(entries, list):
        raise TypeError("scenario file must be a JSON list or {'scenarios': [...]}")
    return [EvalScenario.from_dict(entry) for entry in entries if isinstance(entry, Mapping)]


@dataclass
class _RequestRecord:
    model: str
    messages: int
    tools: int


class FakeModelProvider:
    """Replays scripted steps; never touches the network."""

    def __init__(self, steps: Sequence[ScenarioStep], *, model: str = DEFAULT_SIMULATED_MODEL) -> None:
        self._steps = list(steps)
        self._model = model
        self.calls = 0
        self.requests: list[_RequestRecord] = []

    def get_default_model(self) -> str:
        return self._model

    async def chat_with_retry(self, **kwargs: Any) -> LLMResponse:
        self.calls += 1
        messages = kwargs.get("messages") or []
        tools = kwargs.get("tools") or []
        self.requests.append(
            _RequestRecord(self._model, len(messages), len(tools))
        )
        if not self._steps:
            return LLMResponse(
                content="(script exhausted)",
                finish_reason="stop",
                usage={"prompt_tokens": 1, "completion_tokens": 1},
            )
        step = self._steps.pop(0)
        tool_calls = [
            ToolCallRequest(
                id=str(call.get("id") or f"call_{self.calls}_{index}"),
                name=str(call.get("name") or ""),
                arguments=dict(call.get("arguments") or {}),
            )
            for index, call in enumerate(step.tool_calls)
        ]
        usage = dict(step.usage)
        if not usage:
            prompt_chars = sum(len(str(m.get("content") or "")) for m in messages)
            completion_text = step.content + "".join(
                _text(call.arguments) for call in tool_calls
            )
            usage = {
                "prompt_tokens": _estimate_tokens("x" * prompt_chars),
                "completion_tokens": _estimate_tokens(completion_text or "(empty)"),
            }
        return LLMResponse(
            content=step.content,
            tool_calls=tool_calls,
            finish_reason=step.finish_reason,
            usage=usage,
        )


# ---------------------------------------------------------------------------
# Offline tools (workspace-confined)
# ---------------------------------------------------------------------------


def _safe_child(root: Path, relative: str) -> Path:
    candidate = (root / relative).resolve()
    base = root.resolve()
    if base not in candidate.parents and candidate != base:
        raise ValueError(f"path escapes eval workspace: {relative}")
    return candidate


@tool_parameters(
    {
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "content": {"type": "string"},
        },
        "required": ["path", "content"],
    }
)
class EvalWriteTool(Tool):
    def __init__(self, root: Path) -> None:
        self._root = root

    @property
    def name(self) -> str:
        return "eval_write"

    @property
    def description(self) -> str:
        return "Write a file inside the offline evaluation workspace."

    async def execute(self, **kwargs: Any) -> Any:
        target = _safe_child(self._root, str(kwargs.get("path") or ""))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(str(kwargs.get("content") or ""), encoding="utf-8")
        return f"wrote {kwargs.get('path')}"


@tool_parameters(
    {
        "type": "object",
        "properties": {"path": {"type": "string"}},
        "required": ["path"],
    }
)
class EvalReadTool(Tool):
    def __init__(self, root: Path) -> None:
        self._root = root

    @property
    def name(self) -> str:
        return "eval_read"

    @property
    def description(self) -> str:
        return "Read a file inside the offline evaluation workspace."

    async def execute(self, **kwargs: Any) -> Any:
        target = _safe_child(self._root, str(kwargs.get("path") or ""))
        if not target.is_file():
            raise FileNotFoundError(str(kwargs.get("path")))
        return target.read_text(encoding="utf-8", errors="replace")[:20_000]


@tool_parameters(
    {
        "type": "object",
        "properties": {"message": {"type": "string"}},
    }
)
class EvalEchoTool(Tool):
    @property
    def name(self) -> str:
        return "eval_echo"

    @property
    def description(self) -> str:
        return "Echo a message (offline harness utility)."

    async def execute(self, **kwargs: Any) -> Any:
        return f"echo: {kwargs.get('message', '')}"


@tool_parameters(
    {
        "type": "object",
        "properties": {"reason": {"type": "string"}},
    }
)
class EvalFailTool(Tool):
    @property
    def name(self) -> str:
        return "eval_fail"

    @property
    def description(self) -> str:
        return "Always fail (offline harness failure-path utility)."

    async def execute(self, **kwargs: Any) -> Any:
        raise RuntimeError(str(kwargs.get("reason") or "eval_fail"))


def build_offline_registry(root: str | Path) -> ToolRegistry:
    registry = ToolRegistry()
    workspace = Path(root)
    registry.register(EvalWriteTool(workspace))
    registry.register(EvalReadTool(workspace))
    registry.register(EvalEchoTool())
    registry.register(EvalFailTool())
    return registry


# ---------------------------------------------------------------------------
# Running scenarios
# ---------------------------------------------------------------------------


@dataclass
class EvalOutcome:
    scenario: str
    passed: bool
    reasons: list[str]
    stop_reason: str
    final_content: str
    tools_used: list[str]
    calls: int
    spent_usd: float
    chain_coverage: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "scenario": self.scenario,
            "passed": self.passed,
            "reasons": list(self.reasons),
            "stop_reason": self.stop_reason,
            "final_content": self.final_content,
            "tools_used": list(self.tools_used),
            "calls": self.calls,
            "spent_usd": round(self.spent_usd, 8),
            "chain_coverage": self.chain_coverage,
        }


async def run_scenario(scenario: EvalScenario, *, workspace: str | Path | None = None) -> EvalOutcome:
    model = os.environ.get(OFFLINE_MODEL_ENV, "").strip() or scenario.model
    if workspace is None:
        with tempfile.TemporaryDirectory(prefix="deepcode-eval-") as temp:
            return await run_scenario(scenario, workspace=temp)
    root = Path(workspace)
    root.mkdir(parents=True, exist_ok=True)
    for relative, content in scenario.workspace_files.items():
        target = _safe_child(root, relative)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    provider = FakeModelProvider(scenario.steps, model=model)
    registry = build_offline_registry(root)
    budget = CostBudget(scenario.max_budget_usd) if scenario.max_budget_usd is not None else None
    spec = AgentRunSpec(
        initial_messages=[
            {"role": "system", "content": scenario.system_prompt},
            {"role": "user", "content": scenario.objective or scenario.name},
        ],
        tools=registry,
        model=model,
        max_iterations=scenario.max_iterations,
        max_tool_result_chars=10_000,
        fail_on_tool_error=scenario.fail_on_tool_error,
        cost_budget=budget,
        compaction_clock=CompactionClock(),
    )
    result = await run_agent_spec(provider, spec)

    reasons: list[str] = []
    if scenario.expect_stop_reason and result.stop_reason != scenario.expect_stop_reason:
        reasons.append(
            f"stop_reason {result.stop_reason!r} != expected {scenario.expect_stop_reason!r}"
        )
    for tool in scenario.expect_tools:
        if tool not in result.tools_used:
            reasons.append(f"expected tool {tool!r} was not used")
    for tool in scenario.forbid_tools:
        if tool in result.tools_used:
            reasons.append(f"forbidden tool {tool!r} was used")
    final_content = result.final_content or ""
    if scenario.expect_final_contains and scenario.expect_final_contains not in final_content:
        reasons.append(
            f"final content missing expected substring {scenario.expect_final_contains!r}"
        )
    for relative, expected in scenario.expect_workspace_files.items():
        try:
            actual = _safe_child(root, relative).read_text(encoding="utf-8")
        except (OSError, ValueError) as exc:
            reasons.append(f"expected workspace file {relative!r} unreadable: {exc}")
            continue
        if actual != expected:
            reasons.append(f"workspace file {relative!r} differs from expectation")

    coverage_dict: dict[str, Any] = {}
    if scenario.expected_chains:
        coverage = chain_coverage(
            result.tools_used, scenario.expected_chains
        )
        coverage_dict = coverage.as_dict()
        if scenario.require_full_chain and coverage.missing_chains:
            reasons.append(
                "tool chain coverage incomplete: missing "
                + ", ".join("->".join(chain) for chain in coverage.missing_chains)
            )

    return EvalOutcome(
        scenario=scenario.name,
        passed=not reasons,
        reasons=reasons,
        stop_reason=result.stop_reason,
        final_content=final_content,
        tools_used=list(result.tools_used),
        calls=provider.calls,
        spent_usd=budget.spent_usd if budget is not None else 0.0,
        chain_coverage=coverage_dict,
    )


@dataclass
class SuiteResult:
    name: str
    outcomes: list[EvalOutcome]

    @property
    def pass_rate(self) -> float:
        if not self.outcomes:
            return 0.0
        return sum(1 for item in self.outcomes if item.passed) / len(self.outcomes)

    @property
    def total_cost_usd(self) -> float:
        return sum(item.spent_usd for item in self.outcomes)

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "pass_rate": round(self.pass_rate, 4),
            "total_cost_usd": round(self.total_cost_usd, 8),
            "passed": sum(1 for item in self.outcomes if item.passed),
            "total": len(self.outcomes),
            "outcomes": [item.as_dict() for item in self.outcomes],
        }


async def run_suite(
    scenarios: Sequence[EvalScenario],
    *,
    name: str = "suite",
    workspace: str | Path | None = None,
) -> SuiteResult:
    outcomes = [await run_scenario(scenario, workspace=workspace) for scenario in scenarios]
    return SuiteResult(name=name, outcomes=outcomes)


# ---------------------------------------------------------------------------
# Tool chain coverage
# ---------------------------------------------------------------------------


@dataclass
class ChainCoverageReport:
    observed: list[str]
    total_chains: int
    covered_chains: int
    missing_chains: list[list[str]]
    expected_edges: int
    covered_edges: int
    missing_edges: list[list[str]]

    @property
    def coverage(self) -> float:
        return self.covered_chains / self.total_chains if self.total_chains else 1.0

    @property
    def edge_coverage(self) -> float:
        return self.covered_edges / self.expected_edges if self.expected_edges else 1.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "observed": list(self.observed),
            "coverage": round(self.coverage, 4),
            "covered_chains": self.covered_chains,
            "total_chains": self.total_chains,
            "missing_chains": self.missing_chains,
            "edge_coverage": round(self.edge_coverage, 4),
            "covered_edges": self.covered_edges,
            "expected_edges": self.expected_edges,
            "missing_edges": self.missing_edges,
        }


def is_subsequence(chain: Sequence[str], observed: Sequence[str]) -> bool:
    iterator = iter(observed)
    return all(any(item == wanted for item in iterator) for wanted in chain)


def chain_coverage(
    observed_tools: Sequence[str],
    expected_chains: Sequence[Sequence[str]],
) -> ChainCoverageReport:
    observed = [str(tool) for tool in observed_tools]
    observed_edges = set(pairwise(observed))
    chains = [[str(tool) for tool in chain] for chain in expected_chains if chain]
    missing_chains = [chain for chain in chains if not is_subsequence(chain, observed)]
    expected_edge_set: set[tuple[str, str]] = set()
    for chain in chains:
        expected_edge_set.update(pairwise(chain))
    missing_edges = sorted(observed_edge for observed_edge in expected_edge_set if observed_edge not in observed_edges)
    return ChainCoverageReport(
        observed=observed,
        total_chains=len(chains),
        covered_chains=len(chains) - len(missing_chains),
        missing_chains=missing_chains,
        expected_edges=len(expected_edge_set),
        covered_edges=len(expected_edge_set) - len(missing_edges),
        missing_edges=[list(edge) for edge in missing_edges],
    )


# ---------------------------------------------------------------------------
# Compare suites
# ---------------------------------------------------------------------------


@dataclass
class SuiteComparison:
    baseline_pass_rate: float
    candidate_pass_rate: float
    regressions: list[str]
    improvements: list[str]
    unchanged: list[str]
    cost_delta_usd: float

    @property
    def pass_rate_delta(self) -> float:
        return self.candidate_pass_rate - self.baseline_pass_rate

    def as_dict(self) -> dict[str, Any]:
        return {
            "baseline_pass_rate": round(self.baseline_pass_rate, 4),
            "candidate_pass_rate": round(self.candidate_pass_rate, 4),
            "pass_rate_delta": round(self.pass_rate_delta, 4),
            "regressions": list(self.regressions),
            "improvements": list(self.improvements),
            "unchanged": list(self.unchanged),
            "cost_delta_usd": round(self.cost_delta_usd, 8),
        }


def _suite_mapping(value: SuiteResult | Mapping[str, Any]) -> Mapping[str, Any]:
    return value.as_dict() if isinstance(value, SuiteResult) else value


def compare_suites(
    baseline: SuiteResult | Mapping[str, Any],
    candidate: SuiteResult | Mapping[str, Any],
) -> SuiteComparison:
    base = _suite_mapping(baseline)
    cand = _suite_mapping(candidate)
    base_outcomes = {str(item["scenario"]): bool(item.get("passed")) for item in base.get("outcomes") or ()}
    cand_outcomes = {str(item["scenario"]): bool(item.get("passed")) for item in cand.get("outcomes") or ()}
    names = sorted(set(base_outcomes) | set(cand_outcomes))
    regressions: list[str] = []
    improvements: list[str] = []
    unchanged: list[str] = []
    for name in names:
        before = base_outcomes.get(name)
        after = cand_outcomes.get(name)
        if before is None or after is None:
            unchanged.append(name)
        elif before and not after:
            regressions.append(name)
        elif not before and after:
            improvements.append(name)
        else:
            unchanged.append(name)
    return SuiteComparison(
        baseline_pass_rate=float(base.get("pass_rate") or 0.0),
        candidate_pass_rate=float(cand.get("pass_rate") or 0.0),
        regressions=regressions,
        improvements=improvements,
        unchanged=unchanged,
        cost_delta_usd=float(cand.get("total_cost_usd") or 0.0)
        - float(base.get("total_cost_usd") or 0.0),
    )


# ---------------------------------------------------------------------------
# Pre-run token/cost estimate
# ---------------------------------------------------------------------------


@dataclass
class CostEstimate:
    scenario: str
    model: str
    calls: int
    input_tokens: int
    output_tokens: int
    cost_usd: float | None
    budget_usd: float | None
    within_budget: bool | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "scenario": self.scenario,
            "model": self.model,
            "calls": self.calls,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cost_usd": round(self.cost_usd, 8) if self.cost_usd is not None else None,
            "budget_usd": self.budget_usd,
            "within_budget": self.within_budget,
        }


_ESTIMATE_STEP_INPUT_TOKENS = 250


def estimate_scenario(
    scenario: EvalScenario,
    *,
    model: str | None = None,
) -> CostEstimate:
    simulated = model or os.environ.get(OFFLINE_MODEL_ENV, "").strip() or scenario.model
    calls = max(1, min(len(scenario.steps) or 1, max(1, scenario.max_iterations)))
    base_input = _estimate_tokens(
        scenario.system_prompt + "\n" + (scenario.objective or scenario.name)
    ) + 50
    input_tokens = sum(
        base_input + index * _ESTIMATE_STEP_INPUT_TOKENS for index in range(calls)
    )
    output_tokens = 0
    for step in scenario.steps[:calls]:
        step_text = step.content + "".join(
            _text(call.get("arguments") or {}) for call in step.tool_calls
        )
        output_tokens += _estimate_tokens(step_text or "(empty)")
    if not scenario.steps:
        output_tokens = 50
    info = resolve_model_info(simulated)
    cost_usd: float | None = None
    if info.input_cost_per_1m is not None and info.output_cost_per_1m is not None:
        cost_usd = (
            input_tokens / 1_000_000 * info.input_cost_per_1m
            + output_tokens / 1_000_000 * info.output_cost_per_1m
        )
    within_budget: bool | None = None
    if scenario.max_budget_usd is not None and cost_usd is not None:
        within_budget = cost_usd <= scenario.max_budget_usd
    return CostEstimate(
        scenario=scenario.name,
        model=simulated,
        calls=calls,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cost_usd=cost_usd,
        budget_usd=scenario.max_budget_usd,
        within_budget=within_budget,
    )


# ---------------------------------------------------------------------------
# Static coupling map
# ---------------------------------------------------------------------------

_MAX_COUPLING_FILES = 2_000


@dataclass
class CouplingReport:
    modules: list[str]
    edges: list[tuple[str, str]]
    internal_edges: list[tuple[str, str]]
    external: list[str]
    fan_in: dict[str, int]
    fan_out: dict[str, int]
    cycles: list[list[str]]

    def as_dict(self) -> dict[str, Any]:
        return {
            "modules": self.modules,
            "edges": [list(edge) for edge in self.edges],
            "internal_edges": [list(edge) for edge in self.internal_edges],
            "external": self.external,
            "fan_in": self.fan_in,
            "fan_out": self.fan_out,
            "cycles": self.cycles,
        }


def _imports_for(path: Path, module: str) -> set[str]:
    try:
        source = path.read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(source, filename=str(path))
    except (OSError, SyntaxError, ValueError):
        return set()
    imported: set[str] = set()
    package = module.rpartition(".")[0]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                parts = package.split(".") if package else []
                base = parts[: max(0, len(parts) - (node.level - 1))]
                target = ".".join(base + ([node.module] if node.module else []))
            else:
                target = node.module or ""
            if target:
                imported.add(target)
                for alias in node.names:
                    if alias.name != "*":
                        imported.add(f"{target}.{alias.name}")
    return imported


def _resolve_internal(target: str, modules: set[str]) -> str | None:
    parts = target.split(".")
    for end in range(len(parts), 0, -1):
        candidate = ".".join(parts[:end])
        if candidate in modules:
            return candidate
    return None


def _find_cycles(graph: Mapping[str, set[str]]) -> list[list[str]]:
    index = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    cycles: list[list[str]] = []

    def strongconnect(node: str) -> None:
        nonlocal index
        indices[node] = index
        lowlink[node] = index
        index += 1
        stack.append(node)
        on_stack.add(node)
        for neighbor in sorted(graph.get(node, ())):
            if neighbor not in indices:
                strongconnect(neighbor)
                lowlink[node] = min(lowlink[node], lowlink[neighbor])
            elif neighbor in on_stack:
                lowlink[node] = min(lowlink[node], indices[neighbor])
        if lowlink[node] == indices[node]:
            component: list[str] = []
            while stack:
                member = stack.pop()
                on_stack.discard(member)
                component.append(member)
                if member == node:
                    break
            if len(component) > 1 or node in graph.get(node, ()):
                cycles.append(sorted(component))

    for node in sorted(graph):
        if node not in indices:
            strongconnect(node)
    return cycles


def build_coupling_map(
    root: str | Path,
    *,
    package: str | None = None,
    max_files: int = _MAX_COUPLING_FILES,
) -> CouplingReport:
    base = Path(root)
    prefix = ""
    if package:
        prefix = package
        scoped = base / Path(*package.split("."))
        if scoped.is_dir():
            base = scoped
    files: list[Path] = []
    for path in sorted(base.rglob("*.py")):
        if any(part in {"__pycache__", ".venv", "venv", "node_modules"} for part in path.parts):
            continue
        files.append(path)
        if len(files) >= max_files:
            break
    module_by_file: dict[Path, str] = {}
    for path in files:
        relative = path.relative_to(base).with_suffix("")
        parts = list(relative.parts)
        if parts and parts[-1] == "__init__":
            parts.pop()
        leaf = ".".join(parts)
        if prefix:
            module_by_file[path] = f"{prefix}.{leaf}" if leaf else prefix
        else:
            module_by_file[path] = leaf or "__root__"
    modules = set(module_by_file.values())
    edges: list[tuple[str, str]] = []
    internal_edges: list[tuple[str, str]] = []
    external: set[str] = set()
    fan_in = {module: 0 for module in modules}
    fan_out = {module: 0 for module in modules}
    for path, module in module_by_file.items():
        resolved_targets: set[str] = set()
        for target in sorted(_imports_for(path, module)):
            edges.append((module, target))
            resolved = _resolve_internal(target, modules)
            if resolved is not None and resolved != module:
                resolved_targets.add(resolved)
            elif resolved is None:
                external.add(target.split(".")[0])
        for resolved in sorted(resolved_targets):
            internal_edges.append((module, resolved))
            fan_out[module] += 1
            fan_in[resolved] += 1
    graph: dict[str, set[str]] = {module: set() for module in modules}
    for source, target in internal_edges:
        graph[source].add(target)
    return CouplingReport(
        modules=sorted(modules),
        edges=edges,
        internal_edges=internal_edges,
        external=sorted(external),
        fan_in=fan_in,
        fan_out=fan_out,
        cycles=_find_cycles(graph),
    )


# ---------------------------------------------------------------------------
# Sub-agent folding evaluation
# ---------------------------------------------------------------------------


def _record_field(record: Any, *names: str, default: Any = None) -> Any:
    if isinstance(record, Mapping):
        for name in names:
            if name in record:
                return record[name]
        return default
    for name in names:
        if hasattr(record, name):
            return getattr(record, name)
    return default


def fold_subagent_record(record: Any, *, max_chars: int = 600) -> dict[str, Any]:
    task = str(_record_field(record, "task", default="") or "")
    result = str(_record_field(record, "result", default="") or "")
    return {
        "agent_id": str(_record_field(record, "agent_id", "agentId", default="") or ""),
        "task": task[:max_chars],
        "status": str(_record_field(record, "status", default="unknown") or "unknown"),
        "turns": int(_record_field(record, "completed_turns", "completedTurns", default=0) or 0),
        "result": result[:max_chars],
    }


def fold_session_children(
    records: Iterable[Any],
    parent_session_id: str,
    *,
    max_chars: int = 600,
) -> str:
    lines: list[str] = []
    for record in records:
        parent = str(
            _record_field(record, "parent_session_id", "parentSessionId", default="") or ""
        )
        if parent != parent_session_id:
            continue
        folded = fold_subagent_record(record, max_chars=max_chars)
        lines.append(
            f"- [{folded['status']}] {folded['task'] or folded['agent_id']}"
            + (f" → {folded['result']}" if folded["result"] else "")
        )
    return "\n".join(lines)


@dataclass
class FoldMetrics:
    parent_session_id: str
    child_count: int
    completed: int
    failed: int
    other: int
    total_child_turns: int
    raw_history_chars: int
    folded_chars: int
    folded_summary: str

    @property
    def compression_ratio(self) -> float:
        if self.raw_history_chars <= 0:
            return 0.0
        return self.folded_chars / self.raw_history_chars

    def as_dict(self) -> dict[str, Any]:
        return {
            "parent_session_id": self.parent_session_id,
            "child_count": self.child_count,
            "completed": self.completed,
            "failed": self.failed,
            "other": self.other,
            "total_child_turns": self.total_child_turns,
            "raw_history_chars": self.raw_history_chars,
            "folded_chars": self.folded_chars,
            "compression_ratio": round(self.compression_ratio, 4),
            "folded_summary": self.folded_summary,
        }


def _raw_history_chars(record: Any) -> int:
    history = _record_field(record, "history", default=()) or ()
    chars = 0
    for item in history:
        if isinstance(item, Mapping):
            chars += len(str(item.get("content") or "")) + len(
                str(item.get("reasoning_content") or "")
            )
        else:
            chars += len(str(item))
    return chars


def evaluate_subagent_folding(
    records: Iterable[Any],
    *,
    max_chars: int = 600,
) -> list[FoldMetrics]:
    grouped: dict[str, list[Any]] = {}
    for record in records:
        parent = str(
            _record_field(record, "parent_session_id", "parentSessionId", default="") or ""
        )
        if not parent:
            continue
        grouped.setdefault(parent, []).append(record)

    metrics: list[FoldMetrics] = []
    for parent, children in sorted(grouped.items()):
        statuses = [
            str(_record_field(child, "status", default="unknown") or "unknown")
            for child in children
        ]
        summary = fold_session_children(children, parent, max_chars=max_chars)
        metrics.append(
            FoldMetrics(
                parent_session_id=parent,
                child_count=len(children),
                completed=sum(1 for status in statuses if status == "completed"),
                failed=sum(1 for status in statuses if status == "failed"),
                other=sum(1 for status in statuses if status not in {"completed", "failed"}),
                total_child_turns=sum(
                    int(_record_field(child, "completed_turns", "completedTurns", default=0) or 0)
                    for child in children
                ),
                raw_history_chars=sum(_raw_history_chars(child) for child in children),
                folded_chars=len(summary),
                folded_summary=summary,
            )
        )
    return metrics


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _print_json(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=1))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Offline evaluation harness")
    sub = parser.add_subparsers(dest="command", required=True)

    run_parser = sub.add_parser("run", help="run a scenario suite offline")
    run_parser.add_argument("scenarios", help="scenario JSON file")
    run_parser.add_argument("--name", default="suite")
    run_parser.add_argument("--workspace", default="")
    run_parser.add_argument("--out", default="")

    estimate_parser = sub.add_parser("estimate", help="estimate tokens/cost")
    estimate_parser.add_argument("scenarios", help="scenario JSON file")

    coupling_parser = sub.add_parser("coupling", help="build a Python coupling map")
    coupling_parser.add_argument("root", help="directory to scan")
    coupling_parser.add_argument("--package", default="")

    compare_parser = sub.add_parser("compare", help="compare two suite JSON results")
    compare_parser.add_argument("baseline")
    compare_parser.add_argument("candidate")

    fold_parser = sub.add_parser("fold-journal", help="summarize sub-agent folding")
    fold_parser.add_argument("--root", default="")
    fold_parser.add_argument("--workspace", default="")

    args = parser.parse_args(argv)

    if args.command == "run":
        scenarios = load_scenarios(args.scenarios)
        suite = asyncio.run(
            run_suite(
                scenarios,
                name=args.name,
                workspace=args.workspace or None,
            )
        )
        payload = suite.as_dict()
        if args.out:
            Path(args.out).write_text(
                json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8"
            )
        _print_json(payload)
        return 0 if all(item.passed for item in suite.outcomes) else 1

    if args.command == "estimate":
        scenarios = load_scenarios(args.scenarios)
        _print_json(
            {
                "estimates": [estimate_scenario(item).as_dict() for item in scenarios],
            }
        )
        return 0

    if args.command == "coupling":
        report = build_coupling_map(args.root, package=args.package or None)
        _print_json(report.as_dict())
        return 0

    if args.command == "compare":
        baseline = json.loads(Path(args.baseline).read_text(encoding="utf-8"))
        candidate = json.loads(Path(args.candidate).read_text(encoding="utf-8"))
        comparison = compare_suites(baseline, candidate)
        _print_json(comparison.as_dict())
        return 0 if not comparison.regressions else 1

    if args.command == "fold-journal":
        from core.harness.agents.journal import AgentJournal

        runs = AgentJournal.list_runs(
            root=args.root or None,
            workspace=args.workspace or None,
        )
        records = [record for run in runs for record in run.records]
        _print_json(
            {
                "runs": len(runs),
                "records": len(records),
                "parents": [
                    item.as_dict()
                    for item in evaluate_subagent_folding(records)
                ],
            }
        )
        return 0

    return 2


__all__ = [
    "DEFAULT_SIMULATED_MODEL",
    "OFFLINE_MODEL_ENV",
    "ChainCoverageReport",
    "CostEstimate",
    "CouplingReport",
    "EvalOutcome",
    "EvalScenario",
    "FakeModelProvider",
    "FoldMetrics",
    "ScenarioStep",
    "SuiteComparison",
    "SuiteResult",
    "build_coupling_map",
    "build_offline_registry",
    "chain_coverage",
    "compare_suites",
    "estimate_scenario",
    "evaluate_subagent_folding",
    "fold_session_children",
    "fold_subagent_record",
    "is_subsequence",
    "load_scenarios",
    "run_scenario",
    "run_suite",
]


if __name__ == "__main__":
    raise SystemExit(main())
