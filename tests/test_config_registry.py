"""Read-only configuration registry and legacy-entry audit."""

from __future__ import annotations

import json

from core.config_registry import audit_config, config_sources


def test_config_sources_lists_roles_and_existence(tmp_path):
    workspace = tmp_path / "ws"
    (workspace / ".deepcode").mkdir(parents=True)
    home = tmp_path / "home"
    home.mkdir()
    (home / "deepcode_config.json").write_text("{}", encoding="utf-8")
    (workspace / ".deepcode" / "settings.json").write_text("{}", encoding="utf-8")
    sources = config_sources(workspace, home=home)
    by_key = {(item["scope"], item["kind"]): item for item in sources}
    assert by_key[("user", "runtime-config")]["exists"] is True
    assert by_key[("project", "deepcode-settings")]["exists"] is True
    assert any(s["scope"] == "user" and s["kind"] == "hooks" for s in sources)
    assert any(s["kind"] == "skills-dir" for s in sources)
    assert any(s["kind"] == "agents-dir" for s in sources)


def test_audit_flags_legacy_hooks_block_in_deepcode_settings(tmp_path):
    workspace = tmp_path / "ws"
    (workspace / ".deepcode").mkdir(parents=True)
    home = tmp_path / "home"
    home.mkdir()
    settings = workspace / ".deepcode" / "settings.json"
    settings.write_text(
        json.dumps({"hooks": {"PreToolUse": []}, "//hooks-note": "dead"}),
        encoding="utf-8",
    )
    audit = audit_config(workspace, home=home)
    codes = [issue["code"] for issue in audit["issues"]]
    assert "legacy_hooks_in_settings" in codes
    assert audit["ok"] is True  # warnings only

    settings.write_text(json.dumps({"permissions": {"defaultMode": "allowAll"}}), encoding="utf-8")
    assert audit_config(workspace, home=home)["issues"] == []


def test_audit_flags_canonical_mcp_drift(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    canonical = {
        "mcpServers": {
            "alpha": {"command": "C:/py.exe", "args": ["a.py"]},
            "beta": {"command": "C:/py.exe", "args": ["b.py"]},
        }
    }
    (workspace / "mcp_servers_canonical.json").write_text(
        json.dumps(canonical), encoding="utf-8"
    )
    (workspace / "settings.json").write_text(json.dumps(canonical), encoding="utf-8")
    (workspace / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"alpha": {"command": "C:/py.exe", "args": ["a.py"]}}}),
        encoding="utf-8",
    )
    audit = audit_config(workspace, home=home)
    drift = [issue for issue in audit["issues"] if issue["code"] == "mcp_canonical_drift"]
    assert len(drift) == 1
    assert drift[0]["path"].endswith(".mcp.json")
    assert "missing=['beta']" in drift[0]["message"]


def test_audit_reports_runtime_and_host_mcp_names(tmp_path):
    workspace = tmp_path / "ws"
    (workspace / ".deepcode").mkdir(parents=True)
    home = tmp_path / "home"
    home.mkdir()
    (home / "deepcode_config.json").write_text(
        json.dumps({"mcpServers": {"bounty": {"command": "x"}, "//comment": {}}}),
        encoding="utf-8",
    )
    (workspace / ".deepcode" / "settings.json").write_text(
        json.dumps({"mcpServers": {"bounty-mcp": {"command": "x"}}}),
        encoding="utf-8",
    )
    audit = audit_config(workspace, home=home)
    assert audit["mcp"]["runtime_servers"] == ["bounty"]
    assert audit["mcp"]["project_settings_servers"] == ["bounty-mcp"]


def test_audit_exposes_effective_mcp_plan_and_unapproved_issue(tmp_path):
    workspace = tmp_path / "ws"
    (workspace / ".deepcode").mkdir(parents=True)
    home = tmp_path / "home"
    home.mkdir()
    (home / "deepcode_config.json").write_text(
        json.dumps({"mcpServers": {"bounty": {"command": "x"}}}),
        encoding="utf-8",
    )
    (workspace / ".deepcode" / "settings.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "router-mcp": {"command": "legacy-router", "args": []},
                    "bad": {"command": "x", "env": {"API_KEY": "literal"}},
                }
            }
        ),
        encoding="utf-8",
    )
    (workspace / ".mcp.json").write_text(
        json.dumps(
            {"mcpServers": {"unapproved": {"command": "npx", "args": ["u"]}}}
        ),
        encoding="utf-8",
    )
    audit = audit_config(workspace, home=home)
    codes = [issue["code"] for issue in audit["issues"]]
    assert "mcp_project_json_unapproved" in codes
    assert "mcp_legacy_host_settings_ignored" in codes
    assert audit["mcp"]["effective_servers"] == ["bounty", "router"]
    assert any("not approved" in d for d in audit["mcp"]["resolver_diagnostics"])


def _seed_skill(root, name, body="skill body"):
    directory = root / name
    directory.mkdir(parents=True)
    (directory / "SKILL.md").write_text(body, encoding="utf-8")


def test_audit_detects_skill_and_agent_copy_drift(tmp_path):
    workspace = tmp_path / "ws"
    home = tmp_path / "home"
    _seed_skill(workspace / ".deepcode" / "skills", "alpha", "project version")
    _seed_skill(home / "skills", "alpha", "user drifted version")
    # Same file content: not drift.
    _seed_skill(workspace / ".deepcode" / "skills", "same", "identical")
    _seed_skill(home / "skills", "same", "identical")
    agents_project = workspace / ".deepcode" / "agents"
    agents_user = home / "agents"
    agents_project.mkdir(parents=True)
    agents_user.mkdir(parents=True)
    (agents_project / "finder.md").write_text("project role", encoding="utf-8")
    (agents_user / "finder.md").write_text("user role", encoding="utf-8")

    audit = audit_config(workspace, home=home)
    codes = [issue["code"] for issue in audit["issues"]]
    assert codes.count("skill_user_copy_drift") == 1
    assert codes.count("agent_user_copy_drift") == 1
    statuses = {item["name"]: item["status"] for item in audit["mounts"]["skills"]}
    assert statuses == {"alpha": "drift", "same": "ok"}


def test_audit_detects_broken_user_mount_link(tmp_path):
    workspace = tmp_path / "ws"
    home = tmp_path / "home"
    user_skills = home / "skills"
    user_skills.mkdir(parents=True)
    link = user_skills / "ghost"
    target = tmp_path / "missing-target"
    try:
        link.symlink_to(target, target_is_directory=True)
    except (OSError, NotImplementedError):
        import pytest

        pytest.skip("symlink creation requires privileges on this platform")

    audit = audit_config(workspace, home=home)
    broken = [
        issue for issue in audit["issues"] if issue["code"] == "skill_mount_broken"
    ]
    assert len(broken) == 1
    assert broken[0]["path"].endswith("ghost")
