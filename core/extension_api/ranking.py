"""Differential response ranking (Burp ``ResponseVariationsAnalyzer``).

Given a batch of responses (probe results, API calls, tool outputs), compute
a deterministic variation signature relative to the first baseline sample:
status change, length delta, keyword count deltas and content-hash change.
Higher scores surface the most "interesting" samples without an LLM.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

_WS_RE = re.compile(r"\s+")


@dataclass(frozen=True, slots=True)
class ResponseSample:
    body: str = ""
    status_code: int | None = None
    label: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "status_code": self.status_code,
            "length": len(self.body),
            "sha256": hashlib.sha256(self.body.encode("utf-8", "replace")).hexdigest()[
                :16
            ],
        }


def coerce_sample(raw: Any) -> ResponseSample:
    if isinstance(raw, ResponseSample):
        return raw
    if isinstance(raw, Mapping):
        status = raw.get("status_code", raw.get("status"))
        if isinstance(status, str) and status.isdigit():
            status = int(status)
        if not isinstance(status, int):
            status = None
        body = raw.get("body", raw.get("content", raw.get("text", "")))
        return ResponseSample(
            body="" if body is None else str(body),
            status_code=status,
            label=str(raw.get("label", "")),
        )
    return ResponseSample(body=str(raw))


def count_keywords(text: str, keywords: Iterable[str]) -> dict[str, int]:
    lowered = text.lower()
    counts: dict[str, int] = {}
    for keyword in keywords:
        key = str(keyword)
        if not key:
            continue
        counts[key] = lowered.count(key.lower())
    return counts


def _structural_hash(body: str) -> str:
    normalized = _WS_RE.sub(" ", body.strip())
    return hashlib.sha256(normalized.encode("utf-8", "replace")).hexdigest()


@dataclass(frozen=True, slots=True)
class VariationResult:
    index: int
    label: str
    score: float
    status_changed: bool
    length_delta_ratio: float
    keyword_deltas: Mapping[str, int] = field(default_factory=dict)
    body_changed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "label": self.label,
            "score": self.score,
            "status_changed": self.status_changed,
            "length_delta_ratio": round(self.length_delta_ratio, 4),
            "keyword_deltas": dict(self.keyword_deltas),
            "body_changed": self.body_changed,
        }


class ResponseVariationsAnalyzer:
    """Compare every added response against the first (baseline) response."""

    def __init__(self, keywords: Iterable[str] = ()) -> None:
        self.keywords = tuple(dict.fromkeys(str(k) for k in keywords if str(k)))
        self._samples: list[ResponseSample] = []
        self._signatures: list[dict[str, Any]] = []

    def add(self, response: Any) -> int:
        sample = coerce_sample(response)
        index = len(self._samples)
        self._samples.append(sample)
        self._signatures.append(
            {
                "status": sample.status_code,
                "length": len(sample.body),
                "keywords": count_keywords(sample.body, self.keywords),
                "hash": _structural_hash(sample.body),
            }
        )
        return index

    def __len__(self) -> int:
        return len(self._samples)

    def analyze(self) -> list[VariationResult]:
        if not self._signatures:
            return []
        base = self._signatures[0]
        base_len = max(int(base["length"]), 1)
        base_kw_total = max(sum(base["keywords"].values()), 1)
        results: list[VariationResult] = []
        for index, (sample, sig) in enumerate(zip(self._samples, self._signatures)):
            status_changed = sig["status"] != base["status"]
            length_ratio = min(1.0, abs(int(sig["length"]) - base_len) / base_len)
            deltas = {
                key: int(sig["keywords"][key]) - int(base["keywords"][key])
                for key in self.keywords
            }
            delta_abs = sum(abs(v) for v in deltas.values())
            keyword_ratio = min(1.0, delta_abs / base_kw_total)
            body_changed = sig["hash"] != base["hash"]
            score = 0.0
            if status_changed:
                score += 1.0
            score += 0.5 * length_ratio
            score += 0.8 * keyword_ratio
            if body_changed:
                score += 0.2
            results.append(
                VariationResult(
                    index=index,
                    label=sample.label,
                    score=round(score, 4),
                    status_changed=status_changed,
                    length_delta_ratio=length_ratio,
                    keyword_deltas=deltas,
                    body_changed=body_changed,
                )
            )
        return results


class RankingAlgorithm(StrEnum):
    VARIATION_SCORE = "variation_score"
    STATUS_CHANGE_FIRST = "status_change_first"
    LENGTH_DELTA = "length_delta"


@dataclass(frozen=True, slots=True)
class RankedResponse:
    index: int
    label: str
    score: float
    sample: ResponseSample
    variation: VariationResult

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "label": self.label,
            "score": self.score,
            "variation": self.variation.to_dict(),
        }


def rank_responses(
    responses: Sequence[Any],
    *,
    keywords: Iterable[str] = (),
    algorithm: RankingAlgorithm = RankingAlgorithm.VARIATION_SCORE,
    top_k: int | None = None,
) -> list[RankedResponse]:
    analyzer = ResponseVariationsAnalyzer(keywords)
    samples: list[ResponseSample] = []
    for response in responses:
        analyzer.add(response)
        samples.append(coerce_sample(response))
    variations = analyzer.analyze()
    if algorithm is RankingAlgorithm.STATUS_CHANGE_FIRST:
        key = lambda v: (not v.status_changed, -v.score, v.index)
    elif algorithm is RankingAlgorithm.LENGTH_DELTA:
        key = lambda v: (-v.length_delta_ratio, -v.score, v.index)
    else:
        key = lambda v: (-v.score, v.index)
    ranked = [
        RankedResponse(
            index=v.index,
            label=v.label,
            score=v.score,
            sample=samples[v.index],
            variation=v,
        )
        for v in sorted(variations, key=key)
    ]
    return ranked if top_k is None else ranked[:top_k]


__all__ = [
    "RankedResponse",
    "RankingAlgorithm",
    "ResponseSample",
    "ResponseVariationsAnalyzer",
    "VariationResult",
    "coerce_sample",
    "count_keywords",
    "rank_responses",
]
