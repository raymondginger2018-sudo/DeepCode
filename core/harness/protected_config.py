"""Protected-configuration snapshot / reconcile / rollback.

Ported from CodeMender's ``ProtectedConfigRollback`` family.  The idea: a
code-remediation agent must not be able to "fix" a vulnerability by editing
the CI pipeline, the linter config, or the Makefile.  The write-scope gate
(``core.harness.write_scope``) refuses those writes before they happen; this
module is the second line of defence for the writes that slip through — via
the shell, via a build tool, via a symlink — by snapshotting every protected
configuration file at session start and reconciling the workspace against that
snapshot afterwards:

* **modified** → restored from the snapshot content;
* **deleted** → restored from the snapshot content;
* **created** → removed (it was not in the baseline; a session must not
  introduce a new ``.github/workflows`` file, a new ``Dockerfile``, ...);
* **oversized / unreadable** at snapshot time → recorded as such; an
  oversized file that was modified cannot be restored and is reported in
  ``unrecoverable`` instead of being silently truncated.

The baseline can be persisted across attempts as JSON
(``persist_baseline`` / ``load_baseline``) so an interrupted session or a
retry loop starts from the original files, not from the already-tampered ones.

Everything here is pure ``os``/``hashlib`` against the filesystem; nothing
imports the harness.  ``except_paths`` (fnmatch against the workspace-relative
POSIX path) lets the caller exempt e.g. ``.exploit/**`` — the verify session's
agent-writable artifact directory.
"""

from __future__ import annotations

import base64
import fnmatch
import hashlib
import json
import logging
import os
import stat as stat_module
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from core.harness.write_scope import (
    is_protected_metadata_path,
    is_protected_repo_config,
)

__all__ = [
    "FileSnapshot",
    "ProtectedConfigGuard",
    "ReconcileReport",
    "walk_protected_configs",
]

_log = logging.getLogger(__name__)

_DEFAULT_MAX_BYTES = 1_048_576  # 1 MiB: protected configs are small text files

# Directories the walk never descends into (dependency trees, VCS internals,
# interpreter caches).  ``.deepcode`` is handled specially: only its
# control-plane entries are snapshotted.
_PRUNE_DIRS: frozenset[str] = frozenset(
    {
        "node_modules",
        "__pycache__",
        ".venv",
        "venv",
        ".tox",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".git",
        ".hg",
        ".codemender",
        ".svn",
        ".idea",
        ".vscode",
    }
)

_BASELINE_VERSION = 1


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65_536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _rel_posix(root: str, path: str) -> str:
    return os.path.relpath(path, root).replace(os.sep, "/")


@dataclass
class FileSnapshot:
    """Recorded baseline state of one protected configuration path."""

    rel_path: str
    kind: str = "file"  # "file" | "symlink" | "dir"
    sha256: str = ""
    mode: int = 0
    size: int = 0
    link_target: str = ""
    content_b64: str = ""
    oversized: bool = False
    unreadable: bool = False

    @property
    def content(self) -> bytes:
        if not self.content_b64:
            return b""
        return base64.b64decode(self.content_b64.encode("ascii"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "rel_path": self.rel_path,
            "kind": self.kind,
            "sha256": self.sha256,
            "mode": self.mode,
            "size": self.size,
            "link_target": self.link_target,
            "content_b64": self.content_b64,
            "oversized": self.oversized,
            "unreadable": self.unreadable,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> FileSnapshot:
        return cls(
            rel_path=str(data.get("rel_path", "")),
            kind=str(data.get("kind", "file")),
            sha256=str(data.get("sha256", "")),
            mode=int(data.get("mode", 0) or 0),
            size=int(data.get("size", 0) or 0),
            link_target=str(data.get("link_target", "")),
            content_b64=str(data.get("content_b64", "")),
            oversized=bool(data.get("oversized", False)),
            unreadable=bool(data.get("unreadable", False)),
        )


def _is_protected_rel(rel: str, extra_patterns: tuple[str, ...]) -> bool:
    return is_protected_repo_config(rel, extra_patterns) or is_protected_metadata_path(
        rel
    )


def walk_protected_configs(
    root: str, extra_patterns: tuple[str, ...] | list[str] = ()
) -> list[str]:
    """Workspace-relative POSIX paths of protected configs under ``root``."""

    root = str(root)
    patterns = tuple(extra_patterns or ())
    found: list[str] = []
    if not os.path.isdir(root):
        return found
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        rel_dir = _rel_posix(root, dirpath)
        if rel_dir == ".":
            rel_dir = ""
        # Prune heavy/VCS dirs.  Inside .deepcode keep descending only into
        # control-plane entries so tool-results/ etc. are never traversed.
        kept: list[str] = []
        for name in sorted(dirnames):
            if name in _PRUNE_DIRS:
                continue
            child_rel = f"{rel_dir}/{name}" if rel_dir else name
            if rel_dir == ".deepcode" or rel_dir.startswith(".deepcode/"):
                if not _is_protected_rel(child_rel + "/x", patterns):
                    continue
            kept.append(name)
        dirnames[:] = kept
        for name in sorted(filenames):
            rel = f"{rel_dir}/{name}" if rel_dir else name
            full = os.path.join(dirpath, name)
            if _is_protected_rel(rel, patterns) or (
                os.path.islink(full) and _is_protected_rel(rel, patterns)
            ):
                found.append(rel)
        # Symlinked directories are never descended; record them if protected.
        for name in list(dirnames):
            full = os.path.join(dirpath, name)
            if os.path.islink(full):
                rel = f"{rel_dir}/{name}" if rel_dir else name
                if _is_protected_rel(rel, patterns):
                    found.append(rel)
                dirnames.remove(name)
    return sorted(set(found))


@dataclass
class ReconcileReport:
    """What the reconcile pass did (or would do, with ``dry_run=True``)."""

    restored: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    unrecoverable: list[str] = field(default_factory=list)

    def changed(self) -> bool:
        return bool(self.restored or self.removed or self.failed or self.unrecoverable)

    def summary(self) -> str:
        parts: list[str] = []
        if self.restored:
            parts.append(f"restored {len(self.restored)}")
        if self.removed:
            parts.append(f"removed {len(self.removed)}")
        if self.failed:
            parts.append(f"failed {len(self.failed)}")
        if self.unrecoverable:
            parts.append(f"unrecoverable {len(self.unrecoverable)}")
        return "protected config reconcile: " + (", ".join(parts) if parts else "clean")

    def to_dict(self) -> dict[str, Any]:
        return {
            "restored": list(self.restored),
            "removed": list(self.removed),
            "failed": list(self.failed),
            "unrecoverable": list(self.unrecoverable),
        }


class ProtectedConfigGuard:
    """Snapshot protected configs, then restore/remove anything the session changed."""

    def __init__(
        self,
        root: str,
        *,
        extra_patterns: tuple[str, ...] | list[str] = (),
        except_paths: tuple[str, ...] | list[str] = (),
        max_bytes: int = _DEFAULT_MAX_BYTES,
    ) -> None:
        self.root = str(root)
        self.extra_patterns = tuple(extra_patterns or ())
        # Paths excluded from automatic rollback. Agent workspaces today are
        # also edited by humans / other host tools (skills, agents, settings,
        # hooks); a session snapshot must not silently undo those external
        # edits when the session ends. Direct agent writes still hit the
        # write-scope gate; callers can leave this empty for strict CI-only
        # repositories.
        self.except_paths = tuple(except_paths or ())
        self.max_bytes = int(max_bytes)
        self.baseline: dict[str, FileSnapshot] = {}

    # -- snapshot -----------------------------------------------------------

    def _snapshot_path(self, rel: str) -> FileSnapshot | None:
        full = os.path.join(self.root, rel)
        try:
            st = os.lstat(full)
        except OSError:
            return None
        if stat_module.S_ISLNK(st.st_mode):
            try:
                target = os.readlink(full)
            except OSError:
                target = ""
            return FileSnapshot(
                rel_path=rel,
                kind="symlink",
                mode=stat_module.S_IMODE(st.st_mode),
                link_target=target,
            )
        if stat_module.S_ISDIR(st.st_mode):
            return FileSnapshot(rel_path=rel, kind="dir", mode=stat_module.S_IMODE(st.st_mode))
        if st.st_size > self.max_bytes:
            return FileSnapshot(
                rel_path=rel,
                kind="file",
                mode=stat_module.S_IMODE(st.st_mode),
                size=int(st.st_size),
                oversized=True,
            )
        try:
            with open(full, "rb") as handle:
                data = handle.read()
        except OSError:
            return FileSnapshot(
                rel_path=rel,
                kind="file",
                mode=stat_module.S_IMODE(st.st_mode),
                size=int(st.st_size),
                unreadable=True,
            )
        return FileSnapshot(
            rel_path=rel,
            kind="file",
            sha256=_sha256_bytes(data),
            mode=stat_module.S_IMODE(st.st_mode),
            size=len(data),
            content_b64=base64.b64encode(data).decode("ascii"),
        )

    def snapshot(self) -> dict[str, FileSnapshot]:
        """Capture the current protected-config state as the baseline."""

        self.baseline = {}
        for rel in walk_protected_configs(self.root, self.extra_patterns):
            snap = self._snapshot_path(rel)
            if snap is not None:
                self.baseline[rel] = snap
        return dict(self.baseline)

    # -- inspection -----------------------------------------------------------

    def _is_excepted(self, rel: str, except_paths: tuple[str, ...]) -> bool:
        rel_l = rel.replace("\\", "/")
        for pattern in except_paths:
            pat = str(pattern).replace("\\", "/").rstrip("/")
            if not pat:
                continue
            if fnmatch.fnmatchcase(rel_l, pat) or rel_l == pat:
                return True
            if rel_l.startswith(pat + "/"):
                return True
        return False

    def _current_signature(self, rel: str) -> tuple[str, str, str] | None:
        """(kind, sha256-or-target, mode) of the path now; None if absent."""

        full = os.path.join(self.root, rel)
        try:
            st = os.lstat(full)
        except OSError:
            return None
        mode = stat_module.S_IMODE(st.st_mode)
        if stat_module.S_ISLNK(st.st_mode):
            try:
                return ("symlink", os.readlink(full), mode)
            except OSError:
                return ("symlink", "", mode)
        if stat_module.S_ISDIR(st.st_mode):
            return ("dir", "", mode)
        try:
            return ("file", _sha256_file(full), mode)
        except OSError:
            return ("file", "", mode)

    def _baseline_signature(self, snap: FileSnapshot) -> tuple[str, str, str]:
        if snap.kind == "symlink":
            return ("symlink", snap.link_target, snap.mode)
        if snap.kind == "dir":
            return ("dir", "", snap.mode)
        if snap.oversized or snap.unreadable:
            # Content unknown: movement can only be judged by existence/mode.
            return ("file", "<opaque>", snap.mode)
        return ("file", snap.sha256, snap.mode)

    def verify(
        self, *, except_paths: tuple[str, ...] | list[str] = ()
    ) -> ReconcileReport:
        """Report drift vs the baseline without touching the filesystem."""

        return self._reconcile(
            dry_run=True,
            except_paths=self.except_paths + tuple(except_paths),
        )

    # -- reconcile / rollback -------------------------------------------------

    def reconcile(
        self,
        *,
        dry_run: bool = False,
        except_paths: tuple[str, ...] | list[str] = (),
    ) -> ReconcileReport:
        """Restore modified/deleted baseline files, remove created ones."""

        return self._reconcile(
            dry_run=dry_run,
            except_paths=self.except_paths + tuple(except_paths),
        )

    def rollback(
        self,
        *,
        except_paths: tuple[str, ...] | list[str] = (".exploit",),
        dry_run: bool = False,
    ) -> ReconcileReport:
        """Reconcile everything except paths matching ``except_paths``."""

        return self._reconcile(
            dry_run=dry_run,
            except_paths=self.except_paths + tuple(except_paths),
        )

    def _restore_file(self, rel: str, snap: FileSnapshot, report: ReconcileReport) -> None:
        if snap.oversized or snap.unreadable:
            report.unrecoverable.append(rel)
            return
        full = os.path.join(self.root, rel)
        try:
            parent = os.path.dirname(full)
            if parent and not os.path.isdir(parent):
                os.makedirs(parent, exist_ok=True)
            if os.path.islink(full) or os.path.isdir(full):
                self._remove_path(full)
            with open(full, "wb") as handle:
                handle.write(snap.content)
            if snap.mode and os.name != "nt":
                try:
                    os.chmod(full, snap.mode)
                except OSError:
                    pass
            report.restored.append(rel)
        except OSError as exc:
            _log.warning("protected-config restore failed for %s: %s", rel, exc)
            report.failed.append(rel)

    def _restore_symlink(self, rel: str, snap: FileSnapshot, report: ReconcileReport) -> None:
        full = os.path.join(self.root, rel)
        try:
            if os.path.lexists(full):
                self._remove_path(full)
            os.symlink(snap.link_target, full)
            report.restored.append(rel)
        except OSError as exc:
            _log.warning("protected-config symlink restore failed for %s: %s", rel, exc)
            report.failed.append(rel)

    def _restore_dir(self, rel: str, report: ReconcileReport) -> None:
        full = os.path.join(self.root, rel)
        try:
            if not os.path.isdir(full) or os.path.islink(full):
                if os.path.lexists(full):
                    self._remove_path(full)
                os.makedirs(full, exist_ok=True)
            report.restored.append(rel)
        except OSError as exc:
            _log.warning("protected-config dir restore failed for %s: %s", rel, exc)
            report.failed.append(rel)

    @staticmethod
    def _remove_path(full: str) -> None:
        import shutil

        if os.path.isdir(full) and not os.path.islink(full):
            shutil.rmtree(full)
        else:
            os.remove(full)

    def _reconcile(
        self, *, dry_run: bool, except_paths: tuple[str, ...]
    ) -> ReconcileReport:
        report = ReconcileReport()
        baseline = self.baseline
        for rel, snap in sorted(baseline.items()):
            if self._is_excepted(rel, except_paths):
                continue
            current = self._current_signature(rel)
            if current is None:
                # Deleted (or replaced by nothing): restore.
                if snap.kind == "symlink":
                    if not dry_run:
                        self._restore_symlink(rel, snap, report)
                    else:
                        report.restored.append(rel)
                elif snap.kind == "dir":
                    if not dry_run:
                        self._restore_dir(rel, report)
                    else:
                        report.restored.append(rel)
                else:
                    if not dry_run:
                        self._restore_file(rel, snap, report)
                    else:
                        report.restored.append(rel)
                continue
            base_sig = self._baseline_signature(snap)
            if current == base_sig:
                continue
            # Modified (content, kind, link target or mode changed).
            if snap.kind == "symlink":
                if not dry_run:
                    self._restore_symlink(rel, snap, report)
                else:
                    report.restored.append(rel)
            elif snap.kind == "dir":
                if current[0] != "dir":
                    if not dry_run:
                        self._restore_dir(rel, report)
                    else:
                        report.restored.append(rel)
            else:
                if not dry_run:
                    self._restore_file(rel, snap, report)
                else:
                    report.restored.append(rel)

        # Newly-created protected configs that were not in the baseline.
        current_protected = set(
            walk_protected_configs(self.root, self.extra_patterns)
        )
        for rel in sorted(current_protected - set(baseline)):
            if self._is_excepted(rel, except_paths):
                continue
            if dry_run:
                report.removed.append(rel)
                continue
            full = os.path.join(self.root, rel)
            try:
                self._remove_path(full)
                report.removed.append(rel)
            except OSError as exc:
                _log.warning("protected-config remove failed for %s: %s", rel, exc)
                report.failed.append(rel)
        return report

    # -- persistence ----------------------------------------------------------

    def persist_baseline(self, path: str) -> str:
        """Write the baseline as JSON so a retry can restore the original state."""

        payload = {
            "version": _BASELINE_VERSION,
            "root": os.path.abspath(self.root),
            "extra_patterns": list(self.extra_patterns),
            "except_paths": list(self.except_paths),
            "files": {rel: snap.to_dict() for rel, snap in sorted(self.baseline.items())},
        }
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        return str(target)

    @classmethod
    def load_baseline(
        cls, path: str, root: str | None = None
    ) -> ProtectedConfigGuard:
        """Rebuild a guard (baseline included) from a persisted JSON file."""

        data = json.loads(Path(path).read_text(encoding="utf-8"))
        guard = cls(
            root=root or str(data.get("root", ".")),
            extra_patterns=tuple(data.get("extra_patterns", ())),
            except_paths=tuple(data.get("except_paths", ())),
        )
        files = data.get("files", {}) or {}
        guard.baseline = {
            rel: FileSnapshot.from_dict(snap) for rel, snap in files.items()
        }
        return guard
