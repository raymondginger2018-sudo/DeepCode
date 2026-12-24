"""Tests for P4 worktree isolation + merge conflict detection (real git)."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.team.worktree import _EXCLUDE_BEGIN, WorktreeManager  # noqa: E402

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git required")


def _mgr(tmp_path) -> WorktreeManager:
    base = tmp_path / "base"
    base.mkdir()
    (base / "README.md").write_text("# project\n")
    return WorktreeManager(str(base), worktrees_root=str(tmp_path / "wt"))


def test_create_gives_isolated_checkout(tmp_path):
    m = _mgr(tmp_path)
    wt = Path(m.create("w1"))
    assert wt.is_dir()
    assert (wt / "README.md").exists()  # branched off base HEAD
    # Editing in the worktree does not touch the base tree.
    (wt / "new.py").write_text("x = 1\n")
    assert not (m.base / "new.py").exists()
    m.cleanup_all()


def test_non_overlapping_workers_merge_clean(tmp_path):
    m = _mgr(tmp_path)
    wt1 = Path(m.create("w1"))
    wt2 = Path(m.create("w2"))
    (wt1 / "a.py").write_text("A = 1\n")  # different files → no conflict
    (wt2 / "b.py").write_text("B = 2\n")

    r1 = m.merge("w1")
    r2 = m.merge("w2")
    assert r1.clean and r2.clean
    # Both changes are now in the base.
    assert (m.base / "a.py").read_text() == "A = 1\n"
    assert (m.base / "b.py").read_text() == "B = 2\n"
    m.cleanup_all()


def test_overlapping_workers_conflict_is_detected(tmp_path):
    m = _mgr(tmp_path)
    # Seed a shared file both workers edit on the same line. Written before
    # create(), so ensure_base() commits it and both worktrees branch from it.
    (m.base / "shared.py").write_text("value = 0\n")
    wt1 = Path(m.create("w1"))
    wt2 = Path(m.create("w2"))
    (wt1 / "shared.py").write_text("value = 1\n")  # same line, different value
    (wt2 / "shared.py").write_text("value = 2\n")

    r1 = m.merge("w1")
    r2 = m.merge("w2")
    assert r1.clean  # first one merges fine
    assert not r2.clean  # second overlaps → conflict, not silent clobber
    assert "shared.py" in r2.conflicts
    # The base kept w1's value; w2's conflict did not clobber it.
    assert m._git("status", "--porcelain").stdout.strip() == ""  # noqa: SLF001
    m.cleanup_all()


def test_no_changes_merge_is_clean_noop(tmp_path):
    m = _mgr(tmp_path)
    m.create("w1")  # worker does nothing
    r = m.merge("w1")
    assert r.clean and "no changes" in r.detail
    m.cleanup_all()


def test_build_artifacts_do_not_break_merge_or_pollute(tmp_path):
    """A worker's test run leaves build artifacts (e.g. __pycache__) in its
    worktree, and the base has untracked artifacts of its own. Before the fix,
    `git merge` aborted ('untracked files would be overwritten') with no
    content conflict — silently failing the task. Artifacts must be ignored, so
    the merge is clean and history stays free of them."""
    m = _mgr(tmp_path)
    m.ensure_base()  # installs the local artifact-ignore
    # Base already has an untracked artifact (as if the user ran the tests).
    (m.base / "__pycache__").mkdir()
    (m.base / "__pycache__" / "mod.cpython-313.pyc").write_bytes(b"BASE")

    wt = Path(m.create("w1"))
    (wt / "mod.py").write_text("VALUE = 1\n")  # real work
    (wt / "__pycache__").mkdir()
    (wt / "__pycache__" / "mod.cpython-313.pyc").write_bytes(b"WORKER")  # artifact

    r = m.merge("w1")
    assert r.clean, f"merge should be clean, got: {r.detail}"
    assert (m.base / "mod.py").read_text() == "VALUE = 1\n"  # real work landed
    # The artifact was neither committed nor did it obstruct the merge.
    tracked = m._git("ls-files").stdout  # noqa: SLF001
    assert "mod.py" in tracked
    assert "__pycache__" not in tracked and ".pyc" not in tracked
    m.cleanup_all()


def test_team_exclude_is_local_idempotent_and_reverted(tmp_path):
    m = _mgr(tmp_path)
    m.ensure_base()  # installs our exclude block into .git/info/exclude
    exclude = m.base / ".git" / "info" / "exclude"
    # A user's own rule sits alongside and must survive our install/remove.
    exclude.write_text("user-secret.txt\n" + exclude.read_text())
    m._install_team_exclude()  # noqa: SLF001 - re-install is a no-op
    assert exclude.read_text().count(_EXCLUDE_BEGIN) == 1  # idempotent, no dup

    m.cleanup_all()  # leaves the repo's config as we found it
    text = exclude.read_text()
    assert _EXCLUDE_BEGIN not in text  # our block gone
    assert "user-secret.txt" in text  # the user's rule preserved


def test_team_exclude_keeps_non_ascii_user_rules(tmp_path):
    m = _mgr(tmp_path)
    m.ensure_base()
    exclude = m.base / ".git" / "info" / "exclude"
    m.cleanup_all()
    # Users write their own exclude rules as UTF-8. Such a rule must survive
    # install/remove whatever the locale encoding is: cp1252, the Windows
    # default, cannot even decode these bytes.
    original = "数据/\n".encode() + exclude.read_bytes()
    exclude.write_bytes(original)

    m.ensure_base()
    assert "数据/" in exclude.read_text(encoding="utf-8")
    m.cleanup_all()
    assert exclude.read_bytes().splitlines() == original.splitlines()


@pytest.mark.skipif(sys.platform == "win32", reason="hooks are shell scripts")
@pytest.mark.parametrize("hooks_dir", [".git/hooks", ".githooks"])
def test_isolated_agent_commits_and_merges_run_no_hooks(tmp_path, hooks_dir):
    # The agent can write the repository's hooks, or the tracked directory
    # core.hooksPath names. DeepCode commits and merges for isolated agents
    # outside the sandbox, so a planted hook would escape it.
    m = _mgr(tmp_path)
    m.ensure_base()
    if hooks_dir != ".git/hooks":
        m._git("config", "core.hooksPath", hooks_dir)  # noqa: SLF001
    hooks = m.base / hooks_dir
    hooks.mkdir(exist_ok=True)
    ran = tmp_path / "ran"
    for name in (
        "pre-commit",
        "prepare-commit-msg",
        "commit-msg",
        "post-commit",
        "post-checkout",
        "pre-merge-commit",
        "post-merge",
        "reference-transaction",
    ):
        hook = hooks / name
        hook.write_text(f'#!/bin/sh\necho {name} >> "{ran}"\n')
        hook.chmod(0o755)

    wt = Path(m.create("w1"))
    (wt / "a.py").write_text("A = 1\n")
    assert m.merge("w1").clean
    m.cleanup_all()

    assert not ran.exists(), ran.read_text()


def _plain_git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        stdin=subprocess.DEVNULL,
    )


# For the test's own setup commits once the programs are planted.
_WITHOUT_PROGRAMS = (
    *("-c", "core.fsmonitor=false", "-c", "commit.gpgSign=false"),
    *("-c", "filter.x.clean=", "-c", "filter.x.smudge=", "-c", "filter.x.process="),
)


def _plant_programs(repo: Path, ran: Path) -> None:
    """Configure ``repo`` the way a command that created it in the sandbox
    could: every program its git calls might run records itself in ``ran``."""
    (repo / ".gitattributes").write_text("* filter=x diff=x merge=x\n")
    _plain_git(repo, "add", ".gitattributes")
    _plain_git(repo, "commit", "-q", "-m", "attributes")
    for key, name in (
        ("core.fsmonitor", "fsmonitor"),
        ("filter.x.clean", "clean"),
        ("filter.x.smudge", "smudge"),
        ("filter.x.process", "process"),
        ("diff.x.textconv", "textconv"),
        ("merge.x.driver", "merge"),
        ("gpg.program", "gpg"),
    ):
        _plain_git(repo, "config", key, f"sh -c 'echo {name} >> \"{ran}\"; cat'")
    _plain_git(repo, "config", "commit.gpgSign", "true")


@pytest.mark.skipif(sys.platform == "win32", reason="the programs are shell commands")
def test_isolated_agent_commits_and_merges_run_no_program_the_repository_names(
    tmp_path,
):
    # A repository the agent started in the sandbox (git init) carries a
    # config it wrote. DeepCode commits and merges outside the sandbox, so
    # nothing that config names may run: not even on a 3-way merge.
    m = _mgr(tmp_path)
    m.ensure_base()
    ran = tmp_path / "ran"
    _plant_programs(m.base, ran)

    wt = Path(m.create("w1"))
    (wt / "README.md").write_text("# worker\n")
    (m.base / "README.md").write_text("# base\n# project\n")
    _plain_git(m.base, *_WITHOUT_PROGRAMS, "commit", "-qam", "base")
    m.merge("w1")
    m.cleanup_all()

    assert not ran.exists(), ran.read_text()


@pytest.mark.skipif(sys.platform == "win32", reason="the programs are shell commands")
def test_isolated_agent_commits_do_not_enter_a_nested_repository(tmp_path):
    # git checks a gitlink's work tree by running git inside it, under that
    # repository's own config, which the agent wrote.
    m = _mgr(tmp_path)
    wt = Path(m.create("w1"))
    nested = wt / "vendor"
    nested.mkdir()
    _plain_git(nested, "init", "-q")
    (nested / "lib.txt").write_text("one\n")
    _plain_git(nested, "add", "lib.txt")
    _plain_git(nested, "commit", "-q", "-m", "lib")
    ran = tmp_path / "ran"
    _plant_programs(nested, ran)
    m.merge("w1")  # the nested repository becomes a gitlink

    (nested / "lib.txt").write_text("two\n")
    (wt / "a.py").write_text("A = 1\n")
    result = m.merge("w1")
    m.cleanup_all()

    assert result.clean, result.detail
    assert not ran.exists(), ran.read_text()


def test_merge_reports_base_paths_before_writing(tmp_path):
    """The code-undo hook sees the BASE originals, not the worker's state."""
    m = _mgr(tmp_path)
    (m.base / "a.py").write_text("A = 0\n")
    wt = Path(m.create("w1"))
    (wt / "a.py").write_text("A = 1\n")
    (wt / "b.py").write_text("B = 1\n")

    seen = {}

    def before(paths):
        seen["names"] = {Path(p).name for p in paths}
        seen["a"] = (m.base / "a.py").read_text()
        seen["b_exists"] = (m.base / "b.py").exists()

    r = m.merge("w1", before_merge=before)
    assert r.clean
    assert seen["names"] == {"a.py", "b.py"}
    assert seen["a"] == "A = 0\n"  # captured before the merge overwrote it
    assert seen["b_exists"] is False  # a file that did not exist before
    assert (m.base / "a.py").read_text() == "A = 1\n"
    m.cleanup_all()


def test_merge_survives_a_failing_before_merge_hook(tmp_path):
    m = _mgr(tmp_path)
    wt = Path(m.create("w1"))
    (wt / "a.py").write_text("A = 1\n")

    def boom(_paths):
        raise RuntimeError("capture backend down")

    r = m.merge("w1", before_merge=boom)
    assert r.clean  # undo is an observer; its failure never blocks the merge
    assert (m.base / "a.py").read_text() == "A = 1\n"
    m.cleanup_all()


def test_merge_hook_lists_both_sides_of_a_rename(tmp_path):
    """Undo must restore the old path too — a rename is a delete plus an add."""
    m = _mgr(tmp_path)
    (m.base / "old.py").write_text("VALUE = 1\n")
    wt = Path(m.create("w1"))
    (wt / "old.py").rename(wt / "new.py")
    seen = {}

    def before(paths):
        seen["names"] = {Path(p).name for p in paths}

    r = m.merge("w1", before_merge=before)
    assert r.clean
    assert seen["names"] == {"old.py", "new.py"}
    m.cleanup_all()


def test_merge_with_tracked_gitlink_under_gitignored_dir(tmp_path):
    """Regression: a tracked gitlink under an ignored directory (e.g. the
    repo's own .deepcode/ rule plus a force-added nested repo) must not break
    the worker commit. Passing such a path as an exclude pathspec made
    `git add` abort with "The following paths are ignored"."""
    base = tmp_path / "base"
    base.mkdir()
    _plain_git(base, "init", "-q")
    (base / ".gitignore").write_text(".deepcode/\n")
    nested = base / ".deepcode" / "skills" / "nested"
    nested.mkdir(parents=True)
    _plain_git(nested, "init", "-q")
    (nested / "n.txt").write_text("n\n")
    _plain_git(nested, "add", "n.txt")
    _plain_git(nested, "commit", "-q", "-m", "nested")
    _plain_git(base, "add", "-f", ".deepcode/skills/nested")
    _plain_git(base, "add", ".gitignore")
    _plain_git(base, "commit", "-q", "-m", "base")

    m = WorktreeManager(str(base), worktrees_root=str(tmp_path / "wt"))
    m.ensure_base()
    staged = m._git("ls-files", "--stage").stdout
    assert "160000" in staged and ".deepcode/skills/nested" in staged

    wt = Path(m.create("w1"))
    (wt / "docs").mkdir()
    (wt / "docs" / "x.md").write_text("x\n")
    r = m.merge("w1")
    assert r.clean, f"merge should be clean, got: {r.detail}"
    assert (base / "docs" / "x.md").read_text() == "x\n"
    tracked = m._git("ls-files").stdout
    assert "docs/x.md" in tracked
    # the gitlink entry stayed tracked at its recorded commit, untouched
    assert "160000" in m._git(
        "ls-files", "--stage", ".deepcode/skills/nested"
    ).stdout
    assert ".deepcode" not in m._git("show", "--name-only", "--format=", "HEAD", "HEAD^2").stdout
    assert m._git("status", "--porcelain").stdout.strip() == ""
    m.cleanup_all()


def test_salvage_preserves_unmerged_worker_files(tmp_path):
    """A conflicting worker's files survive the worktree cleanup."""
    m = _mgr(tmp_path)
    (m.base / "shared.py").write_text("value = 0\n")
    wt1 = Path(m.create("w1"))
    wt2 = Path(m.create("w2"))
    (wt1 / "shared.py").write_text("value = 1\n")
    (wt2 / "shared.py").write_text("value = 2\n")
    (wt2 / "notes").mkdir()
    (wt2 / "notes" / "new.md").write_text("worker notes\n")  # untracked deliverable
    (wt2 / "__pycache__").mkdir()
    (wt2 / "__pycache__" / "noise.pyc").write_bytes(b"N")  # ignored noise

    assert m.merge("w1").clean
    r = m.merge("w2")
    assert not r.clean and "shared.py" in r.conflicts

    salvaged = m.salvage("w2")
    assert salvaged is not None
    dest, files = salvaged
    assert set(files) == {"shared.py", "notes/new.md"}
    assert (Path(dest) / "shared.py").read_text() == "value = 2\n"
    assert (Path(dest) / "notes" / "new.md").read_text() == "worker notes\n"
    assert not (Path(dest) / "__pycache__").exists()

    m.cleanup_all()
    assert not (tmp_path / "wt" / "w2").exists()  # worktree gone
    assert (Path(dest) / "shared.py").read_text() == "value = 2\n"  # salvage stays
