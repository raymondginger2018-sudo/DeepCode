"""Editing user/project hooks.json through the ExtensionService."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from core.application.errors import InvalidArgumentError
from core.application.extension_service import ExtensionService


def _service(tmp_path: Path) -> ExtensionService:
    service = ExtensionService(projects=None, skills=None)  # type: ignore[arg-type]
    service.hooks = lambda project_id: None  # type: ignore[method-assign]
    service._project_root = lambda project_id: tmp_path  # type: ignore[method-assign]
    return service


def _read(tmp_path: Path) -> dict:
    return json.loads((tmp_path / ".deepcode" / "hooks.json").read_text("utf-8"))


def test_upsert_appends_matcher_group(tmp_path: Path) -> None:
    service = _service(tmp_path)
    service.upsert_hook(
        "proj_demo",
        event="PreToolUse",
        matcher="Bash",
        handler={"type": "command", "command": "echo guard", "timeout": 30},
        scope="project",
    )
    data = _read(tmp_path)
    assert data == {
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "Bash",
                    "hooks": [
                        {"type": "command", "command": "echo guard", "timeout": 30}
                    ],
                }
            ]
        }
    }


def test_upsert_replaces_index_and_preserves_other_keys(tmp_path: Path) -> None:
    path = tmp_path / ".deepcode" / "hooks.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "disableAllHooks": False,
                "hooks": {
                    "Stop": [{"hooks": [{"type": "command", "command": "echo stop"}]}],
                    "PreToolUse": [{"matcher": "Edit", "hooks": []}],
                },
            }
        ),
        encoding="utf-8",
    )
    service = _service(tmp_path)
    service.upsert_hook(
        "proj_demo",
        event="PreToolUse",
        matcher="Write",
        handler={"type": "prompt", "prompt": "check this"},
        scope="project",
        index=0,
    )
    data = _read(tmp_path)
    assert data["disableAllHooks"] is False
    assert data["hooks"]["Stop"][0]["hooks"][0]["command"] == "echo stop"
    assert data["hooks"]["PreToolUse"] == [
        {
            "matcher": "Write",
            "hooks": [{"type": "prompt", "prompt": "check this"}],
        }
    ]


def test_remove_drops_group_and_empty_event(tmp_path: Path) -> None:
    service = _service(tmp_path)
    service.upsert_hook(
        "proj_demo",
        event="SessionStart",
        matcher="",
        handler={"type": "command", "command": "echo hi"},
        scope="project",
    )
    service.remove_hook(
        "proj_demo", event="SessionStart", index=0, scope="project"
    )
    data = _read(tmp_path)
    assert data["hooks"].get("SessionStart") is None


def test_source_path_edits_the_named_claude_settings_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    settings = home / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(
        json.dumps(
            {
                "hooks": {
                    "Stop": [
                        {
                            "matcher": "x",
                            "hooks": [
                                {"type": "command", "command": "echo first"},
                                {"type": "command", "command": "echo sibling"},
                            ],
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    service = _service(tmp_path)
    service.upsert_hook(
        "proj_demo",
        event="Stop",
        matcher=None,
        handler={"type": "command", "command": "echo edited"},
        scope="user",
        source_path=str(settings),
        index=0,
        handler_index=0,
    )
    data = json.loads(settings.read_text("utf-8"))
    group = data["hooks"]["Stop"][0]
    assert group["matcher"] == "x"
    assert [handler["command"] for handler in group["hooks"]] == [
        "echo edited",
        "echo sibling",
    ]
    # The default user hooks file was not touched.
    assert not (home / ".deepcode" / "hooks.json").exists()

    with pytest.raises(InvalidArgumentError):
        service.upsert_hook(
            "proj_demo",
            event="Stop",
            matcher=None,
            handler={"type": "command", "command": "echo no"},
            scope="user",
            source_path=str(tmp_path / "not-a-hook-file.json"),
        )


def test_multi_handler_group_keeps_siblings_when_edited_or_removed(
    tmp_path: Path,
) -> None:
    path = tmp_path / ".deepcode" / "hooks.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": "Bash",
                            "hooks": [
                                {"type": "command", "command": "echo one"},
                                {"type": "command", "command": "echo two"},
                                {"type": "command", "command": "echo three"},
                            ],
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    service = _service(tmp_path)

    service.upsert_hook(
        "proj_demo",
        event="PreToolUse",
        matcher=None,
        handler={"type": "command", "command": "echo replaced"},
        scope="project",
        index=0,
        handler_index=1,
    )
    group = _read(tmp_path)["hooks"]["PreToolUse"][0]
    assert group["matcher"] == "Bash"
    assert [handler["command"] for handler in group["hooks"]] == [
        "echo one",
        "echo replaced",
        "echo three",
    ]

    # Without a handler index a multi-handler group appends rather than
    # replacing the whole group (the old RPC shape is still compatible).
    service.upsert_hook(
        "proj_demo",
        event="PreToolUse",
        matcher=None,
        handler={"type": "command", "command": "echo appended"},
        scope="project",
        index=0,
    )
    group = _read(tmp_path)["hooks"]["PreToolUse"][0]
    assert [handler["command"] for handler in group["hooks"]] == [
        "echo one",
        "echo replaced",
        "echo three",
        "echo appended",
    ]

    service.remove_hook(
        "proj_demo",
        event="PreToolUse",
        index=0,
        scope="project",
        handler_index=1,
    )
    group = _read(tmp_path)["hooks"]["PreToolUse"][0]
    assert [handler["command"] for handler in group["hooks"]] == [
        "echo one",
        "echo three",
        "echo appended",
    ]


def test_unknown_event_and_bad_handler_are_rejected(tmp_path: Path) -> None:
    service = _service(tmp_path)
    with pytest.raises(InvalidArgumentError):
        service.upsert_hook(
            "proj_demo",
            event="Nope",
            matcher=None,
            handler={"type": "command", "command": "echo"},
            scope="project",
        )
    with pytest.raises(InvalidArgumentError):
        service.upsert_hook(
            "proj_demo",
            event="Stop",
            matcher=None,
            handler={"type": "command", "command": "  "},
            scope="project",
        )
    with pytest.raises(InvalidArgumentError):
        service.upsert_hook(
            "proj_demo",
            event="Stop",
            matcher=None,
            handler={"type": "prompt"},
            scope="project",
        )
