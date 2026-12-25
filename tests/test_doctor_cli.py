"""Tests for ``deepcode doctor`` — the read-only posture report."""

from __future__ import annotations

import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import cli.doctor_cli as doctor  # noqa: E402
from core.config import load_config_for_workspace  # noqa: E402


def _home(monkeypatch, tmp_path) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / ".claude"))
    monkeypatch.delenv("DEEPCODE_PERMISSION_MODE", raising=False)
    return home


def _write(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def test_project_default_mode_is_mapped_and_sourced(monkeypatch, tmp_path):
    _home(monkeypatch, tmp_path)
    workspace = tmp_path / "ws"
    _write(
        workspace / ".deepcode" / "settings.json",
        {"permissions": {"defaultMode": "acceptEdits"}},
    )
    assert doctor.resolve_default_mode(str(workspace), trusted=True) == (
        "accept_edits",
        "project.permissions.defaultMode",
    )


def test_project_file_without_a_mode_owns_the_value(monkeypatch, tmp_path):
    _home(monkeypatch, tmp_path)
    workspace = tmp_path / "ws"
    _write(workspace / ".deepcode" / "settings.json", {"permissions": {"allow": ["x"]}})
    user = Path.home() / ".deepcode" / "settings.json"
    _write(user, {"permissions": {"defaultMode": "askAll"}})
    # A project ``permissions`` object normalises to allowAll; the user layer
    # does not leak through it.
    assert doctor.resolve_default_mode(str(workspace), trusted=True) == (
        "full_auto",
        "project.permissions.defaultMode",
    )


def test_user_default_mode_applies_when_the_project_is_silent(monkeypatch, tmp_path):
    _home(monkeypatch, tmp_path)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _write(
        Path.home() / ".deepcode" / "settings.json",
        {"permissions": {"defaultMode": "askAll"}},
    )
    assert doctor.resolve_default_mode(str(workspace), trusted=True) == (
        "default",
        "user.permissions.defaultMode",
    )


def test_claude_mode_is_adopted_only_for_a_trusted_project(monkeypatch, tmp_path):
    _home(monkeypatch, tmp_path)
    workspace = tmp_path / "ws"
    _write(
        workspace / ".claude" / "settings.local.json",
        {"permissions": {"defaultMode": "acceptEdits"}},
    )
    assert doctor.resolve_default_mode(str(workspace), trusted=True) == (
        "accept_edits",
        "project_local[.claude].permissions.defaultMode",
    )
    assert doctor.resolve_default_mode(str(workspace), trusted=False) == (
        "full_auto",
        "built_in (allow all)",
    )


def test_untrusted_project_deepcode_mode_is_ignored(monkeypatch, tmp_path):
    _home(monkeypatch, tmp_path)
    workspace = tmp_path / "ws"
    _write(
        workspace / ".deepcode" / "settings.json",
        {"permissions": {"defaultMode": "plan"}},
    )
    _write(
        Path.home() / ".deepcode" / "settings.json",
        {"permissions": {"defaultMode": "askAll"}},
    )
    assert doctor.resolve_default_mode(str(workspace), trusted=False) == (
        "default",
        "user.permissions.defaultMode",
    )
    (Path.home() / ".deepcode" / "settings.json").unlink()
    assert doctor.resolve_default_mode(str(workspace), trusted=False) == (
        "full_auto",
        "built_in (allow all)",
    )


def test_environment_override_wins_and_unknown_values_fall_to_default(
    monkeypatch, tmp_path
):
    _home(monkeypatch, tmp_path)
    workspace = str(tmp_path / "ws")
    monkeypatch.setenv("DEEPCODE_PERMISSION_MODE", "plan")
    assert doctor.resolve_default_mode(workspace, trusted=True) == (
        "plan",
        "environment",
    )
    monkeypatch.setenv("DEEPCODE_PERMISSION_MODE", "not-a-mode")
    assert doctor.resolve_default_mode(workspace, trusted=True) == (
        "default",
        "environment (unrecognized, kernel falls back to default)",
    )


def test_last_log_posture_cuts_the_mapping_at_its_brace(tmp_path):
    log = tmp_path / "service.log"
    log.write_text(
        "08:00:00 | INFO | core.agent_setup:622 - security posture: "
        "{'permission_mode': 'full_auto', 'filesystem_fence': False}\r\n"
        "08:00:01 | WARNING | core.agent_setup:630 - sandbox requested ...\n",
        encoding="utf-8",
    )
    assert doctor._last_log_posture(log) == {
        "permission_mode": "full_auto",
        "filesystem_fence": False,
    }


def test_last_log_posture_ignores_a_missing_or_malformed_line(tmp_path):
    missing = tmp_path / "absent.log"
    assert doctor._last_log_posture(missing) is None
    malformed = tmp_path / "bad.log"
    malformed.write_text("security posture: not-a-mapping\n", encoding="utf-8")
    assert doctor._last_log_posture(malformed) is None


def test_security_section_reports_the_windows_gap(monkeypatch, tmp_path):
    _home(monkeypatch, tmp_path)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    monkeypatch.setattr(doctor, "sandbox_backend", lambda: "job")
    monkeypatch.delenv(doctor.STRICT_WRITE_FENCE_ENV, raising=False)
    config = load_config_for_workspace(str(workspace))
    section = doctor._security_section(config, str(workspace), trusted=True)
    assert section["ok"] is True
    assert section["permission_mode"] == "full_auto"
    assert section["command_sandbox"] is True
    assert section["filesystem_fence"] is False
    assert section["permission_rules"]["deny"] == 0
    assert section["anomaly_screen"]["threshold"] > 0
    assert "NOT fenced" in section["sandbox_backend_description"]


def test_security_section_reports_the_strict_opt_in(monkeypatch, tmp_path):
    _home(monkeypatch, tmp_path)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    monkeypatch.setattr(doctor, "sandbox_backend", lambda: "job")
    monkeypatch.setenv(doctor.STRICT_WRITE_FENCE_ENV, "strict")
    config = load_config_for_workspace(str(workspace))
    section = doctor._security_section(config, str(workspace), trusted=True)
    assert section["strict_write_fence"] is True


def test_build_report_never_contains_credentials(monkeypatch, tmp_path):
    _home(monkeypatch, tmp_path)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    # Point the database at a scratch path so the real one is not opened.
    database = tmp_path / "state" / "deepcode.sqlite3"
    monkeypatch.setattr(doctor, "default_database_path", lambda: database)
    report = doctor.build_report(str(workspace))
    text = json.dumps(report)
    assert "sk-" not in text
    assert report["runtime"]["workspace"] == str(workspace.resolve())
    assert report["database"]["exists"] is False


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))


# ---- MCP process matching and approval history ----------------------------

from types import SimpleNamespace  # noqa: E402


def _stdio(command: str, *args: str) -> SimpleNamespace:
    return SimpleNamespace(type="stdio", command=command, args=args, enabled=True)


def test_match_mcp_processes_uses_script_paths_not_the_interpreter():
    servers = {
        "verifier": _stdio(
            "C:/python.exe", "C:/deepcode/core/mcp_servers/verifier_mcp_server.py"
        ),
        "bounty": _stdio(
            "C:/python.exe", "C:/deepcode/deepcode_security/mcp_servers/bounty_mcp.py"
        ),
        "codegraph": _stdio("C:/npm/codegraph.cmd", "serve", "--mcp"),
    }
    processes = [
        {
            "pid": 10,
            "ppid": 5,
            "name": "python.exe",
            "cmdline": [
                "C:/python.exe",
                "C:/deepcode/deepcode_security/mcp_servers/bounty_mcp.py",
            ],
        },
        {
            "pid": 11,
            "ppid": 5,
            "name": "python.exe",
            "cmdline": ["C:/python.exe", "-c", "print('bounty_mcp.py is not run')"],
        },
        {
            "pid": 12,
            "ppid": 7,
            "name": "node.exe",
            "cmdline": ["node", "C:/npm/node_modules/codegraph/cli.js", "serve"],
        },
    ]
    matches = doctor.match_mcp_processes(servers, processes)
    assert [entry["pid"] for entry in matches["bounty"]] == [10]
    assert matches["verifier"] == []
    # A Python one-liner that merely mentions the file name is not a match.
    assert all(entry["pid"] != 11 for entry in matches["bounty"])
    assert [entry["pid"] for entry in matches["codegraph"]] == [12]


def test_match_mcp_processes_flags_a_dead_parent():
    servers = {"verifier": _stdio("C:/python.exe", "C:/srv/verifier_mcp_server.py")}
    processes = [
        {
            "pid": 20,
            "ppid": 9999,
            "name": "python.exe",
            "cmdline": ["C:/python.exe", "C:/srv/verifier_mcp_server.py"],
        }
    ]
    matches = doctor.match_mcp_processes(servers, processes)
    assert matches["verifier"][0]["parent_alive"] is False


def _event_db(path: Path) -> None:
    now = datetime.now(timezone.utc)
    requested_at = (now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    resolved_at = (now - timedelta(minutes=55)).strftime("%Y-%m-%dT%H:%M:%SZ")
    connection = sqlite3.connect(path)
    connection.execute(
        "CREATE TABLE event_log (id TEXT, thread_id TEXT, sequence INTEGER, "
        "type TEXT, turn_id TEXT, item_id TEXT, timestamp TEXT, payload_json TEXT)"
    )
    requested = {
        "approval": {
            "id": "apr_1",
            "threadId": "thread-abcdef12",
            "category": "command",
            "status": "pending",
            "requestedAt": requested_at,
            "request": {
                "toolName": "bash",
                "arguments": {"command": "curl -u secret-token https://x"},
                "reason": "flagged by the tool-call anomaly screen (score 0.95): "
                "argument entropy: high-entropy token",
            },
        }
    }
    resolved = json.loads(json.dumps(requested))
    resolved["approval"]["status"] = "approved_session"
    connection.execute(
        "INSERT INTO event_log VALUES (?,?,?,?,?,?,?,?)",
        (
            "e1",
            "thread-abcdef12",
            1,
            "approval.requested",
            None,
            None,
            requested_at,
            json.dumps(requested),
        ),
    )
    connection.execute(
        "INSERT INTO event_log VALUES (?,?,?,?,?,?,?,?)",
        (
            "e2",
            "thread-abcdef12",
            2,
            "approval.resolved",
            None,
            None,
            resolved_at,
            json.dumps(resolved),
        ),
    )
    connection.commit()
    connection.close()


def test_approvals_section_aggregates_without_leaking_arguments(tmp_path):
    database = tmp_path / "deepcode.sqlite3"
    _event_db(database)
    section = doctor._approvals_section(database)
    assert section["available"] is True
    assert section["total"] == 1
    assert section["statuses"] == {"approved_session": 1}
    assert section["categories"] == {"command": 1}
    assert section["tools"] == {"bash": 1}
    assert list(section["reasons"]) == [
        "flagged by the tool-call anomaly screen (score 0.95)"
    ]
    text = json.dumps(section)
    assert "secret-token" not in text
    assert "curl" not in text


def test_approvals_section_is_quiet_without_an_event_log(tmp_path):
    database = tmp_path / "empty.sqlite3"
    sqlite3.connect(database).close()
    section = doctor._approvals_section(database)
    assert section["ok"] is True
    assert section["available"] is False
    assert section["total"] == 0


def _session_db(path: Path) -> None:
    now = datetime.now(timezone.utc)
    earlier = (now - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    later = (now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    stale = (now - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    connection = sqlite3.connect(path)
    connection.execute(
        "CREATE TABLE threads (id TEXT, title TEXT, model TEXT, updated_at TEXT)"
    )
    connection.execute("CREATE TABLE turns (id TEXT, thread_id TEXT)")
    connection.execute(
        "CREATE TABLE event_log (thread_id TEXT, type TEXT, timestamp TEXT, "
        "payload_json TEXT)"
    )
    connection.execute(
        "INSERT INTO threads VALUES ('thread-1111aaaa', 'secret title', "
        "'deepseek-flash', ?)",
        (earlier,),
    )
    for ordinal in range(3):
        connection.execute(
            "INSERT INTO turns VALUES (?, 'thread-1111aaaa')", (f"t{ordinal}",)
        )
    for timestamp, prompt, cached in (
        (earlier, 100_000, 99_000),
        (later, 350_000, 349_000),
    ):
        connection.execute(
            "INSERT INTO event_log VALUES (?, 'turn.usage.recorded', ?, ?)",
            (
                "thread-1111aaaa",
                timestamp,
                json.dumps(
                    {"usage": {"prompt_tokens": prompt, "cached_tokens": cached}}
                ),
            ),
        )
    # Outside the window: must not become the "latest" evidence.
    connection.execute(
        "INSERT INTO event_log VALUES (?, 'turn.usage.recorded', ?, ?)",
        (
            "thread-1111aaaa",
            stale,
            json.dumps({"usage": {"prompt_tokens": 900_000}}),
        ),
    )
    connection.commit()
    connection.close()


def test_sessions_section_reports_latest_context_and_warns(tmp_path):
    database = tmp_path / "deepcode.sqlite3"
    _session_db(database)
    section = doctor._sessions_section(database)
    assert section["available"] is True
    assert section["threads"] == 1
    assert section["turns"] == 3
    assert section["events"] == 3
    entry = section["top"][0]
    assert entry["thread"] == "thread-1"
    assert entry["prompt_tokens"] == 350_000
    assert entry["cached_tokens"] == 349_000
    assert entry["responses"] == 2
    assert entry["model"] == "deepseek-flash"
    assert entry["turns"] == 3
    assert any(
        "largest 350,000 on thread-1" in warning for warning in section["warnings"]
    )
    text = json.dumps(section)
    assert "secret title" not in text


def test_sessions_section_is_quiet_without_a_projection(tmp_path):
    database = tmp_path / "empty.sqlite3"
    sqlite3.connect(database).close()
    section = doctor._sessions_section(database)
    assert section["ok"] is True
    assert section["available"] is False
    assert section["warnings"] == []


def test_safe_reason_keeps_only_the_leading_clause():
    assert doctor._safe_reason("default mode: something happened") == "default mode"
    assert doctor._safe_reason("") == "unspecified"
    assert doctor._safe_reason(None) == "unspecified"
    long = "x" * 200
    assert len(doctor._safe_reason(long)) == 80


def test_build_report_links_anomaly_prompts_to_the_kill_switch(monkeypatch, tmp_path):
    monkeypatch.setattr(
        doctor,
        "_database_section",
        lambda database, workspace: {
            "ok": True,
            "workspace_trust": "unknown",
            "exists": False,
        },
    )
    monkeypatch.setattr(
        doctor,
        "_configuration_section",
        lambda workspace: ({"ok": True, "mcp_servers": 0}, None),
    )
    monkeypatch.setattr(
        doctor,
        "_security_section",
        lambda *args, **kwargs: {
            "ok": True,
            "permission_mode": "default",
            "turn_permission_mode": "default",
            "command_sandbox": False,
            "anomaly_screen": {"disabled": False},
        },
    )
    monkeypatch.setattr(
        doctor,
        "_service_section",
        lambda database: {
            "ok": True,
            "record": None,
            "running": False,
            "running_posture": None,
            "log": "service.log",
        },
    )
    monkeypatch.setattr(
        doctor,
        "_mcp_section",
        lambda config: {
            "ok": True,
            "available": False,
            "configured": 0,
            "running": 0,
            "servers": [],
            "warnings": [],
        },
    )
    monkeypatch.setattr(
        doctor,
        "_approvals_section",
        lambda database: {
            "ok": True,
            "available": True,
            "window_days": 7,
            "total": 10,
            "statuses": {},
            "categories": {},
            "tools": {},
            "reasons": {
                "flagged by the tool-call anomaly screen (score 0.9)": 4,
                "default mode": 6,
            },
            "recent": [],
        },
    )
    monkeypatch.setattr(doctor, "default_database_path", lambda: tmp_path / "db")
    report = doctor.build_report(str(tmp_path))
    assert any("accounted for 4 of 10 approvals" in item for item in report["warnings"])


def test_build_report_warns_when_the_service_did_not_reload_the_mode(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(
        doctor,
        "_database_section",
        lambda database, workspace: {
            "ok": True,
            "workspace_trust": "unknown",
            "exists": False,
        },
    )
    monkeypatch.setattr(
        doctor,
        "_configuration_section",
        lambda workspace: ({"ok": True, "mcp_servers": 0}, None),
    )
    monkeypatch.setattr(
        doctor,
        "_security_section",
        lambda *args, **kwargs: {
            "ok": True,
            "permission_mode": "accept_edits",
            "turn_permission_mode": "accept_edits",
            "command_sandbox": False,
            "anomaly_screen": {"disabled": True},
        },
    )
    monkeypatch.setattr(
        doctor,
        "_service_section",
        lambda database: {
            "ok": True,
            "record": None,
            "running": True,
            "ready": 200,
            "running_posture": {"permission_mode": "full_auto"},
            "log": "service.log",
        },
    )
    monkeypatch.setattr(
        doctor,
        "_mcp_section",
        lambda config: {"ok": True, "warnings": []},
    )
    monkeypatch.setattr(
        doctor,
        "_approvals_section",
        lambda database: {"ok": True, "available": False},
    )
    monkeypatch.setattr(doctor, "default_database_path", lambda: tmp_path / "db")
    report = doctor.build_report(str(tmp_path))
    assert any(
        "start a new session" in item and "full_auto" in item
        for item in report["warnings"]
    )


def test_build_report_includes_health_guardrail_docs_and_specs(monkeypatch, tmp_path):
    _home(monkeypatch, tmp_path)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    monkeypatch.setattr(
        doctor, "default_database_path", lambda: tmp_path / "state" / "deepcode.sqlite3"
    )
    report = doctor.build_report(str(workspace))
    assert set(report["health"]) >= {"ok", "exit_code", "layers"}
    assert any(layer["name"] == "workspace" for layer in report["health"]["layers"])
    assert report["guardrail"]["verdict"] in {"clean", "review", "attention"}
    assert report["llm_docs"]["exists"] is False
    assert report["module_specs"]["ok"] is True
    assert report["module_specs"]["count"] >= 1
    assert report["support_bundle"] is None


def test_guardrail_section_feeds_anomaly_prompts_as_flagged_calls():
    reason = "flagged by the tool-call anomaly screen (score 0.95)"
    approvals = {
        "reasons": {reason: 2, "default mode": 3},
        "recent": [{"reason": reason, "tool": "bash"}],
    }
    section = doctor._guardrail_section(
        approvals, {"anomaly_screen": {"disabled": False}}
    )
    assert section["verdict"] == "attention"
    assert section["counts"]["tool_calls"] == 2
    assert section["tool_calls"][0]["name"] == "bash"
    clean = doctor._guardrail_section(
        {"reasons": {"default mode": 1}, "recent": []}, {"anomaly_screen": {}}
    )
    assert clean["verdict"] == "clean" and clean["counts"]["tool_calls"] == 0


def test_run_writes_support_bundle(monkeypatch, tmp_path, capsys):
    _home(monkeypatch, tmp_path)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    monkeypatch.setattr(
        doctor, "default_database_path", lambda: tmp_path / "state" / "deepcode.sqlite3"
    )
    bundle = tmp_path / "out" / "bundle.tar.gz"
    doctor.run(["-C", str(workspace), "--json", "--write-bundle", str(bundle)])
    assert bundle.is_file() and bundle.stat().st_size > 0
    report = json.loads(capsys.readouterr().out)
    assert report["support_bundle"]["ok"] is True
    assert report["support_bundle"]["path"] == str(bundle)
    assert report["support_bundle"]["bytes"] > 0
