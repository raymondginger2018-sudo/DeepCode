"""Headless CLI flags compose onto the Session's preset snapshot.

``--allowedTools``/``--disallowedTools``/``--append-system-prompt`` are
persisted with the Session (as the same by-value preset snapshot presets
use), so a resumed Session keeps exactly the composition it started with.
"""

from pathlib import Path

import pytest

from core.agent_presets import METADATA_KEY as PRESET_METADATA_KEY
from core.application import DeepCodeApplication
from core.application.errors import InvalidArgumentError
from core.domain import TrustState

_PRESET_BODY = (
    "---\n"
    "name: reviewer\n"
    "description: Reads code and reports\n"
    "tools: read, grep\n"
    "disallowedTools: bash\n"
    "---\n"
    "You review code carefully.\n"
)


def _application(tmp_path: Path, monkeypatch, *, preset: bool = False):
    monkeypatch.setenv("DEEPCODE_HOME", str(tmp_path / "home"))
    workspace = tmp_path / "ws"
    workspace.mkdir()
    if preset:
        presets = workspace / ".agents" / "presets"
        presets.mkdir(parents=True)
        (presets / "reviewer.md").write_text(_PRESET_BODY, encoding="utf-8")
    application = DeepCodeApplication.open(tmp_path / "state.sqlite3")
    project = application.projects.add(str(workspace), trust_state=TrustState.TRUSTED)
    return application, project


def _stored(application: DeepCodeApplication, thread_id: str):
    session = application.session_store.get_session(thread_id)
    assert session is not None
    return session.metadata.get(PRESET_METADATA_KEY)


def test_allowed_and_disallowed_tools_without_a_preset(tmp_path, monkeypatch):
    application, project = _application(tmp_path, monkeypatch)

    thread = application.threads.start(
        project.id,
        title="Restricted",
        session_kind="headless",
        inherit_default_preset=False,
        allowed_tools=("Read", "Grep"),
        disallowed_tools=("Bash", "read"),
    )

    stored = _stored(application, thread.id)
    assert stored["id"] == "cli"
    assert stored["tools"] == ["read", "grep"]
    assert stored["disallowedTools"] == ["bash", "read"]
    assert stored["prompt"] == ""


def test_cli_allowlist_only_narrows_an_existing_preset(tmp_path, monkeypatch):
    application, project = _application(tmp_path, monkeypatch, preset=True)

    thread = application.threads.start(
        project.id,
        title="Narrowed",
        agent_preset="reviewer",
        allowed_tools=("read", "bash"),
    )

    stored = _stored(application, thread.id)
    assert stored["id"] == "reviewer"
    # Preset already allowed read+grep and denied bash: only read survives.
    assert stored["tools"] == ["read"]
    assert stored["disallowedTools"] == ["bash"]
    assert "review code carefully" in stored["prompt"]


def test_append_system_prompt_extends_the_session_prompt(tmp_path, monkeypatch):
    application, project = _application(tmp_path, monkeypatch, preset=True)

    with_preset = application.threads.start(
        project.id,
        title="Appended",
        agent_preset="reviewer",
        append_system_prompt="Answer in Chinese.",
    )
    stored = _stored(application, with_preset.id)
    assert "review code carefully" in stored["prompt"]
    assert stored["prompt"].rstrip().endswith("Answer in Chinese.")

    bare = application.threads.start(
        project.id,
        title="Bare append",
        session_kind="headless",
        inherit_default_preset=False,
        append_system_prompt="Be terse.",
    )
    stored_bare = _stored(application, bare.id)
    assert stored_bare["id"] == "cli"
    assert stored_bare["prompt"] == "Be terse."


def test_blank_append_and_empty_tool_lists_do_not_create_a_snapshot(
    tmp_path, monkeypatch
):
    application, project = _application(tmp_path, monkeypatch)

    thread = application.threads.start(
        project.id,
        title="Plain",
        session_kind="headless",
        inherit_default_preset=False,
        allowed_tools=(),
        disallowed_tools=None,
        append_system_prompt="   ",
    )

    assert _stored(application, thread.id) is None


def test_oversized_append_system_prompt_is_rejected(tmp_path, monkeypatch):
    application, project = _application(tmp_path, monkeypatch)

    with pytest.raises(InvalidArgumentError):
        application.threads.start(
            project.id,
            title="Too long",
            session_kind="headless",
            inherit_default_preset=False,
            append_system_prompt="x" * 200_001,
        )
