"""PaperBench-style hierarchical rubric grader with deterministic weighting.

Distilled from openai/frontier-evals ``project/paperbench`` (MIT) — the rubric
and grading layer used to score paper replications, plus the CORE-Bench task
capsule shape (easy / medium / hard) for packaging the same kind of task:

- **Rubric tree.** Every node is a requirement with a numeric weight; leaves
  carry a ``task_category`` (Code Development / Code Execution / Result
  Analysis / Subjective Assessment) and internal nodes must not. Validation in
  ``__post_init__`` rejects malformed trees before any judge call.
- **Weighted aggregation.** An internal node's score is the weight-averaged
  score of its children (0.0 when total child weight is 0). A disqualify pass
  zeroes every leaf under a node. ``code_only`` keeps just the code categories.
- **Judge prompts.** Grading is a fresh-context LLM call per leaf with the
  preceding criteria, the criterion, and its category question. Submissions are
  expected to ship ``reproduce.sh`` and ``reproduce.log`` — a missing artefact
  fails the criteria that depend on it. The judge returns ``# Expectations`` /
  ``# Reality`` / ``# Score``; ``parse_judge_response`` extracts a score in
  [0, 1].
- **Injectable grading loop.** ``grade_rubric`` takes a ``judge_fn`` and
  returns the graded tree plus leaf/invalid counts — no network needed in tests.
- **CORE-Bench capsules.** ``CapsuleTask`` captures task_id / capsule_id /
  difficulty (easy = pre-run results, medium = Dockerfile given, hard = README
  only) and renders the difficulty-specific prompt.

Stdlib only; deterministic.
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field, replace
from typing import Any

VALID_TASK_CATEGORIES = (
    "Code Development",
    "Code Execution",
    "Result Analysis",
    "Subjective Assessment",
)
TASK_CATEGORY_QUESTIONS = {
    "Code Development": (
        "Does the submission contain code that implements this criterion?"
    ),
    "Code Execution": (
        "Did the submitted code execute and produce the expected output for this criterion?"
    ),
    "Result Analysis": (
        "Does the submission analyze the results to address this criterion?"
    ),
    "Subjective Assessment": (
        "Does the submission satisfy this criterion on judgment?"
    ),
}
CODE_CATEGORIES = ("Code Development", "Code Execution")

DISQUALIFIED_EXPLANATION = "Disqualified"


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


@dataclass
class RubricNode:
    id: str
    requirements: str
    weight: int | float
    sub_tasks: tuple[RubricNode, ...] = ()
    task_category: str | None = None
    finegrained_task_category: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not self.id.strip():
            raise ValueError("rubric node id must be a non-empty string")
        if not isinstance(self.requirements, str) or not self.requirements.strip():
            raise ValueError(f"rubric node {self.id!r} needs a requirements string")
        if not _is_number(self.weight) or float(self.weight) < 0:
            raise ValueError(f"rubric node {self.id!r} weight must be a number >= 0")
        self.sub_tasks = tuple(self.sub_tasks or ())
        if self.is_leaf:
            if self.task_category not in VALID_TASK_CATEGORIES:
                raise ValueError(
                    f"leaf node {self.id!r} task_category must be one of "
                    f"{VALID_TASK_CATEGORIES}, got {self.task_category!r}"
                )
        elif self.task_category is not None:
            raise ValueError(f"non-leaf node {self.id!r} must not set task_category")
        if (
            self.finegrained_task_category is not None
            and not str(self.finegrained_task_category).strip()
        ):
            raise ValueError(
                f"rubric node {self.id!r} has empty finegrained_task_category"
            )

    # --- shape -------------------------------------------------------------

    @property
    def is_leaf(self) -> bool:
        return not self.sub_tasks

    def leaf_nodes(self) -> list[RubricNode]:
        if self.is_leaf:
            return [self]
        out: list[RubricNode] = []
        for child in self.sub_tasks:
            out.extend(child.leaf_nodes())
        return out

    def descendants_depth_first(self) -> list[tuple[RubricNode, int]]:
        out: list[tuple[RubricNode, int]] = []
        for child in self.sub_tasks:
            out.append((child, 1))
            out.extend(
                (node, depth + 1) for node, depth in child.descendants_depth_first()
            )
        return out

    def walk(self) -> Iterator[tuple[RubricNode, tuple[str, ...]]]:
        yield self, (self.id,)
        for child in self.sub_tasks:
            for node, path in child.walk():
                yield node, (self.id,) + path

    def find(self, node_id: str) -> RubricNode | None:
        for node, _path in self.walk():
            if node.id == node_id:
                return node
        return None

    def find_path_to_descendant(self, node_id: str) -> list[str] | None:
        for node, path in self.walk():
            if node.id == node_id:
                return list(path)
        return None

    def contains(self, node_id: str) -> bool:
        return self.find(node_id) is not None

    def get_parent(self, node_id: str) -> RubricNode | None:
        for node, path in self.walk():
            if node.id == node_id and len(path) > 1:
                return self.find(path[-2])
        return None

    def get_prior_nodes(self, node_id: str) -> list[RubricNode]:
        """Nodes in depth-first order that precede ``node_id``."""
        prior: list[RubricNode] = []
        for node, _path in self.walk():
            if node.id == node_id:
                return prior
            prior.append(node)
        return prior

    # --- structural transforms (return new trees) -------------------------

    def set_sub_tasks(self, sub_tasks: Iterable[RubricNode]) -> RubricNode:
        if self.is_leaf and self.task_category is not None:
            raise ValueError(
                f"cannot add sub_tasks to leaf {self.id!r} without clearing category"
            )
        return replace(self, sub_tasks=tuple(sub_tasks))

    def add_sub_task(self, child: RubricNode) -> RubricNode:
        children = () if self.is_leaf else self.sub_tasks
        return replace(self, sub_tasks=tuple(children) + (child,), task_category=None)

    def set_requirements(self, requirements: str) -> RubricNode:
        return replace(self, requirements=requirements)

    def set_weight(self, weight: float) -> RubricNode:
        return replace(self, weight=weight)

    def set_id(self, new_id: str) -> RubricNode:
        return replace(self, id=new_id)

    def set_task_category(self, category: str) -> RubricNode:
        if not self.is_leaf:
            raise ValueError(f"cannot set task_category on non-leaf {self.id!r}")
        return replace(self, task_category=category)

    def replace(self, node_id: str, replacement: RubricNode) -> RubricNode:
        if self.id == node_id:
            return replacement
        children = tuple(
            child.replace(node_id, replacement) for child in self.sub_tasks
        )
        return replace(self, sub_tasks=children)

    def delete(self, node_id: str) -> RubricNode:
        if self.id == node_id:
            raise ValueError("cannot delete the root node")
        children = tuple(child for child in self.sub_tasks if child.id != node_id)
        new_children = tuple(child.delete(node_id) for child in children)
        return replace(self, sub_tasks=new_children)

    # --- (de)serialization -------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "id": self.id,
            "requirements": self.requirements,
            "weight": self.weight,
            "sub_tasks": [child.to_dict() for child in self.sub_tasks],
            "task_category": self.task_category,
            "finegrained_task_category": self.finegrained_task_category,
        }
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RubricNode:
        return cls(
            id=str(data["id"]),
            requirements=str(data["requirements"]),
            weight=data["weight"],
            sub_tasks=tuple(
                cls.from_dict(item) for item in data.get("sub_tasks") or []
            ),
            task_category=data.get("task_category"),
            finegrained_task_category=data.get("finegrained_task_category"),
        )


@dataclass
class GradedRubricNode(RubricNode):
    score: float = 0.0
    explanation: str = ""

    @classmethod
    def from_rubric(
        cls, node: RubricNode, *, score: float = 0.0, explanation: str = ""
    ) -> GradedRubricNode:
        return cls(
            id=node.id,
            requirements=node.requirements,
            weight=node.weight,
            sub_tasks=tuple(cls.from_rubric(child) for child in node.sub_tasks),
            task_category=node.task_category,
            finegrained_task_category=node.finegrained_task_category,
            score=float(score),
            explanation=explanation,
        )

    def graded_children(self) -> list[GradedRubricNode]:
        return list(self.sub_tasks)  # type: ignore[arg-type]

    def update_all_grades(self) -> None:
        """Recursively recompute internal scores from graded children."""
        children = self.graded_children()
        if not children:
            return
        for child in children:
            child.update_all_grades()
        self.score = score_from_children(children)

    def disqualify(self, reason: str = DISQUALIFIED_EXPLANATION) -> None:
        """Zero every leaf under this node and recompute upward."""
        for node, _path in self.walk():
            if node.is_leaf:
                node.score = 0.0
                node.explanation = reason  # type: ignore[attr-defined]
        self.update_all_grades()
        if self.is_leaf:
            self.score = 0.0
            self.explanation = reason

    def to_dict(self) -> dict[str, Any]:
        data = super().to_dict()
        data["score"] = self.score
        data["explanation"] = self.explanation
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> GradedRubricNode:
        return cls(
            id=str(data["id"]),
            requirements=str(data["requirements"]),
            weight=data["weight"],
            sub_tasks=tuple(
                cls.from_dict(item) for item in data.get("sub_tasks") or []
            ),
            task_category=data.get("task_category"),
            finegrained_task_category=data.get("finegrained_task_category"),
            score=float(data.get("score", 0.0)),
            explanation=str(data.get("explanation", "")),
        )


def score_from_children(children: Iterable[Any]) -> float:
    """Weight-averaged child score; 0.0 when the total child weight is 0."""
    total_weight = 0.0
    total = 0.0
    for child in children:
        weight = float(child.weight)
        total_weight += weight
        total += float(child.score) * weight
    if total_weight == 0.0:
        return 0.0
    return total / total_weight


def validate_tree(root: RubricNode) -> dict[str, Any]:
    errors: list[str] = []
    seen: set[str] = set()
    for node, _path in root.walk():
        if node.id in seen:
            errors.append(f"duplicate rubric node id: {node.id}")
        seen.add(node.id)
        if not _is_number(node.weight) or float(node.weight) < 0:
            errors.append(f"{node.id}: invalid weight {node.weight!r}")
    return {"ok": not errors, "errors": errors, "nodes": len(seen)}


# --- rubric transforms -----------------------------------------------------


def _map_weights(node: RubricNode, fn: Callable[[RubricNode], float]) -> RubricNode:
    children = tuple(_map_weights(child, fn) for child in node.sub_tasks)
    if children:
        rebuilt = replace(node, sub_tasks=children)
        return replace(rebuilt, weight=fn(rebuilt))
    return replace(node, weight=fn(node))


def zero_weight_by_category(node: RubricNode, categories: Iterable[str]) -> RubricNode:
    """Return a copy with leaf weights zeroed for the given categories."""
    targets = set(categories)

    def weight_for(current: RubricNode) -> float:
        if current.is_leaf and current.task_category in targets:
            return 0.0
        return current.weight

    return _map_weights(node, weight_for)


def _keep_categories(node: RubricNode, categories: set[str]) -> bool:
    return any(leaf.task_category in categories for leaf in node.leaf_nodes())


def reduce_to_category(node: RubricNode, categories: Iterable[str]) -> RubricNode:
    """Keep only subtrees that contain a leaf in ``categories``; drop the rest.

    Leaf weights outside the kept categories are zeroed so the kept score is
    the category-restricted score.
    """
    targets = set(categories)
    children = tuple(
        reduced
        for child in node.sub_tasks
        if (reduced := reduce_to_category(child, targets)) is not None
    )
    if node.is_leaf:
        if node.task_category in targets:
            return node
        return None  # type: ignore[return-value]
    if not children:
        return None  # type: ignore[return-value]
    return replace(node, sub_tasks=children)


def code_only(node: RubricNode) -> RubricNode:
    """Reduce the rubric to Code Development + Code Execution leaves."""
    reduced = reduce_to_category(node, CODE_CATEGORIES)
    if reduced is None:
        raise ValueError("rubric has no code-category leaves to keep")
    return reduced


def total_leaf_weight(node: RubricNode) -> float:
    return sum(float(leaf.weight) for leaf in node.leaf_nodes())


def duplicate_with_new_ids(node: RubricNode, prefix: str = "copy_") -> RubricNode:
    counter = 0

    def clone(current: RubricNode) -> RubricNode:
        nonlocal counter
        counter += 1
        return replace(
            current,
            id=f"{prefix}{counter}",
            sub_tasks=tuple(clone(child) for child in current.sub_tasks),
        )

    return clone(node)


# --- judge prompts ---------------------------------------------------------


GRADING_PROMPT = (
    "You are grading a paper-replication submission against one rubric criterion.\n"
    "Use only the submission material in Reality; do not invent evidence.\n"
    "\n# Expectations\n{expectations}\n"
    "\n# Reality\n{reality}\n"
    "\n# Score\n"
    "Give a continuous score between 0 and 1 in the form `Score: <number>`, "
    "followed by a short explanation on the next line."
)

FILE_RANKING_PROMPT = (
    "Rank the files in the submission by how relevant they are to the criterion "
    "below. Return the most relevant paths first, one per line.\n\nCriterion: {criterion}"
)


def build_judge_task_prompt(
    *, code_only: bool = False, resources_provided: bool = False
) -> str:
    """System-style task prompt for the judge (submission shape + rules)."""
    lines = [
        "You are judging whether a submission reproduces the results of a paper.",
        "The submission directory contains the code the replication agent wrote.",
        (
            "It must include `reproduce.sh` (the entry point) and "
            "`reproduce.log` (the captured run output)."
        ),
        (
            "If `reproduce.sh` or `reproduce.log` is missing, mark the criteria that "
            "depend on execution as failed (score 0)."
        ),
        "Grade each leaf criterion independently on a 0..1 continuous scale.",
    ]
    if code_only:
        lines.append(
            "Only code-related criteria (Code Development, Code Execution) are graded."
        )
    if resources_provided:
        lines.append("The submission was allowed to use the provided resources.")
    return "\n".join(lines)


def build_grading_prompt(expectations: str, reality: str) -> str:
    return GRADING_PROMPT.format(
        expectations=expectations.strip(), reality=reality.strip()
    )


def build_criterion_prompt(
    node: RubricNode,
    *,
    preceding_criteria: Iterable[str] = (),
    code_only: bool = False,
) -> str:
    """Prompt for one leaf criterion, wrapping preceding criteria + category question."""
    preceding = "\n".join(f"- {text}" for text in preceding_criteria) or "(none)"
    question = TASK_CATEGORY_QUESTIONS.get(
        node.task_category or "", "Does the submission satisfy this criterion?"
    )
    lines = [
        "<preceding_criteria>",
        preceding,
        "</preceding_criteria>",
        "<criterion>",
        f"{node.id}: {node.requirements}",
        f"Category: {node.task_category} — {question}",
        "</criterion>",
    ]
    if code_only:
        lines.append("(# Note: code-only grading — ignore non-code claims.)")
    return "\n".join(lines)


def build_file_ranking_prompt(criterion: str) -> str:
    return FILE_RANKING_PROMPT.format(criterion=criterion.strip())


def parse_judge_response(text: str) -> dict[str, Any]:
    """Extract ``valid_score`` / ``score`` / ``explanation`` from a judge reply."""
    if not text:
        return {"valid_score": False, "score": 0.0, "explanation": "empty response"}
    lowered = text.lower()
    if "# score" in lowered:
        score_section = text[lowered.find("# score") :]
    elif "score:" in lowered:
        score_section = text[lowered.find("score:") :]
    else:
        return {"valid_score": False, "score": 0.0, "explanation": "no score section"}
    after_label = (
        score_section.split(":", 1)[1] if ":" in score_section else score_section
    )
    number = _first_number(after_label)
    if number is None:
        return {"valid_score": False, "score": 0.0, "explanation": "no number"}
    lines = score_section.splitlines()
    score_line = next(
        (idx for idx, line in enumerate(lines) if _first_number(line) is not None),
        len(lines) - 1,
    )
    rest = [line.strip() for line in lines[score_line + 1 :]]
    while rest and (not rest[0] or rest[0].startswith("#")):
        rest.pop(0)
    explanation = "\n".join(rest).strip()
    valid = 0.0 <= number <= 1.0
    clamped = min(1.0, max(0.0, number))
    return {
        "valid_score": valid,
        "score": clamped,
        "explanation": explanation,
    }


def _first_number(text: str) -> float | None:
    token = ""
    for char in text:
        if char.isdigit() or char in ".-":
            token += char
        elif token:
            break
    if not token:
        return None
    try:
        value = float(token)
    except ValueError:
        return None
    return value if math.isfinite(value) else None


# --- grading loop ----------------------------------------------------------


def grade_rubric(
    root: RubricNode,
    judge_fn: Callable[[GradedRubricNode, str, list[str]], Any],
    *,
    task_prompt: str | None = None,
    code_only_mode: bool = False,
    max_depth: int = 999,
) -> dict[str, Any]:
    """Grade every leaf with ``judge_fn(node, prompt, preceding_criteria)``.

    ``judge_fn`` returns either a float in [0, 1] or a dict with ``score`` /
    ``explanation`` / optional ``valid_score`` / ``token_usage``.
    """
    graded = GradedRubricNode.from_rubric(root)
    prefix_lines = [task_prompt] if task_prompt else []
    preceding: list[str] = list(prefix_lines)
    num_leaves = 0
    num_invalid = 0
    token_usage: dict[str, Any] = {}

    def visit(node: GradedRubricNode, depth: int) -> None:
        nonlocal num_leaves, num_invalid
        if node.is_leaf or depth >= max_depth:
            if node.is_leaf:
                num_leaves += 1
                prompt = build_criterion_prompt(
                    node, preceding_criteria=preceding, code_only=code_only_mode
                )
                result = judge_fn(node, prompt, list(preceding))
                if isinstance(result, dict):
                    raw = result.get("score", 0.0)
                    valid = result.get("valid_score", True)
                    node.explanation = str(result.get("explanation", ""))
                    usage = result.get("token_usage")
                    if isinstance(usage, dict):
                        for key, value in usage.items():
                            if _is_number(value):
                                token_usage[key] = token_usage.get(key, 0) + value
                else:
                    raw, valid = result, True
                if not _is_number(raw) or not (0.0 <= float(raw) <= 1.0) or not valid:
                    num_invalid += 1
                    node.score = 0.0
                    if not node.explanation:
                        node.explanation = "invalid judge score"
                else:
                    node.score = float(raw)
                preceding.append(f"{node.id}: {node.requirements}")
            return
        for child in node.graded_children():
            visit(child, depth + 1)

    visit(graded, 0)
    graded.update_all_grades()
    payload: dict[str, Any] = {
        "score": graded.score,
        "num_leaf_nodes": num_leaves,
        "num_invalid_leaf_nodes": num_invalid,
        "graded_task_tree": graded.to_dict(),
    }
    if token_usage:
        payload["token_usage"] = token_usage
    return payload


def grade_with_scores(
    root: RubricNode, scores: dict[str, float | tuple[float, str]]
) -> dict[str, Any]:
    """Offline grading: seed leaf scores directly by node id (no judge calls)."""
    graded = GradedRubricNode.from_rubric(root)
    num_leaves = 0
    num_invalid = 0

    def visit(node: GradedRubricNode) -> None:
        nonlocal num_leaves, num_invalid
        if node.is_leaf:
            num_leaves += 1
            entry = scores.get(node.id)
            if isinstance(entry, (tuple, list)) and len(entry) == 2:
                value, explanation = entry
                node.explanation = str(explanation)
            else:
                value = entry
            if _is_number(value) and 0.0 <= float(value) <= 1.0:
                node.score = float(value)
            else:
                num_invalid += 1
                node.score = 0.0
                node.explanation = node.explanation or "missing or invalid score"
            return
        for child in node.graded_children():
            visit(child)

    visit(graded)
    graded.update_all_grades()
    return {
        "score": graded.score,
        "num_leaf_nodes": num_leaves,
        "num_invalid_leaf_nodes": num_invalid,
        "graded_task_tree": graded.to_dict(),
    }


def load_graded_tree(data: dict[str, Any]) -> GradedRubricNode:
    return GradedRubricNode.from_dict(data)


# --- metrics ---------------------------------------------------------------


def compute_ars(results: Iterable[Any]) -> float | None:
    """Average replication score across papers (mean of per-paper scores)."""
    scores: list[float] = []
    for item in results:
        if _is_number(item):
            scores.append(float(item))
        elif isinstance(item, dict) and _is_number(item.get("score")):
            scores.append(float(item["score"]))
        elif hasattr(item, "score") and _is_number(item.score):
            scores.append(float(item.score))
    if not scores:
        return None
    return sum(scores) / len(scores)


def compute_agg_stats(scores: Iterable[float]) -> dict[str, Any]:
    values = [float(score) for score in scores if _is_number(score)]
    if not values:
        return {
            "count": 0,
            "mean": None,
            "median": None,
            "std": None,
            "min": None,
            "max": None,
        }
    return {
        "count": len(values),
        "mean": round(sum(values) / len(values), 6),
        "median": round(statistics.median(values), 6),
        "std": round(statistics.pstdev(values), 6) if len(values) > 1 else 0.0,
        "min": min(values),
        "max": max(values),
    }


def per_paper_results(results_by_paper: dict[str, float]) -> list[dict[str, Any]]:
    return [
        {"paper_id": paper_id, "score": float(score)}
        for paper_id, score in sorted(results_by_paper.items())
    ]


# --- CORE-Bench style capsule tasks ---------------------------------------

CORE_DIFFICULTIES = ("easy", "medium", "hard")
DIFFICULTY_HINTS = {
    "easy": "The results are already computed and available in the capsule; "
    "you may answer from the pre-run results.",
    "medium": "A Dockerfile is provided; build the environment and run the code.",
    "hard": "Only the README is provided; write the Dockerfile yourself, build "
    "and run the reproduction from scratch.",
}


@dataclass
class CapsuleTask:
    task_id: str
    capsule_id: str
    difficulty: str
    prompt: str
    result_paths: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.difficulty not in CORE_DIFFICULTIES:
            raise ValueError(f"unknown difficulty: {self.difficulty!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "capsule_id": self.capsule_id,
            "difficulty": self.difficulty,
            "prompt": self.prompt,
            "result_paths": list(self.result_paths),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CapsuleTask:
        return cls(
            task_id=str(data["task_id"]),
            capsule_id=str(data.get("capsule_id", "")),
            difficulty=str(data.get("difficulty", "hard")),
            prompt=str(data.get("prompt", "")),
            result_paths=[str(path) for path in data.get("result_paths", [])],
        )


def capsule_prompt(task: CapsuleTask) -> str:
    """Render the task prompt with the difficulty-specific instruction."""
    lines = [
        f"Task {task.task_id} (capsule {task.capsule_id}, difficulty: {task.difficulty}).",
        task.prompt.strip(),
        DIFFICULTY_HINTS[task.difficulty],
    ]
    if task.result_paths:
        lines.append("Relevant result files: " + ", ".join(task.result_paths))
    return "\n".join(lines)


def capsule_manifest(tasks: Iterable[CapsuleTask]) -> dict[str, Any]:
    items = list(tasks)
    by_difficulty = {difficulty: 0 for difficulty in CORE_DIFFICULTIES}
    for task in items:
        by_difficulty[task.difficulty] = by_difficulty.get(task.difficulty, 0) + 1
    return {
        "count": len(items),
        "by_difficulty": by_difficulty,
        "tasks": [task.to_dict() for task in items],
    }
