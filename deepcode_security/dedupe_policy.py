"""Dedupe pair-decision policy: SAME criterion and refusal-as-NO_DECISION.

Borrowed (Apache-2.0) from ``openai/codex-security``:
``sdk/typescript/src/deduplication/deduplication-prompts.ts`` (SAME is
recommended only when one concrete, behaviour-preserving remediation closes
every reported issue), ``sdk/typescript/src/deduplication/refusal.ts``
(policy refusals are recognised as refusals, not failures) and
``sdk/typescript/docs/findings-service.md`` (a refused pair is recorded as
``NO_DECISION``; it is never retried with another model and stays separate —
separate is not the same as confirmed unique).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

DECISIONS: tuple[str, ...] = ("SAME", "DISTINCT", "NO_DECISION")

# Prompt text for a pair reviewer.  Two findings are SAME only when a single
# concrete fix removes both; surface similarity is explicitly not enough.
SAME_CRITERION = (
    "Decide SAME only when one concrete, behaviour-preserving remediation would "
    "plausibly close every reported issue. A shared repository, service, owner, "
    "CWE, filename, symbol or similar wording is not enough. If no single fix "
    "closes both, choose DISTINCT. If you cannot decide, answer NO_DECISION "
    "with your reason."
)

_REFUSAL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(i|we)\s+(can(?:no|')t|cannot|am unable to|won'?t|will not)\s+(help|assist|comply|do that|provide)",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(i'?m|i am)\s+(not able|unable|sorry,? (but )?i can)", re.IGNORECASE
    ),
    re.compile(
        r"\b(against|violates?)\s+(my|our|the)\s+(policy|policies|guidelines|ethics)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(cannot|can'?t|unable to)\s+(assist|help)\s+with\s+(this|that|such)\b",
        re.IGNORECASE,
    ),
    re.compile(r"(抱歉|对不起).{0,12}(无法|不能|不可以)(协助|帮助|提供|完成)"),
    re.compile(r"(违反|不符合).{0,8}(政策|规范|准则|安全策略)"),
    re.compile(r"拒绝(回答|协助|提供)"),
)


def is_refusal(text: Any) -> bool:
    value = str(text or "")
    return any(pattern.search(value) for pattern in _REFUSAL_PATTERNS)


def parse_pair_decision(payload: Mapping[str, Any] | str | None) -> dict[str, Any]:
    """Normalise one pair reviewer reply.  Anything unusable becomes NO_DECISION."""

    if isinstance(payload, str):
        text = payload
        if is_refusal(text):
            return {
                "decision": "NO_DECISION",
                "rationale": text.strip()[:500],
                "refusal": True,
                "ok": False,
                "error": "policy refusal detected",
            }
        data: Mapping[str, Any] = {"rationale": text}
    elif isinstance(payload, Mapping):
        data = payload
        text = str(
            data.get("rationale") or data.get("reason") or data.get("text") or ""
        )
    else:
        return {
            "decision": "NO_DECISION",
            "rationale": "",
            "refusal": False,
            "ok": False,
            "error": "empty payload",
        }
    rationale = text.strip()[:500]
    decision = str(data.get("decision") or "").strip().upper().replace(" ", "_")
    refusal = (
        bool(data.get("refusal"))
        or is_refusal(rationale)
        or (
            decision == "NO_DECISION"
            and "refus" in str(data.get("error") or "").lower()
        )
    )
    if refusal:
        return {
            "decision": "NO_DECISION",
            "rationale": rationale,
            "refusal": True,
            "ok": False,
            "error": "policy refusal",
        }
    if decision not in DECISIONS:
        return {
            "decision": "NO_DECISION",
            "rationale": rationale,
            "refusal": False,
            "ok": False,
            "error": f"unrecognized decision {decision!r}",
        }
    return {
        "decision": decision,
        "rationale": rationale,
        "refusal": False,
        "ok": True,
        "error": "",
    }


def resolve_pairs(pairs: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Resolve pair decisions into groups.

    ``pairs`` items: ``{"a": id, "b": id, "decision"|"payload": ...}``.
    Rules:
      * SAME edges are merged with union-find only when no DISTINCT or
        NO_DECISION edge exists anywhere inside the merged component
        (a contradiction blocks the merge; the candidates stay separate).
      * A refused pair is recorded as ``NO_DECISION`` and never counted as
        confirmed unique.
    """

    parsed: list[dict[str, Any]] = []
    ids: set[str] = set()
    for pair in pairs:
        a = str(pair.get("a") or pair.get("left") or "")
        b = str(pair.get("b") or pair.get("right") or "")
        if not a or not b or a == b:
            continue
        raw = pair.get("decision") if "decision" in pair else pair.get("payload")
        if isinstance(raw, Mapping):
            raw = {
                **raw,
                **{
                    k: v
                    for k, v in pair.items()
                    if k in {"rationale", "reason", "refusal"}
                },
            }
        elif isinstance(raw, str):
            raw = {
                "decision": raw,
                "rationale": pair.get("rationale", pair.get("reason", "")),
            }
        parsed.append({"a": a, "b": b, **parse_pair_decision(raw)})
        ids.update((a, b))

    parent: dict[str, str] = {cid: cid for cid in ids}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(x: str, y: str) -> None:
        rx, ry = find(x), find(y)
        if rx != ry:
            parent[ry] = rx

    for item in parsed:
        if item["decision"] == "SAME":
            union(item["a"], item["b"])

    members: dict[str, list[str]] = {}
    for cid in sorted(ids):
        members.setdefault(find(cid), []).append(cid)

    contradicted: dict[str, list[dict[str, Any]]] = {}
    for item in parsed:
        if item["decision"] == "SAME":
            continue
        blocker = {
            "a": item["a"],
            "b": item["b"],
            "decision": item["decision"],
            "rationale": item["rationale"],
        }
        for endpoint in (item["a"], item["b"]):
            root = find(endpoint)
            if len(members[root]) > 1:
                bucket = contradicted.setdefault(root, [])
                if blocker not in bucket:
                    bucket.append(blocker)

    groups: list[list[str]] = []
    for root, member_ids in members.items():
        if root in contradicted:
            groups.extend([cid] for cid in member_ids)
        else:
            groups.append(member_ids)

    no_decision_pairs = [
        {
            "a": item["a"],
            "b": item["b"],
            "rationale": item["rationale"],
            "error": item["error"],
        }
        for item in parsed
        if item["decision"] == "NO_DECISION"
    ]
    distinct_pairs = [
        {"a": item["a"], "b": item["b"], "rationale": item["rationale"]}
        for item in parsed
        if item["decision"] == "DISTINCT"
    ]
    return {
        "groups": groups,
        "no_decision_pairs": no_decision_pairs,
        "distinct_pairs": distinct_pairs,
        "contradicted_components": [
            {"members": members[root], "blockers": blockers}
            for root, blockers in contradicted.items()
        ],
        "pairs": parsed,
    }


__all__ = [
    "DECISIONS",
    "SAME_CRITERION",
    "is_refusal",
    "parse_pair_decision",
    "resolve_pairs",
]
