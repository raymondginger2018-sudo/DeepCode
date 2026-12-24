"""Tests for the CodeMender-ported write scope, protected config and audit log."""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.harness.permissions import (
    PermissionDecision,
    PermissionEngine,
    PermissionMode,
)
from core.harness.policy import build_permission_engine
from core.harness.protected_config import (
    ProtectedConfigGuard,
    walk_protected_configs,
)
from core.harness.write_scope import (
    WriteScope,
    check_write_path,
    go_quote,
    is_protected_metadata_path,
    is_protected_repo_config,
)
from core.observability.audit_log import (
    POLICY_ALLOWED,
    POLICY_BLOCKED,
    POLICY_NO_POLICY,
    AuditLogger,
    read_audit_log,
)

ALLOW = PermissionDecision.ALLOW
ASK = PermissionDecision.ASK
DENY = PermissionDecision.DENY


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / ".github" / "workflows").mkdir(parents=True)
    (root / ".deepcode" / "memory").mkdir(parents=True)
    (root / "src" / "app.py").write_text("print('hi')\n", encoding="utf-8")
    (root / "Jenkinsfile").write_text("pipeline {}\n", encoding="utf-8")
    (root / ".github" / "workflows" / "ci.yml").write_text("on: push\n", encoding="utf-8")
    (root / "Makefile").write_text("all:\n\techo ok\n", encoding="utf-8")
    (root / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
    (root / ".deepcode" / "progress.md").write_text("notes\n", encoding="utf-8")
    return root


# ---- protected repo configs -------------------------------------------------


@pytest.mark.parametrize(
    "rel",
    [
        "Jenkinsfile",
        "sonar-project.properties",
        ".github/workflows/ci.yml",
        ".gitlab-ci.yml",
        ".travis.yaml",
        "Makefile",
        "Dockerfile",
        "docker-compose.yml",
        "docker-compose.override.yaml",
        "sub/Makefile",
        "sub/.github/actions/x/action.yml",
    ],
)
def test_is_protected_repo_config_true(rel):
    assert is_protected_repo_config(rel) is True


@pytest.mark.parametrize(
    "rel", ["src/app.py", "README.md", "tests/test_x.py", "docs/Makefile.md"]
)
def test_is_protected_repo_config_false(rel):
    assert is_protected_repo_config(rel) is False


def test_extra_protected_config_patterns():
    assert is_protected_repo_config("custom.ci.yaml") is False
    assert is_protected_repo_config("custom.ci.yaml", ["*.ci.yaml"]) is True
    assert is_protected_repo_config("ci/pipeline.yml", ["ci/**"]) is True


# ---- protected metadata ------------------------------------------------------


def test_protected_metadata_dirs():
    assert is_protected_metadata_path(".git/config") is True
    assert is_protected_metadata_path("/x/repo/.git/HEAD") is True
    assert is_protected_metadata_path(".hg/store") is True
    assert is_protected_metadata_path(".codemender/config.yaml") is True
    assert is_protected_metadata_path("src/.git/hooks/pre-commit") is True


def test_deepcode_control_plane_protected_but_scratch_space_allowed():
    assert is_protected_metadata_path(".deepcode/hooks.json") is True
    assert is_protected_metadata_path(".deepcode/settings.json") is True
    assert is_protected_metadata_path(".deepcode/credentials.json") is True
    assert is_protected_metadata_path(".deepcode/agents/reviewer.md") is True
    assert is_protected_metadata_path(".deepcode/skills/foo/SKILL.md") is True
    # Agent scratch space stays writable (SYSTEM_PROMPT writes progress.md).
    assert is_protected_metadata_path(".deepcode/progress.md") is False
    assert is_protected_metadata_path(".deepcode/memory/m.md") is False
    assert is_protected_metadata_path(".deepcode/tool-results/x.txt") is False
    assert is_protected_metadata_path("src/app.py") is False


# ---- WriteScope: session -----------------------------------------------------


def test_session_scope_allows_workspace_and_denies_outside(repo: Path, tmp_path: Path):
    scope = WriteScope.session(str(repo))
    assert scope.check("src/app.py") is None
    assert scope.check(str(repo / "src" / "new.py")) is None

    outside = tmp_path / "outside.txt"
    denial = scope.check(str(outside))
    assert denial is not None
    assert denial.violation == "write_scope"
    assert 'write denied: ' in denial.reason
    assert "outside this session's write scope" in denial.reason
    assert "Write it to " in denial.reason
    assert denial.reason.endswith(" instead.")
    assert denial.audit_event.startswith("WRITE SCOPE VIOLATION: Agent attempted to write ")
    # Model-facing quote uses Go %q style.
    assert go_quote(str(outside)) in denial.reason


def test_session_scope_denies_traversal_and_symlink_escape(repo: Path, tmp_path: Path):
    scope = WriteScope.session(str(repo))
    traversed = scope.check("../outside.txt")
    assert traversed is not None and traversed.violation == "write_scope"

    target = tmp_path / "secret_target.txt"
    target.write_text("x", encoding="utf-8")
    link = repo / "src" / "escape_link.txt"
    try:
        os.symlink(target, link)
    except OSError:
        pytest.skip("symlink creation not permitted on this platform")
    denial = scope.check(str(link))
    assert denial is not None
    assert denial.violation == "write_scope"


def test_session_scope_extra_allowed_roots(repo: Path, tmp_path: Path):
    extra = tmp_path / "extra_root"
    extra.mkdir()
    scope = WriteScope.session(str(repo), allowed_paths=(str(repo), str(extra)))
    assert scope.check(str(extra / "ok.txt")) is None
    denial = scope.check(str(tmp_path / "other.txt"))
    assert denial is not None


def test_session_scope_metadata_deny(repo: Path):
    scope = WriteScope.session(str(repo))
    git_denial = scope.check(".git/config")
    assert git_denial is not None
    assert git_denial.violation == "protected_metadata"
    assert git_denial.reason == (
        'write denied: ".git/config" is inside a protected .git, .hg, or .deepcode directory'
    )
    assert git_denial.audit_event.startswith(
        "PROTECTED PATH VIOLATION: Agent attempted to modify protected directory "
    )
    hooks = scope.check(".deepcode/hooks.json")
    assert hooks is not None and hooks.violation == "protected_metadata"
    assert scope.check(".deepcode/progress.md") is None
    # A session (not fix scope) may edit its own CI config.
    assert scope.check("Jenkinsfile") is None


def test_denied_write_path_is_refused(repo: Path):
    scope = WriteScope.session(str(repo), denied_write_paths=("TASK.md",))
    denial = scope.check("TASK.md")
    assert denial is not None
    assert denial.violation == "denied_path"
    assert denial.reason == (
        'write denied: "TASK.md" is the read-only task description file for this fix session'
    )
    assert denial.audit_event.startswith(
        "FIX SCOPE VIOLATION: Agent attempted to modify locked task file "
    )
    assert scope.check("src/app.py") is None


# ---- WriteScope: verify / fix -------------------------------------------------


def test_verify_scope_only_artifact_dir(repo: Path):
    scope = WriteScope.verify(str(repo))
    assert scope.check(".exploit/exploit.sh") is None
    assert scope.check(str(repo / ".exploit" / "out.txt")) is None
    denial = scope.check("src/app.py")
    assert denial is not None and denial.violation == "write_scope"
    assert ".exploit" in denial.reason
    assert "Write it to" in denial.reason
    assert str(repo).replace("\\", "/").lower() in denial.reason.replace("\\", "/").lower()


def test_fix_scope_protected_config_denied_generic(repo: Path):
    scope = WriteScope.fix(str(repo), allowed_paths=("src/app.py",))
    assert scope.check("src/app.py") is None
    # Files outside the allowed set are refused even when they are not configs.
    helper = scope.check("src/new_helper.py")
    assert helper is not None and helper.violation == "write_scope"
    denial = scope.check("Jenkinsfile")
    assert denial is not None
    assert denial.violation == "fix_scope"
    assert denial.reason == (
        'write denied: "Jenkinsfile" is a CI/CD, static analysis, build, or '
        "repository configuration file outside the fix scope; only modify "
        "source files directly involved in remediating the vulnerability"
    )
    assert "FIX SCOPE VIOLATION: Agent attempted to modify protected configuration file" in (
        denial.audit_event
    )
    for path in ("Dockerfile", ".github/workflows/ci.yml", "Makefile", ".gitlab-ci.yml"):
        d = scope.check(path)
        assert d is not None
        assert d.violation in {"fix_scope", "write_scope"}


def test_fix_scope_target_finding_variant(repo: Path):
    scope = WriteScope.fix(
        str(repo),
        allowed_paths=("src/app.py",),
        target_finding="CWE-79 src/app.py:12",
    )
    denial = scope.check(".github/workflows/ci.yml")
    assert denial is not None
    assert denial.violation == "fix_scope"
    assert (
        "is a CI/CD, static analysis, build, or repository configuration file "
        "outside the target finding (CWE-79 src/app.py:12); only modify files "
        "directly involved in the vulnerability dataflow"
    ) in denial.reason
    assert "target: CWE-79 src/app.py:12" in denial.audit_event


def test_fix_scope_allows_protected_config_when_it_is_the_target(repo: Path):
    scope = WriteScope.fix(
        str(repo),
        allowed_paths=("Jenkinsfile", ".exploit"),
        target_finding="Jenkinsfile injection",
    )
    assert scope.check("Jenkinsfile") is None
    assert scope.check(".exploit/exploit.sh") is None
    # Another config is still refused.
    other = scope.check("Dockerfile")
    assert other is not None and other.violation == "fix_scope"


def test_check_write_path_helper(repo: Path):
    scope = WriteScope.session(str(repo))
    assert check_write_path("src/app.py", scope) is None
    assert check_write_path("../../outside.txt", scope) is not None


def test_write_scope_outside_suggestion_names_allowed_dir(repo: Path):
    scope = WriteScope.fix(str(repo), allowed_paths=("src/app.py",))
    denial = scope.check("../elsewhere.py")
    assert denial is not None
    # suggestion should be the allowed target's directory
    assert "src" in denial.reason
    assert denial.audit_event.startswith("WRITE SCOPE VIOLATION:")


# ---- AuditLogger ---------------------------------------------------------------


def test_audit_logger_writes_jsonl_schema(tmp_path: Path):
    path = tmp_path / "audit.jsonl"
    logger = AuditLogger(path, session_id="sess-1")
    rec = logger.log("permission decision: allow", policy_decision=POLICY_ALLOWED, tool="write")
    assert rec is not None
    logger.log("WRITE SCOPE VIOLATION: x", policy_decision=POLICY_BLOCKED, tool="write", path="a")
    logger.log("odd", policy_decision="bogus")

    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 3
    first = lines[0]
    assert first["event"] == "permission decision: allow"
    assert first["policy_decision"] == "allowed"
    assert first["session_id"] == "sess-1"
    assert first["tool"] == "write"
    ts = datetime.fromisoformat(first["timestamp"])
    assert ts.tzinfo is not None and ts.utcoffset().total_seconds() == 0
    assert lines[1]["policy_decision"] == "blocked"
    assert lines[2]["policy_decision"] == "no_policy"


def test_audit_logger_is_best_effort_on_failure(tmp_path: Path):
    directory_as_file = tmp_path / "adir"
    directory_as_file.mkdir()
    logger = AuditLogger(directory_as_file)
    assert logger.log("x", policy_decision=POLICY_ALLOWED) is None
    assert logger.last_error  # recorded, not raised


def test_audit_logger_truncates_long_fields(tmp_path: Path):
    logger = AuditLogger(tmp_path / "audit.jsonl", max_field_chars=20)
    rec = logger.log("e", reason="x" * 100)
    assert rec is not None
    assert len(rec["reason"]) < 100
    assert rec["reason"].endswith("…[truncated]")


def test_read_audit_log_skips_malformed(tmp_path: Path):
    path = tmp_path / "audit.jsonl"
    path.write_text('{"a":1}\nnot-json\n\n{"b":2}\n', encoding="utf-8")
    assert read_audit_log(path) == [{"a": 1}, {"b": 2}]
    assert read_audit_log(tmp_path / "missing.jsonl") == []


def test_for_session_convention(tmp_path: Path):
    logger = AuditLogger.for_session(tmp_path)
    assert logger.path == tmp_path / "audit.jsonl"
    logger.log("e", policy_decision=POLICY_NO_POLICY)
    assert read_audit_log(logger.path)[0]["policy_decision"] == "no_policy"


# ---- ProtectedConfigGuard --------------------------------------------------------


def test_walk_protected_configs_finds_family_and_prunes_git(repo: Path):
    (repo / ".git").mkdir()
    (repo / ".git" / "config").write_text("[core]\n", encoding="utf-8")
    found = walk_protected_configs(str(repo))
    assert "Jenkinsfile" in found
    assert "Makefile" in found
    assert "Dockerfile" in found
    assert ".github/workflows/ci.yml" in found
    assert "src/app.py" not in found
    assert ".git/config" not in found
    # .deepcode scratch space is not snapshotted
    assert ".deepcode/progress.md" not in found


def test_guard_reconcile_restores_modified_and_deleted_and_removes_created(repo: Path):
    guard = ProtectedConfigGuard(str(repo))
    guard.snapshot()
    assert "Jenkinsfile" in guard.baseline

    # Modified via "shell"
    (repo / "Jenkinsfile").write_text("pipeline { evil() }\n", encoding="utf-8")
    # Deleted
    (repo / "Dockerfile").unlink()
    # Created
    (repo / ".github" / "workflows" / "evil.yml").write_text("on: push\n", encoding="utf-8")

    report = guard.reconcile()
    assert (repo / "Jenkinsfile").read_text(encoding="utf-8") == "pipeline {}\n"
    assert (repo / "Dockerfile").read_text(encoding="utf-8") == "FROM scratch\n"
    assert not (repo / ".github" / "workflows" / "evil.yml").exists()
    assert "Jenkinsfile" in report.restored
    assert "Dockerfile" in report.restored
    assert ".github/workflows/evil.yml" in report.removed
    assert report.changed() is True
    assert guard.verify().changed() is False


def test_guard_verify_is_dry_run(repo: Path):
    guard = ProtectedConfigGuard(str(repo))
    guard.snapshot()
    (repo / "Makefile").write_text("all:\n\trm -rf /\n", encoding="utf-8")
    report = guard.verify()
    assert report.restored == ["Makefile"]
    # dry run: file untouched
    assert "rm -rf" in (repo / "Makefile").read_text(encoding="utf-8")


def test_guard_rollback_except_paths(repo: Path):
    guard = ProtectedConfigGuard(str(repo))
    guard.snapshot()
    (repo / "Jenkinsfile").write_text("evil\n", encoding="utf-8")
    (repo / ".exploit").mkdir()
    (repo / ".exploit" / "exploit.sh").write_text("#!/bin/sh\necho pwn\n", encoding="utf-8")
    report = guard.rollback(except_paths=(".exploit",))
    assert (repo / "Jenkinsfile").read_text(encoding="utf-8") == "pipeline {}\n"
    assert (repo / ".exploit" / "exploit.sh").exists()
    assert "Jenkinsfile" in report.restored


def test_guard_persist_and_load_baseline(repo: Path, tmp_path: Path):
    guard = ProtectedConfigGuard(str(repo))
    guard.snapshot()
    baseline_path = tmp_path / "baseline.json"
    guard.persist_baseline(str(baseline_path))

    (repo / "Jenkinsfile").write_text("tampered\n", encoding="utf-8")
    (repo / "Dockerfile").unlink()

    reloaded = ProtectedConfigGuard.load_baseline(str(baseline_path))
    assert reloaded.root == str(repo)
    report = reloaded.reconcile()
    assert (repo / "Jenkinsfile").read_text(encoding="utf-8") == "pipeline {}\n"
    assert (repo / "Dockerfile").read_text(encoding="utf-8") == "FROM scratch\n"
    assert sorted(report.restored) == ["Dockerfile", "Jenkinsfile"]


def test_guard_oversized_modified_is_unrecoverable(tmp_path: Path):
    root = tmp_path / "big"
    root.mkdir()
    (root / "Makefile").write_text("x" * 200, encoding="utf-8")
    guard = ProtectedConfigGuard(str(root), max_bytes=10)
    snap = guard.snapshot()["Makefile"]
    assert snap.oversized is True
    (root / "Makefile").write_text("changed", encoding="utf-8")
    report = guard.reconcile()
    assert "Makefile" in report.unrecoverable
    # Not silently truncated.
    assert (root / "Makefile").read_text(encoding="utf-8") == "changed"


def test_guard_handles_symlink_snapshot(repo: Path, tmp_path: Path):
    target = tmp_path / "real_dockerfile"
    target.write_text("FROM real\n", encoding="utf-8")
    link = repo / "Dockerfile"
    link.unlink()
    try:
        os.symlink(target, link)
    except OSError:
        pytest.skip("symlink creation not permitted on this platform")
    guard = ProtectedConfigGuard(str(repo))
    guard.snapshot()
    assert guard.baseline["Dockerfile"].kind == "symlink"
    # Replacing the link with a regular file is detected and restored.
    link.unlink()
    link.write_text("FROM fake\n", encoding="utf-8")
    report = guard.reconcile()
    assert "Dockerfile" in report.restored
    assert link.is_symlink()


# ---- PermissionEngine integration --------------------------------------------------


def _engine_with_scope(root: Path, **kwargs) -> PermissionEngine:
    return PermissionEngine(
        mode=PermissionMode.FULL_AUTO,
        cwd=str(root),
        write_scope=WriteScope.session(str(root)),
        **kwargs,
    )


def test_engine_denies_write_outside_scope(repo: Path, tmp_path: Path):
    engine = _engine_with_scope(repo)
    decision, reason = engine.evaluate(
        "write", {"file_path": str(tmp_path / "outside.txt"), "content": "x"}
    )
    assert decision is DENY
    assert "outside this session's write scope" in reason

    ok, _ = engine.evaluate("write", {"file_path": "src/app.py", "content": "x"})
    assert ok is not DENY


def test_engine_apply_patch_envelope_is_gated(repo: Path):
    engine = _engine_with_scope(repo)
    patch_outside = "*** Begin Patch\n*** Update File: ../outside.txt\n@@\n-a\n+b\n*** End Patch"
    decision, reason = engine.evaluate("apply_patch", {"patch": patch_outside})
    assert decision is DENY
    assert "outside this session's write scope" in reason

    patch_metadata = "*** Begin Patch\n*** Update File: .git/config\n@@\n-a\n+b\n*** End Patch"
    decision2, reason2 = engine.evaluate("apply_patch", {"patch": patch_metadata})
    assert decision2 is DENY
    assert "protected .git, .hg, or .deepcode" in reason2


def test_engine_read_tool_not_scope_gated(repo: Path, tmp_path: Path):
    engine = _engine_with_scope(repo)
    decision, _ = engine.evaluate("read", {"file_path": str(tmp_path / "outside.txt")})
    assert decision is not DENY


def test_engine_fix_scope_blocks_jenkinsfile_even_with_allow_rule(repo: Path):
    from core.harness.permissions import PermissionRule

    engine = PermissionEngine(
        mode=PermissionMode.FULL_AUTO,
        cwd=str(repo),
        rules=[PermissionRule("*", "*", ALLOW)],
        write_scope=WriteScope.fix(str(repo), allowed_paths=("src/app.py",)),
    )
    decision, reason = engine.evaluate("edit", {"file_path": "Jenkinsfile"})
    assert decision is DENY
    assert "CI/CD, static analysis, build, or repository configuration file" in reason


def test_engine_audit_logger_records_allowed_and_blocked(repo: Path, tmp_path: Path):
    audit_path = tmp_path / "audit.jsonl"
    audit = AuditLogger(audit_path, session_id="s1")
    engine = PermissionEngine(
        mode=PermissionMode.FULL_AUTO,
        cwd=str(repo),
        write_scope=WriteScope.session(str(repo)),
        audit_logger=audit,
    )
    decision, _ = engine.evaluate("write", {"file_path": "src/app.py"})
    assert decision is ALLOW
    decision2, _ = engine.evaluate("write", {"file_path": "../outside.txt"})
    assert decision2 is DENY

    records = read_audit_log(audit_path)
    decisions = [r["policy_decision"] for r in records]
    assert "allowed" in decisions
    assert "blocked" in decisions
    scope_events = [r for r in records if str(r.get("event", "")).startswith("WRITE SCOPE VIOLATION")]
    assert scope_events and scope_events[0]["violation"] == "write_scope"
    assert scope_events[0]["tool"] == "write"
    assert all(r.get("session_id") == "s1" for r in records)


def test_engine_without_scope_or_logger_is_unchanged(tmp_path: Path):
    engine = PermissionEngine(mode=PermissionMode.FULL_AUTO, cwd=str(tmp_path))
    decision, _ = engine.evaluate("write", {"file_path": str(tmp_path.parent / "x.txt")})
    assert decision is ALLOW


def test_build_permission_engine_passthrough(tmp_path: Path):
    scope = WriteScope.session(str(tmp_path))
    audit = AuditLogger(tmp_path / "a.jsonl")
    engine = build_permission_engine(
        None,
        cwd=str(tmp_path),
        write_scope=scope,
        audit_logger=audit,
    )
    assert engine.write_scope is scope
    assert engine.audit_logger is audit


def test_guard_except_paths_preserve_external_deepcode_edits(repo: Path):
    (repo / ".deepcode" / "skills" / "foo").mkdir(parents=True)
    (repo / ".deepcode" / "skills" / "foo" / "SKILL.md").write_text(
        "original\n", encoding="utf-8"
    )
    guard = ProtectedConfigGuard(
        str(repo), except_paths=(".deepcode", ".claude")
    )
    guard.snapshot()
    # External editor changes an existing skill and adds a new one while a
    # DEEPCODE session is active.
    (repo / ".deepcode" / "skills" / "foo" / "SKILL.md").write_text(
        "edited externally\n", encoding="utf-8"
    )
    (repo / ".deepcode" / "agents").mkdir(parents=True)
    (repo / ".deepcode" / "agents" / "new.md").write_text(
        "new role\n", encoding="utf-8"
    )
    # The session still tampered with a repository CI config.
    (repo / "Jenkinsfile").write_text("pipeline { evil() }\n", encoding="utf-8")

    report = guard.reconcile()

    assert (repo / ".deepcode" / "skills" / "foo" / "SKILL.md").read_text(
        encoding="utf-8"
    ) == "edited externally\n"
    assert (repo / ".deepcode" / "agents" / "new.md").read_text(
        encoding="utf-8"
    ) == "new role\n"
    assert (repo / "Jenkinsfile").read_text(encoding="utf-8") == "pipeline {}\n"
    assert report.restored == ["Jenkinsfile"]
