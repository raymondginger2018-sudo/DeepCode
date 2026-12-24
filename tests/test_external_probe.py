"""Read-only preflight for the Codex/Claude Code sub-agent backends."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass

from core.harness.agents import external_probe


@dataclass
class _Cli:
    name: str = "fake"
    executable: str = "fake-cli"


def _use_cli(monkeypatch, *, executable: str | None = "/fake/fake-cli"):
    monkeypatch.setattr(external_probe, "resolve_backend", lambda name: _Cli())
    monkeypatch.setattr(external_probe.shutil, "which", lambda name: executable)


def _version_ok(monkeypatch, text: str = "fake 1.2.3"):
    def run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 0, text + "\n", "")

    monkeypatch.setattr(external_probe.subprocess, "run", run)


def test_unknown_backend_is_reported_without_raising():
    probe = external_probe.probe_external_backend("does-not-exist")
    assert probe.ok is False
    assert probe.executable is None
    assert probe.checks[0].name == "backend"
    assert "unknown external backend" in probe.checks[0].detail


def test_missing_executable_fails_before_version(monkeypatch):
    _use_cli(monkeypatch, executable=None)
    probe = external_probe.probe_external_backend("fake")
    assert probe.ok is False
    assert probe.executable is None
    assert [check.name for check in probe.checks] == ["backend", "executable"]
    assert "not found on PATH" in probe.checks[-1].detail


def test_success_reports_version_and_the_auth_warning(monkeypatch):
    _use_cli(monkeypatch)
    _version_ok(monkeypatch)
    probe = external_probe.probe_external_backend("fake")
    assert probe.ok is True
    assert probe.executable == "/fake/fake-cli"
    assert {check.name for check in probe.checks} == {
        "backend",
        "executable",
        "version",
        "temp",
    }
    assert any("authentication" in warning for warning in probe.warnings)


def test_version_timeout_fails_closed(monkeypatch):
    _use_cli(monkeypatch)

    def run(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout", 5))

    monkeypatch.setattr(external_probe.subprocess, "run", run)
    probe = external_probe.probe_external_backend("fake", timeout_s=1)
    assert probe.ok is False
    version = next(check for check in probe.checks if check.name == "version")
    assert version.ok is False
    assert "timed out" in version.detail


def test_version_nonzero_fails_closed(monkeypatch):
    _use_cli(monkeypatch)

    def run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 1, "", "not logged in")

    monkeypatch.setattr(external_probe.subprocess, "run", run)
    probe = external_probe.probe_external_backend("fake")
    assert probe.ok is False
    version = next(check for check in probe.checks if check.name == "version")
    assert version.ok is False
    assert "exited 1" in version.detail


def test_workspace_check_is_optional_and_reported(monkeypatch, tmp_path):
    _use_cli(monkeypatch)
    _version_ok(monkeypatch)
    probe = external_probe.probe_external_backend("fake", workspace=tmp_path)
    assert probe.ok is True
    workspace = next(check for check in probe.checks if check.name == "workspace")
    assert workspace.ok is True

    missing = tmp_path / "missing"
    probe = external_probe.probe_external_backend("fake", workspace=missing)
    assert probe.ok is False
    workspace = next(check for check in probe.checks if check.name == "workspace")
    assert workspace.ok is False


def test_cli_json_and_text(monkeypatch, capsys):
    _use_cli(monkeypatch)
    _version_ok(monkeypatch)
    assert external_probe.main(["fake", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload[0]["backend"] == "fake"
    assert payload[0]["ok"] is True

    monkeypatch.setattr(external_probe.shutil, "which", lambda name: None)
    assert external_probe.main(["fake"]) == 1
    text = capsys.readouterr().out
    assert "FAIL" in text and "executable" in text


def test_cli_rejects_a_nonpositive_timeout(capsys):
    try:
        external_probe.main(["fake", "--timeout", "0"])
    except SystemExit as exc:
        assert exc.code == 2
    else:  # pragma: no cover - argparse must not accept it
        raise AssertionError("argparse accepted a nonpositive timeout")
    assert "must be positive" in capsys.readouterr().err
