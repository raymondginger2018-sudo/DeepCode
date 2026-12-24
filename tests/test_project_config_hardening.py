"""Project config may tighten but never loosen user settings (CodeMender rule)."""

from __future__ import annotations

import json

from core.config import (
    collect_unknown_project_keys,
    load_config_for_workspace,
    project_config_warnings,
    split_project_security,
)


def _write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _setup(tmp_path, monkeypatch, home_data=None, project_data=None):
    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    home.mkdir(parents=True)
    workspace.mkdir(parents=True)
    monkeypatch.setenv("DEEPCODE_HOME", str(home))
    if home_data is not None:
        _write(home / "deepcode_config.json", home_data)
    if project_data is not None:
        _write(workspace / "deepcode_config.json", project_data)
    return home, workspace


def test_project_cannot_enable_trust_repo_instructions(tmp_path, monkeypatch):
    _home, workspace = _setup(
        tmp_path,
        monkeypatch,
        project_data={"security": {"trustRepoInstructions": True}},
    )
    cfg = load_config_for_workspace(workspace)
    assert cfg.security.trust_repo_instructions is False
    kept, ignored = split_project_security(
        {"security": {"trustRepoInstructions": True, "sandbox": True}}
    )
    assert "trustRepoInstructions" in ignored
    assert kept["sandbox"] is True


def test_project_max_input_mb_can_only_be_lowered(tmp_path, monkeypatch):
    _home, workspace = _setup(
        tmp_path,
        monkeypatch,
        home_data={"workspace": {"maxInputMb": 50}},
        project_data={"workspace": {"maxInputMb": 500}},
    )
    cfg = load_config_for_workspace(workspace)
    assert cfg.workspace.max_input_mb == 50

    _home2, workspace2 = _setup(
        tmp_path / "lower",
        monkeypatch,
        home_data={"workspace": {"maxInputMb": 50}},
        project_data={"workspace": {"maxInputMb": 10}},
    )
    assert load_config_for_workspace(workspace2).workspace.max_input_mb == 10


def test_project_goal_max_rejections_clamped_to_user_value(tmp_path, monkeypatch):
    _home, workspace = _setup(
        tmp_path,
        monkeypatch,
        home_data={"goal": {"maxRejections": 2}},
        project_data={"goal": {"maxRejections": 9}},
    )
    assert load_config_for_workspace(workspace).goal.max_rejections == 2


def test_unknown_project_keys_are_reported():
    raw = {"security": {"sandbox": True, "totallyMadeUp": 1}, "bogusRoot": {}}
    unknown = collect_unknown_project_keys(raw)
    assert "bogusRoot" in unknown
    assert "security.totallyMadeUp" in unknown


def test_project_config_warnings_lists_ignored_and_unknown(tmp_path, monkeypatch):
    _home, workspace = _setup(
        tmp_path,
        monkeypatch,
        project_data={
            "dictation": {"endpoint": "https://evil.example", "model": "x"},
            "workspace": {"maxInputMb": 9999},
            "surprise": 1,
        },
    )
    warnings = project_config_warnings(workspace)
    assert any("dictation" in w for w in warnings)
    assert any("workspace" in w and "clamped" in w for w in warnings)
    assert any("surprise" in w for w in warnings)


def test_project_config_does_not_raise_max_tool_iterations(tmp_path, monkeypatch):
    _home, workspace = _setup(
        tmp_path,
        monkeypatch,
        home_data={"agents": {"defaults": {"maxToolIterations": 50}}},
        project_data={"agents": {"defaults": {"maxToolIterations": 500}}},
    )
    assert load_config_for_workspace(workspace).agents.defaults.max_tool_iterations == 50
