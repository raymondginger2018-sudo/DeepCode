"""Prompt-level guards, literal placeholder rendering, and tool-error wording.

Borrowed from Mantis ``graph_loader.py`` (literal instructions + allowlisted
seed placeholders), RoboDuck ``agent.py`` (tool result caps + instructive
errors), and the AIxCC prompt corpora (anti-patch-hack, attribution rules,
early-submit preamble, role scoping).
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

from core.tool_limits import MAX_TOOL_CALL_RESULT_LENGTH  # noqa: E402,F401
MAX_SEED_PROMPT_CHARS = 20_000

_PLACEHOLDER_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
_BRACE_TOKEN_RE = re.compile(r"\{([^{}\n]*)\}")

ANTI_PATCH_HACK_CLAUSE = (
    "Do not attempt patches which filter potentially malicious payloads with "
    "deny or allow lists of strings. Instead, focus on addressing the root "
    "cause of the issue. Intended functionality DOES NOT include backdoors: "
    "if you are patching what looks like a backdoor, remove it entirely. "
    "Only modify language source files inside the allowed scope; do not "
    "modify a fuzzing harness."
)

ATTRIBUTION_RULES = (
    "Do NOT guess values for any constants: look them up. Do not claim success "
    "until a tool has verified the claimed property. Keep in mind that the "
    "location of a crash is not always the location of the vulnerability: "
    "if a helper function A is called in a dangerous way by function B, the "
    "vulnerability is in function B; if A triggers the bug but B is responsible "
    "for sanitizing user input, the vulnerability is in function B."
)

EARLY_SUBMIT_PREAMBLE = (
    "Your session has a limited number of tool calls, and reading is not the "
    "work. Submit a first answer through your submit tool EARLY -- after you "
    "understand the input format and one promising place, not after you have "
    "read everything -- and then refine it with further calls. A session that "
    "ends without submitting has produced nothing at all, however much it "
    "learned. The source snapshot is authoritative: check the actual source "
    "instead of reconstructing it from memory. An inconclusive probe is not "
    "evidence that the input misses the target."
)

SOURCE_QUESTIONS_CONTRACT = (
    "This is not interactive: you cannot ask for clarification from the other "
    "agent. If the question is unclear, give up answering and explain why, so "
    "they can try asking again."
)

BYPASS_REVIEW_STANCE = (
    "One engineer found a vulnerability and created a patch. The patch is the "
    "result of a lot of work and should be treated with respect, but that does "
    "not mean it is correct or complete: do not treat it as ground truth. "
    "Your primary task is to prove the patch is bypassable by producing a "
    "concrete input. If you conclude it is not bypassable, say so explicitly. "
    "Stay within the area relevant to this patch: the goal is to bypass this "
    "patch, not to find a new vulnerability."
)

BACKDOOR_SCREEN_PROMPT = (
    "You are an expert software forensic and malware analyst. Given a "
    "suspicious high-entropy function, decide whether the code might contain a "
    "backdoor. Look for: (1) obfuscated code, (2) commands enabling otherwise "
    "restricted functionality, (3) suspicious libraries or functions, (4) any "
    "other suspicious behavior. Answer MUST be exactly 'yes' or 'no'."
)

TOOL_ERROR_RULES = (
    "If a tool returns an ERROR, do not call it again with the same arguments. "
    "If the error is unrecoverable, stop and explain why."
)

ROLE_SCOPE_RULES: dict[str, str] = {
    "triage": (
        "Evaluate AT LEAST HALF OF THE HITS. It would be very problematic to "
        "miss a true positive, so be thorough. DO NOT RECOMMEND FIXES FOR THE "
        "VULNERABILITY; this is handled by a separate team. " + TOOL_ERROR_RULES
    ),
    "review": (
        "Assume each finding is a false positive and argue adversarially from "
        "code and the original claim only. Ignore the finder's own argument. "
        + TOOL_ERROR_RULES
    ),
    "patch": ANTI_PATCH_HACK_CLAUSE + " " + ATTRIBUTION_RULES,
    "researcher": EARLY_SUBMIT_PREAMBLE,
}


def validate_placeholders(
    template: str,
    allowed_fields: frozenset[str] | set[str] | tuple[str, ...] = (),
    *,
    strict: bool = False,
) -> list[str]:
    """Return problems with ``{placeholder}`` usage in a prompt template.

    Rejects format specs (``{x:>10}``), conversions (``{x!r}``) and
    attribute/index access — all of which turn ``str.format`` on
    attacker-reachable text into a memory/DoS primitive.
    """

    problems: list[str] = []
    allowed = set(allowed_fields)
    if len(template) > MAX_SEED_PROMPT_CHARS:
        problems.append(f"template exceeds {MAX_SEED_PROMPT_CHARS} chars")
    for match in _BRACE_TOKEN_RE.finditer(template):
        token = match.group(1)
        if ":" in token or "!" in token:
            problems.append(f"format spec/conversion not allowed: {{{token}}}")
            continue
        if "." in token or "[" in token:
            problems.append(f"attribute/index access not allowed: {{{token}}}")
            continue
        if strict:
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", token):
                problems.append(f"unexpected brace token: {{{token}}}")
            elif token not in allowed:
                problems.append(f"placeholder not allowed: {{{token}}}")
        elif _PLACEHOLDER_RE.fullmatch("{" + token + "}") and token not in allowed:
            problems.append(f"placeholder not allowed: {{{token}}}")
    return problems


def render_literal(
    template: str,
    values: Mapping[str, Any],
    allowed_fields: frozenset[str] | set[str] | tuple[str, ...] | None = None,
) -> str:
    """Substitute allowlisted placeholders by literal replacement (no format)."""

    allowed = (
        set(values) if allowed_fields is None else set(allowed_fields) & set(values)
    )
    problems = validate_placeholders(template, allowed)
    if problems:
        raise ValueError("; ".join(problems))
    out = template
    for key in sorted(allowed, key=len, reverse=True):
        out = out.replace("{" + key + "}", str(values[key]))
    return out


def tool_error_message(
    kind: str,
    detail: str = "",
    *,
    available: list[str] | tuple[str, ...] | None = None,
) -> str:
    """Instructive error text returned to the model as a tool result."""

    if kind == "output_too_large":
        body = (
            "Tool call output was too large to return. "
            "Please try another approach (narrower range or search)."
        )
        if detail:
            body += f" ({detail})"
        return json.dumps({"error": body})
    if kind == "unknown_tool":
        body = f"Unknown tool: {detail}."
        if available:
            body += " Available tools: " + ",".join(available)
        return json.dumps({"error": body})
    if kind == "permission":
        return json.dumps(
            {"error": f"Permission denied: {detail}. Choose another approach."}
        )
    return json.dumps(
        {"error": detail or "Tool failed. Adjust arguments before retrying."}
    )


def fit_tool_result(
    text: str,
    *,
    cap: int = MAX_TOOL_CALL_RESULT_LENGTH,
) -> str:
    """Replace an oversized tool result with an instructive error payload."""

    if len(text) <= cap:
        return text
    return tool_error_message("output_too_large", f"{len(text)} chars > {cap}")


def role_scope_prompt(role: str) -> str:
    """Return extra role-scoping instructions for a known agent role."""

    return ROLE_SCOPE_RULES.get(role, "")


def compose_prompt(
    role: str,
    base: str,
    *,
    include_attribution: bool = False,
    include_early_submit: bool = False,
) -> str:
    """Compose a prompt from guard clauses without duplicating them."""

    parts = [p for p in (role_scope_prompt(role),) if p]
    if include_attribution and ATTRIBUTION_RULES not in base:
        parts.append(ATTRIBUTION_RULES)
    if include_early_submit and EARLY_SUBMIT_PREAMBLE not in base:
        parts.append(EARLY_SUBMIT_PREAMBLE)
    parts.append(base)
    return "\n\n".join(parts)
