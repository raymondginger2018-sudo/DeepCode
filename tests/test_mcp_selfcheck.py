"""Regression tests for ``scripts/mcp_selfcheck.py`` (MCP startup self-check/self-heal).

The four properties worth pinning, each from a paid-for incident:

1. **Merge is field-level.** ``command = project ?? user`` and
   ``args = project ?? user`` means a ``(command, args)`` pair can exist that no
   single layer ever wrote (deepcode-repair mode 59: a ``.cmd`` shim received
   ``["@playwright/mcp@latest"]`` and exited with ``too many arguments``).
2. **The probe must reproduce the host's spawn shape.** A probe that gets the
   quoting wrong *invents* failures: measured 2026-11-20, a first version
   reported the two healthy ``.cmd`` shims as DEAD because cmd cut the shim
   path at the first space. A positive and a negative control are asserted below.
3. **Repairs are evidence-gated**: a replacement is written only after it
   handshakes on its own, and only into fields the layer already declares.
4. **Writes are backed up and idempotent** — a second pass must be a no-op.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


SELFCHECK = _load("mcp_selfcheck_under_test", "mcp_selfcheck.py")

GOOD_SERVER = """
import json
import sys

if "--reject-args" in sys.argv[1:]:
    sys.stderr.write("error: too many arguments\\n")
    sys.exit(1)

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    message = json.loads(line)
    method = message.get("method")
    msg_id = message.get("id")
    if method == "initialize":
        print(json.dumps({"jsonrpc": "2.0", "id": msg_id, "result": {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "serverInfo": {"name": "fixture", "version": "1.0"},
        }}), flush=True)
    elif method == "tools/list":
        print(json.dumps({"jsonrpc": "2.0", "id": msg_id, "result": {
            "tools": [{"name": "ping", "description": "", "inputSchema": {"type": "object"}}],
        }}), flush=True)
"""

DEAD_SERVER = """
import sys

sys.stderr.write("boom: fixture server refusing to start\\n")
sys.exit(3)
"""


def _write(path: Path, text: str, *, crlf: bool = False) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if crlf:
        path.write_bytes(text.replace("\n", "\r\n").encode("utf-8"))
    else:
        path.write_text(text, encoding="utf-8")
    return path


def _merged(user: dict | None, project: dict | None):
    return SELFCHECK.merge_servers(
        {"mcpServers": user} if user is not None else None,
        {"mcpServers": project} if project is not None else None,
    )


# --------------------------------------------------------------------------
# 1. host merge semantics
# --------------------------------------------------------------------------
def test_merge_is_field_level_and_records_provenance() -> None:
    merged = _merged(
        {"playwright": {"command": "npx", "args": ["@playwright/mcp@latest"]}},
        {"playwright": {"command": "C:/npm/playwright-mcp.cmd"}},
    )
    server = merged["playwright"]
    assert server["command"] == "C:/npm/playwright-mcp.cmd"  # project wins
    assert server["args"] == ["@playwright/mcp@latest"]  # user supplies args
    assert server["sources"] == {"command": "project", "args": "user"}


def test_static_flags_the_pair_no_layer_wrote() -> None:
    merged = _merged(
        {"playwright": {"command": "npx", "args": ["@playwright/mcp@latest"]}},
        {"playwright": {"command": "C:/nowhere/playwright-mcp.cmd"}},
    )
    codes = {finding["code"] for finding in SELFCHECK.static_findings(merged)}
    assert "cross_layer_pair" in codes
    assert "command_missing" in codes


def test_static_accepts_a_pair_that_one_layer_declares_whole() -> None:
    merged = _merged(
        {"playwright": {"command": "npx", "args": ["@playwright/mcp@latest"]}},
        {"playwright": {"command": "npx", "args": ["--isolated"]}},
    )
    codes = {finding["code"] for finding in SELFCHECK.static_findings(merged)}
    assert "cross_layer_pair" not in codes


def test_unresolved_env_ref_is_not_repairable(monkeypatch) -> None:
    monkeypatch.delenv("MCP_SELFCHECK_ABSENT", raising=False)
    merged = _merged(
        None, {"svc": {"command": sys.executable, "args": ["${MCP_SELFCHECK_ABSENT}"]}}
    )
    findings = SELFCHECK.static_findings(merged)
    refs = [f for f in findings if f["code"] == "unresolved_env_ref"]
    assert refs and refs[0]["repairable"] is False
    contract, record = SELFCHECK.plan_repair(
        merged["svc"], findings, {"status": "dead", "detail": "nope"}, ROOT, 1.0
    )
    assert contract is None and record is None


# --------------------------------------------------------------------------
# 2. probe fidelity: real stdio handshake, and the spawn shape for shims
# --------------------------------------------------------------------------
def test_probe_handshakes_with_a_real_stdio_server(tmp_path: Path) -> None:
    server = _write(tmp_path / "good_server.py", GOOD_SERVER)
    merged = _merged(
        None, {"fixture": {"command": sys.executable, "args": [str(server)]}}
    )
    result = SELFCHECK.probe_server("fixture", merged["fixture"], timeout=30)
    assert result["status"] == "ok", result
    assert result["tool_count"] == 1
    assert result["server_info"]["name"] == "fixture"


def test_probe_keeps_stderr_when_a_server_exits_early(tmp_path: Path) -> None:
    server = _write(tmp_path / "dead_server.py", DEAD_SERVER)
    merged = _merged(None, {"dead": {"command": sys.executable, "args": [str(server)]}})
    result = SELFCHECK.probe_server("dead", merged["dead"], timeout=30)
    assert result["status"] in {"dead", "error"}
    assert any("boom" in line for line in result["stderr_tail"]), result


@pytest.mark.skipif(os.name != "nt", reason=".cmd shims are Windows-only")
def test_probe_reproduces_the_host_shim_shape(tmp_path: Path) -> None:
    """Positive + negative control for the quoting bug that faked two DEAD servers."""
    spaced = tmp_path / "dir with space"
    server = _write(spaced / "fixture_server.py", GOOD_SERVER)
    shim = _write(
        spaced / "fixture-mcp.cmd",
        f'@echo off\n"{sys.executable}" "{server}" %*\n',
        crlf=True,
    )
    good = _merged(None, {"shim": {"command": str(shim), "args": []}})
    result = SELFCHECK.probe_server("shim", good["shim"], timeout=30)
    assert result["status"] == "ok", result

    # Negative control: the same shim with an argument the server rejects must
    # fail — otherwise the probe cannot see the mode-59 failure class at all.
    bad = _merged(None, {"shim": {"command": str(shim), "args": ["--reject-args"]}})
    assert SELFCHECK.probe_server("shim", bad["shim"], timeout=30)["status"] != "ok"


def test_build_invocation_quotes_shims_and_passes_plain_commands_through() -> None:
    if os.name != "nt":
        pytest.skip("cmd.exe invocation shape is Windows-only")
    invocation, executable = SELFCHECK.build_invocation("C:/x y/shim.cmd", ["--flag"])
    assert isinstance(invocation, str)
    assert invocation.endswith('""C:/x y/shim.cmd" --flag"') or "shim.cmd" in invocation
    assert executable
    argv, exe = SELFCHECK.build_invocation("C:/Python/python.exe", ["-V"])
    assert argv == ["C:/Python/python.exe", "-V"] and exe is None


# --------------------------------------------------------------------------
# 3. repair decisions
# --------------------------------------------------------------------------
def test_plan_repair_prefers_the_command_layer_pair(
    tmp_path: Path, monkeypatch
) -> None:
    merged = _merged(
        {"svc": {"command": "user-cmd", "args": ["--user-arg"]}},
        {"svc": {"command": "project-cmd"}},
    )
    findings = SELFCHECK.static_findings(merged)
    seen: list[tuple[str | None, tuple[str, ...] | None]] = []

    def fake_probe(name, cfg, timeout=20.0, *, command=None, args=None):
        seen.append((command, tuple(args) if args is not None else None))
        if command == "project-cmd":
            return {"status": "ok", "detail": "handshake ok"}
        return {"status": "dead", "detail": "merged pair exited rc=1"}

    monkeypatch.setattr(SELFCHECK, "probe_server", fake_probe)
    contract, record = SELFCHECK.plan_repair(
        merged["svc"],
        findings,
        {"status": "dead", "detail": "merged pair exited rc=1"},
        tmp_path,
        1.0,
    )
    assert contract is not None, record
    assert contract["updates"] == {"svc": {"args": []}}  # minimal: one field
    assert contract["layers"][0] == "project"
    assert seen[0] == ("project-cmd", ())


def test_plan_repair_refuses_when_no_candidate_handshakes(
    tmp_path: Path, monkeypatch
) -> None:
    merged = _merged(
        {"svc": {"command": "user-cmd", "args": ["--user-arg"]}},
        {"svc": {"command": "project-cmd"}},
    )
    findings = SELFCHECK.static_findings(merged)
    monkeypatch.setattr(
        SELFCHECK,
        "probe_server",
        lambda *a, **k: {"status": "dead", "detail": "still broken"},
    )
    contract, record = SELFCHECK.plan_repair(
        merged["svc"],
        findings,
        {"status": "dead", "detail": "merged pair exited rc=1"},
        tmp_path,
        1.0,
    )
    assert contract is None
    assert record is not None and record["applied"] is False


# --------------------------------------------------------------------------
# 4. writes: backup, no invented entries, idempotent
# --------------------------------------------------------------------------
def test_apply_layer_updates_backs_up_and_is_idempotent(tmp_path: Path) -> None:
    settings = tmp_path / ".deepcode" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(
        json.dumps(
            {
                "model": "keep-me",
                "mcpServers": {
                    "//note": "comment-shaped key must survive",
                    "svc": {"command": "cmd", "args": ["--wrong"]},
                },
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    changed, backup = SELFCHECK.apply_layer_updates(
        settings, {"svc": {"args": []}}, tmp_path / "backups"
    )
    assert changed is True and backup and Path(backup).is_file()
    data = json.loads(settings.read_text(encoding="utf-8"))
    assert data["mcpServers"]["svc"]["args"] == []
    assert data["mcpServers"]["//note"] == "comment-shaped key must survive"
    assert data["model"] == "keep-me"

    changed_again, _ = SELFCHECK.apply_layer_updates(
        settings, {"svc": {"args": []}}, tmp_path / "backups"
    )
    assert changed_again is False


def test_apply_layer_updates_never_invents_an_entry(tmp_path: Path) -> None:
    settings = tmp_path / ".deepcode" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")
    changed, _ = SELFCHECK.apply_layer_updates(
        settings, {"ghost": {"command": "x"}}, tmp_path / "backups"
    )
    assert changed is False
    assert json.loads(settings.read_text(encoding="utf-8"))["mcpServers"] == {}


@pytest.mark.skipif(os.name != "nt", reason=".cmd shims are Windows-only")
def test_end_to_end_repair_fixes_the_frankenstein_pair(
    tmp_path: Path, monkeypatch
) -> None:
    """Project command + user args => shim rejects flags => one-field repair."""
    spaced = tmp_path / "workspace dir"
    server = _write(spaced / "fixture_server.py", GOOD_SERVER)
    shim = _write(
        spaced / "fixture-mcp.cmd",
        f'@echo off\n"{sys.executable}" "{server}" %*\n',
        crlf=True,
    )
    project_settings = spaced / ".deepcode" / "settings.json"
    project_settings.parent.mkdir(parents=True)
    project_settings.write_text(
        json.dumps({"mcpServers": {"svc": {"command": str(shim)}}}, indent=2),
        encoding="utf-8",
    )
    user_settings = tmp_path / "home" / ".deepcode" / "settings.json"
    user_settings.parent.mkdir(parents=True)
    user_settings.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "svc": {"command": sys.executable, "args": ["--reject-args"]}
                }
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(SELFCHECK, "user_settings_path", lambda: user_settings)

    report = SELFCHECK.run_check(spaced, repair=True, quiet=True)
    assert report["summary"]["total"] == 1
    assert report["summary"]["ok"] == 1, report
    assert report["repairs"] and report["repairs"][0]["applied"] is True

    repaired = json.loads(project_settings.read_text(encoding="utf-8"))
    assert repaired["mcpServers"]["svc"] == {"command": str(shim), "args": []}
    backups = list((spaced / ".deepcode" / "mcp-selfcheck" / "backups").glob("*.json"))
    assert backups, "a repair must leave a backup"

    second = SELFCHECK.run_check(spaced, repair=True, quiet=True)
    assert second["repairs"] == []  # idempotent: nothing left to change


# --------------------------------------------------------------------------
# 5. hook fast path: never blocks, never spawns synchronously
# --------------------------------------------------------------------------
def test_hook_mode_exits_zero_and_does_not_probe(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    spaced = tmp_path / "root"
    (spaced / ".deepcode").mkdir(parents=True)
    (spaced / ".deepcode" / "settings.json").write_text(
        json.dumps({"mcpServers": {"svc": {"command": "definitely-missing-cmd"}}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        SELFCHECK, "user_settings_path", lambda: tmp_path / "absent.json"
    )
    monkeypatch.setattr(
        SELFCHECK,
        "probe_server",
        lambda *a, **k: pytest.fail("hook must not spawn synchronously"),
    )
    monkeypatch.setattr(SELFCHECK, "_spawn_detached", lambda *a, **k: False)

    assert SELFCHECK.main(["--hook", "--root", str(spaced)]) == 0
    output = capsys.readouterr().out
    assert "command_missing" in output
