"""Plan steps with machine-verifiable completion gates.

Borrowed from Artiphishell's ``AgentPlan / PlanExecutor``:

* a plan is a list of named steps with ``max_attempts`` and optional critic;
* each attempt records a critic review + result + conversation;
* ``process_step_result`` returns a boolean: ``False`` retries the step with
  feedback appended to the next attempt's instructions.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any


@dataclass
class AgentPlanStep:
    name: str
    description: str
    max_attempts: int = 3
    do_critic_review: bool = False
    critic_instructions: str = ""
    verify: Callable[[Any], Any] | None = None


@dataclass
class AgentPlanStepAttempt:
    result: Any = None
    critic_review: str = ""
    conversation: list[dict[str, Any]] = field(default_factory=list)
    feedback: str = ""
    passed: bool = False


@dataclass
class PlanExecutor:
    steps: list[AgentPlanStep] = field(default_factory=list)
    attempts: dict[str, list[AgentPlanStepAttempt]] = field(default_factory=dict)

    def steps_for(self, name: str) -> list[AgentPlanStepAttempt]:
        return self.attempts.setdefault(name, [])

    def should_retry(self, step: AgentPlanStep) -> bool:
        return len(self.steps_for(step.name)) < max(1, step.max_attempts)

    def next_instruction(self, step: AgentPlanStep) -> str:
        history = self.steps_for(step.name)
        if not history:
            return step.description
        last = history[-1]
        return f"{step.description}\n\nFeedback on the previous attempt: {last.feedback}"

    def process_step_result(
        self,
        step: AgentPlanStep,
        result: Any,
        *,
        feedback: str = "",
        conversation: list[dict[str, Any]] | None = None,
        critic_review: str = "",
    ) -> bool:
        """Record an attempt; return True if the step is done, False to retry."""

        passed = True
        if step.verify is not None:
            try:
                verdict = step.verify(result)
            except Exception as exc:  # noqa: BLE001 - verifier errors are failures
                verdict = False
                feedback = feedback or f"verifier raised: {exc}"
            if isinstance(verdict, tuple):
                passed, extra = bool(verdict[0]), str(verdict[1]) if len(verdict) > 1 else ""
                feedback = feedback or extra
            elif isinstance(verdict, str):
                passed = bool(verdict)
            else:
                passed = bool(verdict)
        attempt = AgentPlanStepAttempt(
            result=result,
            critic_review=critic_review,
            conversation=list(conversation or []),
            feedback=feedback,
            passed=passed,
        )
        self.steps_for(step.name).append(attempt)
        return passed

    def is_complete(self) -> bool:
        return all(bool(self.attempts.get(s.name)) for s in self.steps)

    def summary(self) -> dict[str, Any]:
        return {
            "steps": len(self.steps),
            "completed": sum(1 for s in self.steps if self.attempts.get(s.name)),
            "attempts": {name: len(v) for name, v in self.attempts.items()},
        }
