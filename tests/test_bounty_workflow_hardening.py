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


# ───────────────────────── P0-1 scope fail-closed / post-filter ─────────────────────────


def test_scope_fail_closed_for_all_stages(mcp, monkeypatch):
    _setup_target(mcp, scope_text="")
    captured: list = []
    proc = FakeProc(rc=None)
    _patch_popen(monkeypatch, captured, proc)
    for stage in ("subfinder", "gau", "naabu"):
        res = _j(mcp.bounty_recon_run("example.com", stage=stage, timeout_s=60))
        assert res["ok"] is False, (stage, res)
        assert "fail-closed" in res["error"]
        assert res["scope_filter"]["status"] == "refused"
    assert captured == []

    # explicit override runs, and records that it was unfiltered
    res = _j(
        mcp.bounty_recon_run(
            "example.com", stage="subfinder", timeout_s=60, allow_unfiltered=True
        )
    )
    assert res["ok"] is True, res
    assert res["scope_filter"]["status"] == "skipped_unfiltered_override"
    assert res["scope_filter"]["allow_unfiltered"] is True
    proc.rc = 0
    done = _j(mcp.bounty_recon_status(res["run_id"]))
    assert done["status"] == "ok"


def test_scope_input_filter_requires_text_for_downstream(mcp, monkeypatch):
    _setup_target(mcp, scope_text="")
    adir = Path(bm.ROOT) / "artifacts" / "example.com"
    adir.mkdir(parents=True, exist_ok=True)
    (adir / "subs.txt").write_text("example.com\n", encoding="utf-8")
    captured: list = []
    _patch_popen(monkeypatch, captured, FakeProc(rc=None))
    res = _j(mcp.bounty_recon_run("example.com", stage="httpx", timeout_s=60))
    assert res["ok"] is False
    assert "fail-closed" in res["error"]
    assert res["scope_filter"]["status"] == "refused"
    assert captured == []

    res2 = _j(
        mcp.bounty_recon_run(
            "example.com", stage="httpx", timeout_s=60, allow_unfiltered=True
        )
    )
    assert res2["ok"] is True
    assert res2["scope_filter"]["status"] == "skipped_unfiltered_override"


def test_katana_field_scope_and_post_filter(mcp, monkeypatch):
    _setup_target(mcp)
    adir = Path(bm.ROOT) / "artifacts" / "example.com"
    adir.mkdir(parents=True, exist_ok=True)
    (adir / "live.txt").write_text(
        "https://example.com/\nhttps://out.example.com/\nhttps://unknown.org/\n",
        encoding="utf-8",
    )
    captured: list = []
    proc = FakeProc(rc=None)
    _patch_popen(monkeypatch, captured, proc)
    started = _j(mcp.bounty_recon_run("example.com", stage="katana", timeout_s=60))
    assert started["ok"] is True, started
    assert started["field_scope"].startswith("regex:^")
    cmd = captured[-1]["cmd"]
    assert "-fs" in cmd
    assert cmd[cmd.index("-fs") + 1] == started["field_scope"]
    assert "-rl" not in cmd  # no policy rate configured
    # scoped input only kept IN urls
    scoped = (adir / "live_scoped.txt").read_text(encoding="utf-8").splitlines()
    assert scoped == ["https://example.com/"]

    # tool emits in-scope + out-of-scope URLs; post-filter drops OUT/UNKNOWN
    (adir / "urls.txt").write_text(
        "https://example.com/a\nhttps://out.example.com/b\nhttps://unknown.org/c\n",
        encoding="utf-8",
    )
    proc.rc = 0
    done = _j(mcp.bounty_recon_status(started["run_id"]))
    assert done["status"] == "ok"
    post = done["post_filter"]
    assert post["status"] == "filtered"
    assert post["input"] == 3 and post["kept"] == 1 and post["dropped"] == 2
    assert (adir / "urls.txt").read_text(encoding="utf-8").strip() == "https://example.com/a"
    assert (adir / "urls.raw.txt").is_file()
    assert (adir / "urls.dropped.json").is_file()
    assert done["count"] == 1


def test_subfinder_post_filter(mcp, monkeypatch):
    _setup_target(mcp)
    adir = Path(bm.ROOT) / "artifacts" / "example.com"
    adir.mkdir(parents=True, exist_ok=True)
    captured: list = []
    proc = FakeProc(rc=None)
    _patch_popen(monkeypatch, captured, proc)
    started = _j(mcp.bounty_recon_run("example.com", stage="subfinder", timeout_s=60))
    assert started["ok"] is True, started
    (adir / "subs.txt").write_text(
        "example.com\napi.example.com\nout.example.com\nevil.org\n", encoding="utf-8"
    )
    proc.rc = 0
    done = _j(mcp.bounty_recon_status(started["run_id"]))
    assert done["status"] == "ok"
    assert done["post_filter"]["kept"] == 2 and done["post_filter"]["dropped"] == 2
    assert (adir / "subs.txt").read_text(encoding="utf-8").splitlines() == [
        "example.com",
        "api.example.com",
    ]


# ───────────────────────── P0-2 policy profile ─────────────────────────


def test_policy_profile_validation_and_get_set(mcp):
    bad = _j(mcp.bounty_register_program("bad", policy_profile="{not json"))
    assert bad["ok"] is False
    bad2 = _j(
        mcp.bounty_register_program(
            "bad2", policy_profile=json.dumps({"required_headers": ["x"]})
        )
    )
    assert bad2["ok"] is False
    ok = _j(
        mcp.bounty_register_program(
            "good",
            policy_profile=json.dumps(
                {"max_rate": 5, "unknown_key": 1, "forbidden_stages": ["naabu"]}
            ),
        )
    )
    assert ok["ok"] is True
    assert ok["policy"]["max_rate"] == 5
    assert any("unknown policy key" in w for w in ok["policy_warnings"])

    res = _j(mcp.bounty_policy_set("good", json.dumps({"max_threads": 2})))
    assert res["ok"] is True
    got = _j(mcp.bounty_policy_get("good"))
    assert got["policy"]["max_threads"] == 2
    assert got["policy"]["auto_scan_allowed"] is True
    lst = _j(mcp.bounty_policy_get())
    assert {p["program"] for p in lst["programs"]} == {"good"}


def test_policy_enforced_in_recon_argv_and_blocks(mcp, monkeypatch):
    profile = json.dumps(
        {
            "required_headers": {"X-Bounty-Token": "abc"},
            "user_agent": "BountyBot/1.0",
            "max_rate": 7,
            "max_threads": 3,
            "forbidden_stages": ["naabu"],
        }
    )
    _setup_target(mcp, policy_profile=profile)
    adir = Path(bm.ROOT) / "artifacts" / "example.com"
    adir.mkdir(parents=True, exist_ok=True)
    (adir / "subs.txt").write_text("example.com\n", encoding="utf-8")
    captured: list = []
    proc = FakeProc(rc=None)
    _patch_popen(monkeypatch, captured, proc)

    blocked = _j(mcp.bounty_recon_run("example.com", stage="naabu", timeout_s=60))
    assert blocked["ok"] is False
    assert "forbidden" in blocked["error"]
    assert captured == []

    res = _j(mcp.bounty_recon_run("example.com", stage="httpx", timeout_s=60))
    assert res["ok"] is True, res
    assert res["policy"]["max_rate"] == 7
    cmd = captured[-1]["cmd"]
    assert "-H" in cmd and "X-Bounty-Token: abc" in cmd
    assert "User-Agent: BountyBot/1.0" in cmd
    assert cmd[cmd.index("-rl") + 1] == "7"
    assert cmd[cmd.index("-threads") + 1] == "3"
    assert res["policy_applied"]["headers"] == ["X-Bounty-Token"]
    assert res["policy_applied"]["max_rate"] == 7
    proc.rc = 0
    done = _j(mcp.bounty_recon_status(res["run_id"]))
    assert done["status"] == "ok"
    assert done["policy"]["user_agent"] == "BountyBot/1.0"

    # auto_scan_allowed=false → needs policy_ack; requires_prior_notice → needs policy_ack
    mcp.bounty_policy_set("demo", json.dumps({"auto_scan_allowed": False}))
    denied = _j(mcp.bounty_recon_run("example.com", stage="subfinder", timeout_s=60))
    assert denied["ok"] is False and "auto_scan_allowed" in denied["error"]
    proc2 = FakeProc(rc=None)
    _patch_popen(monkeypatch, captured, proc2)
    acked = _j(
        mcp.bounty_recon_run(
            "example.com", stage="subfinder", timeout_s=60, policy_ack=True
        )
    )
    assert acked["ok"] is True, acked
    proc2.rc = 0
    assert _j(mcp.bounty_recon_status(acked["run_id"]))["status"] == "ok"

    mcp.bounty_policy_set(
        "demo", json.dumps({"requires_prior_notice": True, "auto_scan_allowed": True})
    )
    denied2 = _j(mcp.bounty_recon_run("example.com", stage="subfinder", timeout_s=60))
    assert denied2["ok"] is False and "prior notice" in denied2["error"]


def test_policy_content_runner_args(mcp, monkeypatch):
    profile = json.dumps(
        {
            "required_headers": {"X-Test": "1"},
            "user_agent": "UA/2.0",
            "max_rate": 4,
            "max_threads": 2,
        }
    )
    _setup_target(mcp, policy_profile=profile)
    adir = Path(bm.ROOT) / "artifacts" / "example.com"
    adir.mkdir(parents=True, exist_ok=True)
    (adir / "live.txt").write_text("https://example.com/\n", encoding="utf-8")
    captured: list = []
    proc = FakeProc(rc=None)
    _patch_popen(monkeypatch, captured, proc)
    res = _j(mcp.bounty_recon_run("example.com", stage="content", timeout_s=60))
    assert res["ok"] is True, res
    cmd = captured[-1]["cmd"]
    assert "--header" in cmd and "X-Test: 1" in cmd
    assert "--user-agent" in cmd and "UA/2.0" in cmd
    assert cmd[cmd.index("--rate") + 1] == "4"
    assert cmd[cmd.index("--threads") + 1] == "2"
    proc.rc = 0
    assert _j(mcp.bounty_recon_status(res["run_id"]))["status"] == "ok"


# ───────────────────────── P0-3 takeover DNS robustness ─────────────────────────


def _fake_dns(answers):
    def q(name, rdtype, nameservers=None):
        side = "sys" if nameservers is None else nameservers[0]
        return answers.get((side, name, rdtype), ("nodata", []))

    return q


def test_takeover_transient_dns_is_unknown_not_dangling(monkeypatch):
    monkeypatch.setattr(bt, "_DNS_BACKOFF", 0)

    # System resolver times out for the CNAME, public resolvers time out too.
    timeout_answers = {}
    monkeypatch.setattr(bt, "_dns_query", _fake_dns(timeout_answers))

    def all_timeout(name, rdtype, nameservers=None):
        return ("timeout", [])

    monkeypatch.setattr(bt, "_dns_query", all_timeout)
    res = bt._dns_classify("api.example.com")
    assert res["classification"] == "UNKNOWN_DNS_ERROR"
    assert res["transient_error"] is True

    # CNAME resolves to a takeover suffix, but address lookup is transient -> UNKNOWN.
    def transient_addr(name, rdtype, nameservers=None):
        if rdtype == "CNAME" and name == "api.example.com":
            return ("ok", ["dangling.github.io"])
        if rdtype == "CNAME" and name == "dangling.github.io":
            return ("nodata", [])
        return ("timeout", [])

    monkeypatch.setattr(bt, "_dns_query", transient_addr)
    res2 = bt._dns_classify("api.example.com")
    assert res2["classification"] == "UNKNOWN_DNS_ERROR"
    assert res2["service_target"] == "dangling.github.io"


def test_takeover_confirmed_nxdomain_is_dangling(monkeypatch):
    monkeypatch.setattr(bt, "_DNS_BACKOFF", 0)

    def confirmed(name, rdtype, nameservers=None):
        if rdtype == "CNAME" and name == "api.example.com":
            return ("ok", ["dangling.github.io"])
        if rdtype == "CNAME":
            return ("nodata", [])
        if nameservers is None:
            return ("nxdomain", [])
        return ("nxdomain", [])

    monkeypatch.setattr(bt, "_dns_query", confirmed)
    res = bt._dns_classify("api.example.com")
    assert res["classification"] == "DANGLING_SERVICE"
    assert res["service_target"] == "dangling.github.io"
    assert res["dns_status"]["a"] == "nxdomain"


def test_takeover_unconfirmed_negative_is_unknown(monkeypatch):
    monkeypatch.setattr(bt, "_DNS_BACKOFF", 0)

    def system_nx_public_timeout(name, rdtype, nameservers=None):
        if rdtype == "CNAME" and name == "api.example.com":
            return ("ok", ["dangling.github.io"])
        if rdtype == "CNAME":
            return ("nodata", [])
        if nameservers is None:
            return ("nxdomain", [])
        return ("timeout", [])

    monkeypatch.setattr(bt, "_dns_query", system_nx_public_timeout)
    res = bt._dns_classify("api.example.com")
    assert res["classification"] == "UNKNOWN_DNS_ERROR"


def test_takeover_public_positive_overrides_system_nxdomain(monkeypatch):
    monkeypatch.setattr(bt, "_DNS_BACKOFF", 0)

    def system_nx_public_alive(name, rdtype, nameservers=None):
        if rdtype == "CNAME" and name == "api.example.com":
            return ("ok", ["dangling.github.io"])
        if rdtype == "CNAME":
            return ("nodata", [])
        if nameservers is None:
            return ("nxdomain", [])
        return ("ok", ["203.0.113.10"])

    monkeypatch.setattr(bt, "_dns_query", system_nx_public_alive)
    res = bt._dns_classify("api.example.com")
    assert res["classification"] == "ALIVE"
    assert res["addrs"] == ["203.0.113.10"]


def test_takeover_nxdomain_chain_without_suffix(monkeypatch):
    monkeypatch.setattr(bt, "_DNS_BACKOFF", 0)

    def chain_nx(name, rdtype, nameservers=None):
        if name == "api.example.com" and rdtype == "CNAME":
            return ("ok", ["gone.example.com"])
        if rdtype == "CNAME":
            return ("nodata", [])
        return ("nxdomain", [])

    monkeypatch.setattr(bt, "_dns_query", chain_nx)
    res = bt._dns_classify("api.example.com")
    assert res["classification"] == "DANGLING_NXDOMAIN"
    assert res["cname_chain"] == ["gone.example.com"]


# ───────────────────────── P0-4 recon lifecycle ─────────────────────────


def test_recon_conflict_cancel_and_idempotent_finish(mcp, monkeypatch):
    _setup_target(mcp)
    captured: list = []
    proc = FakeProc(rc=None)
    _patch_popen(monkeypatch, captured, proc)
    started = _j(mcp.bounty_recon_run("example.com", stage="subfinder", timeout_s=60))
    assert started["ok"] is True
    rid = started["run_id"]
    dup = _j(mcp.bounty_recon_run("example.com", stage="subfinder", timeout_s=60))
    assert dup["ok"] is False
    assert dup["existing_run_id"] == rid
    assert "already running" in dup["error"]

    cancelled = _j(mcp.bounty_recon_cancel(rid, reason="test cancel"))
    assert cancelled["ok"] is True
    assert cancelled["status"] == "cancelled"
    assert cancelled["cancel_reason"] == "test cancel"
    assert proc.killed is True
    assert rid not in bm._RUNNING
    again = _j(mcp.bounty_recon_cancel(rid))
    assert again["ok"] is False
    assert "not running" in again["error"]
    status = _j(mcp.bounty_recon_status(rid))
    assert status["finished"] is True
    assert status["status"] == "cancelled"


def test_watchdog_timeout_and_stale_row_reap(mcp, monkeypatch):
    _setup_target(mcp)
    adir = Path(bm.ROOT) / "artifacts" / "example.com"
    adir.mkdir(parents=True, exist_ok=True)
    log_path = adir / "subfinder.log"
    log_path.write_text("", encoding="utf-8")
    with sqlite3.connect(bm.DB_PATH) as conn:
        target_id = conn.execute(
            "SELECT id FROM targets WHERE domain='example.com'"
        ).fetchone()[0]
        cur = conn.execute(
            "INSERT INTO runs (target_id, stage, status, summary, artifact, started_at, finished_at) "
            "VALUES (?,?,?, '', '', '2026-01-01T00:00:00Z', '')",
            (target_id, "subfinder", "running"),
        )
        run_id = int(cur.lastrowid)
        conn.commit()
    proc = FakeProc(rc=None)
    meta = {
        "proc": proc,
        "t0": time.monotonic() - 100,
        "timeout": 30,
        "tool": Path(sys.executable),
        "stage": "subfinder",
        "adir": adir,
        "log": log_path,
        "finished": False,
    }
    bm._RUNNING[run_id] = meta
    assert bm._watchdog_tick(run_id, meta) is True
    assert proc.killed is True
    assert meta["finished"] is True
    assert meta["timed_out_by"] == "watchdog"
    first = meta["result"]
    second = bm._finish_run(run_id, meta, "timeout")
    assert second == first
    with sqlite3.connect(bm.DB_PATH) as conn:
        row = conn.execute(
            "SELECT status, finished_at, summary FROM runs WHERE id = ?", (run_id,)
        ).fetchone()
    assert row[0] == "timeout"
    assert row[1]
    assert json.loads(row[2])["timed_out_by"] == "watchdog"

    # A stale 'running' row not tracked by _RUNNING is reaped on next run start.
    with sqlite3.connect(bm.DB_PATH) as conn:
        cur = conn.execute(
            "INSERT INTO runs (target_id, stage, status, summary, artifact, started_at, finished_at) "
            "VALUES (?,?,?, '', '', '2026-01-01T00:00:00Z', '')",
            (target_id, "subfinder", "running"),
        )
        stale_id = int(cur.lastrowid)
        conn.commit()
    captured: list = []
    proc2 = FakeProc(rc=None)
    _patch_popen(monkeypatch, captured, proc2)
    res = _j(mcp.bounty_recon_run("example.com", stage="subfinder", timeout_s=60))
    assert res["ok"] is True, res
    with sqlite3.connect(bm.DB_PATH) as conn:
        stale_row = conn.execute(
            "SELECT status, finished_at FROM runs WHERE id = ?", (stale_id,)
        ).fetchone()
    assert stale_row[0] == "stale" and stale_row[1]
    proc2.rc = 0
    assert _j(mcp.bounty_recon_status(res["run_id"]))["status"] == "ok"


# ───────────────────────── P1-1 evidence manifest ─────────────────────────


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


def test_record_finding_requires_new_status(mcp):
    _setup_target(mcp)
    rejected = _j(
        mcp.bounty_record_finding(
            "example.com", "forged status", severity="high", status="verified"
        )
    )
    assert rejected["ok"] is False
    assert "must start at status 'new'" in rejected["error"]
    ok = _j(
        mcp.bounty_record_finding(
            "example.com", "normal finding", severity="high", status="new"
        )
    )
    assert ok["ok"] is True and ok["status"] == "new"


def test_takeover_worker_cancel_event_stops_scan(tmp_path, monkeypatch):
    import threading

    called: list[str] = []
    monkeypatch.setattr(
        bt, "_ct_enum", lambda domain: called.append(domain) or ["example.com"]
    )
    db_path = tmp_path / "ledger.db"
    with sqlite3.connect(db_path) as con:
        con.execute(
            "CREATE TABLE runs (id INTEGER PRIMARY KEY, status TEXT, summary TEXT, finished_at TEXT)"
        )
        con.execute(
            "INSERT INTO runs(id, status, summary, finished_at) VALUES (1,'running','','')"
        )
        con.commit()

    def db_factory():
        return sqlite3.connect(db_path)

    cancel = threading.Event()
    cancel.set()
    bt.takeover_worker(
        1, "example.com", tmp_path, db_factory, lambda: "2026-12-23T00:00:00Z", cancel
    )
    with sqlite3.connect(db_path) as con:
        status, raw_summary, finished = con.execute(
            "SELECT status, summary, finished_at FROM runs WHERE id=1"
        ).fetchone()
    summary = json.loads(raw_summary)
    assert called == []
    assert status == "timeout" and finished
    assert summary["status"] == "timeout" and summary["cancelled"] is True
    assert summary["cancelled_at"] == "start"


def test_takeover_status_timeout_sets_cancel_event(mcp, monkeypatch):
    import threading

    _setup_target(mcp)
    started = threading.Event()
    release = threading.Event()

    def fake_worker(scan_id, domain, adir, db_factory, now_fn, cancel_event=None):
        started.set()
        release.wait(3)
        with db_factory() as conn:
            conn.execute(
                "UPDATE runs SET status=?, summary=?, finished_at=? WHERE id=?",
                (
                    "timeout",
                    json.dumps({"stage": "takeover_passive", "status": "timeout"}),
                    now_fn(),
                    scan_id,
                ),
            )
        bt._TAKEOVER_RUNNING.pop(scan_id, None)

    monkeypatch.setattr(bm, "takeover_worker", fake_worker)
    result = _j(mcp.bounty_takeover_scan("example.com", timeout_s=1))
    assert result["ok"] is True, result
    scan_id = result["scan_id"]
    assert started.wait(2)
    meta = bt._TAKEOVER_RUNNING[scan_id]
    meta["t0"] -= 10
    status = _j(mcp.bounty_takeover_status(scan_id))
    assert status["status"] == "timeout"
    assert status["cancel_requested"] is True
    assert meta["cancel_event"].is_set()
    release.set()
    meta["thread"].join(2)
    assert scan_id not in bt._TAKEOVER_RUNNING


def test_evidence_manifest_and_gate_integrity(mcp):
    _setup_target(mcp)
    ev_file = Path(bm.ROOT) / "evidence" / "traffic.txt"
    ev_file.parent.mkdir(parents=True, exist_ok=True)
    ev_file.write_text("request/response proof\n", encoding="utf-8")
    rec = _j(
        mcp.bounty_record_finding(
            "example.com",
            "SQLi login",
            severity="high",
            evidence="sql error in response",
            evidence_files=str(ev_file),
        )
    )
    assert rec["ok"] is True, rec
    fid = int(rec["finding_id"])
    assert rec["evidence_manifest"][0]["path"] == str(ev_file.resolve())
    assert len(rec["evidence_manifest"][0]["sha256"]) == 64
    assert rec["evidence_rejected"] == []

    _pass_all_lenses(mcp, fid)
    gate = _j(mcp.bounty_finding_gate(fid))
    assert gate["gates"]["evidence_integrity"] is True
    assert gate["evidence_manifest"]["status"] == "ok"
    assert gate["ok"] is True, gate

    # tamper -> hash mismatch blocks the gate
    ev_file.write_text("tampered\n", encoding="utf-8")
    gate2 = _j(mcp.bounty_finding_gate(fid))
    assert gate2["ok"] is False
    assert "evidence_integrity" in gate2["blocking"]
    assert gate2["evidence_manifest"]["status"] == "broken"
    assert gate2["evidence_manifest"]["broken"][0]["reason"] == "hash_mismatch"

    # delete -> missing blocks the gate
    ev_file.unlink()
    gate3 = _j(mcp.bounty_finding_gate(fid))
    assert "evidence_integrity" in gate3["blocking"]
    assert gate3["evidence_manifest"]["broken"][0]["reason"] == "missing"

    # re-register fresh file via manifest tool; path outside roots rejected
    ev_file.write_text("restored proof\n", encoding="utf-8")
    reg = _j(mcp.bounty_evidence_manifest(fid, paths=str(ev_file)))
    assert reg["ok"] is True and len(reg["manifest"]) == 1
    assert reg["manifest"][0]["hash_ok"] is True
    outside = _j(mcp.bounty_evidence_manifest(fid, paths="C:/Windows/win.ini"))
    assert outside["ok"] is False
    assert "outside allowed roots" in outside["rejected"][0]["reason"]

    # clear -> manifest missing (non-blocking for legacy findings)
    cleared = _j(mcp.bounty_evidence_manifest(fid, clear=True))
    assert cleared["ok"] is True and cleared["manifest"] == []
    gate4 = _j(mcp.bounty_finding_gate(fid))
    assert gate4["gates"]["evidence_integrity"] is True
    assert gate4["evidence_manifest"]["status"] == "missing"


# ───────────────────────── P1-2 dedupe hardening ─────────────────────────


def test_dedupe_program_prioritization_and_auto_keywords(mcp, monkeypatch):
    rows = [
        {"id": 1, "title": "other", "program_handle": "OtherCo", "program_name": "OtherCo"},
        {"id": 2, "title": "demo hit", "program_handle": "DemoProgram", "program_name": "DemoProgram"},
        {"id": 3, "title": "global hit", "program_handle": "X", "program_name": "X"},
    ]
    prioritized = bp._prioritize_program(rows, "demo", 3)
    assert [r["id"] for r in prioritized] == [2, 1, 3]
    assert [r["id"] for r in bp._prioritize_program(rows, "", 2)] == [1, 2]
    shape = bp.dedupe_search("open redirect")
    assert set(shape["sources"]) == {"h1", "bugcrowd"}
    assert "exists" in shape["sources"]["h1"]

    _setup_target(mcp, program="demo")
    f = _j(
        mcp.bounty_record_finding(
            "example.com", "Reflected XSS", severity="high", vuln_type="CWE-79"
        )
    )
    fid = int(f["finding_id"])
    seen: dict = {}

    def fake_search(keywords, limit=8, program=""):
        seen.update(keywords=keywords, program=program)
        return {"hits": 0, "h1": [], "bugcrowd": [], "errors": [], "sources": {}}

    monkeypatch.setattr(bm, "dedupe_search", fake_search)
    res = _j(mcp.bounty_dedupe_check(fid))
    assert res["ok"] is True
    assert res["auto_keywords"] is True
    assert seen["program"] == "demo"
    assert "Reflected XSS" in seen["keywords"]
    assert "CWE-79" in seen["keywords"]
    assert "example.com" in seen["keywords"]

    # lookup errors block verdict=clear even with a note
    def broken_search(keywords, limit=8, program=""):
        return {
            "hits": 0,
            "h1": [],
            "bugcrowd": [],
            "errors": ["h1 db missing: nope"],
            "sources": {"h1": {"exists": False}},
        }

    monkeypatch.setattr(bm, "dedupe_search", broken_search)
    clear = _j(mcp.bounty_dedupe_check(fid, verdict="clear", note="looks distinct"))
    assert clear["ok"] is False
    assert "incomplete" in clear["error"]
    assert clear["errors"] == ["h1 db missing: nope"]
