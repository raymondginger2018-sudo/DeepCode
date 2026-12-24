"""Layered health exit codes, redacted support bundle, Tier-0/impact/arch scope."""

from __future__ import annotations

import json
import tarfile
from pathlib import Path

from deepcode_security.audit_scope import (
    build_arch_profile,
    impact_candidates,
    is_prunable,
    prune_files,
)
from core.harness.health_layers import (
    EXIT_AUTHORIZATION,
    EXIT_CONFIG,
    EXIT_OK,
    EXIT_REACHABILITY,
    EXIT_TIMEOUT,
    run_health,
)
from core.support_bundle import collect_files, redact_text, scrub_home, write_bundle

# -- health layers -----------------------------------------------------------


def test_health_ok_layers(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPCODE_HOME", str(tmp_path / "home"))
    report = run_health(tmp_path)
    assert report.ok
    assert report.exit_code == EXIT_OK
    assert [layer.name for layer in report.layers] == [
        "credentials",
        "config",
        "workspace",
        "reachability",
        "authorization",
    ]


def test_health_stops_at_failing_workspace_layer(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPCODE_HOME", str(tmp_path / "home"))
    missing = tmp_path / "does-not-exist"
    report = run_health(missing)
    assert not report.ok
    assert report.exit_code == EXIT_CONFIG
    assert report.layers[-1].name == "workspace"


def test_health_reachability_and_authorization_codes(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPCODE_HOME", str(tmp_path / "home"))
    report = run_health(tmp_path, reachability_probe=lambda: False)
    assert report.exit_code == EXIT_REACHABILITY
    report = run_health(
        tmp_path,
        reachability_probe=lambda: True,
        authorization=lambda: (False, "out of scope"),
    )
    assert report.exit_code == EXIT_AUTHORIZATION
    assert report.to_dict()["layers"][-1]["detail"] == "out of scope"


def test_health_timeout_code(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPCODE_HOME", str(tmp_path / "home"))
    report = run_health(tmp_path, timeout_seconds=-1)
    assert report.exit_code == EXIT_TIMEOUT


# -- support bundle ----------------------------------------------------------


def test_support_bundle_redacts_secrets_and_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("DEEPCODE_HOME", str(home))
    monkeypatch.setenv("DEEPCODE_API_TOKEN", "sk-" + "a" * 30)
    files = collect_files(workspace=home)
    env = json.loads(files["environment.json"])
    assert env["DEEPCODE_API_TOKEN"] == "<redacted>"
    assert str(home).lower() not in files["environment.json"].decode().lower()
    assert "~" in files["environment.json"].decode()
    assert "findings.json" not in files


def test_support_bundle_include_content_redacts_and_writes_tar(tmp_path):
    content_dir = tmp_path / "content"
    content_dir.mkdir()
    (content_dir / "findings.json").write_text(
        json.dumps({"title": "x", "api_key": "secret-value-123"}), encoding="utf-8"
    )
    output = tmp_path / "bundle.tar.gz"
    write_bundle(
        output,
        workspace=tmp_path,
        include_content=True,
        content_dir=content_dir,
    )
    with tarfile.open(output, "r:gz") as archive:
        names = archive.getnames()
        assert "manifest.json" in names
        assert "findings.json" in names
        payload = archive.extractfile("findings.json").read().decode()
        assert "secret-value-123" not in payload
        assert "[REDACTED]" in payload


def test_redact_text_and_scrub_home(tmp_path):
    text = "password= hunter2 token: abc123"
    assert "hunter2" not in redact_text(text)
    assert "[REDACTED]" in redact_text(text)
    assert Path.home().name not in scrub_home(str(Path.home() / "x"))


# -- Tier-0 pruner / impact / arch profile -----------------------------------


def test_tier0_prunes_tests_docs_lockfiles_and_deps():
    assert is_prunable("tests/test_app.py").prunable
    assert is_prunable("node_modules/pkg/index.js").prunable
    assert is_prunable("package-lock.json").prunable
    assert is_prunable("static/app.min.js").prunable
    assert is_prunable("src/foo_pb2.py").prunable
    assert is_prunable("types/index.d.ts").prunable
    assert not is_prunable("src/app.py").prunable
    assert not is_prunable("server/handler.go").prunable


def test_prune_files_splits_and_reports_reasons():
    kept, pruned = prune_files(["src/app.py", "docs/readme.md", "src/util.py"])
    assert kept == ["src/app.py", "src/util.py"]
    assert [path for path, _ in pruned] == ["docs/readme.md"]
    assert pruned[0][1]


def test_impact_candidates_finds_one_hop_callers_and_caps(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "auth.py").write_text(
        "def check_login(user):\n    return user\n", encoding="utf-8"
    )
    (tmp_path / "src" / "views.py").write_text(
        "from auth import check_login\ncheck_login('a')\n", encoding="utf-8"
    )
    (tmp_path / "src" / "other.py").write_text("x = 1\n", encoding="utf-8")
    result = impact_candidates(tmp_path, ["src/auth.py"], max_neighbors=10)
    assert "src/views.py" in result.neighbors
    assert "src/other.py" not in result.neighbors
    assert result.symbols == ["check_login"]
    assert not result.truncated

    capped = impact_candidates(tmp_path, ["src/auth.py"], max_neighbors=0)
    assert capped.truncated is True


def test_arch_profile_detects_language_framework_routes_and_auth(tmp_path):
    (tmp_path / "app.py").write_text(
        "from fastapi import FastAPI\n"
        "app = FastAPI()\n"
        "@app.get('/x')\n@login_required\n"
        "def route():\n    return 1\n",
        encoding="utf-8",
    )
    (tmp_path / "models.py").write_text("class X:\n    pass\n", encoding="utf-8")
    profile = build_arch_profile(tmp_path, persist=True)
    assert profile["languages"]["Python"] == 2
    assert "FastAPI" in profile["frameworks"]
    assert "app.py" in profile["route_files"]
    assert "app.py" in profile["auth_files"]
    saved = tmp_path / ".deepcode" / "arch_profile.json"
    assert saved.is_file()
    assert json.loads(saved.read_text(encoding="utf-8"))["scanned_files"] == 2
