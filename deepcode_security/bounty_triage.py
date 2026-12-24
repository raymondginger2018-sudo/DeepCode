"""Finding triage pipeline: hard exclusions, confidence, dedup, novelty, judge.

Borrowings (patterns only unless noted):

- ``HardExclusionRules`` and the >80% confidence gate are adapted from
  Anthropic's ``claude-code-security-review`` (MIT): deterministic path/text
  exclusions for known-noise classes plus a confidence floor for model-triaged
  findings, before anything reaches a report.
- The signature dedup (``crash_type`` + top frame -> rule family + file + line),
  the host-side git novelty precheck, and the ``NEW / DUP_BETTER / DUP_SKIP``
  judge that fails open to ``NEW`` when it cannot decide are adapted from the
  design of Anthropic's ``defending-code-reference-harness``.

Everything here is deterministic and offline: no network, no model calls.
"""

from __future__ import annotations

import hashlib
import re
import subprocess
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

SEVERITIES: tuple[str, ...] = ("info", "low", "medium", "high", "critical")
_SEVERITY_RANK = {name: index for index, name in enumerate(SEVERITIES)}
DEFAULT_MIN_CONFIDENCE = 80


def _compile(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern, re.IGNORECASE)


@dataclass(frozen=True)
class ExclusionMatch:
    rule: str
    reason: str
    hard: bool = True


@dataclass(frozen=True)
class ExclusionRule:
    name: str
    reason: str
    path_patterns: tuple[re.Pattern[str], ...] = ()
    text_patterns: tuple[re.Pattern[str], ...] = ()
    severity_at_most: str | None = None


_DEFAULT_RULES: tuple[ExclusionRule, ...] = (
    ExclusionRule(
        name="lockfile",
        reason="dependency lockfile, not first-party source",
        path_patterns=(
            _compile(
                r"(^|/)(package-lock\.json|yarn\.lock|pnpm-lock\.yaml|poetry\.lock|"
                r"pipfile\.lock|cargo\.lock|composer\.lock|gemfile\.lock|go\.sum)$"
            ),
        ),
    ),
    ExclusionRule(
        name="minified_or_generated_artifact",
        reason="minified or generated artifact",
        path_patterns=(
            _compile(
                r"\.min\.(?:js|css)$|\.(?:map|snap)$|(?:^|/)generated(?:/|$)|"
                r"\.pb\.go$|_pb2\.py$"
            ),
        ),
    ),
    ExclusionRule(
        name="vendored_or_build_output",
        reason="vendored dependency or build output",
        path_patterns=(
            _compile(
                r"(^|/)(node_modules|vendor|third_party|third-party|site-packages|"
                r"\.venv|venv|dist|build)/"
            ),
        ),
    ),
    ExclusionRule(
        name="documentation",
        reason="documentation rather than executable source",
        path_patterns=(
            _compile(
                r"(^|/)(?:readme|changelog|license|contributing)(?:\.[^/]*)?$|"
                r"\.(?:md|rst)$"
            ),
        ),
    ),
    ExclusionRule(
        name="placeholder_credential",
        reason="placeholder/example credential, not a live secret",
        text_patterns=(
            _compile(
                r"\b(?:example|dummy|sample|placeholder|changeme|change-me|"
                r"not[-_ ]a[-_ ]real|redacted|fake)\b"
            ),
            _compile(
                r"AKIAIOSFODNN7EXAMPLE|AKIAI44QH8DHBEXAMPLE|"
                r"\b(?:sk|pk|rk)_test_[A-Za-z0-9]+|your[_-]?(?:api[_-]?)?"
                r"(?:key|token|secret|password)\b|<[A-Za-z0-9 _-]+>"
            ),
        ),
    ),
    ExclusionRule(
        name="denial_of_service",
        reason="DoS / resource-exhaustion class is outside report scope",
        text_patterns=(
            _compile(
                r"\bdenial[- ]of[- ]service\b|\b(?:memory|resource|cpu)\s+"
                r"exhaustion\b|\brate[- ]?limit(?:ing|er)?\b|\bdecompression bomb\b"
            ),
        ),
    ),
    ExclusionRule(
        name="open_redirect",
        reason="standalone open redirect is excluded unless chained",
        text_patterns=(_compile(r"\bopen\s+redirect\b"),),
    ),
    ExclusionRule(
        name="theoretical_or_best_practice",
        reason="theoretical finding or generic best-practice advice",
        text_patterns=(
            _compile(
                r"\b(?:theoretical(?:ly)?|may be vulnerable|could potentially|"
                r"potential(?:ly)? (?:vulnerab|issue)|best[- ]practice|"
                r"security header|missing .*header|verbose error message|"
                r"security misconfiguration advice)\b"
            ),
        ),
    ),
    ExclusionRule(
        name="test_mock_only",
        reason="finding limited to test/mock code",
        text_patterns=(
            _compile(
                r"\b(?:test|mock|fixture|fake)[- ]only\b|"
                r"\bonly (?:in|used by) (?:tests?|mocks?|fixtures?)\b"
            ),
        ),
    ),
)

_GENERATED_HEADER = re.compile(
    r"@generated\b|do not edit|auto[- ]generated|code generated by",
    re.IGNORECASE,
)
_GENERATED_HEADER_BYTES = 4096
_MAX_FILE_BYTES = 2_000_000


@dataclass
class HardExclusionRules:
    """Deterministic exclusions that run before any report or model triage."""

    rules: tuple[ExclusionRule, ...] = _DEFAULT_RULES
    check_generated_headers: bool = True

    def check(
        self,
        finding: Mapping[str, Any],
        *,
        repo_root: str | Path | None = None,
    ) -> ExclusionMatch | None:
        path = _normalized_path(finding)
        severity = str(finding.get("severity") or "").strip().lower()
        text = "\n".join(
            str(finding.get(key) or "") for key in ("title", "message", "rule_id")
        )
        for rule in self.rules:
            if rule.severity_at_most is not None and _SEVERITY_RANK.get(
                severity, 0
            ) > _SEVERITY_RANK.get(rule.severity_at_most, -1):
                continue
            if path and any(p.search(path) for p in rule.path_patterns):
                return ExclusionMatch(rule=rule.name, reason=rule.reason)
            if text and any(p.search(text) for p in rule.text_patterns):
                return ExclusionMatch(rule=rule.name, reason=rule.reason)
        if (
            self.check_generated_headers
            and repo_root is not None
            and path
            and _has_generated_header(Path(repo_root), path)
        ):
            return ExclusionMatch(
                rule="generated_header",
                reason="file declares itself generated",
            )
        return None

    def filter(
        self,
        findings: Iterable[Mapping[str, Any]],
        *,
        repo_root: str | Path | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        kept: list[dict[str, Any]] = []
        excluded: list[dict[str, Any]] = []
        for item in findings:
            record = dict(item)
            match = self.check(record, repo_root=repo_root)
            if match is None:
                kept.append(record)
            else:
                record["excluded_by"] = match.rule
                record["exclusion_reason"] = match.reason
                excluded.append(record)
        return kept, excluded


def _normalized_path(finding: Mapping[str, Any]) -> str:
    raw = str(
        finding.get("file") or finding.get("file_path") or finding.get("path") or ""
    ).strip()
    raw = raw.removeprefix("file:///").replace("\\", "/")
    while raw.startswith("./"):
        raw = raw[2:]
    return raw


def _has_generated_header(repo_root: Path, relative_path: str) -> bool:
    try:
        candidate = (repo_root / relative_path).resolve()
        root = repo_root.resolve()
        if root not in candidate.parents and candidate != root:
            return False
        if not candidate.is_file() or candidate.stat().st_size > _MAX_FILE_BYTES:
            return False
        with candidate.open("rb") as handle:
            head = handle.read(_GENERATED_HEADER_BYTES)
    except OSError:
        return False
    text = head.decode("utf-8", errors="replace")
    return bool(_GENERATED_HEADER.search(text))


# ---------------------------------------------------------------------------
# Confidence gate
# ---------------------------------------------------------------------------


def normalized_confidence(finding: Mapping[str, Any]) -> int | None:
    """Confidence on a 0-100 scale; ``None`` when the finding has none."""

    raw = finding.get("confidence")
    if raw is None or raw == "":
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if 0.0 <= value <= 1.0:
        value *= 100.0
    return round(value)


def confidence_ok(
    finding: Mapping[str, Any],
    *,
    minimum: int = DEFAULT_MIN_CONFIDENCE,
) -> bool:
    """Missing confidence passes; an explicit confidence below the floor fails."""

    confidence = normalized_confidence(finding)
    return confidence is None or confidence >= minimum


# ---------------------------------------------------------------------------
# Signature dedup (crash_type + top frame pattern)
# ---------------------------------------------------------------------------

_RULE_SPLIT = re.compile(r"[./:\s]+")
_RULE_GENERIC_SEGMENTS = frozenset(
    {
        "python",
        "javascript",
        "typescript",
        "java",
        "go",
        "lang",
        "security",
        "audit",
        "rules",
        "rule",
        "semgrep",
        "bandit",
        "gosec",
        "osv",
        "sarif",
    }
)
_NON_ALNUM = re.compile(r"[^a-z0-9]+")
_BANDIT_ID = re.compile(r"^b\d{3}$")


def _slug(text: str) -> str:
    return _NON_ALNUM.sub("-", text.lower()).strip("-")


def rule_family(finding: Mapping[str, Any]) -> str:
    rule_id = (
        str(
            finding.get("rule_id")
            or finding.get("ruleId")
            or finding.get("test_id")
            or ""
        )
        .strip()
        .lower()
    )
    if rule_id:
        compact = _slug(rule_id)
        if _BANDIT_ID.match(compact):
            return compact
        parts = [
            part
            for part in _RULE_SPLIT.split(rule_id)
            if part and part not in _RULE_GENERIC_SEGMENTS
        ]
        if parts:
            return _slug(parts[-1]) or compact or "finding"
        return compact or "finding"
    title = str(finding.get("title") or finding.get("message") or "finding")
    return _slug(title)[:60] or "finding"


def finding_signature(finding: Mapping[str, Any]) -> tuple[str, str, int]:
    """The dedup identity: ``(kind, file, line)`` analog of (type, top frame)."""

    line_raw = (
        finding.get("line")
        if finding.get("line") is not None
        else finding.get("start_line")
    )
    try:
        line = int(line_raw or 0)
    except (TypeError, ValueError):
        line = 0
    return (
        rule_family(finding),
        _normalized_path(finding).lower(),
        max(line, 0),
    )


def signature_text(finding: Mapping[str, Any]) -> str:
    kind, path, line = finding_signature(finding)
    return f"{kind}|{path}|{line}"


def finding_fingerprint(finding: Mapping[str, Any]) -> str:
    return hashlib.sha1(signature_text(finding).encode("utf-8")).hexdigest()


def _finding_rank(finding: Mapping[str, Any]) -> tuple[int, int, int, int]:
    severity = str(finding.get("severity") or "").strip().lower()
    confidence = normalized_confidence(finding) or 0
    evidence = int(
        bool(
            finding.get("evidence")
            or finding.get("poc")
            or finding.get("reproduction")
            or finding.get("steps")
        )
    )
    detail = len(str(finding.get("message") or finding.get("title") or ""))
    return (
        _SEVERITY_RANK.get(severity, 0),
        confidence,
        evidence,
        min(detail, 4000),
    )


def deduplicate_findings(
    findings: Iterable[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Collapse findings sharing a signature; keep the strongest representative."""

    unique: list[dict[str, Any]] = []
    duplicates: list[dict[str, Any]] = []
    index_by_signature: dict[tuple[str, str, int], int] = {}
    for item in findings:
        record = dict(item)
        key = finding_signature(record)
        existing_index = index_by_signature.get(key)
        if existing_index is None:
            index_by_signature[key] = len(unique)
            record["fingerprint"] = finding_fingerprint(record)
            unique.append(record)
            continue
        representative = unique[existing_index]
        loser = record
        if _finding_rank(record) > _finding_rank(representative):
            # Swap: the stronger record becomes the representative.
            loser = representative
            record["fingerprint"] = representative.get("fingerprint") or (
                finding_fingerprint(record)
            )
            unique[existing_index] = record
            representative = record
        representative.setdefault("duplicates", []).append(
            {
                "tool": loser.get("tool"),
                "rule_id": loser.get("rule_id"),
                "severity": loser.get("severity"),
                "title": loser.get("title"),
            }
        )
        loser_record = dict(loser)
        loser_record["duplicate_of"] = signature_text(representative)
        duplicates.append(loser_record)
    return unique, duplicates


# ---------------------------------------------------------------------------
# Host-side novelty precheck (git log base..HEAD -- path)
# ---------------------------------------------------------------------------

_GIT_TIMEOUT_S = 10


def _git(repo: Path, args: Sequence[str]) -> tuple[int, str, str] | None:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_GIT_TIMEOUT_S,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def _safe_relative(path: str) -> bool:
    if not path or path.startswith("/") or re.match(r"^[A-Za-z]:", path):
        return False
    return ".." not in Path(path).parts


def path_commits_since(
    repo: str | Path,
    base_ref: str,
    path: str,
) -> list[str] | None:
    """Commits touching ``path`` since ``base_ref``; ``None`` when unknown.

    ``None`` is the fail-open signal: not a git repo, git missing, bad ref,
    unsafe path, or timeout all mean "cannot decide".
    """

    if not base_ref or not _safe_relative(path):
        return None
    result = _git(
        Path(repo), ["log", "--format=%h %s", f"{base_ref}..HEAD", "--", path]
    )
    if result is None:
        return None
    rc, stdout, _stderr = result
    if rc != 0:
        return None
    return [line for line in stdout.splitlines() if line.strip()]


def novelty_status(
    finding: Mapping[str, Any],
    *,
    repo_root: str | Path | None,
    base_ref: str,
) -> dict[str, Any]:
    """Whether the finding's file changed since ``base_ref`` (fail-open)."""

    if repo_root is None or not base_ref:
        return {"status": "unknown", "commits": [], "reason": "novelty check disabled"}
    path = _normalized_path(finding)
    commits = path_commits_since(repo_root, base_ref, path)
    if commits is None:
        return {"status": "unknown", "commits": [], "reason": "git history unavailable"}
    if commits:
        return {"status": "changed_since_base", "commits": commits[:10], "reason": ""}
    return {
        "status": "unchanged_since_base",
        "commits": [],
        "reason": f"no commits since {base_ref} touch {path}",
    }


def filter_novel(
    findings: Iterable[Mapping[str, Any]],
    *,
    repo_root: str | Path | None,
    base_ref: str,
    require_changed: bool = True,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    kept: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    for item in findings:
        record = dict(item)
        info = novelty_status(record, repo_root=repo_root, base_ref=base_ref)
        record["novelty"] = info
        if require_changed and info["status"] == "unchanged_since_base":
            record["excluded_by"] = "not_novel"
            record["exclusion_reason"] = info["reason"]
            rejected.append(record)
        else:
            kept.append(record)
    return kept, rejected


# ---------------------------------------------------------------------------
# Judge: NEW / DUP_BETTER / DUP_SKIP (fail-open NEW)
# ---------------------------------------------------------------------------


class JudgeVerdict(StrEnum):
    NEW = "NEW"
    DUP_BETTER = "DUP_BETTER"
    DUP_SKIP = "DUP_SKIP"


@dataclass(frozen=True)
class JudgeDecision:
    verdict: JudgeVerdict
    rationale: str
    existing_signature: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict.value,
            "rationale": self.rationale,
            "existing_signature": self.existing_signature,
        }


def judge_finding(
    candidate: Mapping[str, Any],
    existing: Iterable[Mapping[str, Any]],
    *,
    signature_fn: Callable[[Mapping[str, Any]], Any] = finding_signature,
) -> JudgeDecision:
    """Decide whether a candidate duplicates an existing finding."""

    try:
        key = signature_fn(candidate)
        for item in existing:
            if signature_fn(item) != key:
                continue
            if _finding_rank(candidate) > _finding_rank(item):
                return JudgeDecision(
                    JudgeVerdict.DUP_BETTER,
                    "same signature; candidate ranks above existing finding",
                    str(key),
                )
            return JudgeDecision(
                JudgeVerdict.DUP_SKIP,
                "same signature; existing finding ranks at least as high",
                str(key),
            )
        return JudgeDecision(JudgeVerdict.NEW, "no existing finding shares signature")
    except Exception as exc:  # noqa: BLE001 - fail-open like defending-code judge
        return JudgeDecision(JudgeVerdict.NEW, f"judge failed open: {exc}")


def judge_findings(
    candidates: Iterable[Mapping[str, Any]],
    existing: Iterable[Mapping[str, Any]] = (),
) -> list[tuple[dict[str, Any], JudgeDecision]]:
    existing_list = list(existing)
    out: list[tuple[dict[str, Any], JudgeDecision]] = []
    for item in candidates:
        record = dict(item)
        out.append((record, judge_finding(record, existing_list)))
    return out


# ---------------------------------------------------------------------------
# Combined pipeline
# ---------------------------------------------------------------------------


@dataclass
class TriageResult:
    kept: list[dict[str, Any]] = field(default_factory=list)
    excluded: list[dict[str, Any]] = field(default_factory=list)
    duplicates: list[dict[str, Any]] = field(default_factory=list)
    decisions: list[dict[str, Any]] = field(default_factory=list)
    raw_count: int = 0

    def summary(self) -> dict[str, int]:
        return {
            "raw": self.raw_count,
            "kept": len(self.kept),
            "excluded": len(self.excluded),
            "duplicates": len(self.duplicates),
            "judged_duplicate_skip": sum(
                1 for d in self.decisions if d.get("verdict") == JudgeVerdict.DUP_SKIP
            ),
        }


def triage_findings(
    findings: Iterable[Mapping[str, Any]],
    *,
    rules: HardExclusionRules | None = None,
    min_confidence: int | None = DEFAULT_MIN_CONFIDENCE,
    repo_root: str | Path | None = None,
    existing: Iterable[Mapping[str, Any]] = (),
    novelty_ref: str | None = None,
) -> TriageResult:
    """Run hard exclusions -> confidence -> dedup -> novelty -> judge."""

    items = [dict(item) for item in findings]
    raw_count = len(items)
    active_rules = rules if rules is not None else HardExclusionRules()

    kept: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []
    for item in items:
        match = active_rules.check(item, repo_root=repo_root)
        if match is not None:
            item["excluded_by"] = match.rule
            item["exclusion_reason"] = match.reason
            excluded.append(item)
            continue
        if min_confidence is not None and not confidence_ok(
            item, minimum=min_confidence
        ):
            item["excluded_by"] = "low_confidence"
            item["exclusion_reason"] = (
                f"confidence {normalized_confidence(item)} below {min_confidence}"
            )
            excluded.append(item)
            continue
        kept.append(item)

    kept, duplicates = deduplicate_findings(kept)

    if novelty_ref:
        kept, not_novel = filter_novel(kept, repo_root=repo_root, base_ref=novelty_ref)
        excluded.extend(not_novel)

    existing_list = list(existing)
    decisions: list[dict[str, Any]] = []
    judged: list[dict[str, Any]] = []
    if existing_list:
        for record, decision in judge_findings(kept, existing_list):
            record["judge_verdict"] = decision.verdict.value
            decisions.append(
                {
                    "fingerprint": record.get("fingerprint")
                    or finding_fingerprint(record),
                    **decision.as_dict(),
                    "excluded": decision.verdict is JudgeVerdict.DUP_SKIP,
                }
            )
            if decision.verdict is JudgeVerdict.DUP_SKIP:
                record["excluded_by"] = "judge:DUP_SKIP"
                record["exclusion_reason"] = decision.rationale
                duplicates.append(record)
            else:
                judged.append(record)
        kept = judged
    else:
        for record in kept:
            decisions.append(
                {
                    "fingerprint": record.get("fingerprint")
                    or finding_fingerprint(record),
                    **judge_finding(record, ()).as_dict(),
                    "excluded": False,
                }
            )

    return TriageResult(
        kept=kept,
        excluded=excluded,
        duplicates=duplicates,
        decisions=decisions,
        raw_count=raw_count,
    )


__all__ = [
    "DEFAULT_MIN_CONFIDENCE",
    "SEVERITIES",
    "ExclusionMatch",
    "ExclusionRule",
    "HardExclusionRules",
    "JudgeDecision",
    "JudgeVerdict",
    "TriageResult",
    "confidence_ok",
    "deduplicate_findings",
    "filter_novel",
    "finding_fingerprint",
    "finding_signature",
    "judge_finding",
    "judge_findings",
    "normalized_confidence",
    "novelty_status",
    "path_commits_since",
    "rule_family",
    "signature_text",
    "triage_findings",
]
