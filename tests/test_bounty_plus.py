# -*- coding: utf-8 -*-
"""bounty_plus 单元测试：scope 过滤 / 攻击面 / 查重 / 对抗验证 / 靶场计分。

不启动 MCP server，不发起外部网络请求；gym 计分只读本地 scenarios + sample findings。
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from deepcode_security.mcp_servers import bounty_plus as bp

ROOT = Path(__file__).resolve().parents[1]


def test_wildcard_subtree_and_exclusion():
    scope = bp.parse_scope_hosts(
        "*.example.com\nhttps://api.example.com/v1\nexcluding: admin.example.com\n"
    )
    assert bp.classify_host("www.example.com", scope)[0] == "IN"
    assert bp.classify_host("example.com", scope)[0] == "IN"  # wildcard includes apex
    assert bp.classify_host("admin.example.com", scope)[0] == "OUT"
    assert bp.classify_host("evil.test", scope)[0] == "UNKNOWN"


def test_registered_root_always_in():
    scope = bp.parse_scope_hosts("https://api.example.com\n")
    assert bp.classify_host("example.com", scope, root_domain="example.com")[0] == "IN"


def test_filter_lines_url_mode():
    res = bp.filter_lines(
        [
            "https://api.example.com/a?q=1",
            "https://admin.example.com/secret",
            "https://evil.test/y",
            "example.com",
        ],
        "*.example.com\nexcluding: admin.example.com\n",
        root_domain="example.com",
        url_mode=True,
    )
    kept = [line for line in res["kept"]]
    assert "https://api.example.com/a?q=1" in kept
    assert "example.com" in kept
    assert res["stats"]["kept"] == 2
    assert res["stats"]["out"] == 1
    assert res["stats"]["unknown"] == 1


def test_filter_lines_host_mode():
    res = bp.filter_lines(
        ["api.example.com", "evil.test", "example.com"],
        "*.example.com\n",
        root_domain="example.com",
        url_mode=False,
    )
    assert set(res["kept"]) == {"api.example.com", "example.com"}


def test_build_surface_counts_and_params(tmp_path):
    (tmp_path / "live.txt").write_text(
        "https://api.example.com/a?q=1\nhttps://api.example.com/b?id=2\nhttps://evil.test/x\n",
        encoding="utf-8",
    )
    (tmp_path / "gau.txt").write_text(
        "https://api.example.com/hist?page=3\nhttps://evil.test/y\n", encoding="utf-8"
    )
    surface = bp.build_surface(tmp_path, "*.example.com\n", "example.com")
    assert surface["counts"]["web"] == 2
    assert surface["counts"]["historical"] == 1
    assert surface["counts"]["parameterized_urls"] == 3
    assert set(surface["params"]) == {"q", "id", "page"}
    assert surface["scope_filters"]["web"]["out"] + surface["scope_filters"]["web"]["unknown"] == 1


def test_dedupe_search_shape():
    res = bp.dedupe_search("open redirect")
    assert res["query"]
    assert isinstance(res["h1"], list)
    assert isinstance(res["bugcrowd"], list)
    assert res["hits"] == len(res["h1"]) + len(res["bugcrowd"])


def test_normalize_signature_and_program_match():
    sig = bp.normalize_signature(
        "Query Injection in /wp-json/forescout/autosuggest/search/<query>?q=x CWE-943"
    )
    assert "/wp-json/forescout/autosuggest/search/*" in sig["paths"]
    assert "q" in sig["params"]
    assert "query_injection" in sig["vuln_classes"]
    assert bp.programs_match("netflix", "netflix") is True
    assert bp.programs_match("demo", "DemoProgram") is True
    assert bp.programs_match("netflix", "x") is False


def test_corpus_persist_duplicate_original_and_search(tmp_path):
    db = tmp_path / "ledger.db"
    con = sqlite3.connect(db)
    bp.ensure_corpus_schema(con)
    con.execute(
        "CREATE TABLE known_issues_snapshots (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "program TEXT, source TEXT, content TEXT, created_at TEXT)"
    )
    payload = {
        "data": {
            "id": "4348542",
            "type": "report",
            "attributes": {
                "title": "Query Injection in Custom Autosuggest Endpoint",
                "state": "duplicate",
                "severity_rating": "medium",
                "submitted_at": "2026-12-23T12:57:12Z",
                "original_report_id": "3758643",
                "vulnerability_information": (
                    "GET /wp-json/forescout/autosuggest/search/x returns all docs via "
                    "Elasticsearch query injection"
                ),
            },
            "relationships": {
                "program": {
                    "data": {
                        "type": "program",
                        "id": "1",
                        "attributes": {
                            "handle": "forescout_technologies",
                            "name": "Forescout",
                        },
                    }
                },
                "weakness": {
                    "data": {"attributes": {"name": "Improper Input Validation"}}
                },
                "duplicate_of": {
                    "data": {
                        "id": "3758643",
                        "attributes": {
                            "title": (
                                "Query Injection in Custom Autosuggest Endpoint Causes "
                                "Over-Broad Document Disclosure"
                            ),
                            "state": "informative",
                            "severity_rating": "medium",
                            "submitted_at": "2026-05-24T13:54:55Z",
                        },
                    }
                },
            },
        }
    }
    assert bp.upsert_report_corpus(con, payload) == "4348542"
    assert bp.upsert_duplicate_original(con, payload) == "3758643"
    con.execute(
        "INSERT INTO known_issues_snapshots (program,source,content,created_at) "
        "VALUES (?,?,?,?)",
        (
            "forescout_technologies",
            "test",
            "/wp-json/forescout/autosuggest query injection known issue",
            "2026-12-23T00:00:00Z",
        ),
    )
    con.commit()
    con.close()
    hits = bp.corpus_search(
        "/wp-json/forescout/autosuggest query injection",
        program="forescout_technologies",
        ledger_db=db,
    )
    ids = [h["report_id"] for h in hits]
    assert "3758643" in ids and "4348542" in ids
    assert all(h["same_program"] for h in hits)
    original = next(h for h in hits if h["report_id"] == "3758643")
    assert original["state"] == "informative"
    ki = bp.known_issues_search(
        "forescout_technologies",
        "/wp-json/forescout/autosuggest query injection",
        ledger_db=db,
    )
    assert ki and "autosuggest" in ki[0]["line"]


def test_verification_status_and_gate():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE findings (id INTEGER PRIMARY KEY, title TEXT, status TEXT,
            evidence TEXT, updated_at TEXT);
        CREATE TABLE verifications (id INTEGER PRIMARY KEY AUTOINCREMENT,
            finding_id INTEGER, lens TEXT, verdict TEXT, note TEXT, created_at TEXT);
        CREATE TABLE dedupe_checks (id INTEGER PRIMARY KEY AUTOINCREMENT,
            finding_id INTEGER, keywords TEXT, result TEXT, verdict TEXT, note TEXT,
            created_at TEXT);
        """
    )
    conn.execute(
        "INSERT INTO findings VALUES (1,'IDOR','new','GET /user?id=2 proof','')"
    )
    conn.commit()
    assert bp.refresh_finding_status(conn, 1) == "new"
    conn.execute(
        "INSERT INTO verifications (finding_id,lens,verdict,note,created_at) "
        "VALUES (1,'repro','pass','', '')"
    )
    assert bp.refresh_finding_status(conn, 1) == "new"
    conn.execute(
        "INSERT INTO verifications (finding_id,lens,verdict,note,created_at) "
        "VALUES (1,'impact','pass','', '')"
    )
    conn.execute(
        "INSERT INTO verifications (finding_id,lens,verdict,note,created_at) "
        "VALUES (1,'dedupe','pass','', '')"
    )
    assert bp.refresh_finding_status(conn, 1) == "verified"
    gate = bp.finding_gate(conn, 1)
    assert gate["ok"] is False  # dedupe_checks 还没有 clear
    conn.execute(
        "INSERT INTO dedupe_checks (finding_id,keywords,result,verdict,note,created_at) "
        "VALUES (1,'idor','{}','clear','distinct from public reports','')"
    )
    conn.commit()
    assert bp.finding_gate(conn, 1)["ok"] is True
    # 任一 fail → rejected
    conn.execute(
        "INSERT INTO verifications (finding_id,lens,verdict,note,created_at) "
        "VALUES (1,'repro','fail','cannot reproduce', '')"
    )
    assert bp.refresh_finding_status(conn, 1) == "rejected"
    conn.close()


def test_refresh_finding_status_preserves_advanced_states():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE findings (id INTEGER PRIMARY KEY, title TEXT, status TEXT,
            evidence TEXT, updated_at TEXT);
        CREATE TABLE verifications (id INTEGER PRIMARY KEY AUTOINCREMENT,
            finding_id INTEGER, lens TEXT, verdict TEXT, note TEXT, created_at TEXT);
        """
    )
    for idx, status in enumerate(
        ("reported", "triaged", "resolved", "duplicate", "informative"), start=1
    ):
        conn.execute(
            "INSERT INTO findings VALUES (?,?,?,?,?)",
            (idx, "f", status, "evidence", "2026-01-01T00:00:00Z"),
        )
        for lens in ("repro", "impact", "dedupe"):
            conn.execute(
                "INSERT INTO verifications (finding_id,lens,verdict,note,created_at) "
                "VALUES (?,?,?,'', '')",
                (idx, lens, "pass"),
            )
        conn.commit()
        assert bp.refresh_finding_status(conn, idx) == status
        row = conn.execute("SELECT status FROM findings WHERE id = ?", (idx,)).fetchone()
        assert row["status"] == status
    # A still-pre-submission finding continues to track lens results.
    conn.execute("INSERT INTO findings VALUES (99,'g','verified','evidence','')")
    conn.execute(
        "INSERT INTO verifications (finding_id,lens,verdict,note,created_at) "
        "VALUES (99,'repro','fail','cannot repro', '')"
    )
    conn.commit()
    assert bp.refresh_finding_status(conn, 99) == "rejected"
    conn.close()


def test_gym_score_baseline():
    scenarios = json.loads((ROOT / "bounty/gym/scenarios.json").read_text(encoding="utf-8"))
    findings = json.loads(
        (ROOT / "bounty/gym/samples/partial-findings.json").read_text(encoding="utf-8")
    )["findings"]
    score = bp.score_findings(findings, scenarios)
    assert score["matched"] == 5
    assert score["false_positives"] == 1
    assert score["recall"] == round(5 / len(scenarios), 3)
    assert score["report_gate_pass"] == 5
    assert "path-traversal" in score["missed"]
