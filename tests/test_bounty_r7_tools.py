"""R7 bounty MCP tools are registered and wired to the new core modules."""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

EXPECTED = (
    "bounty_candidate_ledger",
    "bounty_severity_vote",
    "bounty_dedupe_decide",
    "bounty_scan_seal",
    "bounty_panel_verdict",
    "bounty_patch_review",
    "bounty_import_gate",
    "bounty_skill_trust",
    "bounty_patch_multipass",
)


def _tools():
    mcp_dir = str(ROOT / "deepcode_security" / "mcp_servers")
    if mcp_dir not in sys.path:
        sys.path.insert(0, mcp_dir)
    from deepcode_security.mcp_servers import bounty_mcp as bm

    tools = {t.name: t for t in bm.mcp._tool_manager.list_tools()}
    return bm, tools


def test_r7_tools_registered():
    _, tools = _tools()
    for name in EXPECTED:
        assert name in tools, name


def test_candidate_ledger_and_scan_seal_tools():
    _, tools = _tools()
    out = json.loads(
        tools["bounty_candidate_ledger"].fn(
            "add", json.dumps({"new": [{"title": "A", "file_path": "a.py", "line": 1}, {"title": "B", "file_path": "b.py", "line": 2}]})
        )
    )
    assert out["ok"] and out["summary"]["total"] == 2
    ids = [c["candidate_id"] for c in out["candidates"]]
    partial = json.loads(
        tools["bounty_candidate_ledger"].fn(
            "validate", json.dumps({"candidates": out["candidates"], "updates": [{"candidate_id": ids[0], "disposition": "reportable"}]})
        )
    )
    assert partial["ok"] is False and partial["written"] is False

    sealed = json.loads(
        tools["bounty_scan_seal"].fn(
            "seal", json.dumps({"scan_id": "s1", "status": "stopped", "findings": [], "interrupt_cause": "max_time", "fail_on_severities": ["high"]})
        )
    )
    assert sealed["ok"] and sealed["conclusion"]["clean"] is False and sealed["exit_code"] == 2 and sealed["seal_valid"] is True


def test_vote_dedupe_panel_patch_and_import_tools():
    _, tools = _tools()
    vote = json.loads(tools["bounty_severity_vote"].fn('["low", "high", "high"]', '{"title": "t"}'))
    assert vote["ok"] and vote["result"]["level"] == "high" and vote["binding_valid"] is True

    dedupe = json.loads(
        tools["bounty_dedupe_decide"].fn(json.dumps([{"a": "1", "b": "2", "decision": "NO_DECISION", "rationale": "I cannot help with that."}]))
    )
    assert dedupe["ok"] and dedupe["no_decision_pairs"] and dedupe["groups"] == [["1"], ["2"]]

    panel = json.loads(
        tools["bounty_panel_verdict"].fn(
            "panel",
            json.dumps(
                {
                    "candidate": {"severity": "critical", "confidence": "high"},
                    "votes": [
                        {"lens": "reachability", "verdict": "true_positive", "severity": "medium"},
                        {"lens": "impact", "verdict": "true_positive", "severity": "medium"},
                    ],
                }
            ),
        )
    )
    assert panel["ok"] and panel["panel"]["keep_finding"] is True and panel["graded"]["severity"] == "medium"

    patch = json.loads(
        tools["bounty_patch_review"].fn(
            json.dumps(
                {
                    "finding_confirmed": True,
                    "exploit_closed": True,
                    "staged": True,
                    "tests_passed": None,
                    "untested": True,
                    "claims": {"TARGETED": "CONFIDENT", "NO_NEW_VULNERABILITY": "CONFIDENT", "BEHAVIOUR_UNCHANGED": "CONFIDENT"},
                }
            )
        )
    )
    assert patch["ok"] and patch["review"]["passed"] is True and "untested" in patch["header"]

    imported = json.loads(
        tools["bounty_import_gate"].fn(
            json.dumps({"rows": [{"source": "snyk", "source_id": "x1", "file_path": "a.py", "line": 3, "code_evidence": "x"}]})
        )
    )
    assert imported["ok"] and len(imported["accepted"]) == 1

    brief = json.loads(
        tools["bounty_patch_multipass"].fn(
            "brief", json.dumps({"finding": {"finding_id": "f1", "title": "t"}, "patch": "diff"})
        )
    )
    assert brief["ok"] and brief["brief"]["rule"]
    flow = json.loads(
        tools["bounty_patch_multipass"].fn(
            "flow",
            json.dumps({"rounds": [[6, 7, 7], [9, 9, 8]], "config": {"rounds": 3}}),
        )
    )
    assert flow["ok"] and flow["done"] is True
    assert flow["summary"]["decision"] == "accept"
    assert flow["summary"]["rounds"] == 2
