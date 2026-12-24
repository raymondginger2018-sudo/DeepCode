"""Worktree isolation + merge with conflict detection (P4).

Each worker builds in its own ``git worktree`` off the base — real parallel
isolation, so two workers editing different files never see each other's
half-done state. When a worker finishes, its branch is merged back into the
base; git's own 3-way merge *is* the diff-hunk conflict detector (§4.5): if
two workers changed overlapping lines, the merge reports a conflict and we
surface it instead of silently clobbering one worker's work.

Complements the P2.d shadow snapshot (per-worker, in-round undo) — this is
between-worker isolation. Pure git plumbing; no agent, no LLM.
"""

from __future__ import annotations

import asyncio
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from loguru import logger

from core.agent_runtime.processes import hidden_console_kwargs
from core.safe_git import MovedWorkTreeError, safe_git_env, safe_git_options

_GIT_IDENTITY = (
    "-c",
    "user.name=DeepCode Team",
    "-c",
    "user.email=team@deepcode.local",
)
_BRANCH_PREFIX = "team/"
_SALVAGE_MAX_FILE_BYTES = 10 * 1024 * 1024

# Paths a worker must never commit: the team's own scratch state (.deepcode/ —
# task board + per-worker loop state) and build-artifact noise a worker's test
# run leaves in its worktree. Committing either pollutes the user's history AND
# breaks merges — git aborts a merge whose incoming (committed) artifact would
# overwrite an untracked artifact of the same path in the base, a failure with
# no content conflict at all. We install these into the base repo's
# `.git/info/exclude`, which is:
#   • local (never committed or pushed),
#   • additive — it supplements, never overrides, the user's own .gitignore,
#   • effective only on UNTRACKED files, so it can never hide anything the
#     user's repo already tracks,
#   • shared by every linked worktree (it lives in the common git dir).
# The list is the footprint the team's own runs create plus universal noise —
# not project source, so nothing a worker legitimately authors is caught.
_TEAM_EXCLUDE = (
    ".deepcode/",
    "__pycache__/",
    "*.py[cod]",
    ".pytest_cache/",
    ".mypy_cache/",
    ".ruff_cache/",
    ".coverage",
    "node_modules/",
    ".DS_Store",
    # Secret-shaped files a worker must never commit or merge back by accident.
    ".env",
    ".env.*",
    "!.env.example",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "id_rsa*",
    "id_ed25519*",
    "id_ecdsa*",
    ".netrc",
    ".npmrc",
    ".pypirc",
    ".aws/",
    ".ssh/",
    "*.log",
)
_EXCLUDE_BEGIN = "# >>> deepcode team (auto, local-only) >>>"
_EXCLUDE_END = "# <<< deepcode team (auto, local-only) <<<"


@dataclass
class MergeResult:
    worker_id: str
    clean: bool
    conflicts: list[str] = field(default_factory=list)
    detail: str = ""
    # Where :meth:`WorktreeManager.salvage` copied the worker's files when the
    # merge could not be applied (empty when clean / nothing to save).
    salvage_dir: str = ""
    changed: list[str] = field(default_factory=list)


class WorktreeError(RuntimeError):
    pass


class WorktreeManager:
    """Own the base repo + per-worker worktrees for one team run."""

    def __init__(
        self,
        base_workspace: str,
        worktrees_root: str | None = None,
        *,
        allow_init: bool = True,
    ):
        self.base = Path(base_workspace).resolve()
        # Worktrees live OUTSIDE the base tree (git forbids nesting a worktree
        # inside its main tree's tracked area); default to a sibling dir.
        self.worktrees_root = (
            Path(worktrees_root).resolve()
            if worktrees_root
            else self.base.parent / (self.base.name + ".worktrees")
        )
        # When False (AgentControl's path), a workspace that is not already a
        # git repository is refused instead of silently receiving a `git init`
        # + an initial commit of every file in the directory.
        self.allow_init = bool(allow_init)
        self._branches: dict[str, str] = {}

    # -- git helpers -----------------------------------------------------------

    def _git(self, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
        # Outside the sandbox, on repositories the agents write to.
        try:
            options = safe_git_options(cwd or self.base)
        except MovedWorkTreeError as exc:
            raise WorktreeError(str(exc)) from exc
        return subprocess.run(
            ["git", *options, *args],
            cwd=str(cwd or self.base),
            capture_output=True,
            text=True,
            timeout=120,
            stdin=subprocess.DEVNULL,
            env=safe_git_env(),
            **hidden_console_kwargs(),
        )

    def _git_ok(
        self, *args: str, cwd: Path | None = None
    ) -> subprocess.CompletedProcess:
        proc = self._git(*args, cwd=cwd)
        if proc.returncode != 0:
            raise WorktreeError(
                f"git {' '.join(args)} failed: {proc.stderr.strip() or proc.stdout.strip()}"
            )
        return proc

    def _add_all(self, cwd: Path) -> None:
        """Stage everything (honoring info/exclude) except gitlinks: git checks
        a gitlink's work tree by running git inside it, under that nested
        repository's own config, which the agent wrote."""
        listed = self._git_ok("ls-files", "--stage", "-z", cwd=cwd).stdout
        gitlinks = [
            entry.split("\t", 1)[1]
            for entry in listed.split("\0")
            if entry.startswith("160000 ")
        ]
        # A tracked gitlink can sit under an ignored directory (e.g. a
        # `.deepcode/` rule over a force-added nested repo). Naming such a
        # path in the exclude pathspec makes `git add` abort with "The
        # following paths are ignored" — so never name it; the ignore rule
        # already keeps untracked content out, and we reset any gitlink
        # commit after staging instead.
        ignored = self._ignored_paths(gitlinks, cwd) if gitlinks else set()
        excluded = [
            f":(exclude,literal){path}"
            for path in gitlinks
            if path not in ignored
        ]
        self._git_ok(*_GIT_IDENTITY, "add", "-A", "--", ".", *excluded, cwd=cwd)
        if ignored:
            self._git(
                *_GIT_IDENTITY, "reset", "-q", "--", *sorted(ignored), cwd=cwd
            )

    def _ignored_paths(self, paths: list[str], cwd: Path) -> set[str]:
        """The subset of ``paths`` covered by git's ignore rules (including
        ``.git/info/exclude``).

        ``git check-ignore`` rejects the literal-pathspec environment the
        hardened :meth:`_git` calls set, so it runs without those two
        variables — it only reads ignore rules and runs nothing a repository
        names. Any error is treated as "not ignored" (the caller then falls
        back to the plain exclude pathspec).
        """
        try:
            options = safe_git_options(cwd)
        except MovedWorkTreeError:
            return set()
        env = safe_git_env()
        env.pop("GIT_LITERAL_PATHSPECS", None)
        env.pop("GIT_NOGLOB_PATHSPECS", None)
        proc = subprocess.run(
            ["git", *options, "check-ignore", "--no-index", "-z", "--stdin"],
            cwd=str(cwd),
            input="\0".join(paths),
            capture_output=True,
            text=True,
            timeout=120,
            env=env,
            check=False,
            **hidden_console_kwargs(),
        )
        if proc.returncode not in (0, 1):
            return set()
        return {name for name in proc.stdout.split("\0") if name}

    # -- lifecycle -------------------------------------------------------------

    def is_git_repo(self) -> bool:
        """True when ``base`` is already inside a git work tree (no side effects)."""
        if (self.base / ".git").exists():
            return True
        proc = self._git("rev-parse", "--is-inside-work-tree")
        return proc.returncode == 0 and proc.stdout.strip().lower() == "true"

    def is_dirty(self) -> bool:
        """True when tracked files in the base have uncommitted changes."""
        proc = self._git("status", "--porcelain", "--untracked-files=no")
        return proc.returncode == 0 and bool(proc.stdout.strip())

    def ensure_base(self) -> None:
        """Make the base a git repo with at least one commit (worktrees need a
        HEAD to branch from). Idempotent.

        With ``allow_init=False`` a directory that is not already inside a git
        repository raises :class:`WorktreeError` instead of creating a repo and
        committing every file in it.
        """
        self.base.mkdir(parents=True, exist_ok=True)
        if not self.is_git_repo():
            if not self.allow_init:
                raise WorktreeError(
                    "workspace is not a git repository: isolated work needs a git "
                    "repo (run `git init` and commit, or spawn with isolate=false "
                    "to share the workspace)"
                )
            self._git_ok("init", "-q")
        self._install_team_exclude()
        # A worktree needs a commit to branch from; create one if HEAD is unborn.
        if self._git("rev-parse", "--verify", "HEAD").returncode != 0:
            self._add_all(self.base)
            self._git_ok(
                *_GIT_IDENTITY, "commit", "--allow-empty", "-q", "-m", "team base"
            )

    def _install_team_exclude(self) -> None:
        """Add the team's build-artifact ignore block to the repo's local
        ``.git/info/exclude`` (idempotent). See :data:`_TEAM_EXCLUDE`."""
        # Resolve the common git dir (works for both a normal repo and one we
        # just init'd); `.git` is a dir here since worktrees don't exist yet.
        proc = self._git("rev-parse", "--git-common-dir")
        if proc.returncode != 0:
            return
        common = Path(proc.stdout.strip())
        if not common.is_absolute():
            common = self.base / common
        info = common / "info"
        info.mkdir(parents=True, exist_ok=True)
        exclude = info / "exclude"
        existing = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
        if _EXCLUDE_BEGIN in existing:
            return  # already installed
        block = "\n".join((_EXCLUDE_BEGIN, *_TEAM_EXCLUDE, _EXCLUDE_END))
        sep = "" if not existing or existing.endswith("\n") else "\n"
        exclude.write_text(f"{existing}{sep}{block}\n", encoding="utf-8")

    def create(self, worker_id: str) -> str:
        """Create an isolated worktree on a fresh branch for ``worker_id``."""
        self.ensure_base()
        branch = _BRANCH_PREFIX + worker_id
        path = self.worktrees_root / worker_id
        if path.exists():  # a re-run — drop the old one first
            self.cleanup(worker_id)
        self.worktrees_root.mkdir(parents=True, exist_ok=True)
        # -B resets the branch if it lingered from a crashed run.
        self._git_ok("worktree", "add", "-q", "-B", branch, str(path), "HEAD")
        self._branches[worker_id] = branch
        return str(path)

    def commit_worker(self, worker_id: str, message: str = "") -> bool:
        """Commit the worker's changes in its worktree. Returns True if there
        was anything to commit."""
        path = self.worktrees_root / worker_id
        self._add_all(path)
        # Look at what is actually STAGED (post-exclusion), not the raw working
        # tree — a worker that only wrote ignored state has nothing to merge.
        staged = self._git("diff", "--cached", "--name-only", cwd=path)
        if not staged.stdout.strip():
            return False  # worker produced no committable change
        self._git_ok(
            *_GIT_IDENTITY,
            "commit",
            "-q",
            "-m",
            message or f"worker {worker_id}",
            cwd=path,
        )
        return True

    def merge(
        self,
        worker_id: str,
        before_merge: Callable[[list[str]], None] | None = None,
    ) -> MergeResult:
        """Merge a worker's branch into the base; detect conflicts.

        Commits the worker's working changes first, then does a real 3-way
        merge into the base. On conflict the merge is aborted and the
        conflicting files are reported — nothing is clobbered.

        ``before_merge`` receives the ABSOLUTE BASE paths this merge is about
        to write, before git touches them — the hook code undo uses to
        snapshot originals that a worker's throwaway worktree would otherwise
        make unrecoverable. A merge that later fails leaves at most redundant
        backups of unchanged files, never a wrong restore.
        """
        branch = self._branches.get(worker_id, _BRANCH_PREFIX + worker_id)
        changed = self.commit_worker(worker_id)
        if not changed:
            return MergeResult(worker_id, clean=True, detail="no changes to merge")

        blocker = self.merge_blocker()
        if blocker:
            return MergeResult(worker_id, clean=False, detail=f"merge blocked: {blocker}")

        if before_merge is not None:
            self._notify_before_merge(branch, before_merge)

        merge = self._git(
            *_GIT_IDENTITY,
            "merge",
            "--no-ff",
            "-m",
            f"merge {worker_id}",
            branch,
        )
        if merge.returncode == 0:
            return MergeResult(worker_id, clean=True, detail="merged")

        # The merge failed. Distinguish the two very different causes:
        #   • unmerged files present → a real 3-way content conflict;
        #   • none present → the working tree blocked the merge before it began
        #     (e.g. an untracked file in the base the branch also adds). Report
        #     that honestly rather than as a phantom "0-file conflict".
        # Either way abort so the base stays consistent (nothing half-merged).
        conflicts = self._git("diff", "--name-only", "--diff-filter=U").stdout.split()
        self._git("merge", "--abort")
        if conflicts:
            return MergeResult(
                worker_id,
                clean=False,
                conflicts=conflicts,
                detail=f"merge conflict in {len(conflicts)} file(s)",
            )
        reason = next(
            (ln.strip() for ln in merge.stderr.splitlines() if ln.strip()),
            "merge failed",
        )
        return MergeResult(worker_id, clean=False, detail=f"merge blocked: {reason}")

    def merge_blocker(self) -> str:
        """Why the base cannot take a merge right now (empty when it can)."""
        git_dir = self._git("rev-parse", "--git-dir")
        if git_dir.returncode == 0:
            gd = Path(git_dir.stdout.strip())
            if not gd.is_absolute():
                gd = self.base / gd
            for marker, label in (
                ("MERGE_HEAD", "unfinished merge"),
                ("rebase-merge", "unfinished rebase"),
                ("rebase-apply", "unfinished rebase/am"),
                ("CHERRY_PICK_HEAD", "unfinished cherry-pick"),
                ("REVERT_HEAD", "unfinished revert"),
            ):
                if (gd / marker).exists():
                    return f"base repository has an {label} ({marker}); finish or abort it first"
        if self._git("symbolic-ref", "-q", "HEAD").returncode != 0:
            return "base repository is in detached HEAD state; check out a branch first"
        return ""

    def branch_name(self, worker_id: str) -> str:
        return self._branches.get(worker_id, _BRANCH_PREFIX + worker_id)

    def commit_only(self, worker_id: str, message: str = "") -> bool:
        """Commit the worker's work on its branch without merging it into base."""
        return self.commit_worker(worker_id, message)

    def changed_files(self, worker_id: str) -> list[str]:
        """Paths changed on the worker's branch relative to base HEAD."""
        branch = self.branch_name(worker_id)
        proc = self._git("diff", "--name-only", "--no-renames", "HEAD", branch)
        if proc.returncode != 0:
            return []
        return [line for line in proc.stdout.splitlines() if line.strip()]

    def salvage(
        self, worker_id: str, dest: str | Path | None = None
    ) -> tuple[str, list[str]] | None:
        """Copy a worker's unmerged changes out of its worktree.

        The worktree is throwaway and is removed right after a failed merge,
        so without this a conflict / blocked merge silently destroys the
        worker's files. Copies every changed or untracked file (relative to
        the base branch) into a durable directory and returns
        ``(dest_dir, copied_paths)`` — ``None`` when nothing was recoverable.
        """
        path = self.worktrees_root / worker_id
        if not path.is_dir():
            return None
        names: set[str] = set()
        branch = self._branches.get(worker_id, _BRANCH_PREFIX + worker_id)
        committed = self._git(
            "diff", "--name-only", "--no-renames", "-z", "HEAD", branch,
            cwd=self.base,
        )
        if committed.returncode == 0:
            names.update(n for n in committed.stdout.split("\0") if n.strip())
        # Uncommitted / untracked changes still in the worktree (e.g. the
        # commit itself failed); porcelain honors ignore rules, so team
        # scratch state and build artifacts never leak into the salvage.
        status = self._git(
            "status", "--porcelain", "-z", "--untracked-files=all", cwd=path
        )
        if status.returncode == 0:
            entries = status.stdout.split("\0")
            index = 0
            while index < len(entries):
                entry = entries[index]
                index += 1
                if len(entry) < 4:
                    continue
                code, rel = entry[:2], entry[3:]
                names.add(rel)
                if "R" in code or "C" in code:
                    index += 1  # a rename/copy emits its source path next
        target = (
            Path(dest)
            if dest is not None
            else self.base / ".deepcode" / "agents" / "salvage" / worker_id
        )
        copied: list[str] = []
        for rel in sorted(names):
            src = path / rel
            if not src.is_file():
                continue  # deletion, or a directory-only entry
            try:
                if src.stat().st_size > _SALVAGE_MAX_FILE_BYTES:
                    continue  # a bulky artifact, not a deliverable
                out = target / rel
                out.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, out)
                copied.append(rel)
            except OSError:
                logger.exception("salvage copy failed for {}", rel)
        if not copied:
            return None
        return str(target), copied

    def _notify_before_merge(
        self, branch: str, callback: Callable[[list[str]], None]
    ) -> None:
        """Hand ``callback`` the base paths the branch changes.

        ``-z`` keeps non-ASCII filenames verbatim (the default path quoting
        would hand the callback a literal quoted string); ``--no-renames``
        lists BOTH sides of a rename, so undo also restores the old path. The
        callback's own failure must not block a merge — undo is an observer.
        """
        listing = self._git("diff", "--name-only", "--no-renames", "-z", "HEAD", branch)
        if listing.returncode != 0:
            return
        paths = [
            str(self.base / name) for name in listing.stdout.split("\0") if name.strip()
        ]
        if not paths:
            return
        try:
            callback(paths)
        except Exception:  # noqa: BLE001 - capture must not block the merge
            logger.exception("before_merge callback failed for {}", branch)

    def cleanup(self, worker_id: str, *, delete_branch: bool = True) -> None:
        """Remove a worker's worktree (best-effort).

        ``delete_branch=False`` keeps the worker's branch so unmerged work
        survives (the ``auto_merge=False`` path).
        """
        path = self.worktrees_root / worker_id
        self._git("worktree", "remove", "--force", str(path))
        if delete_branch:
            self._git("branch", "-D", self.branch_name(worker_id))

    def cleanup_all(self) -> None:
        for worker_id in list(self._branches):
            self.cleanup(worker_id)
        self._git("worktree", "prune")
        self._remove_team_exclude()  # leave the repo's config as we found it

    def _remove_team_exclude(self) -> None:
        """Remove the ignore block installed by :meth:`_install_team_exclude`,
        so the team leaves the user's repo exactly as it found it (only the
        intended merge commits remain). Idempotent / best-effort."""
        proc = self._git("rev-parse", "--git-common-dir")
        if proc.returncode != 0:
            return
        common = Path(proc.stdout.strip())
        if not common.is_absolute():
            common = self.base / common
        exclude = common / "info" / "exclude"
        if not exclude.exists():
            return
        text = exclude.read_text(encoding="utf-8")
        if _EXCLUDE_BEGIN not in text:
            return
        before, _, rest = text.partition(_EXCLUDE_BEGIN)
        _, _, after = rest.partition(_EXCLUDE_END)
        cleaned = (before.rstrip("\n") + "\n" + after.lstrip("\n")).strip("\n")
        exclude.write_text(cleaned + "\n" if cleaned else "", encoding="utf-8")


# ---------------------------------------------------------------------------
# Process-wide per-workspace git lock
# ---------------------------------------------------------------------------
# Each AgentControl used to hold its own asyncio lock, so two sessions on the
# same repository could run worktree add/merge/cleanup (and index.lock) at
# once. This registry serialises base-repo git operations across every
# AgentControl in the process for the same resolved workspace.

_ASYNC_LOCKS: dict[tuple[int, str], asyncio.Lock] = {}


def workspace_git_lock(base: str | Path) -> asyncio.Lock:
    """An asyncio lock shared by every caller targeting the same workspace."""

    loop = asyncio.get_running_loop()
    key = (id(loop), str(Path(base).resolve()))
    lock = _ASYNC_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _ASYNC_LOCKS[key] = lock
    return lock


__all__ = [
    "MergeResult",
    "WorktreeError",
    "WorktreeManager",
    "workspace_git_lock",
]
