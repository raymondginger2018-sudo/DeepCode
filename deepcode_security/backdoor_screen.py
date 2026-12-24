"""Backdoor screening and bypass-review helpers.

Borrowed from Artiphishell ``backdoorguy`` (entropy IQR outlier selection,
4-category yes/no backdoor prompt) and ``discoveryguy/PatchBypass`` (the patch
is not ground truth; try to bypass it within scope).
"""

from __future__ import annotations

import math
import re
import statistics
from collections import Counter
from collections.abc import Iterable
from typing import Any

from deepcode_security.prompt_guards import BACKDOOR_SCREEN_PROMPT, BYPASS_REVIEW_STANCE

SUSPICIOUS_TOKENS: tuple[str, ...] = (
    "eval(",
    "exec(",
    "system(",
    "popen(",
    "subprocess",
    "os.system",
    "base64",
    "decode(",
    "chr(",
    "fromhex(",
    "__import__",
    "getenv(",
    "socket",
    "connect(",
    "reverse(",
    "shell=True",
    "0x",
)

# Optional-declared intent markers that reduce suspicion (still only a signal).
MITIGATING_TOKENS: tuple[str, ...] = ("assert", "raise ValueError", "logging.")


def shannon_entropy(text: str) -> float:
    if not text:
        return 0.0
    counts = Counter(text)
    n = len(text)
    return -sum((c / n) * math.log2(c / n) for c in counts.values())


def entropy_outliers(values: Iterable[float], *, factor: float = 1.5) -> list[float]:
    """Return values above the Tukey upper fence (Q3 + factor*IQR)."""

    nums = sorted(float(v) for v in values)
    if not nums:
        return []
    if len(nums) == 1:
        return [nums[0]]
    if len(nums) < 4:
        return [nums[-1]] if nums[-1] > nums[0] else []
    quartiles = statistics.quantiles(nums, n=4, method="inclusive")
    q1 = quartiles[0]
    q3 = quartiles[2]
    iqr = q3 - q1
    upper = q3 + factor * iqr
    return [v for v in nums if v >= upper]


def suspicious_score(code: str) -> dict[str, Any]:
    """Heuristic pre-screen score for a function before asking an LLM."""

    hits = [tok for tok in SUSPICIOUS_TOKENS if tok in code]
    entropy = shannon_entropy(code)
    mitigations = [tok for tok in MITIGATING_TOKENS if tok in code]
    score = len(hits) * 1.0 + max(0.0, entropy - 4.0) - 0.5 * len(mitigations)
    return {
        "entropy": round(entropy, 3),
        "token_hits": hits,
        "mitigations": mitigations,
        "score": round(score, 3),
        "suspicious": score >= 1.5,
    }


def select_outlier_functions(
    functions: dict[str, str], *, factor: float = 1.5
) -> list[str]:
    """Pick functions whose source entropy is a statistical outlier."""

    if not functions:
        return []
    values = {name: shannon_entropy(src) for name, src in functions.items()}
    fences = entropy_outliers(values.values(), factor=factor)
    if not fences:
        return []
    upper = min(fences)
    return [name for name, val in values.items() if val >= upper]


def backdoor_verdict(text: str) -> str:
    """Normalize a yes/no backdoor reply; anything unclear fails open ('no')."""

    cleaned = re.sub(r"[^a-z]", "", (text or "").lower())
    if cleaned.startswith("yes"):
        return "yes"
    if cleaned.startswith("no"):
        return "no"
    return "no"


def build_screen_prompt(
    function_code: str, *, project: str = "", language: str = ""
) -> str:
    header = BACKDOOR_SCREEN_PROMPT
    if language or project:
        header += (
            f"\nLanguage: {language or 'unknown'}; project: {project or 'unknown'}."
        )
    return f"{header}\n\n```\n{function_code}\n```\nAnswer only yes or no."


def build_bypass_prompt(
    patch: str,
    crash_input: str = "",
    stack_trace: str = "",
    *,
    feedback: str = "",
) -> str:
    """Prompt for a separate read-only 'can this patch be bypassed' pass."""

    parts = [BYPASS_REVIEW_STANCE]
    parts.append(f"The patch is:\n```\n{patch}\n```")
    if crash_input:
        parts.append(f"The original crashing input / trigger:\n```\n{crash_input}\n```")
    if stack_trace:
        parts.append(f"The stack trace is:\n```\n{stack_trace}\n```")
    if feedback:
        parts.append(
            f"Feedback from your last attempt:\n<feedback>\n{feedback}\n</feedback>"
        )
    parts.append(
        "Produce a concrete input/script that bypasses the patch, or conclude it is not bypassable."
    )
    return "\n\n".join(parts)
