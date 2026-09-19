#!/usr/bin/env python3
"""Mechanize the DSH fork's upgrade flow: record divergence, gate it, plan merges.

Why this exists
---------------
The fork at ``deepseek-harness/`` carries local customizations on top of upstream
DSH.  Upgrading to a new upstream tag used to be a manual
``git diff --binary <old> <new> | git apply --3way`` whose failure mode was
discovering conflicts only after the worktree was already dirty.  Three questions
are worth answering *before* touching the worktree:

    --write TAG   what is my divergence right now?   (snapshot, JSON)
    --check       did anything diverge unrecorded?   (gate, exit 1 on findings)
    --plan TAG    what will collide upgrading to TAG? (pre-flight, no writes)

``--from TAG`` belongs to ``--plan`` alone (it overrides the baseline tag as the
merge anchor) and is rejected with a usage error anywhere else.

Where the baseline lives
------------------------
The baseline is a fork-side record, so it lives in *this* repository (the fork's
own tooling layer), not in ``deepseek-harness/``: that tree is upstream's, and a
stray SHA there trips ``scripts/verify-repository-references.ts``.

Collision semantics
-------------------
``--plan`` uses real three-way semantics, because a two-way diff is wrong:

    base           = merge-base(HEAD, TAG)
    local_delta    = diff(base, HEAD)        # what I changed since the fork point
    upstream_delta = diff(base, TAG)         # what upstream changed since then
    collide        = local_delta & upstream_delta

Exact conflicts come from ``git merge-tree --write-tree``, which performs the
merge in the object database only: the worktree and the index are untouched, but
a tree object *is* written (it is unreferenced and will be garbage-collected).
``merge-tree`` returns 0 for a clean merge, 1 when conflicts exist, and other
codes (e.g. 128 for unrelated histories) for real errors, so the three cases are
distinguished rather than lumped together.

Usage
-----
    py scripts/dsh_upgrade_baseline.py --write dsh-v0.1.6-alpha.2
    py scripts/dsh_upgrade_baseline.py --check
    py scripts/dsh_upgrade_baseline.py --plan dsh-v0.1.7-alpha.1
    py scripts/dsh_upgrade_baseline.py --plan <tag> --fail-on-collisions

Exit codes: 0 ok / 1 findings / 2 usage error.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

# The forked upstream tree is a sibling of this tooling repo, so the default is
# derived rather than written down.  Hardcoding an absolute workspace path would
# both break on any other clone and re-introduce exactly the local-path trace
# ``scripts/check_local_paths.py`` exists to scrub.
DEFAULT_REPO = str(Path(__file__).resolve().parent.parent / "deepseek-harness")
DEFAULT_BASELINE = Path(__file__).resolve().parent.parent / ".dsh-upgrade-baseline.json"

SCHEMA = 1

#: ``git diff --name-status`` letters to a stable, readable word.
_KIND = {
    "M": "modified",
    "A": "added",
    "D": "deleted",
    "R": "renamed",
    "C": "copied",
    "T": "typechange",
    "U": "unmerged",
}


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Run git in ``repo`` and never raise on a non-zero exit.

    ``-c core.quotepath=false`` keeps non-ASCII paths literal instead of
    octal-escaped, and UTF-8 with ``errors="replace"`` avoids the cp936 decode
    crash this machine's console code page would otherwise cause.  Callers decide
    what a non-zero exit means, because git overloads exit 1.
    """
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "core.quotepath=false", *args],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def _require_repo(repo: Path) -> None:
    done = _git(repo, "rev-parse", "--git-dir")
    if done.returncode != 0:
        raise SystemExit(f"not a git repository: {repo}")


def _require_tag(repo: Path, tag: str) -> str:
    """Resolve ``tag`` to a commit SHA, or fail loudly."""
    done = _git(repo, "rev-parse", "--verify", "--quiet", f"{tag}^{{commit}}")
    if done.returncode != 0 or not done.stdout.strip():
        raise SystemExit(f"tag or commit not found: {tag}")
    return done.stdout.strip()


def _head(repo: Path) -> str:
    done = _git(repo, "rev-parse", "HEAD")
    if done.returncode != 0:
        raise SystemExit("cannot resolve HEAD")
    return done.stdout.strip()


def divergence(repo: Path, tag: str) -> dict[str, str]:
    """Map every path diverging between ``tag`` and HEAD to a change kind.

    ``--no-renames`` is deliberate: rename detection is heuristic and influenced
    by repo config, so leaving it on would make the baseline drift for reasons
    unrelated to the code.  Deletions are kept: dropping them would hide the
    "upstream deleted a file I still patch" case.
    """
    done = _git(repo, "diff", "--name-status", "--no-renames", tag, "HEAD", "--")
    result: dict[str, str] = {}
    for line in done.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        status = parts[0].strip()[:1].upper()
        path = parts[-1].strip()
        if path:
            result[path] = _KIND.get(status, status.lower() or "modified")
    return result


def _changed_paths(repo: Path, base: str, tag: str) -> set[str]:
    """Paths that differ between two commits."""
    done = _git(repo, "diff", "--name-only", "--no-renames", base, tag, "--")
    return {line.strip() for line in done.stdout.splitlines() if line.strip()}


def merge_tree_conflicts(repo: Path, tag: str) -> list[str] | None:
    """Exact conflicted paths for merging ``tag`` into HEAD, or ``None`` on error.

    ``-z`` is used rather than line mode because paths may contain spaces or
    newlines.  The NUL-separated shape is::

        <tree-oid>\\0<path>\\0<path>\\0\\0<info>\\0...

    so parsing stops at the first empty field, which terminates the path list;
    everything after it is human-readable detail we do not need.  ``None`` means
    git could not attempt the merge at all (unrelated histories, missing tag),
    which is a different outcome from "zero conflicts".
    """
    done = _git(repo, "merge-tree", "--write-tree", "-z", "--name-only", "HEAD", tag)
    if done.returncode == 0:
        return []
    if done.returncode != 1:
        return None
    fields = done.stdout.split("\0")
    paths: list[str] = []
    for field in fields[1:]:  # fields[0] is the resulting tree OID
        if field == "":
            break
        paths.append(field)
    return paths


def _merge_base(repo: Path, left: str, right: str) -> str | None:
    done = _git(repo, "merge-base", left, right)
    return done.stdout.strip() or None if done.returncode == 0 else None


def _is_ancestor(repo: Path, ancestor: str, descendant: str) -> bool:
    return (
        _git(repo, "merge-base", "--is-ancestor", ancestor, descendant).returncode == 0
    )


def _load_baseline(path: Path) -> dict[str, object]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise SystemExit(
            f"no baseline at {path} — record one first with --write <tag>"
        ) from error
    except json.JSONDecodeError as error:
        raise SystemExit(f"baseline at {path} is not valid JSON: {error}") from error


# --------------------------------------------------------------------------- #
# modes
# --------------------------------------------------------------------------- #


def write_baseline(repo: Path, tag: str, path: Path, as_json: bool) -> int:
    _require_tag(repo, tag)
    divergent = divergence(repo, tag)
    payload = {
        "schema": SCHEMA,
        "tool": "dsh_upgrade_baseline",
        "baselineTag": tag,
        "baselineCommit": _require_tag(repo, tag),
        "headCommit": _head(repo),
        "count": len(divergent),
        "divergent": dict(sorted(divergent.items())),
    }
    path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    if as_json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print(f"baseline written: {path}")
        print(f"  tag={tag}  divergent files={len(divergent)}")
    return 0


def check_baseline(repo: Path, path: Path, as_json: bool, quiet: bool) -> int:
    recorded = _load_baseline(path)
    recorded_divergent = dict(recorded.get("divergent") or {})
    tag = str(recorded.get("baselineTag") or "")
    if not tag:
        raise SystemExit(f"baseline at {path} has no baselineTag")

    current = divergence(repo, tag)
    unrecorded = {p: current[p] for p in sorted(set(current) - set(recorded_divergent))}
    stale = sorted(set(recorded_divergent) - set(current))
    changed_kind = {
        p: (recorded_divergent[p], current[p])
        for p in sorted(set(current) & set(recorded_divergent))
        if recorded_divergent[p] != current[p]
    }

    payload = {
        "baselineTag": tag,
        "recordedCount": len(recorded_divergent),
        "currentCount": len(current),
        "unrecorded": unrecorded,
        "stale": stale,
        "changedKind": {k: list(v) for k, v in changed_kind.items()},
    }
    if as_json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    elif not quiet:
        print(
            f"baseline tag: {tag}  ({len(recorded_divergent)} recorded, {len(current)} now)"
        )
        for name, kind in unrecorded.items():
            print(f"  unrecorded: {kind:11s} {name}")
        for name, (before, after) in changed_kind.items():
            print(f"  kind drift: {name}: {before} -> {after}")
        for name in stale:
            print(f"  stale:      {name} (recorded but no longer divergent)")
        if not unrecorded and not changed_kind:
            print("  ok: divergence matches the baseline")
        elif stale and not unrecorded and not changed_kind:
            print("  note: only stale entries — upstream may have absorbed them")

    # Stale entries are informational: upstream catching up with a local patch is
    # not a reason to block.  Only *unrecorded* divergence is.
    return 1 if unrecorded or changed_kind else 0


def plan_upgrade(
    repo: Path,
    tag: str,
    from_tag: str | None,
    fail_on_collisions: bool,
    as_json: bool,
    quiet: bool,
) -> int:
    _require_tag(repo, tag)

    if _is_ancestor(repo, tag, "HEAD"):
        payload = {"to": tag, "alreadyAncestor": True, "collide": [], "conflicts": []}
        if as_json:
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        elif not quiet:
            print(f"{tag} is already an ancestor of HEAD — nothing to merge.")
        return 0

    base = _merge_base(repo, "HEAD", tag)
    if base is None:
        raise SystemExit(f"no merge base between HEAD and {tag} (unrelated histories)")

    local_delta = set(divergence(repo, base))
    upstream_delta = _changed_paths(repo, base, tag)
    collide = sorted(local_delta & upstream_delta)
    clean = sorted(local_delta - upstream_delta)
    untouched = sorted(upstream_delta - local_delta)

    conflicts = merge_tree_conflicts(repo, tag)
    conflicts_set = set(conflicts) if conflicts is not None else set()
    clean_collisions = [p for p in collide if p not in conflicts_set]

    payload = {
        "from": from_tag,
        "to": tag,
        "alreadyAncestor": False,
        "mergeBase": base,
        "localDelta": len(local_delta),
        "upstreamDelta": len(upstream_delta),
        "collide": collide,
        "cleanCollisions": clean_collisions,
        "conflicts": sorted(conflicts_set),
        "mergeTreeError": conflicts is None,
        "clean": clean,
        "untouched": untouched,
    }
    if as_json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    elif not quiet:
        print(f"plan: upgrade to {tag}  (merge base {base[:12]})")
        print(f"  local delta:    {len(local_delta)} files")
        print(f"  upstream delta: {len(upstream_delta)} files")
        print(f"  collide (both touched): {len(collide)} files")
        if conflicts is None:
            print("  merge-tree: could not attempt the merge (see git stderr)")
        else:
            print(f"  exact conflicts: {len(conflicts)} files")
        for path in collide:
            mark = "CONFLICT" if path in conflicts_set else "clean   "
            print(f"    {mark} {path}")
        if not collide:
            print("  nothing collides — a clean textual merge is expected")

    if conflicts is None:
        return 1
    if fail_on_collisions and conflicts_set:
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="dsh_upgrade_baseline",
        description="Record, gate, and pre-flight the DSH fork's divergence from upstream.",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", metavar="TAG", help="snapshot divergence against TAG")
    mode.add_argument(
        "--check", action="store_true", help="gate current divergence vs baseline"
    )
    mode.add_argument(
        "--plan", metavar="TAG", help="predict merge collisions upgrading to TAG"
    )
    parser.add_argument("--from", dest="from_tag", metavar="TAG", default=None)
    parser.add_argument(
        "--repo", default=DEFAULT_REPO, help=f"git repo (default {DEFAULT_REPO})"
    )
    parser.add_argument("--baseline", default=str(DEFAULT_BASELINE))
    parser.add_argument("--fail-on-collisions", action="store_true")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument(
        "--quiet", action="store_true", help="suppress the human report"
    )
    args = parser.parse_args(argv)

    # ``--from`` only narrows ``--plan``.  Silently ignoring it elsewhere would be
    # the worst outcome for a verification tool: ``--check --from <old>`` would
    # answer "did my whole divergence change?" while the operator asked "did I
    # diverge since <old>?", and report a green that was never asked for.
    if args.from_tag is not None and not args.plan:
        parser.error("--from applies only to --plan")

    repo = Path(args.repo)
    baseline_path = Path(args.baseline)
    _require_repo(repo)

    if args.write:
        return write_baseline(repo, args.write, baseline_path, args.json)
    if args.check:
        return check_baseline(repo, baseline_path, args.json, args.quiet)

    from_tag = args.from_tag
    if from_tag is None and baseline_path.exists():
        from_tag = str(_load_baseline(baseline_path).get("baselineTag") or "") or None
    return plan_upgrade(
        repo, args.plan, from_tag, args.fail_on_collisions, args.json, args.quiet
    )


if __name__ == "__main__":
    sys.exit(main())
