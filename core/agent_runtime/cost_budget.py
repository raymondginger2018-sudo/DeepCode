"""Hard USD spend fuse for an agent session.

Semantics follow the Claude Agent SDK's ``max_budget_usd`` option
(``claude-agent-sdk-python``, MIT): the cap is checked *after* every provider
response is accounted, so one in-flight request can carry the spend past the
cap by at most a single response — but no further model request is issued
once the cap is reached. The run stops with ``stop_reason="budget_usd"``.

The ``CostBudget`` object is shared between an :class:`AgentSession` and every
:class:`AgentRunSpec` that session builds, so the cap is cumulative across
Turns and compaction calls. A host that wants a per-Turn cap passes a fresh
``CostBudget`` instead.

Spend is priced from :mod:`core.providers.catalog` (USD per 1M input/output
tokens). A model whose pricing is unknown contributes 0 USD and bumps
``unpriced_calls`` so a caller can tell "no spend" from "cannot price".
Cached prompt tokens are billed at the standard input rate here: a cap that
under-counts cached input would not be a cap.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from typing import Any

from core.providers.catalog import ModelInfo, resolve_model_info

BUDGET_USD_ENV = "DEEPCODE_MAX_BUDGET_USD"
STOP_REASON_BUDGET_USD = "budget_usd"


def _as_int(value: Any) -> int:
    try:
        number = int(value or 0)
    except (TypeError, ValueError):
        return 0
    return max(0, number)


def _as_positive_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    return number


def resolve_max_budget_usd(configured: Any) -> float | None:
    """Effective cap: ``DEEPCODE_MAX_BUDGET_USD`` > config value > None.

    Mirrors :func:`core.providers.catalog.resolve_generation_max_tokens`:
    the environment escape hatch wins, an unparseable/non-positive value is
    ignored, and ``None`` means no cap.
    """
    override = os.environ.get(BUDGET_USD_ENV, "").strip()
    if override:
        parsed = _as_positive_float(override)
        if parsed is not None:
            return parsed
    return _as_positive_float(configured)


class CostBudget:
    """Cumulative USD accounting plus a hard cap, shared across runs."""

    def __init__(
        self,
        max_budget_usd: float,
        *,
        pricing: Callable[[str | None], ModelInfo] = resolve_model_info,
    ) -> None:
        limit = _as_positive_float(max_budget_usd)
        if limit is None:
            raise ValueError("max_budget_usd must be a positive number")
        self.max_budget_usd = limit
        self._pricing = pricing
        self.spent_usd = 0.0
        self.calls = 0
        self.unpriced_calls = 0
        self.last_model = ""

    def charge(self, model: str | None, usage: Mapping[str, Any] | None) -> float:
        """Add one provider response's cost; returns the delta in USD."""
        self.calls += 1
        self.last_model = str(model or "")
        data = usage or {}
        prompt_tokens = _as_int(data.get("prompt_tokens"))
        completion_tokens = _as_int(data.get("completion_tokens"))
        if prompt_tokens <= 0 and completion_tokens <= 0:
            return 0.0
        try:
            info = self._pricing(model)
        except Exception:  # noqa: BLE001 - pricing must never break a run
            info = None
        price_in = getattr(info, "input_cost_per_1m", None)
        price_out = getattr(info, "output_cost_per_1m", None)
        if price_in is None and price_out is None:
            self.unpriced_calls += 1
            return 0.0
        delta = 0.0
        if price_in is not None:
            delta += prompt_tokens / 1_000_000 * float(price_in)
        if price_out is not None:
            delta += completion_tokens / 1_000_000 * float(price_out)
        self.spent_usd += delta
        return delta

    @property
    def exceeded(self) -> bool:
        return self.spent_usd >= self.max_budget_usd

    @property
    def remaining_usd(self) -> float:
        return max(0.0, self.max_budget_usd - self.spent_usd)

    def stop_message(self) -> str:
        """The user-facing note when the cap ends the run."""
        return (
            "Stopped: max_budget_usd is reached "
            f"(${self.spent_usd:.4f} spent of ${self.max_budget_usd:.4f}). "
            "No further model requests were made. Raise max_budget_usd "
            f"(or {BUDGET_USD_ENV}) to continue."
        )

    def summary(self) -> dict[str, Any]:
        return {
            "max_budget_usd": self.max_budget_usd,
            "spent_usd": round(self.spent_usd, 6),
            "remaining_usd": round(self.remaining_usd, 6),
            "exceeded": self.exceeded,
            "calls": self.calls,
            "unpriced_calls": self.unpriced_calls,
            "last_model": self.last_model,
        }


__all__ = [
    "BUDGET_USD_ENV",
    "STOP_REASON_BUDGET_USD",
    "CostBudget",
    "resolve_max_budget_usd",
]
