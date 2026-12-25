"""Smoke tests for the new bounty MCP wrappers and the extended CLI surface."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "codemender_tools.py"

_WRAPPER_SCRIPT = r"""
import json, os, sys
sys.path.insert(0, r"__ROOT__/deepcode_security/mcp_servers")
from deepcode_security.mcp_servers import bounty_mcp as b
out = {}
print(json.dumps({"ok": b.bounty_register_program("demo")}, ensure_ascii=False)[:200])
print(b.bounty_register_target("demo", "example.com", authorized=True, authorization_ack=True))
print(b.bounty_record_finding("example.com", "Test finding", severity="high", evidence="/x?q=1"))
print(b.bounty_score_finding(1, impact=4, likelihood=4))
print(b.bounty_verify_finding(1, "repro", "pass", "repr", level="full_service"))
print(b.bounty_reportability(1))
print(b.bounty_coverage("example.com", action="sync"))
print(b.bounty_coverage("example.com", action="summary"))
print(b.bounty_inspection_verdict("example.com", "a.py"))
print(b.bounty_import_findings(json.dumps([{"title": "xss\\u001b[31m", "severity": "high"}]), source="nuclei"))
print(b.bounty_import_sarif(json.dumps({"version": "2.1.0", "runs": []})))
print(b.bounty_export_sarif("example.com"))
print(b.bounty_budget("example.com", "breaker", tokens=10, turns=1, progress=False))
ws = os.path.join(os.environ["BOUNTY_ROOT"], "ws")
os.makedirs(os.path.join(ws, "web"), exist_ok=True)
with open(os.path.join(ws, "web", "app.py"), "w", encoding="utf-8") as fh:
    fh.write("@app.route('/x')\\ndef h(q):\\n    return eval(q)\\n")
print(b.bounty_finding_gate(1))
print(b.bounty_finding_occurrences(1))
print(b.bounty_verifier_input(1))
print(b.bounty_verifier_verdict(1, json.dumps({"decision": "needs_validation", "reason": "x"})))
print(b.bounty_tiered_verify(1, structural_reachable="true", micro="true"))
print(b.bounty_patch_gate(1, True, False, True))
print(b.bounty_apply_claim(1, json.dumps({"notes": "claim note", "priority_hint": "high"})))
print(b.bounty_validate_findings(json.dumps([{"verdict": "confirmed", "fingerprint": "app.py:CWE-89:abc", "title": "SQLi", "description": "d", "root_cause": "c", "intended_behavior": "p", "severity": "high", "trace": [{"kind": "entrypoint", "file": "app.py", "line": 1, "scope": "f", "description": "e"}, {"kind": "sink", "file": "app.py", "line": 2, "scope": "f", "description": "s"}], "evidence": [{"file": "app.py", "line": 2, "description": "obs"}]}])))
print(b.bounty_poc_gate(1, workspace=os.path.join(ws, "missing")))
print(b.bounty_threat_model("example.com"))
print(b.bounty_org_context("example.com"))
print(b.bounty_rank(ws))
print(b.bounty_sinks(ws))
print(b.bounty_snapshot(ws))
print(b.bounty_arch(ws))
print(b.bounty_impact(ws, "web/app.py"))
print(b.bounty_prune("node_modules/a.js,web/app.py"))
"""


def _wrapper_env(tmp_path: Path) -> dict[str, str]:
    return {
        **os.environ,
        "BOUNTY_ROOT": str(tmp_path / "bounty-root"),
        "PYTHONIOENCODING": "utf-8",
    }


def test_bounty_mcp_wrappers_smoke(tmp_path):
    script = _WRAPPER_SCRIPT.replace("__ROOT__", str(ROOT).replace("\\", "/"))
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_wrapper_env(tmp_path),
        cwd=str(ROOT),
        check=False,
        timeout=120,
        stdin=subprocess.DEVNULL,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    payloads = []
    for line in lines:
        try:
            payloads.append(json.loads(line))
        except ValueError:
            continue
    flat = json.dumps(payloads, ensure_ascii=False)
    assert '"ok": true' in json.dumps(payloads[1], ensure_ascii=False).lower()
    assert "needs_review" in flat or "ready" in flat
    assert "coverage" in flat or "summary" in flat
    assert "verdict" in flat  # inspection verdict
    assert "intent" in flat  # import findings trust tier
    assert "2.1.0" in flat  # SARIF export
    assert "VERIFIED_SECURE" in flat  # patch gate
    assert "needs_validation" in flat  # verifier verdict fail-closed
    assert '"slices"' in flat  # ranking over the workspace
    assert "NO_WORKSPACE" in flat  # poc gate refuses a missing workspace


def _run_cli(*args: str):
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=str(ROOT),
        check=False,
        timeout=120,
        stdin=subprocess.DEVNULL,
    )


def test_cli_rank_sinks_snapshot(tmp_path):
    (tmp_path / "web").mkdir()
    (tmp_path / "web" / "app.py").write_text(
        "import os\n@app.route('/x')\ndef h():\n    os.system('x')\n",
        encoding="utf-8",
    )
    proc = _run_cli("rank", "--workspace", str(tmp_path), "--json")
    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout)
    assert result["slices"][0]["key"] == "web"
    assert "match_rate" in result["coverage"]

    proc = _run_cli("sinks", "--workspace", str(tmp_path), "--json")
    assert proc.returncode == 0
    sinks = json.loads(proc.stdout)
    assert any(item["category"] == "command_exec" for item in sinks)

    proc = _run_cli("snapshot", "--workspace", str(tmp_path))
    assert proc.returncode == 0
    assert proc.stdout.strip().startswith(("content:", "commit", "sha"))


def test_cli_validate_findings_and_coverage(tmp_path):
    (tmp_path / "app.py").write_text("a\nb\nc\n", encoding="utf-8")
    finding = {
        "verdict": "confirmed",
        "fingerprint": "app.py:CWE-89:abc",
        "title": "SQL injection",
        "description": "concat",
        "root_cause": "concat",
        "intended_behavior": "params",
        "severity": "high",
        "trace": [
            {
                "kind": "entrypoint",
                "file": "app.py",
                "line": 1,
                "scope": "f",
                "description": "e",
            },
            {
                "kind": "sink",
                "file": "app.py",
                "line": 2,
                "scope": "f",
                "description": "s",
            },
        ],
        "evidence": [{"file": "app.py", "line": 2, "description": "obs"}],
    }
    good = tmp_path / "good.json"
    good.write_text(json.dumps([finding]), encoding="utf-8")
    proc = _run_cli("validate-findings", str(good), "--repo", str(tmp_path), "--json")
    assert proc.returncode == 0, proc.stdout
    assert json.loads(proc.stdout)["ok"] is True

    bad_finding = dict(finding, trace=[finding["trace"][1], finding["trace"][0]])
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps([bad_finding]), encoding="utf-8")
    proc = _run_cli("validate-findings", str(bad), "--repo", str(tmp_path))
    assert proc.returncode == 1

    ledger = {
        "target": "x",
        "units": [
            {
                "coverage_id": "x:web:http:app:web",
                "surface": "domain",
                "boundary": "http",
                "subsystem": "app",
                "attack_class": "web",
                "starting_paths": [],
                "selected_blocks": ["web"],
                "excluded_blocks": [],
                "prior_status": "new",
                "attempts": [],
                "wave": 1,
                "status": "planned",
                "agent_id": None,
                "reviewed_paths": [],
                "local_checks": [],
                "result_fingerprints": [],
                "unresolved": [],
            }
        ],
    }
    path = tmp_path / "coverage.json"
    path.write_text(json.dumps(ledger), encoding="utf-8")
    proc = _run_cli("coverage-validate", str(path), "--json")
    assert proc.returncode == 0, proc.stdout
    ledger["units"][0]["status"] = "deferred"
    path.write_text(json.dumps(ledger), encoding="utf-8")
    proc = _run_cli("coverage-validate", str(path))
    assert proc.returncode == 1


def test_bounty_mcp_script_handshake_and_ledger_round_trip(tmp_path):
    """The configured launch mode (script path) resolves its split modules."""
    server = ROOT / "deepcode_security" / "mcp_servers" / "bounty_mcp.py"
    proc = subprocess.Popen(
        [sys.executable, str(server)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        cwd=str(ROOT),
        env=_wrapper_env(tmp_path),
    )

    def call(req_id: int, method: str, params: dict | None = None) -> dict:
        payload = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            payload["params"] = params
        proc.stdin.write(json.dumps(payload) + "\n")
        proc.stdin.flush()
        line = proc.stdout.readline()
        assert line, proc.stderr.read()[-2000:]
        return json.loads(line)

    try:
        init = call(
            1,
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "pytest", "version": "1"},
            },
        )
        assert init["result"]["serverInfo"]["name"] == "bounty-mcp"
        proc.stdin.write('{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
        proc.stdin.flush()

        names = {tool["name"] for tool in call(2, "tools/list")["result"]["tools"]}
        assert len(names) >= 98
        assert {
            "bounty_register_program",
            "bounty_register_target",
            "bounty_record_finding",
            "bounty_ledger_list",
        } <= names

        def invoke(req_id: int, name: str, arguments: dict) -> dict:
            result = call(req_id, "tools/call", {"name": name, "arguments": arguments})
            text = result["result"]["content"][0]["text"]
            assert "Error executing tool" not in text
            return json.loads(text)

        assert invoke(3, "bounty_register_program", {"name": "smoke-prog"})["ok"]
        assert invoke(
            4,
            "bounty_register_target",
            {
                "program": "smoke-prog",
                "domain": "example.com",
                "authorized": True,
                "authorization_ack": True,
                "scope_text": "in scope: *.example.com\n",
            },
        )["ok"]
        finding = invoke(
            5,
            "bounty_record_finding",
            {
                "domain": "example.com",
                "title": "Reflected XSS",
                "severity": "high",
                "evidence": "GET /search?q=<svg>",
            },
        )
        assert finding["ok"] and finding["finding_id"] == 1
        ledger = invoke(6, "bounty_ledger_list", {})
        assert ledger["ok"] and ledger["programs"][0]["name"] == "smoke-prog"
        assert ledger["findings"][0]["title"] == "Reflected XSS"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
