"""Tests for the bounty toolkit scripts (sast_scan / oob / h1_outcome_sync /
bench / target_init). Pure functions and filesystem-only paths — no network."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "bounty" / "tools"
BENCH = ROOT / "bounty" / "bench"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


sast_scan = _load("bounty_sast_scan", TOOLS / "sast_scan.py")
oob = _load("bounty_oob", TOOLS / "oob.py")
h1_sync = _load("bounty_h1_outcome_sync", TOOLS / "h1_outcome_sync.py")
target_init = _load("bounty_target_init", TOOLS / "target_init.py")
h1_watch = _load("bounty_h1_watch_pending", TOOLS / "h1_watch_pending.py")


# ── sast_scan ──────────────────────────────────────────────────────────


def test_normalize_sarif_maps_fields_and_relativizes(tmp_path):
    target = tmp_path / "repo"
    target.mkdir()
    doc = {
        "runs": [
            {
                "tool": {"driver": {"name": "semgrep"}},
                "results": [
                    {
                        "ruleId": "python.lang.security.audit.eval",
                        "level": "error",
                        "message": {"text": "Use of eval\nsecond line"},
                        "locations": [
                            {
                                "physicalLocation": {
                                    "artifactLocation": {"uri": str(target / "a.py").replace("\\", "/")},
                                    "region": {"startLine": 7},
                                }
                            }
                        ],
                    },
                    {"ruleId": "r2", "level": "note", "message": {"text": "low"}},
                ],
            }
        ]
    }
    out = sast_scan.normalize_sarif(doc, target, "semgrep")
    assert len(out) == 2
    first = out[0]
    assert first["rule_id"] == "python.lang.security.audit.eval"
    assert first["title"] == "Use of eval"
    assert first["severity"] == "high"
    assert first["file"] == "a.py"
    assert first["line"] == 7
    assert out[1]["severity"] == "low"
    assert out[1]["file"] == ""


def test_bandit_sarif_and_merge(tmp_path):
    data = {
        "results": [
            {
                "test_id": "B602",
                "test_name": "subprocess_popen_with_shell_equals_true",
                "issue_text": "subprocess call with shell=True",
                "issue_severity": "HIGH",
                "filename": str(tmp_path / "app.py"),
                "line_number": 12,
            }
        ]
    }
    doc = sast_scan.bandit_sarif(data, tmp_path)
    assert doc["version"] == "2.1.0"
    result = doc["runs"][0]["results"][0]
    assert result["ruleId"] == "B602"
    assert result["level"] == "error"
    assert result["locations"][0]["physicalLocation"]["region"]["startLine"] == 12
    merged = sast_scan.merge_sarif([doc, {"runs": [{"tool": {"driver": {"name": "x"}}}]}, "bad"])
    assert len(merged["runs"]) == 2


def test_select_scanners_by_language(tmp_path):
    (tmp_path / "app.py").write_text("print(1)\n", encoding="utf-8")
    assert sast_scan.select_scanners(tmp_path, []) == ["semgrep", "bandit"]
    go = tmp_path / "go"
    go.mkdir()
    (go / "main.go").write_text("package main\n", encoding="utf-8")
    (go / "go.mod").write_text("module x\n", encoding="utf-8")
    chosen = sast_scan.select_scanners(go, [])
    assert chosen[0] == "semgrep" and "gosec" in chosen and "osv" in chosen
    assert sast_scan.select_scanners(tmp_path, ["bandit"]) == ["bandit"]


# ── oob ────────────────────────────────────────────────────────────────


def _write_lines(path: Path, rows: list[dict]) -> None:
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def test_interactions_dedupe_dns_retries(tmp_path):
    sdir = tmp_path / "s"
    sdir.mkdir()
    _write_lines(
        sdir / "stdout.log",
        [
            {"protocol": "dns", "full-id": "abc.oast.pro", "q-type": "A", "raw-request": "id 1"},
            {"protocol": "dns", "full-id": "abc.oast.pro", "q-type": "A", "raw-request": "id 2"},
            {"protocol": "dns", "full-id": "abc.oast.pro", "q-type": "AAAA", "raw-request": "id 3"},
            {"protocol": "http", "full-id": "abc.oast.pro", "q-type": "", "raw-request": "GET /a"},
            {"protocol": "http", "full-id": "abc.oast.pro", "q-type": "", "raw-request": "GET /b"},
        ],
    )
    records = oob._interactions(sdir, "interactsh")
    assert len(records) == 4  # two DNS (A, AAAA) + two distinct HTTP requests
    _write_lines(
        sdir / "interactions.jsonl",
        [{"protocol": "dns", "full-id": "abc.oast.pro", "q-type": "A", "raw-request": "id 9"}],
    )
    records = oob._interactions(sdir, "interactsh")
    assert len(records) == 4  # -o file duplicates the stdout log; still deduped


def test_interactions_http_listener_and_describe(tmp_path):
    sdir = tmp_path / "h"
    sdir.mkdir()
    _write_lines(
        sdir / "http.jsonl",
        [{"protocol": "http", "method": "POST", "path": "/?x=1", "remote": "127.0.0.1", "body": "a=b"}],
    )
    records = oob._interactions(sdir, "http")
    assert len(records) == 1
    assert records[0]["full-id"] == "/?x=1"
    assert "POST /?x=1" in oob._describe(records[0])
    text = oob._describe(
        {"protocol": "http", "full-id": "x.oast.pro", "raw-request": "GET /p HTTP/1.1\r\nHost: x\r\n\r\n"}
    )
    assert text.startswith("[http] x.oast.pro") and "\r" not in text and "\n" not in text


def test_pid_alive():
    import os

    assert oob._pid_alive(os.getpid()) is True
    assert oob._pid_alive(0) is False
    assert oob._pid_alive(2_000_000_000) is False


# ── h1_outcome_sync ────────────────────────────────────────────────────


def test_extract_report_id():
    assert h1_sync.extract_report_id({"report_id": "4324008"}) == "4324008"
    assert h1_sync.extract_report_id({"report_id": "", "report_url": "https://hackerone.com/reports/4325636"}) == "4325636"
    assert h1_sync.extract_report_id({"report_url": "https://hackerone.com/reports/abc"}) == ""
    assert h1_sync.extract_report_id({}) == ""


def test_map_h1_state():
    assert h1_sync.map_h1_state("triaged") == {"state": "triaged", "status": "triaged", "outcome": None}
    assert h1_sync.map_h1_state("Resolved")["outcome"] == "resolved"
    assert h1_sync.map_h1_state("duplicate")["status"] == "duplicate"
    assert h1_sync.map_h1_state("not-applicable") == {"state": "not-applicable", "status": "informative", "outcome": "na"}
    assert h1_sync.map_h1_state("spam")["outcome"] == "na"
    assert h1_sync.map_h1_state("open") == {"state": "open", "status": "reported", "outcome": None}
    assert h1_sync.map_h1_state("brand-new-state") is None


def test_decide_action_paths():
    resolved = h1_sync.map_h1_state("resolved")
    dup = h1_sync.map_h1_state("duplicate")
    triaged = h1_sync.map_h1_state("triaged")
    open_ = h1_sync.map_h1_state("open")

    # reported -> triaged is a legal update
    d = h1_sync.decide_action("reported", triaged, "", [], "1")
    assert d["action"] == "update" and d["new_status"] == "triaged"

    # reported -> duplicate is legal, records outcome
    d = h1_sync.decide_action("reported", dup, "", [], "1")
    assert d["action"] == "update" and d["new_status"] == "duplicate" and d["outcome"] == "dup"

    # terminal stays put (informative != duplicate)
    d = h1_sync.decide_action("informative", dup, "", [], "1")
    assert d["action"] == "skipped" and "terminal" in d["reason"]

    # same terminal repeats -> unchanged (with sync marker) or outcome-only if outcome missing
    d = h1_sync.decide_action(
        "duplicate", dup, "[h1-sync 2026-12-19] report 1 state=duplicate", ["dup"], "1"
    )
    assert d["action"] == "unchanged" and d["reason"] == "already synced"
    d = h1_sync.decide_action("resolved", resolved, "", [], "1")
    assert d["action"] == "outcome" and d["outcome"] == "resolved"

    # report still open and finding already reported -> unchanged
    d = h1_sync.decide_action("reported", open_, "", [], "1")
    assert d["action"] == "unchanged"

    # legacy status treated like new: allowed to jump to resolved
    d = h1_sync.decide_action("candidate", resolved, "", [], "1")
    assert d["action"] == "update"

    # verified -> duplicate: allowed directly? verified allows reported/resolved/duplicate/informative
    d = h1_sync.decide_action("verified", dup, "", [], "1")
    assert d["action"] == "update"

    # unknown state
    d = h1_sync.decide_action("reported", None, "", [], "1")
    assert d["action"] == "skipped"


# ── bench ──────────────────────────────────────────────────────────────


def test_bench_extract_findings_and_selftest():
    run_bench = _load("bounty_run_bench", BENCH / "run_bench.py")
    findings, parsed = run_bench.extract_findings('```json\n{"findings":[{"title":"x"}]}\n```')
    assert parsed and findings == [{"title": "x"}]
    findings, parsed = run_bench.extract_findings('Here: {"findings": []} thanks')
    assert parsed and findings == []
    findings, parsed = run_bench.extract_findings("no json here")
    assert not parsed and findings == []
    findings, parsed = run_bench.extract_findings("")
    assert not parsed and findings == []
    proc = subprocess.run(
        [sys.executable, str(BENCH / "run_bench.py"), "selftest"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "selftest ok" in proc.stdout


# ── target_init ────────────────────────────────────────────────────────


def test_target_init_scaffolds_and_refuses_overwrite(tmp_path):
    result = target_init.init_target(
        "acme", program="ACME VDP", domain="acme.example", policy_url="https://example/policy",
        root=tmp_path,
    )
    assert result["ok"]
    progress = Path(result["path"])
    text = progress.read_text(encoding="utf-8")
    assert text.startswith("# acme — 目标准入与进度")
    assert "ACME VDP" in text and "https://example/policy" in text and "acme.example" in text
    assert "{target}" not in text and "{program}" not in text
    assert (tmp_path / "acme" / "evidence").is_dir()
    again = target_init.init_target("acme", root=tmp_path)
    assert not again["ok"] and "already exists" in again["error"]
    forced = target_init.init_target("acme", program="X", root=tmp_path, force=True)
    assert forced["ok"]
    bad = target_init.init_target("../evil", root=tmp_path)
    assert not bad["ok"] and "invalid" in bad["error"]


def test_watch_pending_reads_ledger_and_skips_terminal(tmp_path):
    import sqlite3

    db = tmp_path / "ledger.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE findings (id INTEGER PRIMARY KEY, title TEXT, status TEXT)")
        conn.execute("CREATE TABLE submissions (id INTEGER PRIMARY KEY, finding_id INTEGER, platform TEXT, report_id TEXT, report_url TEXT)")
        conn.executemany(
            "INSERT INTO findings VALUES (?,?,?)",
            [(1, "awaiting triage", "reported"), (2, "already triaged", "triaged"),
             (3, "closed duplicate", "duplicate"), (4, "resolved", "resolved")],
        )
        conn.executemany(
            "INSERT INTO submissions VALUES (?,?,?,?,?)",
            [(1, 1, "hackerone", "111", ""), (2, 2, "hackerone", "", "https://hackerone.com/reports/222"),
             (3, 3, "hackerone", "333", ""), (4, 4, "bugcrowd", "444", "")],
        )
        conn.commit()
    pending = h1_watch.pending_reports(db)
    assert [rid for rid, _ in pending] == ["111"]
    with_triaged = h1_watch.pending_reports(db, include_triaged=True)
    assert {rid for rid, _ in with_triaged} == {"111", "222"}


def test_watch_pending_explicit_ids_and_validation():
    args = h1_watch.parse_args(["--report-id", "123", "--report-id", "456,789", "--request-timeout", "5"])
    assert args.report_id == ["123", "456,789"]
    assert args.request_timeout == 5.0
    # non-numeric explicit ids are rejected by main before any network call
    assert h1_watch.main(["--report-id", "not-a-number"]) == 2
