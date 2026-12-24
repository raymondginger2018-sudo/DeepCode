"""Multi-pass patch competition: blind candidates, scored rounds, fresh-base replay.

Borrowed (Apache-2.0) from ``openai/codex-security``:
``plugins/codex-security/multi-pass/flows/latest.yaml`` (3 rounds, accept
threshold 7/10, early stop 9/10; three blind reviewers on completeness,
behaviour and maintainability), ``flows/graph.yaml`` (serial refine after a
rejection vs parallel restart) and ``skills/fix-finding-multipass/SKILL.md``
(blind solvers/reviewers; replay the diff on a fresh base and verify the tree
id).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

DEFAULT_ROUNDS = 3
DEFAULT_ACCEPT_THRESHOLD = 7.0
DEFAULT_EARLY_STOP = 9.0
DEFAULT_REVIEWERS = 3
SCORE_SCALE = 10.0

REVIEW_DIMENSIONS: tuple[str, ...] = ("completeness", "behaviour", "maintainability")

BLIND_REVIEW_RULE = (
    "Reviewers never see another reviewer's scores, the solver's rationale, or "
    "peer workspaces. Score each dimension 0-10 from the patch and the finding alone."
)


@dataclass(frozen=True)
class MultiPassConfig:
    rounds: int = DEFAULT_ROUNDS
    accept_threshold: float = DEFAULT_ACCEPT_THRESHOLD
    early_stop: float = DEFAULT_EARLY_STOP
    reviewers: int = DEFAULT_REVIEWERS
    scale: float = SCORE_SCALE

    def to_dict(self) -> dict[str, Any]:
        return {
            "rounds": self.rounds,
            "accept_threshold": self.accept_threshold,
            "early_stop": self.early_stop,
            "reviewers": self.reviewers,
            "scale": self.scale,
        }


def blind_reviewer_brief(
    *,
    finding: Mapping[str, Any],
    patch_text: str,
    dimensions: Sequence[str] = REVIEW_DIMENSIONS,
) -> dict[str, Any]:
    """What one blind reviewer may see: the finding facts and the patch only."""

    safe_finding = {
        k: finding.get(k)
        for k in ("finding_id", "title", "file_path", "line", "cwe")
        if k in finding
    }
    return {
        "dimensions": list(dimensions),
        "finding": safe_finding,
        "patch": str(patch_text),
        "rule": BLIND_REVIEW_RULE,
        "other_reviewers": "hidden",
    }


def score_round(
    scores: Sequence[float], config: MultiPassConfig | None = None
) -> dict[str, Any]:
    cfg = config or MultiPassConfig()
    values = [max(0.0, min(cfg.scale, float(s))) for s in scores]
    if not values:
        return {
            "mean": 0.0,
            "scores": [],
            "accepted": False,
            "early_stop": False,
            "complete": False,
        }
    mean = round(sum(values) / len(values), 4)
    return {
        "mean": mean,
        "scores": values,
        "accepted": mean >= cfg.accept_threshold,
        "early_stop": mean >= cfg.early_stop,
        "complete": len(values) >= cfg.reviewers,
    }


@dataclass
class MultiPassFlow:
    config: MultiPassConfig = field(default_factory=MultiPassConfig)
    history: list[dict[str, Any]] = field(default_factory=list)
    decision: str = ""
    winner_round: int | None = None

    def record_round(
        self,
        scores: Sequence[float],
        *,
        round_index: int | None = None,
        parallel_available: bool = False,
    ) -> dict[str, Any]:
        index = round_index if round_index is not None else len(self.history) + 1
        result = score_round(scores, self.config)
        if not result["complete"]:
            decision = "need_more_reviewers"
        elif result["early_stop"]:
            decision = "stop_early_accept"
            self.winner_round = index
        elif result["accepted"]:
            decision = "accept"
            self.winner_round = index
        elif len(self.history) + 1 >= self.config.rounds:
            decision = "parallel_restart" if parallel_available else "exhausted"
        else:
            decision = "refine_serial"
        entry = {"round": index, **result, "decision": decision}
        self.history.append(entry)
        self.decision = decision
        return entry

    @property
    def done(self) -> bool:
        return self.decision in {"stop_early_accept", "accept", "exhausted"}

    def best_round(self) -> dict[str, Any] | None:
        scored = [item for item in self.history if item.get("complete")]
        if not scored:
            return None
        return max(scored, key=lambda item: (item["mean"], -item["round"]))

    def summary(self) -> dict[str, Any]:
        return {
            "config": self.config.to_dict(),
            "rounds": len(self.history),
            "decision": self.decision,
            "winner_round": self.winner_round,
            "best": self.best_round(),
            "history": list(self.history),
        }


def replay_on_fresh_base(
    *,
    patch_text: str,
    base_revision: str,
    replay_fn: Callable[[str, str], Mapping[str, Any]],
    expected_tree_id: str | None = None,
) -> dict[str, Any]:
    """Replay the accepted diff on a clean base and verify the resulting tree id."""

    if not str(patch_text or "").strip():
        return {
            "ok": False,
            "reason": "empty patch",
            "tree_id": "",
            "tree_matches": False,
        }
    try:
        outcome = dict(replay_fn(patch_text, base_revision) or {})
    except Exception as exc:  # noqa: BLE001 - a failed replay is data
        return {
            "ok": False,
            "reason": f"replay error: {exc}",
            "tree_id": "",
            "tree_matches": False,
        }
    ok = bool(outcome.get("ok"))
    tree_id = str(outcome.get("tree_id") or "")
    tree_matches = (
        True
        if expected_tree_id is None
        else (bool(tree_id) and tree_id == expected_tree_id)
    )
    return {
        "ok": ok and tree_matches,
        "reason": str(
            outcome.get("reason")
            or ("" if ok and tree_matches else "replay or tree id mismatch")
        ),
        "tree_id": tree_id,
        "tree_matches": tree_matches,
        "base_revision": base_revision,
    }


__all__ = [
    "BLIND_REVIEW_RULE",
    "DEFAULT_ACCEPT_THRESHOLD",
    "DEFAULT_EARLY_STOP",
    "DEFAULT_REVIEWERS",
    "DEFAULT_ROUNDS",
    "REVIEW_DIMENSIONS",
    "MultiPassConfig",
    "MultiPassFlow",
    "blind_reviewer_brief",
    "replay_on_fresh_base",
    "score_round",
]
