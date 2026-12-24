"""Hardening tests for the bounty workflow (P0/P1/P2 rollout, 2026-12-20).

Covers:
- scope fail-closed on ALL recon stages + explicit allow_unfiltered override;
- katana/js -fs field scope + post-filter of subfinder/katana artifacts;
- machine-readable policy profile (set/get/register, argv injection, refusals);
- takeover DNS: transient errors -> UNKNOWN_DNS_ERROR, multi-resolver confirmation;
- recon lifecycle: duplicate-run conflict, cancel, watchdog timeout, stale rows;
- evidence manifest (sha256) + finding_gate evidence_integrity;
- dedupe hardening (program prioritization, auto keywords, errors block clear);
- report_check G1 CWE dual-DB, G4/G5b artifacts, G7 incremental capability, G8 policy;
- bounty_preflight verdicts; bounty_program_watch save/diff/status + recon warning;
- tool_health version probe; SQLite PRAGMA setup; tool-group env toggle;
- bounty_outcome_sync / bounty_pending_watch script wrappers.
"""
from __future__ import annotations
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
import pytest
ROOT = Path(__file__).resolve().parents[1]
_MCP_DIR = str(ROOT / "deepcode_security" / "mcp_servers")
if _MCP_DIR not in sys.path:
    sys.path.insert(0, _MCP_DIR)
from deepcode_security.mcp_servers import bounty_mcp as bm
from deepcode_security.mcp_servers import bounty_plus as bp
from deepcode_security.mcp_servers import bounty_takeover as bt
def _j(raw: str) -> dict:
    return json.loads(raw)
@pytest.fixture()
def mcp(tmp_path, monkeypatch):
    monkeypatch.setattr(bm, "ROOT", tmp_path)
    monkeypatch.setattr(bm, "DB_PATH", tmp_path / "ledger.db")
    bm._RUNNING.clear()
    yield bm
    for meta in list(bm._RUNNING.values()):
        meta["finished"] = True
        try:
            meta["proc"].kill()
        except Exception:
            pass
    bm._RUNNING.clear()
def _register(mcp, program: str = "demo", policy_profile: str = "") -> dict:
    res = _j(mcp.bounty_register_program(program, policy_profile=policy_profile))
    assert res["ok"], res
    return res
def _setup_target(
    mcp,
    domain: str = "example.com",
    program: str = "demo",
    scope_text: str = "in scope: *.example.com\nexcluded from scope: out.example.com\n",
    audited: bool = True,
    policy_profile: str = "",
) -> str:
    _register(mcp, program, policy_profile)
    res = _j(
        mcp.bounty_register_target(
            program,
            domain,
            authorized=True,
            authorization_ack=True,
            scope_text=scope_text,
        )
    )
    assert res["ok"], res
    if audited:
        with sqlite3.connect(bm.DB_PATH) as conn:
            conn.execute(
                "UPDATE targets SET scope_audited_at = '2026-01-01T00:00:00Z' WHERE domain = ?",
                (domain,),
            )
            conn.commit()
    return domain
class FakeProc:
    pid = 987654

    def __init__(self, rc=None):
        self.rc = rc
        self.killed = False
        self.stdin = self
        self.stdin_data = ""

    def write(self, data):
        self.stdin_data += data

    def close(self):
        pass

    def poll(self):
        return self.rc

    def kill(self):
        self.killed = True
        self.rc = -9

    def wait(self, timeout=None):
        return self.rc
def _patch_popen(monkeypatch, captured: list, proc: FakeProc):
    def fake_popen(cmd, **kw):
        captured.append({"cmd": [str(c) for c in cmd], "kw": kw})
        return proc

    monkeypatch.setattr(bm, "_find_tool", lambda stage: Path(sys.executable))
    monkeypatch.setattr(bm.subprocess, "Popen", fake_popen)
def _seed_audited(mcp):
    _setup_target(mcp)
def _fake_dns(answers):
    def q(name, rdtype, nameservers=None):
        side = "sys" if nameservers is None else nameservers[0]
        return answers.get((side, name, rdtype), ("nodata", []))

    return q
def _pass_all_lenses(mcp, fid: int):
    assert _j(
        mcp.bounty_verify_finding(
            fid, "repro", "pass", "reproduced", level="service"
        )
    )["ok"]
    assert _j(mcp.bounty_verify_finding(fid, "impact", "pass", "impact clear"))["ok"]
    assert _j(mcp.bounty_verify_finding(fid, "dedupe", "pass", "checked"))["ok"]
    dedupe = _j(mcp.bounty_dedupe_check(fid, verdict="clear", note="distinct from public reports"))
    assert dedupe["ok"], dedupe
def _run_report_check(tmp_path: Path, text: str, *extra: str) -> dict:
    tmp_path.mkdir(parents=True, exist_ok=True)
    report = tmp_path / "report.md"
    report.write_text(text, encoding="utf-8")
    env = {
        **os.environ,
        "PYTHONIOENCODING": "utf-8",
        "PYTHONPATH": str(ROOT),
    }
    proc = subprocess.run(
        [
            sys.executable,
            str(ROOT / "bounty" / "report_check.py"),
            str(report),
            "--json",
            *extra,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=str(ROOT),
        env=env,
        check=False,
        timeout=120,
        stdin=subprocess.DEVNULL,
    )
    assert proc.stdout.strip(), proc.stderr[-1000:]
    return json.loads(proc.stdout)
_BASE_REPORT = """# Issue CWE-89 in search
Severity: high
Control: baseline response returns generic error.
Attack: payload ' causes SQL error crash.
Victim impact: unauthorized access to session data (IDOR-like).
Testing notes: scope example.com; User-Agent: TestBot/1.0; header X-Test-Header: 1.
![proof](proof.png)
"""


def test_h1_submit_requires_dedupe_clear(mcp, monkeypatch):
    _setup_target(mcp, program="demo")
    f = _j(
        mcp.bounty_record_finding(
            "example.com", "Reflected XSS", severity="high", vuln_type="CWE-79"
        )
    )
    fid = int(f["finding_id"])
    monkeypatch.setattr(
        bm,
        "dedupe_search",
        lambda keywords, limit=8, program="": {
            "hits": 0,
            "h1": [],
            "bugcrowd": [],
            "errors": [],
            "sources": {},
        },
    )
    blocked = _j(mcp.bounty_submit_record(fid, platform="hackerone", report_id="123456"))
    assert blocked["ok"] is False
    assert "dedupe" in blocked["error"]
    assert _j(mcp.bounty_dedupe_check(fid, verdict="clear", note="distinct"))["ok"]
    ok = _j(mcp.bounty_submit_record(fid, platform="hackerone", report_id="123456"))
    assert ok["ok"] is True and ok["created"] is True


# ───────────────────────── P1-3 report_check G1/G4/G5b/G7/G8 ─────────────────────────


def _run_report_check(tmp_path: Path, text: str, *extra: str) -> dict:
    tmp_path.mkdir(parents=True, exist_ok=True)
    report = tmp_path / "report.md"
    report.write_text(text, encoding="utf-8")
    env = {
        **os.environ,
        "PYTHONIOENCODING": "utf-8",
        "PYTHONPATH": str(ROOT),
    }
    proc = subprocess.run(
        [
            sys.executable,
            str(ROOT / "bounty" / "report_check.py"),
            str(report),
            "--json",
            *extra,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=str(ROOT),
        env=env,
        check=False,
        timeout=120,
        stdin=subprocess.DEVNULL,
    )
    assert proc.stdout.strip(), proc.stderr[-1000:]
    return json.loads(proc.stdout)


_BASE_REPORT = """# Issue CWE-89 in search
Severity: high
Control: baseline response returns generic error.
Attack: payload ' causes SQL error crash.
Victim impact: unauthorized access to session data (IDOR-like).
Testing notes: scope example.com; User-Agent: TestBot/1.0; header X-Test-Header: 1.
![proof](proof.png)
"""


def test_report_check_g1_cwe_dual_db_and_g7_g8(tmp_path):
    data = _run_report_check(tmp_path, _BASE_REPORT, "--sim-ack", "--known-issues-ack")
    g1 = data["gates"]["G1_payability"]
    joined = " ".join(g1.get("evidence", []))
    assert "CWE-89 -> injection" in joined
    assert "h1 " in joined and "bugcrowd " in joined
    assert g1["status"] in ("PASS", "WARN", "FAIL")
    assert data["gates"]["G3_evidence"]["status"] == "PASS"
    assert data["gates"]["G7_incremental_capability"]["status"] == "PASS"
    assert data["gates"]["G8_policy_compliance"]["status"] == "PASS"

    # G7: low/info info-disclosure without incremental capability -> FAIL; with proof -> PASS
    weak = "# Low severity: public API key in JS bundle\nControl baseline, attack payload, unauthorized reading of public config values.\n"
    d_weak = _run_report_check(tmp_path / "w", weak, "--sim-ack", "--known-issues-ack")
    assert d_weak["gates"]["G7_incremental_capability"]["status"] == "FAIL"
    strong = (
        "# Low severity: public API key in JS bundle\n"
        "Control baseline. Attack payload. Beyond what is public, unauthenticated access lets "
        "the attacker read PII of other tenants (incremental capability).\n"
    )
    d_strong = _run_report_check(tmp_path / "s", strong, "--sim-ack", "--known-issues-ack")
    assert d_strong["gates"]["G7_incremental_capability"]["status"] == "PASS"

    # G8: policy profile header/UA checks
    profile = json.dumps(
        {"required_headers": {"X-Test-Header": "1"}, "user_agent": "TestBot/1.0"}
    )
    d_ok = _run_report_check(
        tmp_path / "ok",
        _BASE_REPORT,
        "--sim-ack",
        "--known-issues-ack",
        "--policy-profile",
        profile,
    )
    assert d_ok["gates"]["G8_policy_compliance"]["status"] == "PASS"
    d_missing = _run_report_check(
        tmp_path / "miss",
        "# Issue CWE-79\nControl attack unauthorized.\n",
        "--sim-ack",
        "--known-issues-ack",
        "--policy-profile",
        json.dumps({"required_headers": {"X-Required-Header": "1"}}),
    )
    assert d_missing["gates"]["G8_policy_compliance"]["status"] == "FAIL"
    assert "X-Required-Header" in d_missing["gates"]["G8_policy_compliance"]["detail"]

    # G4 / G5b artifacts: missing -> FAIL, present -> PASS with sha256
    d_bad_art = _run_report_check(
        tmp_path / "art1",
        _BASE_REPORT,
        "--sim-ack",
        "--known-issues-ack",
        "--sim-artifact",
        str(tmp_path / "nope.png"),
    )
    assert d_bad_art["gates"]["G4_na_simulation"]["status"] == "FAIL"
    art = tmp_path / "sim.txt"
    art.write_text("NA simulation done\n", encoding="utf-8")
    d_art = _run_report_check(
        tmp_path / "art2",
        _BASE_REPORT,
        "--sim-ack",
        "--known-issues-ack",
        "--sim-artifact",
        str(art),
        "--known-issues-artifact",
        str(art),
    )
    assert d_art["gates"]["G4_na_simulation"]["status"] == "PASS"
    assert "sha256=" in " ".join(d_art["gates"]["G4_na_simulation"]["evidence"])
    assert d_art["gates"]["G5_known_issues"]["status"] == "PASS"
    assert "sha256=" in " ".join(d_art["gates"]["G5_known_issues"]["evidence"])


# ───────────────────────── P1-4 preflight ─────────────────────────


def test_preflight_verdicts(mcp):
    _setup_target(mcp)
    empty = _j(mcp.bounty_preflight("example.com"))
    assert empty["ok"] is True
    assert empty["preflight"]["verdict"] == "WATCH"
    assert any("incomplete" in c for c in empty["preflight"]["cautions"])

    skip = _j(
        mcp.bounty_preflight(
            "example.com",
            signup_self_serve="false",
            sandbox_credentials="false",
            sandbox_in_scope="false",
            security_logic_readable="true",
            vpn_required="false",
        )
    )
    assert skip["preflight"]["verdict"] == "SKIP"
    assert skip["preflight"]["blockers"]

    watch = _j(
        mcp.bounty_preflight(
            "example.com",
            signup_self_serve="true",
            sandbox_credentials="true",
            sandbox_in_scope="true",
            security_logic_readable="true",
            vpn_required="true",
        )
    )
    assert watch["preflight"]["verdict"] == "WATCH"
    assert any("VPN" in c for c in watch["preflight"]["cautions"])
    assert any("signup" in c.lower() for c in watch["preflight"]["cautions"])

    go = _j(
        mcp.bounty_preflight(
            "example.com",
            signup_self_serve="false",
            sandbox_credentials="true",
            sandbox_in_scope="true",
            security_logic_readable="true",
            vpn_required="false",
        )
    )
    assert go["preflight"]["verdict"] == "GO", go

    ledger = _j(mcp.bounty_ledger_list(program="demo", include_runs=False))
    pre = ledger["targets"][0]["preflight"]
    assert json.loads(pre)["verdict"] == "GO"


# ───────────────────────── P1-5 program watch ─────────────────────────


def test_program_watch_save_diff_status_and_recon_warning(mcp, monkeypatch):
    _setup_target(mcp)
    s1 = _j(
        mcp.bounty_program_watch(
            action="save", program="demo", kind="policy", content="in scope: a.example.com\n"
        )
    )
    assert s1["ok"] is True and s1["changed"] is True
    s2 = _j(
        mcp.bounty_program_watch(
            action="save", program="demo", kind="policy", content="in scope: a.example.com\n"
        )
    )
    assert s2["changed"] is False
    s3 = _j(
        mcp.bounty_program_watch(
            action="save",
            program="demo",
            kind="policy",
            content="in scope: a.example.com\nin scope: b.example.com\n",
        )
    )
    assert s3["changed"] is True
    diff = _j(mcp.bounty_program_watch(action="diff", program="demo", kind="policy"))
    assert diff["ok"] is True
    assert diff["changed"] is True
    assert "in scope: b.example.com" in diff["added"]
    assert diff["removed"] == []
    assert "b.example.com" in diff["added_domains"]
    listed = _j(mcp.bounty_program_watch(action="list", program="demo"))
    assert listed["count"] == 3
    status = _j(mcp.bounty_program_watch(action="status", program="demo"))
    assert status["stale"] is False
    assert status["kinds"][0]["kind"] == "policy"

    # stale policy snapshot -> recon emits non-blocking warning
    with sqlite3.connect(bm.DB_PATH) as conn:
        conn.execute(
            "UPDATE program_watch_snapshots SET created_at='2020-01-01T00:00:00Z'"
        )
        conn.commit()
    stale_status = _j(mcp.bounty_program_watch(action="status", program="demo"))
    assert stale_status["stale"] is True
    assert "days old" in stale_status["reason"]

    adir = Path(bm.ROOT) / "artifacts" / "example.com"
    adir.mkdir(parents=True, exist_ok=True)
    captured: list = []
    proc = FakeProc(rc=None)
    _patch_popen(monkeypatch, captured, proc)
    started = _j(mcp.bounty_recon_run("example.com", stage="subfinder", timeout_s=60))
    assert started["ok"] is True, started
    assert started["program_watch_warning"]["stale"] is True
    proc.rc = 0
    assert _j(mcp.bounty_recon_status(started["run_id"]))["status"] == "ok"

    unknown = _j(mcp.bounty_program_watch(action="status", program="nope"))
    assert unknown["stale"] is True


# ───────────────────────── P2-10 tool health / P2-11 sqlite ─────────────────────────


def test_tool_health_version_probe(mcp, monkeypatch):
    monkeypatch.setattr(bm, "_find_tool", lambda stage: Path(sys.executable))
    res = _j(mcp.bounty_tool_health())
    entry = res["tools"]["subfinder"]
    assert entry["alive"] is True
    assert entry["version_ok"] is True
    assert "python" in entry["version"].lower()

    class FakeRun:
        returncode = 1
        stdout = ""
        stderr = ""

    monkeypatch.setattr(bm.subprocess, "run", lambda *a, **k: FakeRun())
    res2 = _j(mcp.bounty_tool_health())
    entry2 = res2["tools"]["subfinder"]
    assert entry2["alive"] is True
    assert entry2["version_ok"] is False
    assert "version probe failed" in entry2["hint"]


def test_sqlite_pragmas(mcp):
    with bm._db() as conn:
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 30000
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1


# ───────────────────────── P2-12 tool group toggle ─────────────────────────


def test_tool_group_toggle_env():
    script = (
        'import sys, json; sys.path.insert(0, r"__MCP__"); '
        "from deepcode_security.mcp_servers import bounty_mcp as b; print(json.dumps(list(b.ENABLED_TOOL_GROUPS)))"
    ).replace("__MCP__", _MCP_DIR)
    env = {
        **os.environ,
        "BOUNTY_ROOT": str(Path(os.environ.get("TEMP", ".")) / "bounty_toggle_test"),
        "BOUNTY_DISABLE_TOOL_GROUPS": "aux,r3,r4,r5,r6,r7",
        "PYTHONIOENCODING": "utf-8",
    }
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        cwd=str(ROOT),
        check=False,
        timeout=120,
        stdin=subprocess.DEVNULL,
    )
    assert proc.returncode == 0, proc.stderr[-1500:]
    last = [ln for ln in proc.stdout.splitlines() if ln.strip()][-1]
    assert json.loads(last) == []


# ───────────────────────── P2-13 outcome sync / pending watch ─────────────────────────


def test_outcome_sync_and_pending_watch_wrappers(mcp, monkeypatch):
    calls: list = []

    def fake_run(name, args, timeout=120):
        calls.append((name, list(args), timeout))
        if name.endswith("h1_outcome_sync.py"):
            return 0, json.dumps({"ok": True, "dry_run": "--dry-run" in args}), ""
        return 0, "4325636 [x] state=triaged\nREADY: DoD triaged\n", ""

    monkeypatch.setattr(bm, "_run_script", fake_run)
    res = _j(mcp.bounty_outcome_sync(dry_run=True, report_id="4325636", timeout=20))
    assert res["ok"] is True
    assert res["dry_run"] is True
    assert calls[-1][0] == "tools/h1_outcome_sync.py"
    assert "--dry-run" in calls[-1][1] and "--json" in calls[-1][1]
    assert calls[-1][1][calls[-1][1].index("--report-id") + 1] == "4325636"
    assert calls[-1][2] == 20
    assert _j(json.dumps(bm._meta_get("outcome_sync_last")))["ok"] is True

    bad = _j(mcp.bounty_outcome_sync(report_id="not-a-number"))
    assert bad["ok"] is False
    assert "numeric" in bad["error"]

    watch = _j(mcp.bounty_pending_watch(timeout=15))
    assert watch["ok"] is True
    assert watch["ready"] is True
    assert calls[-1][0] == "tools/h1_watch_pending.py"
    assert _j(json.dumps(bm._meta_get("pending_watch_last")))["ready"] is True

    def failing(name, args, timeout=120):
        return 1, "", "boom"

    monkeypatch.setattr(bm, "_run_script", failing)
    fail_res = _j(mcp.bounty_outcome_sync(dry_run=False))
    assert fail_res["ok"] is False
    assert fail_res["rc"] == 1


def test_finding_gate_merges_reportability_blockers_into_blocking(mcp):
    _setup_target(mcp)
    rec = _j(
        mcp.bounty_record_finding(
            "example.com", "SQLi login", severity="high", evidence="proof"
        )
    )
    fid = int(rec["finding_id"])
    assert _j(mcp.bounty_verify_finding(fid, "repro", "pass", "ok"))["ok"]
    assert _j(mcp.bounty_verify_finding(fid, "impact", "pass", "ok"))["ok"]
    assert _j(mcp.bounty_verify_finding(fid, "dedupe", "pass", "ok"))["ok"]
    assert _j(mcp.bounty_dedupe_check(fid, verdict="clear", note="distinct"))["ok"]

    # No authoritative Tier-3 level yet: reportability blocks and the finding
    # gate must surface the same reason instead of reporting ok=True.
    gate = _j(mcp.bounty_finding_gate(fid))
    assert gate["reportability"]["reportable"] is False
    assert "verification_level" in gate["reportability"]["blocked_by"]
    assert "verification_level" in gate["blocking"]
    assert gate["ok"] is False

    # Tier 3 / service level clears the reportability blocker.
    assert _j(mcp.bounty_verify_finding(fid, "repro", "pass", "ok", level="service"))["ok"]
    gate2 = _j(mcp.bounty_finding_gate(fid))
    assert gate2["reportability"]["blocked_by"] == []
    assert gate2["blocking"] == []
    assert gate2["ok"] is True


def test_finding_gate_surfaces_stale_snapshot_blocker(mcp):
    _setup_target(mcp)
    rec = _j(
        mcp.bounty_record_finding(
            "example.com",
            "SQLi login",
            severity="high",
            evidence="proof",
            snapshot_id="old-snap",
        )
    )
    fid = int(rec["finding_id"])
    assert _j(mcp.bounty_verify_finding(fid, "repro", "pass", "ok", level="service"))["ok"]
    assert _j(mcp.bounty_verify_finding(fid, "impact", "pass", "ok"))["ok"]
    assert _j(mcp.bounty_verify_finding(fid, "dedupe", "pass", "ok"))["ok"]
    assert _j(mcp.bounty_dedupe_check(fid, verdict="clear", note="distinct"))["ok"]
    gate = _j(mcp.bounty_finding_gate(fid, current_snapshot="new-snap"))
    assert "snapshot_current" in gate["blocking"]
    assert gate["ok"] is False


def test_report_gate_forwards_sim_and_known_issue_artifacts(mcp, monkeypatch):
    captured: list[str] = []

    def fake_run_script(name, args, timeout=120):
        captured.extend(args)
        return 0, json.dumps({"overall": "PASS", "gates": {}, "blocking": []}), ""

    monkeypatch.setattr(bm, "_run_script", fake_run_script)
    report = Path(bm.ROOT) / "report.md"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text("# Report\nSQLi\n", encoding="utf-8")
    res = _j(
        mcp.bounty_report_gate(
            str(report),
            sim_ack=True,
            known_issues_ack=True,
            sim_artifact="C:/tmp/sim.txt",
            known_issues_artifact="C:/tmp/known.txt",
        )
    )
    assert res["ok"] is True
    assert "--sim-artifact" in captured
    assert captured[captured.index("--sim-artifact") + 1] == "C:/tmp/sim.txt"
    assert "--known-issues-artifact" in captured
    assert captured[captured.index("--known-issues-artifact") + 1] == "C:/tmp/known.txt"
