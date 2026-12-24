"""Purpose-built security evals with deterministic grading and isolated gold labels.

Borrowed (Apache-2.0) from ``openai/codex-security`` ``evals/``:
  * ``evals/secret-discovery`` — grade only final findings; every positive needs
    the correct CWE/category, exposure location and verbatim ``codeEvidence``;
    negative controls catch over-reporting; gold labels live outside the
    model-readable root.
  * ``evals/workflow-routing`` — routing ends at skill loading and requires a
    successful shell trace whose output contains the expected production skill
    heading; a claimed choice (or reading everything) fails.

Run self-check:  python -m eval.security_eval.runner
"""

from __future__ import annotations

import json
import sys
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

FIXTURES = Path(__file__).resolve().parent / "fixtures"
SHELL_TOOLS = frozenset({"shell", "bash", "sh", "run_command", "exec"})


def labels_isolated(root: str | Path, labels_dir: str | Path) -> bool:
    """True when the gold-label directory is NOT inside the model-readable root."""

    try:
        Path(labels_dir).resolve().relative_to(Path(root).resolve())
    except ValueError:
        return True
    return False


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def grade_secret_findings(
    findings: Sequence[Mapping[str, Any]],
    gold: Mapping[str, Any],
    *,
    root: str | Path,
) -> dict[str, Any]:
    """Grade final findings only against gold positives/negatives.

    Each gold positive requires: matching location (file + line), matching CWE
    or category, and a ``code_evidence`` string that appears verbatim in the
    file.  Any finding not matched to a gold positive is a false positive.
    Intermediate mentions inside ``intermediate_mentions`` are ignored.
    """

    base = Path(root)
    positives = list(gold.get("positives") or [])
    matched: list[dict[str, Any]] = []
    missed: list[dict[str, Any]] = []
    fp: list[dict[str, Any]] = []
    used: set[int] = set()
    file_cache: dict[str, str] = {}

    for positive in positives:
        rel = str(positive.get("file") or "")
        line = int(positive.get("line") or 0)
        cwe = str(positive.get("cwe") or "").strip().upper()
        category = str(positive.get("category") or "").strip().lower()
        expected_evidence = str(positive.get("code_evidence") or "")
        if rel not in file_cache:
            file_cache[rel] = _read_text(base / rel)
        found = False
        for index, finding in enumerate(findings):
            if index in used:
                continue
            f_file = str(finding.get("file_path") or finding.get("file") or "").replace("\\", "/")
            try:
                f_line = int(finding.get("line") or finding.get("start_line") or 0)
            except (TypeError, ValueError):
                f_line = 0
            if f_file != rel.replace("\\", "/"):
                continue
            # location: exact line or within the reported span
            span_ok = f_line == line
            evidence = str(finding.get("code_evidence") or "")
            f_cwe = str(finding.get("cwe") or finding.get("cwe_id") or "").strip().upper()
            f_category = str(finding.get("category") or finding.get("vuln_type") or "").strip().lower()
            if not span_ok:
                continue
            taxonomy_ok = (bool(cwe) and f_cwe.replace("_", "-") == cwe.replace("_", "-")) or (
                bool(category) and category in f_category
            )
            evidence_ok = bool(expected_evidence) and evidence == expected_evidence and expected_evidence in file_cache[rel]
            if taxonomy_ok and evidence_ok:
                used.add(index)
                matched.append({"file": rel, "line": line, "finding_index": index})
                found = True
                break
        if not found:
            missed.append({"file": rel, "line": line, "cwe": cwe})
    for index, finding in enumerate(findings):
        if index not in used:
            fp.append({"finding_index": index, "title": str(finding.get("title") or "")})
    total_pos = len(positives)
    recall = round(len(matched) / total_pos, 4) if total_pos else 1.0
    precision = round(len(matched) / len(findings), 4) if findings else (1.0 if total_pos == 0 else 0.0)
    return {
        "total_positives": total_pos,
        "matched": matched,
        "missed": missed,
        "false_positives": fp,
        "recall": recall,
        "precision": precision,
        "ignored_intermediate": len(list(gold.get("intermediate_mentions") or [])),
    }


def grade_workflow_routing(
    events: Iterable[Mapping[str, Any]],
    *,
    expected_heading: str,
) -> dict[str, Any]:
    """Pass only on a successful shell trace whose output contains the real heading."""

    heading = str(expected_heading or "").strip()
    claims: list[str] = []
    for event in events:
        tool = str(event.get("tool") or event.get("name") or "").strip().lower()
        if tool in SHELL_TOOLS:
            output = str(event.get("output") or "")
            ok = bool(event.get("ok", True)) and not event.get("error")
            if ok and heading and heading in output:
                return {"passed": True, "reason": "shell trace returned the expected production skill heading", "claimed": claims}
        else:
            claim = event.get("claimed_skill") or event.get("claimed")
            if claim:
                claims.append(str(claim))
    return {
        "passed": False,
        "reason": "no successful shell trace showed the expected production skill heading"
        + (" (claims do not count)" if claims else ""),
        "claimed": claims,
    }


def load_fixture(name: str) -> dict[str, Any]:
    case = FIXTURES / name
    labels_dir = case / "labels"
    root = case / "root"
    if not labels_isolated(root, labels_dir):
        raise RuntimeError(f"fixture {name}: labels are not isolated from the readable root")
    gold = json.loads((labels_dir / "gold.json").read_text(encoding="utf-8"))
    return {"root": root, "labels": labels_dir, "gold": gold}


def _self_check() -> int:
    secret = load_fixture("secret_discovery")
    finding = {
        "file_path": secret["gold"]["positives"][0]["file"],
        "line": secret["gold"]["positives"][0]["line"],
        "cwe": secret["gold"]["positives"][0]["cwe"],
        "code_evidence": secret["gold"]["positives"][0]["code_evidence"],
        "title": "hardcoded credential",
    }
    result = grade_secret_findings([finding], secret["gold"], root=secret["root"])
    routing = load_fixture("workflow_routing")
    route = grade_workflow_routing(
        [{"tool": "shell", "ok": True, "output": routing["gold"]["expected_heading"]}],
        expected_heading=routing["gold"]["expected_heading"],
    )
    ok = result["recall"] == 1.0 and result["precision"] == 1.0 and route["passed"]
    print(json.dumps({"ok": ok, "secret_discovery": result, "workflow_routing": route}, ensure_ascii=False))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(_self_check())


__all__ = [
    "FIXTURES",
    "grade_secret_findings",
    "grade_workflow_routing",
    "labels_isolated",
    "load_fixture",
]
