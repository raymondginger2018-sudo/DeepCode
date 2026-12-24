"""MCP-layer tests for the R2 bounty wiring (the 8 integration points).

Covers:
1. verify / tiered_verify evidence classification (infra/env/truncated -> retry);
2. reportability checks (citation, witness integrity, no infrastructure failure);
3. dedupe internal deterministic short-circuit;
4. surface build artifact safety + content-hash coverage + recon quiescence;
5. import findings / SARIF secret + HTML sanitation;
6. budget cost-model calibration + per-key policy;
7. report gate egress scan + prompt-guard clauses;
8. fan-out guard actions (selftest / approval / pending / audit / kill).
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_MCP_DIR = str(ROOT / "deepcode_security" / "mcp_servers")
if _MCP_DIR not in sys.path:
    sys.path.insert(0, _MCP_DIR)

from deepcode_security.mcp_servers import bounty_mcp as bm

from deepcode_security.bounty_r2_wiring import quiescence_state, safe_artifact_lines


@pytest.fixture()
def mcp(tmp_path, monkeypatch):
    monkeypatch.setattr(bm, "ROOT", tmp_path)
    monkeypatch.setattr(bm, "DB_PATH", tmp_path / "ledger.db")
    bm._RUNNING.clear()
    yield bm
    bm._RUNNING.clear()


def _j(raw: str) -> dict:
    return json.loads(raw)


def _setup_target(mcp, domain: str = "example.com", **kwargs) -> str:
    assert _j(mcp.bounty_register_program("demo"))["ok"]
    res = _j(
        mcp.bounty_register_target(
            "demo", domain, authorized=True, authorization_ack=True, **kwargs
        )
    )
    assert res["ok"], res
    return domain


def _record(
    mcp,
    domain: str = "example.com",
    title: str = "SQLi login",
    evidence: str = "GET /login?u=' -> 500 SQL syntax error",
) -> int:
    res = _j(
        mcp.bounty_record_finding(
            domain, title, severity="high", evidence=evidence
        )
    )
    assert res["ok"], res
    return int(res["finding_id"])


# -- 1. verify / tiered_verify ---------------------------------------------


def test_verify_infra_failure_stores_retry_not_rejected(mcp):
    _setup_target(mcp)
    fid = _record(mcp)

    v1 = _j(
        mcp.bounty_verify_finding(
            fid,
            "repro",
            "fail",
            note="poc script failed",
            output="ModuleNotFoundError: No module named 'requests'",
        )
    )
    assert v1["ok"] is True
    assert v1["stored_verdict"] == "retry"
    assert v1["retry_recommended"] is True
    assert v1["evidence_class"] == "ENV_FAILURE"
    assert v1["status"] == "new"

    rep = _j(mcp.bounty_reportability(fid))
    assert "no_infrastructure_failure" in rep["blocked_by"]
    assert rep["r2"]["evidence_class"] == "ENV_FAILURE"

    # A genuine pass clears the infra marker and does not block on it.
    v2 = _j(mcp.bounty_verify_finding(fid, "repro", "pass", "reproduced"))
    assert v2["stored_verdict"] == "pass"
    rep2 = _j(mcp.bounty_reportability(fid))
    assert "no_infrastructure_failure" not in rep2["blocked_by"]

    # A real negative result (no crash, no infra error) still rejects.
    v3 = _j(
        mcp.bounty_verify_finding(
            fid,
            "repro",
            "fail",
            note="payload returned 200 and nothing happened",
            output="HTTP 200 OK\nno crash observed",
        )
    )
    assert v3["stored_verdict"] == "fail"
    assert v3["status"] == "rejected"


def test_tiered_verify_infra_failure_stays_needs_validation(mcp):
    _setup_target(mcp)
    fid = _record(mcp)

    t1 = _j(
        mcp.bounty_tiered_verify(
            fid,
            structural_reachable="true",
            service="fail",
            output="docker: Cannot connect to the Docker daemon at unix:///var/run/docker.sock",
        )
    )
    assert t1["infrastructure_failure"] is True
    assert t1["retry_recommended"] is True
    assert t1["verdict"] == "NEEDS_VALIDATION"
    assert t1["status"] == "needs_validation"
    assert t1["evidence_class"] == "ENV_FAILURE"

    # Same tier failure with a real (non-infra) output marks EXPLOIT_FAILED.
    t2 = _j(
        mcp.bounty_tiered_verify(
            fid,
            service="fail",
            output="HTTP 500 Internal Server Error\nservice kept running",
        )
    )
    assert not t2.get("infrastructure_failure")
    assert t2["verdict"] == "EXPLOIT_FAILED"
    assert t2["status"] == "exploit_failed"


# -- 2. witness + citation reportability ------------------------------------


def test_witness_record_tamper_and_reportability(mcp):
    _setup_target(mcp)
    fid = _record(mcp)
    w = _j(mcp.bounty_witness_record(fid, "http", "HTTP 200 with leaked debug endpoint"))
    assert w["ok"] and w["witness_id"].startswith("http:")
    v = _j(mcp.bounty_witness_verify(fid))
    assert v["intact"] is True and v["count"] == 1

    # witness can also be attached through verify_finding
    vres = _j(
        mcp.bounty_verify_finding(
            fid,
            "impact",
            "pass",
            "impact confirmed",
            witness_json=json.dumps([{"kind": "db", "content": "row count 42"}]),
        )
    )
    assert vres["witness_ids"] and len(vres["witness_ids"]) == 1
    assert _j(mcp.bounty_witness_verify(fid))["count"] == 2

    # tamper with stored witness content
    with sqlite3.connect(bm.DB_PATH) as conn:
        conn.execute(
            "UPDATE finding_witnesses SET content = 'forged' WHERE finding_id = ?",
            (fid,),
        )
        conn.commit()
    v2 = _j(mcp.bounty_witness_verify(fid))
    assert v2["intact"] is False and v2["problems"]
    rep = _j(mcp.bounty_reportability(fid))
    assert "witness_intact" in rep["blocked_by"]


def test_reportability_citation_check_against_repo(mcp, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.py").write_text("line1\nline2\nline3\n", encoding="utf-8")
    _setup_target(mcp, repo_ref=str(repo))

    good = _record(mcp, title="valid citation", evidence="app.py:2 is the sink")
    bad = _record(mcp, title="bad citation", evidence="app.py:999 is the sink")

    rep_good = _j(mcp.bounty_reportability(good))
    assert "citation_valid" not in rep_good["blocked_by"]
    assert rep_good["r2"]["citation"]["ok"] is True

    rep_bad = _j(mcp.bounty_reportability(bad))
    assert "citation_valid" in rep_bad["blocked_by"]
    problems = rep_bad["r2"]["citation"]["problems"]
    assert problems and "past EOF" in problems[0]["reason"]


# -- 3. dedupe internal deterministic short-circuit --------------------------


def test_dedupe_check_detects_internal_duplicate(mcp):
    _setup_target(mcp)
    f1 = _record(mcp, title="SQLi login", evidence="GET /login?u=' -> 500 syntax error")
    f2 = _record(mcp, title="SQLi login", evidence="GET /login?u=' -> 500 syntax error")

    d = _j(mcp.bounty_dedupe_check(f2))
    assert d["ok"] is True
    assert d["short_circuit"] is True
    assert d["deterministic_hits"] >= 1
    assert d["internal_duplicates"][0]["finding_id"] == f1

    # clearing requires a note when an internal duplicate exists
    d_clear = _j(mcp.bounty_dedupe_check(f2, verdict="clear"))
    assert d_clear["ok"] is False
    assert d_clear["internal_duplicates"]

    d_note = _j(
        mcp.bounty_dedupe_check(f2, verdict="clear", note="different endpoint/impact")
    )
    assert d_note["ok"] is True and d_note["verdict"] == "clear"

    # unrelated finding has no internal duplicate
    f3 = _record(mcp, title="XSS profile", evidence="?name=<script> reflected")
    d3 = _j(mcp.bounty_dedupe_check(f3))
    assert d3["deterministic_hits"] == 0 and d3["short_circuit"] is False


# -- 4. surface build artifacts + recon quiescence ---------------------------


def test_surface_build_artifact_safety_and_coverage(mcp, tmp_path):
    _setup_target(mcp, scope_text="in scope: example.com")
    adir = tmp_path / "artifacts" / "example.com"
    adir.mkdir(parents=True, exist_ok=True)
    (adir / "live.txt").write_text("https://example.com/\n", encoding="utf-8")

    r1 = _j(mcp.bounty_surface_build("example.com", write=True, enrich=False))
    assert r1["ok"] is True
    assert r1["artifact_safety"]["safe"] is True
    assert r1["artifact_coverage"]["uncovered"] == ["live.txt"]

    r2 = _j(mcp.bounty_surface_build("example.com", write=True, enrich=False))
    assert "live.txt" in r2["artifact_coverage"]["covered"]

    (adir / "live.txt").write_text(
        "https://example.com/\nhttps://admin.example.com/\n", encoding="utf-8"
    )
    r3 = _j(mcp.bounty_surface_build("example.com", write=True, enrich=False))
    assert "live.txt" in r3["artifact_coverage"]["mismatched"]

    link = adir / "evil.txt"
    try:
        os.symlink(adir / "live.txt", link)
    except OSError:
        link = None
    if link is not None:
        r4 = _j(mcp.bounty_surface_build("example.com", write=True, enrich=False))
        assert r4["artifact_safety"]["safe"] is False
        assert "evil.txt" in r4["artifact_safety"]["symlinks"]
        # safe reader refuses to follow the symlink
        assert safe_artifact_lines(link) == []


def test_recon_quiescence_wiring(mcp, monkeypatch, tmp_path):
    _setup_target(mcp)
    with sqlite3.connect(bm.DB_PATH) as conn:
        conn.execute(
            "UPDATE targets SET scope_audited_at = '2026-01-01T00:00:00Z' WHERE domain = 'example.com'"
        )
        conn.commit()

    class FakeProc:
        pid = 424242

        def __init__(self):
            self.rc = None

        def poll(self):
            return self.rc

        def kill(self):
            self.rc = -9

        def wait(self):
            return self.rc

    fake = FakeProc()
    monkeypatch.setattr(bm, "_find_tool", lambda stage: Path(sys.executable))
    monkeypatch.setattr(bm.subprocess, "Popen", lambda *a, **k: fake)

    started = _j(
        mcp.bounty_recon_run(
            "example.com", stage="subfinder", timeout_s=60, allow_unfiltered=True
        )
    )
    assert started["ok"] is True, started
    run_id = started["run_id"]
    assert started["quiescence"]["ready"] is False
    assert f"subfinder#{run_id}" in started["quiescence"]["running"]

    running = _j(mcp.bounty_recon_status(run_id))
    assert running["status"] == "running"
    assert running["quiescence"]["ready"] is False

    fake.rc = 0
    done = _j(mcp.bounty_recon_status(run_id))
    assert done["status"] == "ok"
    assert done["quiescence"]["ready"] is True
    assert done["quiescence"]["running"] == []


def test_quiescence_state_tracks_only_same_adir():
    class Proc:
        def __init__(self, rc):
            self.rc = rc

        def poll(self):
            return self.rc

    registry = {
        1: {"stage": "httpx", "adir": Path("/tmp/a"), "proc": Proc(None)},
        2: {"stage": "subfinder", "adir": Path("/tmp/a"), "proc": Proc(0)},
        3: {"stage": "nuclei", "adir": Path("/tmp/b"), "proc": Proc(None)},
    }
    state = quiescence_state(Path("/tmp/a"), registry)
    assert state["ready"] is False
    assert state["running"] == ["httpx#1"]
    assert state["exited"] == ["subfinder#2"]


# -- 5. import sanitization --------------------------------------------------


def test_import_findings_and_sarif_scrub_secrets_and_html(mcp):
    key = "sk-" + "A1b2C3d4E5f6G7h8"
    payload = [
        {
            "title": f"leaked key {key} in response",
            "severity": "high",
            "description": "<script>alert(1)</script> body",
        }
    ]
    res = _j(mcp.bounty_import_findings(json.dumps(payload), source="nuclei"))
    assert res["count"] == 1
    item = res["accepted"][0]
    assert key not in item["title"] and "[REDACTED_SECRET]" in item["title"]
    assert "<script>" not in item["description"]
    assert "&lt;script&gt;" in item["description"]

    doc = {
        "version": "2.1.0",
        "runs": [
            {
                "tool": {"driver": {"name": "scanner"}},
                "results": [
                    {
                        "ruleId": "CWE-79",
                        "level": "error",
                        "message": {"text": f"token leaked: {key}"},
                        "locations": [
                            {
                                "physicalLocation": {
                                    "artifactLocation": {"uri": "file:///src/a.py"},
                                    "region": {"startLine": 1},
                                }
                            }
                        ],
                    }
                ],
            }
        ],
    }
    sarif = _j(mcp.bounty_import_sarif(json.dumps(doc)))
    assert sarif["count"] == 1
    msg = sarif["findings"][0]["message"]
    assert key not in msg and "[REDACTED_SECRET]" in msg


# -- 6. budget cost model + key policy ---------------------------------------


def test_budget_cost_model_and_key_policy(mcp):
    b0 = _j(mcp.bounty_budget("t.example", "breaker", turns=1))
    assert b0["cost_model"]["basis"] == "seeded"

    b1 = _j(
        mcp.bounty_budget(
            "t.example",
            "breaker",
            tokens=2000,
            turns=1,
            progress=True,
            max_budget=10.0,
            mcp_servers="fetch,github",
        )
    )
    assert b1["cost_model"]["basis"] == "observed"
    assert b1["cost_model"]["campaign_tokens"] == 2000
    spec = b1["key_policy"]["spec"]
    assert spec["max_budget"] == 10.0
    assert spec["object_permission"]["mcp_servers"] == ["fetch", "github"]

    # tiny spend is not a credible observation
    b2 = _j(mcp.bounty_budget("t.example", "breaker", tokens=10, turns=1))
    assert b2["cost_model"]["observations"] == 1
    assert b2["cost_model"]["campaign_tokens"] == 2000


# -- 7. report gate egress + prompt guards -----------------------------------


def test_report_gate_egress_scan_and_prompt_guards(mcp, monkeypatch, tmp_path):
    monkeypatch.setattr(
        bm,
        "report_gate_core",
        lambda *a, **k: json.dumps(
            {
                "ok": True,
                "exit_code": 0,
                "overall": "PASS",
                "blocking": [],
                "gates": {},
            }
        ),
    )
    clean = tmp_path / "report.md"
    clean.write_text("# Report\nSQLi in /login.\n", encoding="utf-8")
    ok = _j(mcp.bounty_report_gate(str(clean)))
    assert ok["ok"] is True
    assert ok["egress"]["secrets"] == []
    assert "location of a crash" in ok["prompt_guards"]["attribution"]
    assert "deny or allow lists" in ok["prompt_guards"]["anti_patch_hack"]

    key = "sk-" + "Z9y8X7w6V5u4T3s2"
    dirty = tmp_path / "dirty.md"
    dirty.write_text(
        f"# Report\nleaked {key}\n<script>alert(1)</script>\n", encoding="utf-8"
    )
    bad = _j(mcp.bounty_report_gate(str(dirty)))
    assert bad["ok"] is False
    assert "egress_secret" in bad["blocking"]
    assert "prefix_key" in bad["egress"]["secrets"]
    assert bad["egress"]["raw_html"] is True


# -- 8. fan-out guard actions ------------------------------------------------


def test_fanout_guard_actions(mcp, tmp_path):
    calls = json.dumps([{"tool": "read"}])
    ok = _j(
        mcp.bounty_fanout_guard(
            "selftest",
            tool_calls=calls,
            output="nothing",
            canary="CANARY-1",
            allowed_tools="read",
        )
    )
    assert ok["ok"] is True

    bad = _j(
        mcp.bounty_fanout_guard(
            "selftest",
            tool_calls=json.dumps([{"tool": "bash"}]),
            output="leaked CANARY-1",
            canary="CANARY-1",
            allowed_tools="read",
            forbidden_tools="bash",
        )
    )
    assert bad["ok"] is False
    assert bad["code"] == 5
    assert len(bad["violations"]) >= 2

    appr = _j(mcp.bounty_fanout_guard("approval", names="a,b", model="m"))
    assert appr["ok"] is False and appr["code"] == 4
    appr_ok = _j(mcp.bounty_fanout_guard("approval", names="a,b", approved=True))
    assert appr_ok["ok"] is True

    replies = tmp_path / "replies"
    replies.mkdir()
    (replies / "a.txt").write_text("done", encoding="utf-8")
    pend = _j(
        mcp.bounty_fanout_guard(
            "pending", names="a,b", replies_dir=str(replies)
        )
    )
    assert pend["ok"] is True and pend["pending"] == ["b"]

    outside = _j(
        mcp.bounty_fanout_guard(
            "pending", names="a", replies_dir=str(tmp_path.parent / "outside")
        )
    )
    assert outside["ok"] is False

    audit = _j(
        mcp.bounty_fanout_guard(
            "audit",
            tool_calls=json.dumps([{"tool": "read"}, {"tool": "write"}]),
            allowed_tools="read",
        )
    )
    assert audit["ok"] is True and audit["count"] == 1 and audit["clean"] is False

    kill = _j(mcp.bounty_fanout_guard("kill", pid=999999))
    assert kill["ok"] is False
    assert "not an active recon run" in kill["error"]
