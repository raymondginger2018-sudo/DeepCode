"""Regression tests for the skills INDEX.md registration check (C-10).

A skill directory on disk is not a landed capability: the index is what makes a
skill discoverable, so an unregistered skill is one nobody invokes.  Measured on
2026-09-27, 13 of the 143 project skills were on disk and absent from
``.deepcode/skills/INDEX.md`` -- ``verification-baseline`` among them, in active
use.  Nothing reported it, which is why the check exists.

These tests pin the detector itself.  The ratchet (today's 13 frozen in
``.skill-audit-baseline``, a new one failing) is pinned by
:func:`test_an_unregistered_skill_reaches_the_hygiene_ratchet`, because a
detector that is never wired into the gate would pass every other test here.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


AUDIT = _load("skill_audit_index_under_test", "skill_audit.py")


def _tree(tmp_path: Path, *, index: str | None) -> tuple[Path, Path, Path]:
    """(skills root, index path, the skill dir just created)."""
    root = tmp_path / ".deepcode" / "skills"
    skill = root / "registered-example"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\nname: registered-example\ndescription: fixture\n---\n", encoding="utf-8"
    )
    index_path = root / "INDEX.md"
    if index is not None:
        index_path.write_text(index, encoding="utf-8")
    return root, index_path, skill


def _pin(monkeypatch, root: Path, index: Path) -> None:
    """Point the module at the fixture tree.

    ``INDEX_PATH``/``INDEX_ROOT`` are derived from ``ROOT`` at import time, so
    patching ``ROOT`` alone would leave the real paths in place -- and the test
    would then be asserting against the repository instead of the fixture.
    """
    monkeypatch.setattr(AUDIT, "INDEX_PATH", index)
    monkeypatch.setattr(AUDIT, "INDEX_ROOT", root)


def test_a_registered_skill_is_not_reported(tmp_path: Path, monkeypatch) -> None:
    root, index, _ = _tree(tmp_path, index="# Skills\n\n- registered-example\n")
    _pin(monkeypatch, root, index)

    assert AUDIT.audit_index_registration() == []


def test_an_unregistered_skill_is_reported(tmp_path: Path, monkeypatch) -> None:
    root, index, _ = _tree(tmp_path, index="# Skills\n\n- something-else\n")
    _pin(monkeypatch, root, index)

    assert AUDIT.audit_index_registration() == ["registered-example"]


def test_no_index_means_nothing_to_check(tmp_path: Path, monkeypatch) -> None:
    """A tree without an index is not a violation -- it is an absent instrument."""
    root, index, _ = _tree(tmp_path, index=None)
    _pin(monkeypatch, root, index)

    assert AUDIT.audit_index_registration() == []


def test_a_directory_without_skill_md_is_left_to_the_hygiene_check(
    tmp_path: Path, monkeypatch
) -> None:
    """Not-a-skill and not-registered are different findings and must not double-report.

    A directory with no ``SKILL.md`` is already ``no-skill-md`` hygiene debt; if
    this check also claimed it, one real problem would cost two baseline lines
    and the counts would stop meaning anything.
    """
    root, index, _ = _tree(tmp_path, index="# Skills\n\n- registered-example\n")
    (root / "not-a-skill").mkdir()
    _pin(monkeypatch, root, index)

    assert AUDIT.audit_index_registration() == []


def test_an_unregistered_skill_reaches_the_hygiene_ratchet() -> None:
    """The check must be *wired*, not merely correct.

    ``_collect_hygiene`` is what the baseline ratchet and the gate's exit code
    read, so an unregistered skill has to arrive there as a baselineable
    ``fail`` entry.  Without this, the detector could be perfect and the gate
    would still be green.
    """
    hygiene = AUDIT._collect_hygiene([], ["ghost-skill"])

    assert hygiene == [
        (
            "index-unregistered|.deepcode/skills/ghost-skill",
            "not in INDEX.md: .deepcode/skills/ghost-skill/",
            "fail",
        )
    ]


def test_registered_skills_produce_no_hygiene_entry() -> None:
    """The converse, so the test above cannot pass on an unconditional entry."""
    assert AUDIT._collect_hygiene([], []) == []
    assert AUDIT._collect_hygiene([], None) == []
