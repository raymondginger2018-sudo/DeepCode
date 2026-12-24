"""CLI + bounty evidence helpers for the landed CodeMender-inspired tooling."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "codemender_tools.py"

from deepcode_security.bounty_evidence import (
    export_findings,
    fingerprint_finding,
    occurrence_summary,
    poc_gate,
    record_occurrence,
)


def _run(*args: str, cwd: Path | None = None):
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=str(cwd or ROOT),
        check=False,
    )


def test_cli_health_ok_and_failure_code(tmp_path):
    env_home = tmp_path / "home"
    env_home.mkdir()
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "health", "--workspace", str(tmp_path), "--json"],
        capture_output=True,
        text=True,
        env={**__import__("os").environ, "DEEPCODE_HOME": str(env_home)},
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True

    missing = tmp_path / "missing"
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "health", "--workspace", str(missing)],
        capture_output=True,
        text=True,
        env={**__import__("os").environ, "DEEPCODE_HOME": str(env_home)},
        check=False,
    )
    assert proc.returncode == 20


def test_cli_prune_and_arch(tmp_path):
    proc = _run("prune", "src/app.py", "tests/test_x.py", "--json")
    assert proc.returncode == 0
    payload = json.loads(proc.stdout.splitlines()[-1])
    assert payload["kept"] == ["src/app.py"]

    (tmp_path / "app.py").write_text(
        "from fastapi import FastAPI\napp = FastAPI()\n@app.get('/')\ndef x(): return 1\n",
        encoding="utf-8",
    )
    proc = _run("arch", "--workspace", str(tmp_path), "--json")
    assert proc.returncode == 0
    profile = json.loads(proc.stdout)
    assert profile["languages"].get("Python") == 1
    assert "FastAPI" in profile["frameworks"]


def test_cli_impact_truncation_exit_code(tmp_path):
    (tmp_path / "auth.py").write_text("def check_login(u):\n    return u\n", encoding="utf-8")
    for i in range(3):
        (tmp_path / f"caller{i}.py").write_text(
            "from auth import check_login\ncheck_login(1)\n", encoding="utf-8"
        )
    proc = _run(
        "impact", "auth.py", "--workspace", str(tmp_path),
        "--max-neighbors", "1", "--fail-on-truncation", "--json",
    )
    assert proc.returncode == 50
    payload = json.loads(proc.stdout)
    assert payload["truncated"] is True


def test_cli_report_export_and_verify_poc(tmp_path):
    finding = {
        "title": "<img src=x onerror=alert(1)>",
        "file_path": "src/app.py",
        "vulnerability_type": "CWE-89",
        "vulnerability_id": "CWE-89",
        "vulnerable_snippet": "cursor.execute(q)",
        "analysis": "concat",
        "severity": "HIGH",
        "start_line": 1,
        "end_line": 1,
        "confidence": 90,
    }
    src = tmp_path / "findings.json"
    src.write_text(json.dumps([finding]), encoding="utf-8")
    out = tmp_path / "report.html"
    proc = _run("report", "--input", str(src), "--format", "html", "--output", str(out))
    assert proc.returncode == 0
    html = out.read_text(encoding="utf-8")
    assert "<img src=x" not in html
    assert "&lt;img src=x" in html

    finding_file = tmp_path / "finding.json"
    finding_file.write_text(json.dumps(finding), encoding="utf-8")
    proc = _run("verify-poc", str(tmp_path), "--finding", str(finding_file), "--json")
    assert proc.returncode == 0
    verdict = json.loads(proc.stdout)
    assert verdict["status"] == "EXPLOIT_FAILED"
    assert "no exploit.sh" in verdict["reason"]


def test_cli_support_bundle_writes_tar(tmp_path):
    out = tmp_path / "bundle.tar.gz"
    proc = _run(
        "support-bundle", "--workspace", str(tmp_path), "-o", str(out)
    )
    assert proc.returncode == 0, proc.stderr
    assert out.is_file()


def test_bounty_evidence_fingerprint_occurrences_and_export(tmp_path):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    finding = {"title": "SQLi", "target": "a.example", "evidence": "q=1", "cwe": "CWE-89"}
    fp = fingerprint_finding(finding)
    assert helper_same(fp, finding)

    record_occurrence(conn, 7, run_id="r1", status="new", severity="high", confidence=60, observed_at="2026-01-01")
    record_occurrence(conn, 7, run_id="r2", status="verified", severity="high", confidence=95, observed_at="2026-01-02")
    summary = occurrence_summary(conn, 7)
    assert summary["seen_count"] == 2
    assert summary["first_seen"] == "2026-01-01"
    assert summary["last_seen"] == "2026-01-02"

    md = export_findings([{"title": "=cmd|' /C calc'!A0", "severity": "HIGH", "file_path": "a.py"}])
    assert "=cmd\\|" in md


def helper_same(fp: str, finding: dict) -> bool:
    return fp == fingerprint_finding(dict(finding))


def test_bounty_poc_gate_rejects_incomplete_payload(tmp_path):
    result = poc_gate(str(tmp_path), {"title": "x"})
    assert result["ok"] is False
    assert result["status"] == "INVALID"
    assert "missing required argument" in result["reason"]
