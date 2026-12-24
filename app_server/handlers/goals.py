"""Thread Goal RPC handlers."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app_server.errors import InvalidParams
from core.application.views import goal_outcome_view, thread_goal_view
from core.domain.thread_goal import KEEP_TIME_BUDGET, GoalCheck
from core.skills.models import MAX_SELECTED_SKILLS

if TYPE_CHECKING:
    from app_server.params import Params


def _goal_checks(params: Params) -> tuple[GoalCheck, ...]:
    """A checklist from request parameters: ``[{requirement, command?}]``."""

    value = params.values.get("checks")
    if not isinstance(value, list):
        raise InvalidParams("checks must be an array")
    checks: list[GoalCheck] = []
    for entry in value:
        if not isinstance(entry, dict) or set(entry) - {"requirement", "command"}:
            raise InvalidParams("each check must be {requirement, command}")
        requirement = entry.get("requirement")
        command = entry.get("command", [])
        if not isinstance(requirement, str) or not isinstance(command, list):
            raise InvalidParams("a check needs a requirement and a command list")
        if any(not isinstance(part, str) for part in command):
            raise InvalidParams("a check command must be a list of strings")
        try:
            checks.append(GoalCheck(requirement=requirement, command=tuple(command)))
        except ValueError as exc:
            raise InvalidParams(str(exc)) from exc
    return tuple(checks)


class GoalHandlers:
    def _thread_goal_get(self, params: Params) -> dict[str, Any]:
        params.only("threadId")
        thread_id = str(params.string("threadId"))
        goals = self.application.goals
        goal, outcome = goals.read_with_outcome(thread_id)
        settled = goal is None or goals.execution_settled(goal, outcome)
        if settled and goal is not None:
            # The deciding Turn may have settled after the read above: read
            # again so a settled answer comes with the usage it settled.
            again, again_outcome = goals.read_with_outcome(thread_id)
            if (
                again is not None
                and again.id == goal.id
                and again.status is goal.status
                and (again_outcome.decided_by_turn_id if again_outcome else None)
                == (outcome.decided_by_turn_id if outcome else None)
            ):
                goal, outcome = again, again_outcome
        return {
            **self._goal_view(goal, outcome),
            "reviews": list(goals.read_reviews(thread_id, goal)),
            "executionSettled": settled,
        }

    def _thread_goal_set(self, params: Params) -> dict[str, Any]:
        params.only(
            "threadId",
            "objective",
            "tokenBudget",
            "skills",
            "expectedGoalId",
            "start",
            "checks",
            "timeBudgetSeconds",
        )
        thread_id = str(params.string("threadId"))
        existing = self.application.goals.read(thread_id)
        checks = _goal_checks(params) if "checks" in params.values else ()
        if existing is not None and "checks" in params.values:
            raise InvalidParams(
                "checks can be set only when creating a Goal; use "
                "thread/goal/checks/confirm"
            )
        expected_goal_id = (
            params.nullable_string("expectedGoalId")
            if "expectedGoalId" in params.values
            else None
        )
        skills = (
            params.string_array("skills", maximum=MAX_SELECTED_SKILLS)
            if "skills" in params.values
            else (existing.skill_ids if existing is not None else ())
        )
        objective = (
            str(params.string("objective"))
            if "objective" in params.values
            else existing.objective
            if existing is not None
            else None
        )
        if objective is None:
            raise InvalidParams("objective is required when creating a Goal")
        token_budget = (
            params.optional_integer(
                "tokenBudget",
                minimum=1,
                maximum=2_147_483_647,
            )
            if "tokenBudget" in params.values
            else existing.token_budget
            if existing is not None
            else None
        )
        time_budget = (
            params.optional_integer(
                "timeBudgetSeconds", minimum=1, maximum=2_147_483_647
            )
            if "timeBudgetSeconds" in params.values
            else KEEP_TIME_BUDGET
        )
        start = params.boolean("start", default=True)
        if existing is None:
            if expected_goal_id is not None:
                raise InvalidParams(
                    "expectedGoalId must be null or omitted when creating a Goal"
                )
            self.application.goals.create(
                thread_id,
                objective=objective,
                token_budget=token_budget,
                skill_ids=skills,
                checks=checks,
                time_budget_seconds=(
                    None if time_budget is KEEP_TIME_BUDGET else time_budget
                ),
                start=start,
                client_surface=self.client_surface,
            )
        else:
            if expected_goal_id is None:
                raise InvalidParams(
                    "expectedGoalId is required when editing an existing Goal"
                )
            self.application.goals.edit(
                thread_id,
                expected_goal_id=expected_goal_id,
                objective=objective,
                token_budget=token_budget,
                skill_ids=skills,
                time_budget_seconds=time_budget,
                continue_work=start,
                client_surface=self.client_surface,
            )
        return self._goal_result(thread_id)

    def _thread_goal_pause(self, params: Params) -> dict[str, Any]:
        params.only("threadId", "expectedGoalId")
        thread_id = str(params.string("threadId"))
        self.application.goals.pause(
            thread_id,
            expected_goal_id=str(params.string("expectedGoalId")),
        )
        return self._goal_result(thread_id)

    def _thread_goal_resume(self, params: Params) -> dict[str, Any]:
        params.only(
            "threadId", "expectedGoalId", "connectionId", "model", "reasoningEffort"
        )
        thread_id = str(params.string("threadId"))
        self.application.goals.resume(
            thread_id,
            expected_goal_id=str(params.string("expectedGoalId")),
            client_surface=self.client_surface,
            connection_id=params.string("connectionId", required=False),
            model=params.string("model", required=False),
            reasoning_effort=params.string("reasoningEffort", required=False),
        )
        return self._goal_result(thread_id)

    def _thread_goal_continue(self, params: Params) -> dict[str, Any]:
        params.only(
            "threadId", "expectedGoalId", "connectionId", "model", "reasoningEffort"
        )
        result = self.application.goals.continue_goal(
            str(params.string("threadId")),
            expected_goal_id=str(params.string("expectedGoalId")),
            client_surface=self.client_surface,
            connection_id=params.string("connectionId", required=False),
            model=params.string("model", required=False),
            reasoning_effort=params.string("reasoningEffort", required=False),
        )
        return {
            **self._goal_result(result.goal.thread_id),
            "disposition": result.disposition.value,
            "turnId": result.turn_id,
        }

    def _thread_goal_clear(self, params: Params) -> dict[str, Any]:
        params.only("threadId", "expectedGoalId")
        thread_id = str(params.string("threadId"))
        self.application.goals.clear(
            thread_id,
            expected_goal_id=str(params.string("expectedGoalId")),
        )
        return {"goal": None, "outcome": None}

    def _thread_goal_checks_confirm(self, params: Params) -> dict[str, Any]:
        params.only("threadId", "expectedGoalId", "checks")
        thread_id = str(params.string("threadId"))
        self.application.goals.confirm_checks(
            thread_id,
            expected_goal_id=str(params.string("expectedGoalId")),
            checks=_goal_checks(params),
        )
        return self._goal_result(thread_id)

    def _thread_goal_checks_dismiss(self, params: Params) -> dict[str, Any]:
        params.only("threadId", "expectedGoalId")
        thread_id = str(params.string("threadId"))
        self.application.goals.dismiss_proposed_checks(
            thread_id,
            expected_goal_id=str(params.string("expectedGoalId")),
        )
        return self._goal_result(thread_id)

    def _goal_result(self, thread_id: str) -> dict[str, Any]:
        # Read back after the change, Goal and outcome together: a Turn may
        # settle as soon as the change commits, and pairing the changed Goal
        # with that Turn's outcome would describe no state that existed.
        goal, outcome = self.application.goals.read_with_outcome(thread_id)
        return {
            **self._goal_view(goal, outcome),
            "reviews": list(self.application.goals.read_reviews(thread_id, goal)),
        }

    @staticmethod
    def _goal_view(goal, outcome) -> dict[str, Any]:
        return {
            "goal": thread_goal_view(goal) if goal is not None else None,
            "outcome": (goal_outcome_view(outcome) if outcome is not None else None),
        }
