"""Unified ``deepcode`` entry: the TUI is the default surface, classic TUI stays explicit."""

from __future__ import annotations

import subprocess
import sys
from types import SimpleNamespace

import pytest

import deepcode
from cli import tui_launcher

TUI_THREAD_ID = "bc7cafcb"
CLASSIC_SESSION_ID = "0a5cb7a5-c39d-4c39-a11b-05f8b22b8df6"


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["--project", "C:\\work"],
        ["--project=C:\\work"],
        ["--prompt", "fix the tests"],
        ["--once"],
        ["--database", "x.db"],
        ["--repo", "C:\\deepcode"],
        ["--no-cold-start"],
        ["--last"],
        ["--continue"],
        ["--output-format", "json"],
        ["--allowedTools", "Read"],
        ["--settings", "s.json"],
        ["--turn-timeout", "30"],
        ["--trust"],
        ["--add-dir", "C:\\other"],
        ["--resume", TUI_THREAD_ID],
        ["-r", TUI_THREAD_ID],
        ["--resume"],
        ["--resume=" + TUI_THREAD_ID],
    ],
)
def test_tui_signals_route_to_tui(argv):
    assert tui_launcher.should_route_to_tui(argv) is True


@pytest.mark.parametrize(
    "argv",
    [
        ["classic-tui", "--resume", TUI_THREAD_ID],
        ["chat"],
        ["--resume", CLASSIC_SESSION_ID],
        ["-r", CLASSIC_SESSION_ID],
        ["--resume=" + CLASSIC_SESSION_ID],
        ["-m", "deepseek-v4-flash"],
        ["-c", "team"],
        ["-w", "C:\\work"],
        ["--access", "read-only"],
        ["--reasoning-effort", "high"],
        ["--max-iterations", "3"],
        ["--trust", "-w", "C:\\work"],
        ["--trust", "--access", "read-only"],
        ["--add-dir", "C:\\other", "-m", "deepseek-v4-flash"],
        ["--unknown-flag"],
    ],
)
def test_classic_tui_signals_stay_on_python(argv):
    assert tui_launcher.should_route_to_tui(argv) is False


def test_tui_only_flag_beats_a_classic_uuid_resume():
    # Mixing a TUI-only flag with a UUID is user error, but the explicit TUI
    # signal is the clearer intent.
    assert (
        tui_launcher.should_route_to_tui(
            ["--resume", CLASSIC_SESSION_ID, "--no-cold-start"]
        )
        is True
    )


def _patch_entry(monkeypatch, tmp_path):
    entry = tmp_path / "cli.js"
    entry.write_text("// bundle", encoding="utf-8")
    monkeypatch.setattr(deepcode, "_bootstrap_logging", lambda: None)
    monkeypatch.setattr(tui_launcher, "resolve_tui_entry", lambda root=None: entry)
    monkeypatch.setattr(tui_launcher, "resolve_node", lambda: "node")
    calls: list[list[str]] = []

    def fake_run(argv, **kwargs):
        calls.append(list(argv))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    return entry, calls


def test_bare_deepcode_launches_tui(monkeypatch, tmp_path):
    _, calls = _patch_entry(monkeypatch, tmp_path)
    monkeypatch.delenv("DEEPCODE_CLASSIC_TUI", raising=False)
    monkeypatch.delenv("DEEPCODE_DEFAULT_TUI", raising=False)
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(sys, "argv", ["deepcode"])

    with pytest.raises(SystemExit) as exit:
        deepcode.main()

    assert exit.value.code == 0
    assert len(calls) == 1
    assert calls[0][:2] == ["node", str(tmp_path / "cli.js")]
    assert calls[0][2:] == []


def test_bare_deepcode_keeps_piped_stdin_on_classic_tui(monkeypatch):
    monkeypatch.setattr(deepcode, "_bootstrap_logging", lambda: None)
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: False))
    monkeypatch.setattr(sys, "argv", ["deepcode"])
    monkeypatch.setattr(
        tui_launcher,
        "run_tui",
        lambda argv=None, **kw: pytest.fail("piped bare input must stay on the TUI"),
    )

    from cli.tui import app as tui_app

    calls: list[list[str] | None] = []
    monkeypatch.setattr(tui_app, "main", lambda argv=None: calls.append(argv) or 0)

    with pytest.raises(SystemExit) as exit:
        deepcode.main()

    assert exit.value.code == 0
    assert calls == [None]


def test_tui_subcommand_forwards_flags(monkeypatch, tmp_path):
    _, calls = _patch_entry(monkeypatch, tmp_path)
    monkeypatch.setattr(sys, "argv", ["deepcode", "tui", "--resume", TUI_THREAD_ID])

    with pytest.raises(SystemExit) as exit:
        deepcode.main()

    assert exit.value.code == 0
    assert calls[0][2:] == ["--resume", TUI_THREAD_ID]


def test_legacy_ink_subcommand_still_reaches_tui(monkeypatch, tmp_path):
    _, calls = _patch_entry(monkeypatch, tmp_path)
    monkeypatch.setattr(sys, "argv", ["deepcode", "ink", "--resume", TUI_THREAD_ID])

    with pytest.raises(SystemExit) as exit:
        deepcode.main()

    assert exit.value.code == 0
    assert calls[0][2:] == ["--resume", TUI_THREAD_ID]


def test_short_hex_resume_routes_to_tui(monkeypatch, tmp_path):
    _, calls = _patch_entry(monkeypatch, tmp_path)
    monkeypatch.setattr(sys, "argv", ["deepcode", "--resume", TUI_THREAD_ID])

    with pytest.raises(SystemExit) as exit:
        deepcode.main()

    assert exit.value.code == 0
    assert calls[0][2:] == ["--resume", TUI_THREAD_ID]


def test_classic_tui_escape_hatch_opens_classic_tui(monkeypatch):
    monkeypatch.setattr(deepcode, "_bootstrap_logging", lambda: None)
    monkeypatch.setenv("DEEPCODE_CLASSIC_TUI", "1")
    monkeypatch.setattr(sys, "argv", ["deepcode"])

    from cli.tui import app as tui_app

    calls: list[list[str] | None] = []
    monkeypatch.setattr(tui_app, "main", lambda argv=None: calls.append(argv) or 0)
    monkeypatch.setattr(tui_launcher, "run_tui", lambda argv=None, **kw: pytest.fail(
        "the TUI must not launch under DEEPCODE_CLASSIC_TUI=1"
    ))

    with pytest.raises(SystemExit) as exit:
        deepcode.main()

    assert exit.value.code == 0
    assert calls == [None]


def test_legacy_default_tui_env_still_opens_classic_tui(monkeypatch):
    monkeypatch.setattr(deepcode, "_bootstrap_logging", lambda: None)
    monkeypatch.delenv("DEEPCODE_CLASSIC_TUI", raising=False)
    monkeypatch.setenv("DEEPCODE_DEFAULT_TUI", "1")
    monkeypatch.setattr(sys, "argv", ["deepcode"])

    from cli.tui import app as tui_app

    calls: list[list[str] | None] = []
    monkeypatch.setattr(tui_app, "main", lambda argv=None: calls.append(argv) or 0)
    monkeypatch.setattr(tui_launcher, "run_tui", lambda argv=None, **kw: pytest.fail(
        "the TUI must not launch under DEEPCODE_DEFAULT_TUI=1"
    ))

    with pytest.raises(SystemExit) as exit:
        deepcode.main()

    assert exit.value.code == 0
    assert calls == [None]


def test_missing_tui_bundle_reports_build_hint(monkeypatch, tmp_path, capsys):
    missing = tmp_path / "nope" / "cli.js"
    monkeypatch.setattr(tui_launcher, "resolve_tui_entry", lambda root=None: missing)

    code = tui_launcher.run_tui(["--help"])

    assert code == 1
    err = capsys.readouterr().err
    assert "TUI entry not found" in err
    assert "cd tui" in err
    assert "npm run build" in err
    assert "deepcode classic-tui" in err


def test_missing_node_reports_install_hint(monkeypatch, tmp_path, capsys):
    entry = tmp_path / "cli.js"
    entry.write_text("// bundle", encoding="utf-8")
    monkeypatch.setattr(tui_launcher, "resolve_tui_entry", lambda root=None: entry)
    monkeypatch.setattr(tui_launcher, "resolve_node", lambda: None)

    code = tui_launcher.run_tui([])

    assert code == 1
    err = capsys.readouterr().err
    assert "Node.js" in err
    assert "DEEPCODE_NODE" in err


def test_run_tui_forwards_node_and_flags(monkeypatch, tmp_path):
    entry, _ = _patch_entry(monkeypatch, tmp_path)
    seen: list[tuple[list[str], dict]] = []

    def fake_run(command, **kwargs):
        seen.append((list(command), kwargs))
        return SimpleNamespace(returncode=7)

    monkeypatch.setattr(subprocess, "run", fake_run)

    code = tui_launcher.run_tui(["--resume", TUI_THREAD_ID])

    assert code == 7
    assert seen[0][0] == ["node", str(entry), "--resume", TUI_THREAD_ID]


def test_help_advertises_both_surfaces(monkeypatch, capsys):
    monkeypatch.setattr(deepcode, "_bootstrap_logging", lambda: None)
    monkeypatch.setattr(sys, "argv", ["deepcode", "--help"])

    deepcode.main()

    out = capsys.readouterr().out
    assert "deepcode tui" in out
    assert "deepcode classic-tui" in out
    assert "DEEPCODE_CLASSIC_TUI" in out
