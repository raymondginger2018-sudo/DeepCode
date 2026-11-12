"""Tests for ``scripts/dsh_upgrade_baseline.py``.

Two invariants carry the weight here.

**The collision report must be true three-way, not two-way.**  A two-way
``diff(baselineTag, HEAD)`` looks right and is wrong: it reports the whole
upstream delta as "local divergence" whenever the upstream tag is not yet an
ancestor of HEAD — which is exactly the state this tool exists for.  The test
that pins this builds a fixture where upstream and local touch *different*
files, asserts nothing collides, and would fail loudly against a two-way
implementation.

**The gate must fail on unrecorded divergence and only on that.**  A baseline
that blocks whenever anything changed is a baseline nobody keeps current; a
baseline that blocks on nothing is decoration.  Stale entries — upstream
catching up with a local patch — are informational, so they must not by
themselves turn the gate red.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from scripts.dsh_upgrade_baseline import (
    divergence,
    main,
    merge_tree_conflicts,
)

# --------------------------------------------------------------------------- #
# fixtures
# --------------------------------------------------------------------------- #


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(repo), "-c", "core.quotepath=false", *args],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    return done.stdout


def _init(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", "-b", "main", ".")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "test")
    _git(repo, "config", "core.autocrlf", "false")


def _commit(repo: Path, message: str) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "--no-gpg-sign", "-m", message)


@pytest.fixture()
def forked(tmp_path: Path) -> Path:
    """A repo where local and upstream each changed a different file.

    ``base`` is tagged, then ``upstream`` branches and touches ``theirs.txt``
    while ``main`` touches ``mine.txt``.  Merging must be clean and, crucially,
    the collision report must be *empty* — no file was touched by both sides.
    """
    repo = tmp_path / "repo"
    _init(repo)
    (repo / "shared.txt").write_text("base\n", encoding="utf-8")
    (repo / "theirs.txt").write_text("base\n", encoding="utf-8")
    (repo / "mine.txt").write_text("base\n", encoding="utf-8")
    _commit(repo, "base")
    _git(repo, "tag", "v1")

    _git(repo, "checkout", "-q", "-b", "upstream")
    (repo / "theirs.txt").write_text("upstream\n", encoding="utf-8")
    _commit(repo, "upstream change")
    _git(repo, "tag", "v2")

    _git(repo, "checkout", "-q", "main")
    (repo / "mine.txt").write_text("local\n", encoding="utf-8")
    _commit(repo, "local change")
    return repo


@pytest.fixture()
def colliding(tmp_path: Path) -> Path:
    """A repo where local and upstream changed the *same* line.

    Also carries an upstream-only file, so "collide" and "untouched" are
    distinguishable in one report.
    """
    repo = tmp_path / "repo"
    _init(repo)
    (repo / "shared.txt").write_text("a\nb\nc\n", encoding="utf-8")
    _commit(repo, "base")
    _git(repo, "tag", "v1")

    _git(repo, "checkout", "-q", "-b", "upstream")
    (repo / "shared.txt").write_text("a\nUPSTREAM\nc\n", encoding="utf-8")
    (repo / "theirs.txt").write_text("new\n", encoding="utf-8")
    _commit(repo, "upstream change")
    _git(repo, "tag", "v2")

    _git(repo, "checkout", "-q", "main")
    (repo / "shared.txt").write_text("a\nLOCAL\nc\n", encoding="utf-8")
    _commit(repo, "local change")
    return repo


# --------------------------------------------------------------------------- #
# divergence
# --------------------------------------------------------------------------- #


def test_divergence_is_empty_at_the_tag_itself(forked: Path) -> None:
    """A tag's own commit diverges from nothing — the trivial, trustworthy case."""
    assert divergence(forked, "v2") != {}  # v2 is on the upstream branch, not HEAD

    _git(forked, "tag", "head-tag", "HEAD")
    assert divergence(forked, "head-tag") == {}


def test_divergence_reports_kind_and_keeps_deletions(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init(repo)
    (repo / "keep.txt").write_text("x\n", encoding="utf-8")
    (repo / "gone.txt").write_text("x\n", encoding="utf-8")
    (repo / "edit.txt").write_text("x\n", encoding="utf-8")
    _commit(repo, "base")
    _git(repo, "tag", "v1")

    (repo / "edit.txt").write_text("y\n", encoding="utf-8")
    (repo / "gone.txt").unlink()
    (repo / "added.txt").write_text("z\n", encoding="utf-8")
    _commit(repo, "change")

    result = divergence(repo, "v1")
    assert result["edit.txt"] == "modified"
    assert result["gone.txt"] == "deleted"
    assert result["added.txt"] == "added"
    assert "keep.txt" not in result


def test_divergence_keeps_cjk_paths_literal(tmp_path: Path) -> None:
    """Without ``core.quotepath=false`` git octal-escapes non-ASCII names."""
    repo = tmp_path / "repo"
    _init(repo)
    (repo / "说明.md").write_text("x\n", encoding="utf-8")
    _commit(repo, "base")
    _git(repo, "tag", "v1")
    (repo / "说明.md").write_text("y\n", encoding="utf-8")
    _commit(repo, "edit")

    result = divergence(repo, "v1")
    assert "说明.md" in result


# --------------------------------------------------------------------------- #
# --write / --check
# --------------------------------------------------------------------------- #


def test_write_then_check_is_clean(forked: Path, tmp_path: Path) -> None:
    baseline = tmp_path / "baseline.json"
    assert (
        main(["--repo", str(forked), "--baseline", str(baseline), "--write", "v1"]) == 0
    )
    recorded = json.loads(baseline.read_text(encoding="utf-8"))
    assert recorded["baselineTag"] == "v1"
    assert recorded["count"] == 1
    assert list(recorded["divergent"]) == ["mine.txt"]

    assert main(["--repo", str(forked), "--baseline", str(baseline), "--check"]) == 0


def test_check_fails_on_unrecorded_divergence(forked: Path, tmp_path: Path) -> None:
    baseline = tmp_path / "baseline.json"
    main(["--repo", str(forked), "--baseline", str(baseline), "--write", "v1"])

    # A new local change that nobody has recorded is the whole point of the gate.
    (forked / "sneaky.txt").write_text("drift\n", encoding="utf-8")
    _commit(forked, "unrecorded local edit")

    assert main(["--repo", str(forked), "--baseline", str(baseline), "--check"]) == 1


def test_check_tolerates_stale_entries(forked: Path, tmp_path: Path) -> None:
    """Upstream absorbing a local file is progress, not a red light."""
    baseline = tmp_path / "baseline.json"
    main(["--repo", str(forked), "--baseline", str(baseline), "--write", "v1"])

    # Revert the local file to its v1 content so the recorded entry goes stale:
    # a bare `git checkout -- mine.txt` would restore the committed local edit
    # (HEAD == index), leaving nothing to commit.
    _git(forked, "checkout", "-q", "v1", "--", "mine.txt")
    _commit(forked, "drop the local change")

    assert main(["--repo", str(forked), "--baseline", str(baseline), "--check"]) == 0


def test_check_without_baseline_is_an_error(forked: Path, tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        main(
            [
                "--repo",
                str(forked),
                "--baseline",
                str(tmp_path / "absent.json"),
                "--check",
            ]
        )


def test_check_json_reports_the_new_file(forked: Path, tmp_path: Path, capsys) -> None:
    baseline = tmp_path / "baseline.json"
    main(["--repo", str(forked), "--baseline", str(baseline), "--write", "v1"])
    capsys.readouterr()  # drop the write report: the JSON read must start at byte 0
    (forked / "later.txt").write_text("x\n", encoding="utf-8")
    _commit(forked, "later")

    assert (
        main(["--repo", str(forked), "--baseline", str(baseline), "--check", "--json"])
        == 1
    )
    payload = json.loads(capsys.readouterr().out)
    assert "later.txt" in payload["unrecorded"]


# --------------------------------------------------------------------------- #
# --plan
# --------------------------------------------------------------------------- #


def test_plan_reports_no_collision_when_sides_are_disjoint(
    forked: Path, capsys
) -> None:
    """The load-bearing test: a two-way diff would call this a collision."""
    assert main(["--repo", str(forked), "--plan", "v2", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)

    assert payload["alreadyAncestor"] is False
    assert payload["collide"] == []
    assert payload["conflicts"] == []
    assert "theirs.txt" in payload["untouched"]
    assert "mine.txt" in payload["clean"]


def test_plan_reports_real_conflicts(colliding: Path, capsys) -> None:
    assert main(["--repo", str(colliding), "--plan", "v2", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)

    assert payload["collide"] == ["shared.txt"]
    assert payload["conflicts"] == ["shared.txt"]
    assert payload["cleanCollisions"] == []


def test_plan_fail_on_collisions_sets_exit_code(colliding: Path, capsys) -> None:
    assert main(["--repo", str(colliding), "--plan", "v2", "--fail-on-collisions"]) == 1
    capsys.readouterr()


def test_plan_short_circuits_on_an_ancestor_tag(forked: Path, capsys) -> None:
    """Planning a merge that is already contained is a no-op, not a red light."""
    assert main(["--repo", str(forked), "--plan", "v1", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["alreadyAncestor"] is True


def test_plan_defaults_from_tag_to_the_baseline(
    colliding: Path, tmp_path: Path, capsys
) -> None:
    baseline = tmp_path / "baseline.json"
    main(["--repo", str(colliding), "--baseline", str(baseline), "--write", "v1"])
    capsys.readouterr()  # drop the write report: the JSON read must start at byte 0

    assert (
        main(
            [
                "--repo",
                str(colliding),
                "--baseline",
                str(baseline),
                "--plan",
                "v2",
                "--json",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["from"] == "v1"


# --------------------------------------------------------------------------- #
# merge-tree plumbing and argument handling
# --------------------------------------------------------------------------- #


def test_merge_tree_conflicts_is_empty_for_a_clean_merge(forked: Path) -> None:
    assert merge_tree_conflicts(forked, "v2") == []


def test_merge_tree_conflicts_lists_the_path(colliding: Path) -> None:
    assert merge_tree_conflicts(colliding, "v2") == ["shared.txt"]


def test_merge_tree_conflicts_is_none_when_the_merge_cannot_be_attempted(
    tmp_path: Path,
) -> None:
    """``None`` must mean "git refused", not "clean" — the two are opposite."""
    repo = tmp_path / "repo"
    _init(repo)
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    _commit(repo, "one")
    _git(repo, "checkout", "-q", "--orphan", "other")
    _git(repo, "rm", "-q", "-rf", ".")
    (repo / "b.txt").write_text("b\n", encoding="utf-8")
    _commit(repo, "two")

    assert merge_tree_conflicts(repo, "main") is None


def test_unknown_tag_is_rejected(forked: Path) -> None:
    with pytest.raises(SystemExit):
        main(["--repo", str(forked), "--plan", "no-such-tag"])


def test_missing_repo_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        main(["--repo", str(tmp_path / "nope"), "--check"])


def test_a_mode_is_required(forked: Path) -> None:
    with pytest.raises(SystemExit) as error:
        main(["--repo", str(forked)])
    assert error.value.code == 2


@pytest.mark.parametrize(
    "argv",
    [
        ["--check"],
        ["--write", "v1"],
    ],
)
def test_from_is_rejected_outside_plan(
    forked: Path, tmp_path: Path, argv: list[str]
) -> None:
    """``--from`` must not be silently ignored by modes that cannot honour it.

    ``--check --from v1`` is the trap: the check would compare against the
    baseline's own tag and print a green, while the operator believes the
    divergence window was narrowed to ``v1``.  A verification tool answering a
    question nobody asked is worse than one that refuses.
    """
    with pytest.raises(SystemExit) as error:
        main(
            [
                "--repo",
                str(forked),
                "--baseline",
                str(tmp_path / "b.json"),
                "--from",
                "v1",
                *argv,
            ]
        )
    assert error.value.code == 2


def test_from_is_accepted_by_plan(forked: Path, capsys) -> None:
    """The guard above must not overshoot: ``--plan`` still honours ``--from``."""
    assert main(["--repo", str(forked), "--plan", "v2", "--from", "v1", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["from"] == "v1"
    assert payload["collide"] == []
