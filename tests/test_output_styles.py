"""Claude Code output styles: discovery, selection and composition."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from core.agent_presets import METADATA_KEY as PRESET_METADATA_KEY
from core.agent_presets import AgentPresetSnapshot
from core.application import DeepCodeApplication
from core.domain import TrustState
from core.harness.output_styles import (
    OutputStyleError,
    load_output_styles,
    resolve_output_style,
    write_output_style_setting,
)

_STYLE = """\
---
name: {name}
description: {description}
keep-coding-instructions: {keep}
---
{prompt}
"""


def _home(tmp_path: Path, monkeypatch, settings: dict | None = None) -> Path:
    home = tmp_path / "claude"
    home.mkdir()
    if settings is not None:
        (home / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home))
    return home


def _write_style(root: Path, name: str, *, text: str, keep: bool = False) -> None:
    directory = root / "output-styles"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{name}.md").write_text(
        _STYLE.format(
            name=name,
            description=f"{name} description",
            keep="true" if keep else "false",
            prompt=text,
        ),
        encoding="utf-8",
    )


def test_builtin_styles_are_always_available(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch)
    styles = load_output_styles(None)
    assert {"default", "explanatory", "learning"} <= set(styles)
    assert styles["default"].prompt == ""
    assert "educational" in styles["explanatory"].description.lower()


def test_user_style_is_discovered(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    _write_style(home, "Concise", text="Answer in three sentences.", keep=True)

    style = resolve_output_style(None, name="Concise")
    assert style.prompt == "Answer in three sentences."
    assert style.keep_coding_instructions is True
    assert style.description == "Concise description"


def test_project_styles_load_only_trusted_and_win_collisions(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _write_style(home, "Concise", text="user text")
    _write_style(workspace / ".claude", "Concise", text="project text")
    _write_style(workspace / ".claude", "Extra", text="project only")

    untrusted = load_output_styles(str(workspace), project_trusted=False)
    assert untrusted["concise"].prompt == "user text"
    assert "extra" not in untrusted

    trusted = load_output_styles(str(workspace), project_trusted=True)
    assert trusted["concise"].prompt == "project text"
    assert trusted["extra"].prompt == "project only"


def test_settings_select_a_style_and_project_overrides_when_trusted(
    tmp_path, monkeypatch
):
    home = _home(tmp_path, monkeypatch, {"outputStyle": "Concise"})
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _write_style(home, "Concise", text="user text")
    _write_style(workspace / ".claude", "Extra", text="extra text")
    (workspace / ".claude").mkdir(exist_ok=True)
    (workspace / ".claude" / "settings.json").write_text(
        json.dumps({"outputStyle": "Extra"}), encoding="utf-8"
    )

    assert resolve_output_style(str(workspace), project_trusted=False).name == "Concise"
    assert resolve_output_style(str(workspace), project_trusted=True).name == "Extra"


def test_unknown_style_reports_the_roster(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch)
    with pytest.raises(OutputStyleError, match="available"):
        resolve_output_style(None, name="Nope")


def test_keep_coding_instructions_defaults_to_false(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    style_dir = home / "output-styles"
    style_dir.mkdir()
    (style_dir / "custom.md").write_text("---\nname: Custom\n---\nBody", encoding="utf-8")
    assert resolve_output_style(None, name="Custom").keep_coding_instructions is False


def test_write_setting_preserves_other_keys_without_a_bom(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch, {"model": "deepseek-v4-flash", "permissions": {}})
    path = write_output_style_setting("Explanatory")
    raw = path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    data = json.loads(raw.decode("utf-8"))
    assert data["outputStyle"] == "Explanatory"
    assert data["model"] == "deepseek-v4-flash"
    assert data["permissions"] == {}


def test_composition_appends_or_replaces():
    base = AgentPresetSnapshot(id="cli")
    appended = base.with_output_style(name="Explanatory", prompt="STYLE", keep=True)
    assert appended.compose_system_prompt("BASE") == "BASE\n\nSTYLE"

    replaced = base.with_output_style(name="Custom", prompt="STYLE", keep=False)
    assert replaced.compose_system_prompt("BASE") == "STYLE"

    persona = AgentPresetSnapshot(id="preset", prompt="PERSONA")
    styled = persona.with_output_style(name="Custom", prompt="STYLE", keep=False)
    assert styled.compose_system_prompt("BASE") == "STYLE\n\n## Persona\nPERSONA"

    cleared = appended.with_output_style(name=None, prompt="", keep=True)
    assert cleared.compose_system_prompt("BASE") == "BASE"

    payload = appended.to_metadata()
    assert payload["outputStyle"] == "Explanatory"
    roundtrip = AgentPresetSnapshot.from_metadata(payload)
    assert roundtrip is not None
    assert roundtrip.fingerprint() == appended.fingerprint()


def _application(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("DEEPCODE_HOME", str(tmp_path / "deepcode-home"))
    workspace = tmp_path / "ws"
    workspace.mkdir()
    application = DeepCodeApplication.open(tmp_path / "state.sqlite3")
    project = application.projects.add(str(workspace), trust_state=TrustState.TRUSTED)
    return application, project, workspace


def test_thread_start_bakes_the_selected_style(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch, {"outputStyle": "Explanatory"})
    application, project, _workspace = _application(tmp_path, monkeypatch)

    thread = application.threads.start(project.id, title="Styled")

    session = application.session_store.get_session(thread.id)
    assert session is not None
    stored = session.metadata.get(PRESET_METADATA_KEY)
    assert stored["outputStyle"] == "Explanatory"
    assert "Explanatory mode" in stored["outputStylePrompt"]
    assert stored["outputStyleKeep"] is True


def test_set_output_style_switches_mid_session_and_clears(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    _write_style(home, "Concise", text="Be brief.", keep=True)
    application, project, _workspace = _application(tmp_path, monkeypatch)
    thread = application.threads.start(project.id, title="Styled")
    session = application.session_store.get_session(thread.id)
    assert session is not None
    assert session.metadata.get("project_trusted") is True

    application.threads.set_output_style(thread.id, "Concise")
    session = application.session_store.get_session(thread.id)
    assert session is not None
    stored = session.metadata.get(PRESET_METADATA_KEY)
    assert stored["outputStyle"] == "Concise"
    assert stored["outputStylePrompt"] == "Be brief."

    application.threads.set_output_style(thread.id, "default")
    session = application.session_store.get_session(thread.id)
    assert session is not None
    stored = session.metadata.get(PRESET_METADATA_KEY)
    assert stored.get("outputStyle") is None
    assert not stored.get("outputStylePrompt")

    with pytest.raises(Exception):
        application.threads.set_output_style(thread.id, "Nope")
