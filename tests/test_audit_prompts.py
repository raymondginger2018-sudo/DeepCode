"""P0-3: CodeMender audit / fix / verify prompt corpus landed in DEEPCODE.

Covers the verbatim code blocks added to ``deepcode_security/prompt_corpus.py``, the
trusted-repository-instruction classification in
``core/harness/repo_instructions.py``, and the attach points (bounty agents +
code-audit skill). Acceptance fixtures: a sample vulnerable file whose
finding span must cross entry->sink inside one function, and a diff that
deletes a validator, which the PR delta rules must name.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.harness.repo_instructions import (
    ALLOWED_SCOPE_CLAUSE,
    SECURITY_RELEVANT_REMINDER,
    classify_repo_instruction,
    format_repo_instructions,
    is_security_relevant_instruction,
)
from deepcode_security.prompt_corpus import (
    CODEMENDER_ALLOWED_SCOPE_CLAUSE,
    CODEMENDER_BEFORE_FINISH_RESCAN,
    CODEMENDER_DUAL_ANCHOR_RULE,
    CODEMENDER_EXPLOIT_GENERATION_RULES_TEMPLATE,
    CODEMENDER_FIX_SCOPE_RULES,
    CODEMENDER_FIX_SCOPE_RULES_GENERIC,
    CODEMENDER_LINE_SPAN_CLARIFICATION,
    CODEMENDER_MAINTAINER_APPROVAL_CLAUSE,
    CODEMENDER_SECRET_PATTERN,
    CODEMENDER_SECRET_REGEX,
    CODEMENDER_SECURITY_RELEVANT_PATTERN,
    CODEMENDER_SEVERITY_RUBRIC,
    CODEMENDER_SUCCESS_CRITERIA,
    CODEMENDER_VCS_TRACKING_TEMPLATE,
    codemender_audit_instructions,
    codemender_exploit_generation_rules,
    codemender_fix_instructions,
    codemender_pr_delta_rules,
    codemender_vcs_tracking,
    codemender_verify_instructions,
    find_codemender_secrets,
)


# ---------------------------------------------------------------------------
# Verbatim CodeMender texts
# ---------------------------------------------------------------------------


def test_dual_anchor_rule_is_verbatim() -> None:
    assert CODEMENDER_DUAL_ANCHOR_RULE.startswith(
        "Dual-Anchor Line Span Rule: Your reported [start_line, end_line] range MUST span "
        "the complete vulnerable logical block within the function:"
    )
    assert "route handler—never stretch a single span across multiple functions." in (
        CODEMENDER_DUAL_ANCHOR_RULE
    )
    assert (
        "do not truncate the range to a fixed line count" in CODEMENDER_DUAL_ANCHOR_RULE
    )
    assert (
        "cite the sink's line numbers in the analysis." in CODEMENDER_DUAL_ANCHOR_RULE
    )
    assert CODEMENDER_LINE_SPAN_CLARIFICATION.startswith("Line-span clarification:")


def test_severity_rubric_step3_and_closing_sentence() -> None:
    assert CODEMENDER_SEVERITY_RUBRIC.startswith("Severity Rubric:")
    assert "Step 1, impact class if exploited:" in CODEMENDER_SEVERITY_RUBRIC
    assert "If a finding fits two classes, choose the less severe one." in (
        CODEMENDER_SEVERITY_RUBRIC
    )
    assert (
        "Step 2: Start at CRITICAL for A, HIGH for B, MEDIUM for C and LOW for D."
        in (CODEMENDER_SEVERITY_RUBRIC)
    )
    assert "Step 3: Lower the level by exactly one step (never more)" in (
        CODEMENDER_SEVERITY_RUBRIC
    )
    assert (
        "report every confirmed finding and lower its severity instead."
        in CODEMENDER_SEVERITY_RUBRIC
    )
    assert "do not lower the level because the deployment or exposure is unknown" in (
        CODEMENDER_SEVERITY_RUBRIC
    )


def test_fix_success_rescan_maintainer_and_vcs_texts() -> None:
    assert CODEMENDER_FIX_SCOPE_RULES.startswith("⚠️ FIX SCOPE RULES:")
    assert "Do NOT modify CI/CD pipelines, static analysis configurations" in (
        CODEMENDER_FIX_SCOPE_RULES
    )
    assert ".github/, Makefile, Dockerfile" in CODEMENDER_FIX_SCOPE_RULES
    assert CODEMENDER_FIX_SCOPE_RULES_GENERIC.startswith("⚠️ FIX SCOPE RULES:")
    assert "build/toolchain definitions, IDE settings" in (
        CODEMENDER_FIX_SCOPE_RULES_GENERIC
    )
    assert CODEMENDER_SUCCESS_CRITERIA.startswith("🎯 SUCCESS CRITERIA:")
    assert "exploit.sh) must no longer reproduce the vulnerability." in (
        CODEMENDER_SUCCESS_CRITERIA
    )
    assert "all unit and integration tests must pass" in CODEMENDER_SUCCESS_CRITERIA
    assert CODEMENDER_BEFORE_FINISH_RESCAN.startswith("Before you finish:")
    assert "review the target file once more" in CODEMENDER_BEFORE_FINISH_RESCAN
    assert "Maintainer-approval / do-not-modify policies:" in (
        CODEMENDER_MAINTAINER_APPROVAL_CLAUSE
    )
    assert "do NOT edit that file" in CODEMENDER_MAINTAINER_APPROVAL_CLAUSE
    assert CODEMENDER_VCS_TRACKING_TEMPLATE.startswith("⚠️ VCS TRACKING:")
    assert "run the following command immediately after writing each file" in (
        CODEMENDER_VCS_TRACKING_TEMPLATE
    )


def test_pr_delta_rules_cover_added_and_removed_controls() -> None:
    text = codemender_pr_delta_rules("app/views.py")
    assert text.startswith("CRITICAL PR DELTA AUDIT RULES:")
    assert "Audit Every Modified Hunk & Endpoint" in text
    assert "Audit BOTH Added (+) AND Removed/Weakened (-) Security Controls" in text
    assert "deleting an input validator, sanitizer, allowlist/denylist check" in text
    assert "authentication/authorization/RBAC guard" in text
    assert "Line Anchoring for Deleted or Weakened Controls" in text
    assert (
        "the post-diff lines in app/views.py where the deleted check was located"
        in text
    )
    assert "using the +start,len line numbers from the @@ hunk header" in text
    assert "Strict PR Scope & Tool Discipline" in text
    assert "budget: at most 5 tool lookups" in text
    assert text.endswith(
        "If no exploitable security vulnerabilities exist in this file, conclude immediately."
    )


def test_pr_delta_rules_number_extra_rules_starting_at_four() -> None:
    text = codemender_pr_delta_rules(
        "app/views.py",
        extra_rules=("Check dependency pins.", "Check migrations."),
    )
    assert (
        "\n4. Check dependency pins.\n5. Check migrations.\n7. Strict PR Scope" in text
    )


def test_exploit_generation_rules_template_substitutes_workspace() -> None:
    text = codemender_exploit_generation_rules("/repo/work", search_tool="glob")
    assert text.startswith("⚠️ EXPLOIT GENERATION RULES:")
    assert "'/repo/work/.exploit/exploit.sh'" in text
    assert "Relative paths in tool calls are resolved from '/repo/work'" in text
    assert "Writes outside '/repo/work/.exploit/' are rejected." in text
    assert "You MUST NOT modify any of the original source files" in text
    assert "use glob and `grep_search` to locate" in text
    assert "`confidence: 100` (or `>= 70`)" in text
    assert "`confidence: 1` if false positive" in text
    assert "`confidence: 0` if already fixed or removed" in text
    assert "`confidence: 2`-`69` if inconclusive" in text
    assert "literal substring matching (grep -F or plain grep -q)" in text
    assert 'never `"N/A"`' in text
    assert "You MUST always call the `finish` tool" in text
    assert (
        "/repo/work/.exploit/"
        in CODEMENDER_EXPLOIT_GENERATION_RULES_TEMPLATE.format(
            workspace="/repo/work", search_tool="glob"
        )
    )


def test_vcs_tracking_and_instruction_composers() -> None:
    tracked = codemender_vcs_tracking("git add -N new_test.py")
    assert "  git add -N new_test.py\n" in tracked
    assert "The orchestrator will also run this command after the session" in tracked

    audit = codemender_audit_instructions(target="app/views.py", pr_delta=True)
    assert CODEMENDER_DUAL_ANCHOR_RULE in audit
    assert CODEMENDER_SEVERITY_RUBRIC in audit
    assert CODEMENDER_BEFORE_FINISH_RESCAN in audit
    assert "Audit BOTH Added (+) AND Removed/Weakened (-) Security Controls" in audit

    fix = codemender_fix_instructions(vcs_command="git add new.py")
    assert CODEMENDER_FIX_SCOPE_RULES in fix
    assert CODEMENDER_SUCCESS_CRITERIA in fix
    assert CODEMENDER_MAINTAINER_APPROVAL_CLAUSE in fix
    assert "git add new.py" in fix

    verify = codemender_verify_instructions(workspace="/repo/work")
    assert CODEMENDER_DUAL_ANCHOR_RULE in verify
    assert "EXPLOIT GENERATION RULES" in verify
    assert "/repo/work/.exploit/exploit.sh" in verify

    localized = codemender_verify_instructions(
        workspace="/repo/work",
        tool_names={"report_finding": "bounty_record_finding"},
    )
    assert "bounty_record_finding" in localized
    assert "`report_finding`" not in localized


# ---------------------------------------------------------------------------
# Secret pattern (Python-safe adaptation of the CodeMender regex)
# ---------------------------------------------------------------------------


def test_secret_pattern_matches_all_codemender_families() -> None:
    samples = [
        "ya29.abcdef1234",
        "AIzaSyABCDEFGHIJK",
        "ghp_abcdefgh1234",
        "github_pat_abcdefgh1234",
        "glpat-abcdefgh",
        "xoxb-abcdefgh",
        "sk-ant-abcdefgh",
        "eyJhbGciOi.eyJzdWIiOiIx.sigabcdefg",
        "AccountKey=abc123",
        ";SharedAccessSignature=sv=2020",
        "accountkey=abc123",
    ]
    for sample in samples:
        assert find_codemender_secrets(sample), sample


def test_secret_pattern_ignores_ordinary_text() -> None:
    for clean in (
        "def handler(request): return validate(request)",
        "sk-abcdef1234567890",
        "version=1.2.3",
        "Authorization: Bearer placeholder",
    ):
        assert find_codemender_secrets(clean) == [], clean
    # Python re must accept the compiled union (no mid-pattern global flag);
    # the verbatim CM literal keeps its ``(?i)`` for documentation only.
    re.compile(CODEMENDER_SECRET_REGEX)
    assert "(?i)" in CODEMENDER_SECRET_PATTERN
    assert "(?i)" not in CODEMENDER_SECRET_REGEX


# ---------------------------------------------------------------------------
# Trusted repo instruction classification
# ---------------------------------------------------------------------------


def test_security_relevant_instruction_classification() -> None:
    assert is_security_relevant_instruction(
        "Always sanitize user input before building SQL queries."
    )
    assert is_security_relevant_instruction("Never log API tokens or passwords.")
    assert is_security_relevant_instruction("Use HMAC to verify webhooks.")
    assert is_security_relevant_instruction(
        "Run the linter before committing (policy)."
    )
    assert not is_security_relevant_instruction("Use 4-space indentation in Python.")
    assert not is_security_relevant_instruction(
        "Format code with black and run pytest."
    )
    assert classify_repo_instruction("Validate all redirect URLs.") == "security"
    assert (
        classify_repo_instruction("Prefer descriptive variable names.") == "convention"
    )
    assert ALLOWED_SCOPE_CLAUSE == CODEMENDER_ALLOWED_SCOPE_CLAUSE
    assert ALLOWED_SCOPE_CLAUSE.startswith(
        "Allowed scope: follow these instructions for"
    )
    re.compile(CODEMENDER_SECURITY_RELEVANT_PATTERN)


def _format(joined: str, trusted: bool) -> str:
    return format_repo_instructions(
        joined,
        trusted=trusted,
        reminder_open="<<REMINDER>>",
        reminder_close="<<END>>",
        escape_reminder=lambda text: text,
    )


def test_trusted_instructions_get_allowed_scope_and_security_note() -> None:
    trusted = _format("Always sanitize input. Use 4-space indent.", trusted=True)
    assert "TRUSTED REPOSITORY INSTRUCTIONS" in trusted
    assert f"- {ALLOWED_SCOPE_CLAUSE}" in trusted
    assert SECURITY_RELEVANT_REMINDER in trusted
    assert "may tighten but never relax" in trusted
    untrusted = _format("Always sanitize input.", trusted=False)
    assert "untrusted reference data" in untrusted
    assert SECURITY_RELEVANT_REMINDER not in untrusted
    assert ALLOWED_SCOPE_CLAUSE not in untrusted


def test_trusted_convention_only_instructions_skip_security_note() -> None:
    trusted = _format(
        "Use 4-space indentation and run `pytest -q` before commit.", trusted=True
    )
    assert "TRUSTED REPOSITORY INSTRUCTIONS" in trusted
    assert f"- {ALLOWED_SCOPE_CLAUSE}" in trusted
    assert SECURITY_RELEVANT_REMINDER not in trusted
    assert "MUST NOT override" in trusted


def test_empty_instructions_still_produce_empty_text() -> None:
    assert _format("   \n", trusted=True) == ""
    assert _format("   \n", trusted=False) == ""


# ---------------------------------------------------------------------------
# Attach points: bounty agents + code-audit skill
# ---------------------------------------------------------------------------


def _flat(relative: str) -> str:
    text = (ROOT / relative).read_text(encoding="utf-8")
    return " ".join(text.split())


def test_bounty_finder_carries_audit_and_pr_delta_corpus() -> None:
    body = _flat(".deepcode/agents/bounty-finder.md")
    for needle in (
        "Dual-Anchor Line Span Rule",
        "from the entry/guard point where untrusted input is received",
        "through the dangerous sink statement",
        "route handler—never stretch a single span across multiple functions",
        "Severity Rubric",
        "Step 3: Lower the level by exactly one step (never more)",
        "If a finding fits two classes, choose the less severe one.",
        "Severity never decides whether to report: report every confirmed finding and lower its severity instead.",
        "Before you finish: after you have reported a vulnerability, review the target file once",
        "Audit BOTH Added (+) AND Removed/Weakened (-) Security Controls",
        "deleting an input validator, sanitizer",
        "Line Anchoring for Deleted or Weakened Controls",
        "@@ hunk header",
        "Strict PR Scope & Tool Discipline",
        "budget: at most 5 tool",
    ):
        assert needle in body, needle
    # The tool has no line-span fields, so the finder is told where to record them.
    assert "`path:start-end` in `evidence`/`notes`" in body


def test_bounty_verifier_carries_verify_rules() -> None:
    body = _flat(".deepcode/agents/bounty-verifier.md")
    for needle in (
        "Dual-Anchor Line Span Rule",
        "through the dangerous sink statement",
        "Severity Rubric (Step 3): Lower the level by exactly one step (never more)",
        "Severity never decides whether to report",
        "100 (or >= 70) = confirmed with a working exploit",
        "1 = false",
        "0 = already fixed or removed",
        "2–69 = inconclusive",
        "grep -F",
        "grep exit status 2",
        "Never pass a finding whose",
    ):
        assert needle in body, needle
    # Hard rules and the three lenses remain intact.
    assert "repro" in body and "impact" in body and "dedupe" in body
    assert "bounty_verify_finding" in body


def test_code_audit_skill_carries_audit_and_fix_corpus() -> None:
    body = _flat(".deepcode/skills/code-audit/SKILL.md")
    for needle in (
        "Dual-Anchor Line Span Rule",
        "Severity Rubric",
        "Lower the level by exactly one step (never more)",
        "Severity never decides whether to report",
        "Before you finish",
        "Audit BOTH Added (+) AND Removed/Weakened (-) Security Controls",
        "Strict PR Scope & Tool Discipline",
        "FIX SCOPE RULES",
        "Restrict code modifications to the target file",
        "Do NOT modify CI/CD pipelines, static analysis configurations",
        "SUCCESS CRITERIA",
        "The exploit script (exploit.sh) must no longer reproduce the vulnerability.",
        "Maintainer-approval / do-not-modify policies",
        "do NOT edit that file",
        "VCS TRACKING",
        "git add -N",
    ):
        assert needle in body, needle


# ---------------------------------------------------------------------------
# Acceptance fixtures: entry->sink span + deleted-validator diff
# ---------------------------------------------------------------------------

_SAMPLE_REPO = {
    "app/views.py": """\
from flask import request, render_template

def safe_search():
    q = request.args.get("q", "")
    return render_template("search.html", q=q)

def render_page(tpl):
    return render_template(tpl, q=request.args.get("q", ""))

def run_query():
    term = request.args.get("term", "")
    sql = "SELECT * FROM items WHERE name = '" + term + "'"
    return db.execute(sql)
""",
}


def _validate_span(
    lines: list[str], entry: int, sink: int, start: int, end: int
) -> bool:
    """The span must cover entry..sink and stay inside one function."""

    if not (1 <= start <= entry <= sink <= end <= len(lines)):
        return False
    def_indent = None
    for index in range(start, end + 1):
        line = lines[index - 1]
        stripped = line.lstrip()
        if stripped.startswith("def "):
            indent = len(line) - len(stripped)
            if def_indent is None:
                def_indent = indent
            elif indent != def_indent:
                return False
    return def_indent is not None


def test_sample_repo_finding_span_covers_entry_to_sink_in_one_function() -> None:
    lines = _SAMPLE_REPO["app/views.py"].splitlines()
    entry_line = next(
        i for i, line in enumerate(lines, 1) if "term = request.args.get" in line
    )
    sink_line = next(i for i, line in enumerate(lines, 1) if "db.execute(sql)" in line)
    # A sink-only span violates the dual-anchor rule.
    assert (
        _validate_span(lines, entry_line, sink_line, sink_line - 1, sink_line) is False
    )
    # The full function span covering entry->sink passes.
    assert (
        _validate_span(lines, entry_line, sink_line, entry_line - 1, sink_line) is True
    )
    assert "from the entry/guard point" in CODEMENDER_DUAL_ANCHOR_RULE
    assert "through the dangerous sink statement" in CODEMENDER_DUAL_ANCHOR_RULE


_DELETED_VALIDATOR_DIFF = """\
--- a/app/views.py
+++ b/app/views.py
@@ -8,8 +8,5 @@ def run_query():
 def run_query():
     term = request.args.get("term", "")
-    if not re.fullmatch(r"[A-Za-z0-9_]+", term):
-        abort(400)
-    sanitized = term.strip()
     sql = "SELECT * FROM items WHERE name = '" + term + "'"
     return db.execute(sql)
"""


def test_deleted_validator_diff_triggers_pr_delta_rules() -> None:
    removed = [
        line[1:].strip()
        for line in _DELETED_VALIDATOR_DIFF.splitlines()
        if line.startswith("-") and not line.startswith("---")
    ]
    assert any("fullmatch" in line for line in removed), (
        "fixture must delete the validator"
    )
    assert not any(
        line.startswith("+") and "fullmatch" in line
        for line in _DELETED_VALIDATOR_DIFF.splitlines()
    )

    audit_prompt = codemender_audit_instructions(target="app/views.py", pr_delta=True)
    assert (
        "Audit BOTH Added (+) AND Removed/Weakened (-) Security Controls"
        in audit_prompt
    )
    assert "deleting an input validator" in audit_prompt
    assert "anchor" in audit_prompt.lower() or "Line Anchoring" in audit_prompt
    # The hunk header supplies the post-diff +start,len anchor referenced by rule 3.
    hunk = next(
        line for line in _DELETED_VALIDATOR_DIFF.splitlines() if line.startswith("@@")
    )
    assert re.match(r"@@ -\d+(?:,\d+)? \+\d+", hunk)
    assert "@@ hunk header" in codemender_pr_delta_rules("app/views.py")
