"""Three-claim patch review gate (targeted / no new vulnerability / behaviour unchanged).

Design patterns re-implemented for DEEPCODE after studying Anthropic's Claude
Security plugin (proprietary; ideas only, no text or code copied):

* an independent verifier reviews the staged diff directly (not a prose
  summary) and must vouch for three claims with ``CONFIDENT``:
    - TARGETED               the change addresses this one finding only;
    - NO_NEW_VULNERABILITY   the diff opens no new vulnerability;
    - BEHAVIOUR_UNCHANGED    inputs accepted by the code are unchanged
                             (a change to accepted inputs is a behaviour change);
* PASS requires: finding confirmed, exploit closed, tests passed, staged diff
  only, no unrelated change, and all three claims CONFIDENT;
* the patch is never applied automatically; when no project test exercised
  the changed code the result is flagged ``untested``;
* one objection gets one revision round; a second objection declines the patch.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

CLAIMS: tuple[str, ...] = ("TARGETED", "NO_NEW_VULNERABILITY", "BEHAVIOUR_UNCHANGED")
CLAIM_VALUES: tuple[str, ...] = ("CONFIDENT", "NOT_CONFIDENT", "UNSURE")
MAX_REVISION_ROUNDS = 1

PATCH_HEADER_TEMPLATE = (
    "# {title}\n"
    "# Finding: {finding_id}\n"
    "# Review: analyzed by independent verifier and a fresh adversarial reviewer\n"
    "# Claims: TARGETED={targeted} NO_NEW_VULNERABILITY={no_new_vulnerability} BEHAVIOUR_UNCHANGED={behaviour_unchanged}\n"
    "# Tests: {tests}\n"
    "# Apply: git apply <this file>  (not applied automatically)\n"
)

# Staging markers used by helper tooling; kept here so tests do not depend on
# the proprietary plugin's wire format.
STAGE_FORMAT = "STAGED\n{body}\nEND_STAGED\n"


def normalize_claim(value: Any) -> str:
    raw = str(value or "").strip().upper().replace("-", "_").replace(" ", "_")
    aliases = {"TRUE": "CONFIDENT", "YES": "CONFIDENT", "FALSE": "NOT_CONFIDENT", "NO": "NOT_CONFIDENT", "MAYBE": "UNSURE", "UNKNOWN": "UNSURE"}
    raw = aliases.get(raw, raw)
    return raw if raw in CLAIM_VALUES else "UNSURE"


def evaluate_patch_review(
    *,
    finding_confirmed: bool,
    exploit_closed: bool,
    staged: bool,
    tests_passed: bool | None,
    untested: bool = False,
    unrelated_changes: bool = False,
    security_weakening: bool = False,
    claims: Mapping[str, Any] | None = None,
    revision_rounds: int = 0,
    objections: Sequence[str] = (),
) -> dict[str, Any]:
    """Deterministic PASS/REJECT for one patch, with blocking reasons."""

    normalized_claims = {name: normalize_claim((claims or {}).get(name)) for name in CLAIMS}
    blocking: list[str] = []
    if not finding_confirmed:
        blocking.append("finding_not_confirmed")
    if not exploit_closed:
        blocking.append("exploit_not_closed")
    if not staged:
        blocking.append("changes_not_staged")
    if tests_passed is False:
        blocking.append("tests_failed")
    if tests_passed is None and not untested:
        blocking.append("test_status_unknown")
    if unrelated_changes:
        blocking.append("unrelated_changes")
    if security_weakening:
        blocking.append("security_weakening_change")
    for name in CLAIMS:
        if normalized_claims[name] != "CONFIDENT":
            blocking.append(f"claim_{name.lower()}_{normalized_claims[name].lower()}")
    if objections and int(revision_rounds) >= MAX_REVISION_ROUNDS:
        blocking.append("objection_unresolved_after_revision")

    passed = not blocking
    tests_ran = bool(tests_passed) and not untested
    return {
        "passed": passed,
        "blocking": blocking,
        "claims": normalized_claims,
        "untested": bool(untested or not tests_ran),
        "tests_ran": tests_ran,
        "revision_rounds": int(revision_rounds),
        "objections": list(objections),
        "apply_automatically": False,
    }


def render_patch_header(
    *,
    title: str,
    finding_id: str,
    review: Mapping[str, Any],
) -> str:
    """Header comment placed above a unified diff (git apply ignores ``#`` lines)."""

    claims = review.get("claims") or {}
    if review.get("tests_ran"):
        tests_text = "project tests ran on changed code"
    elif review.get("untested"):
        tests_text = "untested: no project test exercised the changed code"
    else:
        tests_text = "unknown"
    return PATCH_HEADER_TEMPLATE.format(
        title=str(title).replace("\n", " ")[:200],
        finding_id=str(finding_id),
        targeted=normalize_claim(claims.get("TARGETED")),
        no_new_vulnerability=normalize_claim(claims.get("NO_NEW_VULNERABILITY")),
        behaviour_unchanged=normalize_claim(claims.get("BEHAVIOUR_UNCHANGED")),
        tests=tests_text,
    )


__all__ = [
    "CLAIMS",
    "CLAIM_VALUES",
    "MAX_REVISION_ROUNDS",
    "PATCH_HEADER_TEMPLATE",
    "STAGE_FORMAT",
    "evaluate_patch_review",
    "normalize_claim",
    "render_patch_header",
]
