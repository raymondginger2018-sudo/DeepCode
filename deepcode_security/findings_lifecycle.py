"""Finding identity, deduplication and cross-run occurrence tracking.

Mirrors CodeMender's ``state`` package:

* CWE canonicalisation and family grouping (``cwe-78`` / ``cwe-89`` /
  ``cwe-79`` ...) so ``command injection``, ``CWE-77`` and ``CWE-78`` collapse
  to one family instead of three findings;
* a stable fingerprint from normalized relative path + significant snippet
  lines + canonical weakness type, with a legacy-less-snippet fallback;
* line-span overlap merging (``expandOverlappingSpanAndSnippet``);
* an occurrence ledger equivalent: append-only events per finding with
  status/confidence/severity, plus a rollup (``seen_count``, ``first_seen``,
  ``last_seen``, ``reopened``) so repeated scans report *net new* findings.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

_CWE_RE = re.compile(r"\bcwe[-_ ]?(\d+)\b", re.IGNORECASE)

# Canonical family map (CWE id -> canonical id). Members of the same family
# are treated as the same weakness class for deduplication.
_CWE_FAMILY: dict[int, int] = {
    77: 78,
    88: 89,
    79: 79,
    80: 79,
    81: 79,
    82: 79,
    83: 79,
    84: 79,
    85: 79,
    86: 79,
    87: 79,
    89: 89,
    90: 89,
    943: 89,
    22: 22,
    23: 22,
    24: 22,
    25: 22,
    27: 22,
    28: 22,
    29: 22,
    30: 22,
    31: 22,
    32: 22,
    33: 22,
    34: 22,
    35: 22,
    36: 22,
    94: 94,
    95: 94,
    96: 94,
    97: 94,
    98: 94,
    59: 59,
    61: 22,
    20: 20,
    120: 120,
    787: 120,
    121: 120,
    122: 120,
    125: 125,
    129: 129,
    119: 119,
    416: 416,
    415: 416,
    362: 362,
    367: 362,
    732: 732,
    250: 732,
    276: 732,
    284: 284,
    285: 284,
    287: 287,
    306: 306,
    613: 613,
    640: 640,
    200: 200,
    209: 200,
    532: 532,
    538: 538,
    798: 798,
    312: 312,
    319: 312,
    327: 327,
    328: 327,
    330: 330,
    338: 330,
    918: 918,
    601: 601,
    352: 352,
    434: 434,
    502: 502,
    611: 611,
    776: 776,
}

_PHRASE_FAMILY: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(command|os|shell)\s+injection\b", re.IGNORECASE), "CWE-78"),
    (re.compile(r"\bsql\s+injection\b", re.IGNORECASE), "CWE-89"),
    (re.compile(r"\b(xss|cross[- ]site scripting)\b", re.IGNORECASE), "CWE-79"),
    (re.compile(r"\b(path|directory)\s+traversal\b", re.IGNORECASE), "CWE-22"),
    (re.compile(r"\b(code|template)\s+injection\b", re.IGNORECASE), "CWE-94"),
    (re.compile(r"\blink\s+following\b|\bsymlink\b", re.IGNORECASE), "CWE-59"),
    (
        re.compile(r"\b(open\s+redirect|unvalidated\s+redirect)\b", re.IGNORECASE),
        "CWE-601",
    ),
    (
        re.compile(r"\b(ssrf|server[- ]side request forgery)\b", re.IGNORECASE),
        "CWE-918",
    ),
    (
        re.compile(r"\b(deserialization|insecure deserialization)\b", re.IGNORECASE),
        "CWE-502",
    ),
    (
        re.compile(
            r"\b(hard[- ]coded|hardcoded)\s+(secret|password|credential)", re.IGNORECASE
        ),
        "CWE-798",
    ),
    (re.compile(r"\b(subdomain|domain)\s+takeover\b", re.IGNORECASE), "CWE-284"),
    (re.compile(r"\b(buffer|heap|stack)\s+overflow\b", re.IGNORECASE), "CWE-120"),
    (re.compile(r"\buse[- ]after[- ]free\b", re.IGNORECASE), "CWE-416"),
    (re.compile(r"\b(out[- ]of[- ]bounds)\b", re.IGNORECASE), "CWE-125"),
    (re.compile(r"\b(authentication|auth)\s+bypass\b", re.IGNORECASE), "CWE-287"),
    (re.compile(r"\b(missing|improper)\s+authoriz", re.IGNORECASE), "CWE-862"),
    (re.compile(r"\b(xxe|xml external entity)\b", re.IGNORECASE), "CWE-611"),
    (re.compile(r"\b(weak|insecure|predictable)\s+random", re.IGNORECASE), "CWE-330"),
)

_STATUS_ALIASES: dict[str, str] = {
    "open": "OPEN",
    "new": "OPEN",
    "verified": "VERIFIED",
    "exploit_failed": "EXPLOIT_FAILED",
    "fixed": "FIXED",
    "resolved": "FIXED",
    "dismissed": "DISMISSED",
    "duplicate": "DISMISSED",
    "informative": "DISMISSED",
    "reopened": "REOPENED",
}

_TRIVIAL_LINE = re.compile(r"^[\s{}()\[\],;]*$")


def canonical_cwe_id(raw: Any) -> int | None:
    """Extract the first CWE number from ``raw`` (CWE-89, "cwe 89", "SQLi")."""

    text = str(raw or "")
    match = _CWE_RE.search(text)
    if match:
        return int(match.group(1))
    for pattern, label in _PHRASE_FAMILY:
        if pattern.search(text):
            return int(label.split("-")[1])
    return None


def cwe_family(cwe_id: int | None) -> int | None:
    if cwe_id is None:
        return None
    return _CWE_FAMILY.get(cwe_id, cwe_id)


def canonical_cwe_label(raw: Any) -> str:
    """``CWE-78`` for any spelling in the same family, or ``UNKNOWN``."""

    cwe = canonical_cwe_id(raw)
    if cwe is None:
        return "UNKNOWN"
    family = cwe_family(cwe) or cwe
    return f"CWE-{family}"


def effective_vuln_type(finding: Mapping[str, Any]) -> str:
    """The canonical type used for display and fingerprints."""

    for key in ("vuln_type", "vulnerability_type", "vuln_id", "vulnerability_id"):
        value = finding.get(key)
        label = canonical_cwe_label(value)
        if label != "UNKNOWN":
            return label
    title = finding.get("title") or finding.get("description") or ""
    return canonical_cwe_label(title)


def normalize_snippet(snippet: Any) -> str:
    """Whitespace-collapsed, comment-stripped code used for fingerprints."""

    lines: list[str] = []
    for raw in str(snippet or "").splitlines():
        line = re.sub(r"\s+", " ", raw).strip()
        if not line or _TRIVIAL_LINE.match(line):
            continue
        lines.append(line)
    return "\n".join(lines)


def significant_lines(snippet: Any) -> list[str]:
    """The non-trivial lines of a snippet, capped to avoid noise."""

    lines = normalize_snippet(snippet).splitlines()
    return lines[:40]


def compute_fingerprint(
    *,
    file_path: str,
    vuln_type: str = "",
    snippet: str = "",
    title: str = "",
) -> str:
    """Stable SHA-256 fingerprint for a finding.

    Inputs: normalized relative path (slash, casefold) + canonical weakness
    family + significant snippet lines. When there is no snippet, the
    whitespace-collapsed title is used instead so re-reports still collide.
    """

    path = str(file_path or "").replace("\\", "/").strip().lower()
    while path.startswith("./"):
        path = path[2:]
    kind = canonical_cwe_label(vuln_type or title)
    body = normalize_snippet(snippet) or " ".join(str(title or "").split()).lower()
    payload = f"{path}\x1f{kind}\x1f{body}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def findings_overlap(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    """Two findings overlap when they share file + type + line span."""

    if str(a.get("file_path") or "") != str(b.get("file_path") or ""):
        return False
    type_a = effective_vuln_type(a)
    type_b = effective_vuln_type(b)
    if type_a != "UNKNOWN" and type_b != "UNKNOWN" and type_a != type_b:
        return False
    start_a, end_a = _span(a)
    start_b, end_b = _span(b)
    if start_a <= 0 or start_b <= 0:
        return type_a == type_b
    return start_a <= end_b and start_b <= end_a


def _span(finding: Mapping[str, Any]) -> tuple[int, int]:
    try:
        start = int(finding.get("start_line") or 0)
    except (TypeError, ValueError):
        start = 0
    try:
        end = int(finding.get("end_line") or start)
    except (TypeError, ValueError):
        end = start
    end = max(end, start)
    return start, end


def merge_overlapping(findings: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Collapse findings whose file/type/line spans overlap.

    The first finding wins; the merged one widens its span, keeps the higher
    severity/confidence and joins the distinct titles into ``merged_titles``.
    """

    rank = {"CRITICAL": 4, "HIGH": 3, "MEDIUM": 2, "LOW": 1, "INFO": 0, "": 0}
    merged: list[dict[str, Any]] = []
    for raw in findings:
        item = dict(raw)
        target = next((m for m in merged if findings_overlap(m, item)), None)
        if target is None:
            merged.append(item)
            continue
        start_a, end_a = _span(target)
        start_b, end_b = _span(item)
        if start_a and start_b:
            target["start_line"] = min(start_a, start_b)
            target["end_line"] = max(end_a, end_b)
        if rank.get(str(item.get("severity", "")).upper(), 0) > rank.get(
            str(target.get("severity", "")).upper(), 0
        ):
            target["severity"] = item.get("severity")
        try:
            if int(item.get("confidence") or 0) > int(target.get("confidence") or 0):
                target["confidence"] = item.get("confidence")
        except (TypeError, ValueError):
            pass
        titles = list(target.get("merged_titles") or [])
        title = item.get("title")
        if title and title != target.get("title") and title not in titles:
            titles.append(title)
        if titles:
            target["merged_titles"] = titles
    return merged


def normalize_status(status: Any) -> str:
    return _STATUS_ALIASES.get(str(status or "").strip().lower(), "OPEN") or "OPEN"


@dataclass
class FindingRecord:
    """Cross-run state for one fingerprint."""

    fingerprint: str
    file_path: str = ""
    vuln_type: str = "UNKNOWN"
    title: str = ""
    status: str = "OPEN"
    severity: str = ""
    confidence: int = 0
    first_seen: str = ""
    last_seen: str = ""
    first_run_id: str = ""
    last_run_id: str = ""
    seen_count: int = 0
    reopened: bool = False
    discovery_snapshot: str = ""
    occurrences: list[dict[str, Any]] = field(default_factory=list)


class OccurrenceLedger:
    """In-memory occurrence ledger with the same rollup rules as state.db."""

    def __init__(self) -> None:
        self.records: dict[str, FindingRecord] = {}

    def record(
        self,
        finding: Mapping[str, Any],
        *,
        run_id: str = "",
        event_type: str = "SCAN",
        observed_at: str = "",
        snapshot_id: str = "",
    ) -> tuple[FindingRecord, bool]:
        """Record an observation; returns ``(record, is_new)``.

        A finding that was FIXED or DISMISSED and is reported again comes back
        as REOPENED with ``reopened=True``.
        """

        fp = compute_fingerprint(
            file_path=str(finding.get("file_path") or ""),
            vuln_type=str(
                finding.get("vuln_type")
                or finding.get("vulnerability_type")
                or finding.get("vuln_id")
                or ""
            ),
            snippet=str(
                finding.get("vulnerable_snippet") or finding.get("snippet") or ""
            ),
            title=str(finding.get("title") or ""),
        )
        incoming_status = normalize_status(finding.get("status"))
        timestamp = str(observed_at or finding.get("updated_at") or "")
        record = self.records.get(fp)
        is_new = record is None
        if record is None:
            record = FindingRecord(
                fingerprint=fp,
                file_path=str(finding.get("file_path") or ""),
                vuln_type=effective_vuln_type(finding),
                title=str(finding.get("title") or ""),
                status=incoming_status,
                severity=str(finding.get("severity") or ""),
                confidence=_int(finding.get("confidence")),
                first_seen=timestamp,
                last_seen=timestamp,
                first_run_id=run_id,
                last_run_id=run_id,
                seen_count=1,
                discovery_snapshot=str(
                    snapshot_id or finding.get("discovery_snapshot") or ""
                ),
            )
            self.records[fp] = record
        else:
            record.seen_count += 1
            record.last_seen = timestamp or record.last_seen
            record.last_run_id = run_id or record.last_run_id
            if record.status in {"FIXED", "DISMISSED"} and incoming_status in {
                "OPEN",
                "REOPENED",
                "VERIFIED",
            }:
                record.status = "REOPENED"
                record.reopened = True
            elif incoming_status not in {"OPEN", "REOPENED"}:
                record.status = incoming_status
            record.severity = str(finding.get("severity") or record.severity)
            record.confidence = max(record.confidence, _int(finding.get("confidence")))
            # If the code changed since discovery, the old verdict is stale: a
            # new snapshot invalidates the prior trust decisions (Mantis).
            new_snapshot = str(snapshot_id or finding.get("discovery_snapshot") or "")
            if (
                new_snapshot
                and record.discovery_snapshot
                and new_snapshot != record.discovery_snapshot
            ):
                record.discovery_snapshot = new_snapshot
                if record.status == "VERIFIED":
                    record.status = "REOPENED"
                    record.reopened = True
        record.occurrences.append(
            {
                "event_type": event_type,
                "run_id": run_id,
                "status": incoming_status,
                "severity": str(finding.get("severity") or ""),
                "confidence": _int(finding.get("confidence")),
                "observed_at": timestamp,
                "snapshot_id": str(
                    snapshot_id or finding.get("discovery_snapshot") or ""
                ),
            }
        )
        return record, is_new

    def new_since(
        self, records: Iterable[FindingRecord], since_index: int
    ) -> list[FindingRecord]:
        return [r for r in records if r.first_seen and r.seen_count <= 1][since_index:]

    def summary(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for record in self.records.values():
            counts[record.status] = counts.get(record.status, 0) + 1
        return counts


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def is_verdict_current(record: FindingRecord, current_snapshot: str) -> bool:
    """Whether a verdict was produced against ``current_snapshot``.

    A missing or different snapshot means the code has moved on; the verdict
    must be re-verified rather than trusted (Mantis snapshot gating).
    """

    if not current_snapshot:
        return True  # legacy unpinned mode
    return (
        bool(record.discovery_snapshot)
        and record.discovery_snapshot == current_snapshot
    )


__all__ = [
    "FindingRecord",
    "OccurrenceLedger",
    "canonical_cwe_id",
    "canonical_cwe_label",
    "compute_fingerprint",
    "cwe_family",
    "effective_vuln_type",
    "findings_overlap",
    "is_verdict_current",
    "merge_overlapping",
    "normalize_snippet",
    "normalize_status",
    "significant_lines",
]
