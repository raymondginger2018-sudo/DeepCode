"""Regression tests for the skill budget check (P1-2, SkillBloat arXiv:2608.21929).

A skill is instructions plus references, not a vendored checkout: on 2026-09-14
``.deepcode/skills/harmony-next`` weighed 127 MB and carried a 17 MB nested ``.git``
clone of its upstream, and nothing in the repo reported it.  These tests pin the
detector (oversized / too many files / nested git) at a scaled-down budget.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


AUDIT = _load("skill_audit_under_test", "skill_audit.py")


def _skill(root: Path, name: str, *, references: int = 1, payload: int = 16) -> Path:
    skill = root / name
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\nname: x\ndescription: y\n---\n", encoding="utf-8"
    )
    for index in range(references):
        (skill / f"ref{index}.md").write_text("x" * payload, encoding="utf-8")
    return skill


@pytest.fixture(autouse=True)
def _tiny_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """Scale the budget down so the tests do not have to write megabytes."""
    monkeypatch.setattr(AUDIT, "SKILL_MAX_BYTES", 64)
    monkeypatch.setattr(AUDIT, "SKILL_MAX_FILES", 2)


def test_a_normal_skill_is_within_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(AUDIT, "ROOT", tmp_path)
    _skill(tmp_path, "small", references=1)

    assert AUDIT.audit_bloat([tmp_path]) == []


def test_an_oversized_skill_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(AUDIT, "ROOT", tmp_path)
    _skill(tmp_path, "fat", references=2, payload=64)

    findings = AUDIT.audit_bloat([tmp_path])

    assert [finding["path"] for finding in findings] == ["fat"]
    assert findings[0]["bytes"] > AUDIT.SKILL_MAX_BYTES
    assert findings[0]["nested_git"] == []


def test_too_many_files_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(AUDIT, "ROOT", tmp_path)
    _skill(tmp_path, "many", references=3)

    findings = AUDIT.audit_bloat([tmp_path])

    assert [finding["path"] for finding in findings] == ["many"]
    assert findings[0]["files"] == 4


def test_a_nested_git_repo_is_reported_and_not_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The nested repo is the cheap half of the fix, so it is named separately."""
    monkeypatch.setattr(AUDIT, "ROOT", tmp_path)
    skill = _skill(tmp_path, "vendored")
    (skill / ".git").mkdir()
    (skill / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")

    findings = AUDIT.audit_bloat([tmp_path])

    assert [finding["path"] for finding in findings] == ["vendored"]
    assert findings[0]["nested_git"] == [".git"]
    assert findings[0]["bytes"] <= 64, "nested .git payload must not inflate the budget"


def test_harmony_next_is_no_longer_bloated_by_a_nested_checkout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Acceptance for P2-2 (2026-09-14): the 127 MB skill is now 55 MB, no .git."""
    skill = ROOT / ".deepcode" / "skills" / "harmony-next"
    if not skill.is_dir():
        pytest.skip("harmony-next is a local-only skill")
    # The real budget, not the scaled-down one the other tests use.
    monkeypatch.setattr(AUDIT, "SKILL_MAX_BYTES", 5 * 1024 * 1024)
    monkeypatch.setattr(AUDIT, "SKILL_MAX_FILES", 500)
    key = skill.relative_to(ROOT).as_posix()

    findings = {
        finding["path"]: finding for finding in AUDIT.audit_bloat([skill.parent])
    }

    assert key in findings, "harmony-next still exceeds the 5 MiB budget"
    assert findings[key]["nested_git"] == []
    assert findings[key]["files"] < 5000
