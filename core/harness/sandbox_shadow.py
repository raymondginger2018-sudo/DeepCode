"""P0-5: Python shadow-file sweep after a sandboxed session (from CodeMender).

Python's import machinery prefers extension modules (``.so``/``.pyd``) over
readable sources, trusts startup hooks (``sitecustomize.py``,
``usercustomize.py``, ``*.pth``), and will run pre-existing bytecode in place
of a source file changed or removed later.  A session that can write the
workspace could therefore leave code behind that runs *outside* the sandbox
after the session ends.  CodeMender's ``sandbox.scanPythonShadowFiles`` /
``quarantineOrRemoveFiles`` / ``WarnSandboxPythonShadowFiles`` and the
``cmd.preparePythonShadowFiles`` messages are ported here:

1. take a cheap snapshot of every tracked Python file under the workspace
   before the session runs (``.py``/``.pyc``/``.pyo``/``.so``/``.pyd``/
   ``.pth`` + startup hooks; time- and file-budgeted);
2. rescan when the session ends and classify what changed:
   * new/changed bytecode and startup hooks -> **delete** when the session
     was sandboxed (keep + warn when it was not);
   * new/changed importable extensions (``.so``/``.pyd``) -> **quarantine**
     under ``<workspace>/.deepcode/sandbox-shadow-quarantine/<run-id>/``
     preserving the relative path (keep + warn when unsandboxed);
   * pre-existing stale bytecode that would now run in place of a source the
     session changed or removed -> **delete**;
   * pre-existing extensions that now shadow a ``.py`` or package created or
     changed during the session -> **warn** and register in the persistent
     deny list (``<workspace>/.deepcode/sandbox-shadow-deny.json``), which
     ``SandboxPolicy.for_workspace`` merges into ``unreadable`` so the
     seatbelt / bwrap backends block reads and ``import`` of that module
     fails inside the sandbox.  The Windows ``sandbox-user`` launcher does
     not consume ``unreadable`` (no per-file read ACL in that backend); the
     files are still listed in the deny store for the path-gating backends
     and the warning tells the user a readable source is shadowed.

The ``sandbox-user`` backend fences *writes*, so the destructive part of the
sweep (removing / quarantining files written during the session) is the
mechanism that keeps Python from loading them outside the sandbox.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import time
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field

from loguru import logger

__all__ = [
    "DENY_FILE_NAME",
    "MSG_BLOCKED_IN_SANDBOX",
    "MSG_HOST_SHADOW_WARN",
    "MSG_PREEXISTING_SHADOW",
    "MSG_QUARANTINED_EXT",
    "MSG_REMOVED_SESSION_FILES",
    "MSG_REMOVED_STALE_PYC",
    "MSG_TRUNCATED",
    "QUARANTINE_DIR_NAME",
    "STARTUP_HOOK_NAMES",
    "TRACKED_SUFFIXES",
    "PythonShadowGuard",
    "PythonShadowSnapshot",
    "ShadowSweepReport",
    "TrackedFile",
    "bytecode_candidates_for_source",
    "clear_denied_paths",
    "extension_module_stem",
    "file_digest",
    "is_init_shadow_ext",
    "is_pycache_dir",
    "is_python_shadow_ext",
    "is_shadow_bytecode",
    "is_startup_hook",
    "load_denied_paths",
    "register_denied_paths",
    "scan_python_files",
    "session_sandboxed",
    "shadow_sweep_enabled",
    "snapshot_python_files",
    "sweep_python_shadows",
]

# CodeMender's exact messages (sandbox.preparePythonShadowFiles /
# WarnSandboxPythonShadowFiles).
MSG_HOST_SHADOW_WARN = (
    "Found %d Python file(s) that Python may run instead of the readable "
    "source: %s. Re-enable the sandbox to block them."
)
MSG_REMOVED_SESSION_FILES = (
    "Removed %d Python bytecode, startup-hook or shared-library (.so/.pyd) "
    "file(s) written during the sandboxed session so Python cannot load them "
    "outside the sandbox: %s"
)
MSG_QUARANTINED_EXT = (
    "Quarantined %d importable shared-library build output(s) (.so/.pyd) to %s "
    "so Python cannot load them outside the sandbox (run with --sandbox=false "
    "to keep them in place): %s"
)
MSG_PREEXISTING_SHADOW = (
    "%d pre-existing Python extension module(s) now shadow a .py or package "
    "created during the sandboxed session and will run instead of the "
    "readable source outside the sandbox: %s"
)
MSG_BLOCKED_IN_SANDBOX = (
    "Blocking %d Python file(s) in the sandbox that Python would run instead "
    "of the readable source; imports of those modules fail inside the "
    "sandbox. Delete them if they are your own build output: %s"
)
MSG_REMOVED_STALE_PYC = (
    "Removed %d pre-existing Python bytecode file(s) that would now run in "
    "place of a source file the sandboxed session changed or removed: %s"
)
MSG_TRUNCATED = (
    "Python shadow snapshot was truncated by the time/file budget; the sweep "
    "may be incomplete."
)

DENY_FILE_NAME = "sandbox-shadow-deny.json"
QUARANTINE_DIR_NAME = "sandbox-shadow-quarantine"

STARTUP_HOOK_NAMES = frozenset({"sitecustomize.py", "usercustomize.py"})
TRACKED_SUFFIXES = (".py", ".pyc", ".pyo", ".so", ".pyd", ".pth")
_EXTENSION_SUFFIXES = (".so", ".pyd")
_BYTECODE_SUFFIXES = (".pyc", ".pyo")

_PRUNE_DIRS = frozenset(
    {".git", ".hg", ".svn", "node_modules", ".deepcode", ".mypy_cache", ".pytest_cache"}
)

# ``evil.cpython-312-x86_64-linux-gnu.so`` / ``evil.cp312-win_amd64.pyd`` /
# ``evil.abi3.so`` — the module name stops before the ABI tag.
_EXT_TAG_RE = re.compile(
    r"^(?P<stem>.+?)\.(?:cpython-\d+|cp\d+|abi3|pypy|graalpy)", re.IGNORECASE
)

_DIGEST_CHUNK = 1024 * 1024
_MAX_DIGEST_BYTES = 64 * 1024 * 1024
_DEFAULT_TIME_BUDGET_S = 0.5
_DEFAULT_MAX_FILES = 4000


# ---------------------------------------------------------------------------
# Predicates (CM sandbox.isPythonShadowExt / isShadowBytecode / isInitShadowExt)
# ---------------------------------------------------------------------------


def is_startup_hook(path: str | os.PathLike[str]) -> bool:
    name = os.path.basename(str(path)).lower()
    return name in STARTUP_HOOK_NAMES or name.endswith(".pth")


def is_pycache_dir(path: str | os.PathLike[str]) -> bool:
    return os.path.basename(os.path.normpath(str(path))).lower() == "__pycache__"


def is_python_shadow_ext(path: str | os.PathLike[str]) -> bool:
    """Whether ``path`` is an importable shared-library extension module."""

    name = os.path.basename(str(path)).lower()
    for suffix in _EXTENSION_SUFFIXES:
        if name.endswith(suffix) and len(name) > len(suffix):
            return True
    return False


def extension_module_stem(path: str | os.PathLike[str]) -> str:
    """The module name an extension file would be imported as (or ``""``)."""

    name = os.path.basename(str(path)).lower()
    base = ""
    for suffix in _EXTENSION_SUFFIXES:
        if name.endswith(suffix) and len(name) > len(suffix):
            base = name[: -len(suffix)]
            break
    if not base:
        return ""
    match = _EXT_TAG_RE.match(base)
    return match.group("stem") if match else base


def is_init_shadow_ext(path: str | os.PathLike[str]) -> bool:
    """CM ``sandbox.isInitShadowExt``: an extension named ``__init__``."""

    return extension_module_stem(path) == "__init__"


def is_shadow_bytecode(path: str | os.PathLike[str]) -> bool:
    """Whether Python could load this bytecode in place of readable source.

    CM ``sandbox.isShadowBytecode``: bytecode inside ``__pycache__`` is always
    shadow bytecode; legacy ``mod.pyc`` next to ``mod.py`` is shadow only when
    the source is absent.
    """

    raw = str(path)
    lowered = raw.lower()
    if not lowered.endswith(_BYTECODE_SUFFIXES):
        return False
    parts = lowered.replace("\\", "/").split("/")
    if "__pycache__" in parts:
        return True
    # Outside ``__pycache__`` Python only loads legacy ``mod.pyc`` next to
    # (or instead of) ``mod.py``; ``mod.cpython-312.pyc`` here is inert.
    name = parts[-1]
    if name.count(".") != 1:
        return False
    return not os.path.exists(raw[:-1])


# ---------------------------------------------------------------------------
# Snapshot / scan
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TrackedFile:
    path: str
    mtime_ns: int
    size: int
    digest: str = ""


@dataclass
class PythonShadowSnapshot:
    roots: tuple[str, ...] = ()
    files: dict[str, TrackedFile] = field(default_factory=dict)
    truncated: bool = False


def file_digest(path: str | os.PathLike[str]) -> str:
    """SHA-256 of the file contents (``""`` when unreadable or too large)."""

    try:
        if os.path.getsize(path) > _MAX_DIGEST_BYTES:
            return ""
        digest = hashlib.sha256()
        with open(path, "rb") as handle:
            while True:
                chunk = handle.read(_DIGEST_CHUNK)
                if not chunk:
                    break
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return ""


def _is_tracked_name(name: str) -> bool:
    lowered = name.lower()
    if lowered in STARTUP_HOOK_NAMES or lowered.endswith(".pth"):
        return True
    return lowered.endswith(TRACKED_SUFFIXES)


def _should_digest(path: str) -> bool:
    lowered = str(path).lower()
    return lowered.endswith(_EXTENSION_SUFFIXES) or is_startup_hook(path)


def scan_python_files(
    roots: Iterable[str | os.PathLike[str]],
    *,
    time_budget_s: float = _DEFAULT_TIME_BUDGET_S,
    max_files: int = _DEFAULT_MAX_FILES,
) -> tuple[dict[str, TrackedFile], bool]:
    """Budgeted walk of ``roots``; returns ``(files, truncated)``."""

    files: dict[str, TrackedFile] = {}
    deadline = time.monotonic() + max(0.0, float(time_budget_s))
    truncated = False
    for root in roots:
        base = os.path.abspath(str(root))
        if not os.path.isdir(base):
            continue
        stack = [base]
        while stack and not truncated:
            directory = stack.pop()
            if time.monotonic() > deadline:
                truncated = True
                break
            try:
                with os.scandir(directory) as iterator:
                    entries = list(iterator)
            except OSError:
                continue
            for entry in entries:
                if time.monotonic() > deadline:
                    truncated = True
                    break
                try:
                    is_dir = entry.is_dir(follow_symlinks=False)
                except OSError:
                    continue
                if is_dir:
                    if entry.name.lower() not in _PRUNE_DIRS:
                        stack.append(entry.path)
                    continue
                if not _is_tracked_name(entry.name):
                    continue
                if len(files) >= max_files:
                    truncated = True
                    break
                try:
                    stat = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                path = os.path.abspath(entry.path)
                digest = file_digest(path) if _should_digest(path) else ""
                files[path] = TrackedFile(
                    path=path,
                    mtime_ns=stat.st_mtime_ns,
                    size=stat.st_size,
                    digest=digest,
                )
    return files, truncated


def snapshot_python_files(
    roots: Iterable[str | os.PathLike[str]],
    *,
    time_budget_s: float = _DEFAULT_TIME_BUDGET_S,
    max_files: int = _DEFAULT_MAX_FILES,
) -> PythonShadowSnapshot:
    normalized = tuple(os.path.abspath(str(root)) for root in roots)
    files, truncated = scan_python_files(
        normalized, time_budget_s=time_budget_s, max_files=max_files
    )
    return PythonShadowSnapshot(roots=normalized, files=files, truncated=truncated)


def _file_changed(old: TrackedFile, new: TrackedFile) -> bool:
    if old.digest and new.digest:
        return old.digest != new.digest
    return old.mtime_ns != new.mtime_ns or old.size != new.size


# ---------------------------------------------------------------------------
# Shadow detection helpers
# ---------------------------------------------------------------------------


def bytecode_candidates_for_source(source_path: str | os.PathLike[str]) -> list[str]:
    """Bytecode files Python could run in place of ``source_path``."""

    source = os.path.abspath(str(source_path))
    directory = os.path.dirname(source)
    name = os.path.basename(source).lower()
    stem = name[:-3] if name.endswith(".py") else name
    candidates: list[str] = []
    cache_dir = os.path.join(directory, "__pycache__")
    try:
        with os.scandir(cache_dir) as iterator:
            for entry in iterator:
                try:
                    if not entry.is_file():
                        continue
                except OSError:
                    continue
                lowered = entry.name.lower()
                if lowered.startswith(stem + ".") and lowered.endswith(_BYTECODE_SUFFIXES):
                    candidates.append(os.path.abspath(entry.path))
                elif lowered in {stem + ".pyc", stem + ".pyo"}:
                    candidates.append(os.path.abspath(entry.path))
    except OSError:
        pass
    # Legacy (non-__pycache__) bytecode next to the source.
    for suffix in (".pyc", ".pyo"):
        legacy = os.path.join(directory, stem + suffix)
        if os.path.exists(legacy):
            candidates.append(os.path.abspath(legacy))
    return candidates


def _pre_existing_shadow_extensions(
    source_path: str,
    current: dict[str, TrackedFile],
    snapshot_files: dict[str, TrackedFile],
    session_exts: set[str],
) -> list[str]:
    """Pre-existing extensions that would shadow the ``.py`` at ``source_path``."""

    source = os.path.abspath(source_path)
    directory = os.path.dirname(source)
    name = os.path.basename(source).lower()
    if not name.endswith(".py"):
        return []
    stem = name[:-3]
    if stem == "__init__":
        # ``pkg/__init__.py`` is shadowed by ``pkg/__init__*.so`` in the
        # package directory, and the package itself by ``pkg.so`` next to it.
        checks = [
            (directory, "__init__"),
            (os.path.dirname(directory), os.path.basename(directory).lower()),
        ]
    else:
        checks = [(directory, stem)]
    shadows: list[str] = []
    for search_dir, wanted_stem in checks:
        if not wanted_stem:
            continue
        try:
            with os.scandir(search_dir) as iterator:
                for entry in iterator:
                    try:
                        if not entry.is_file():
                            continue
                    except OSError:
                        continue
                    path = os.path.abspath(entry.path)
                    if path in session_exts:
                        continue  # quarantined this sweep; cannot shadow
                    if path not in snapshot_files or path not in current:
                        continue  # not pre-existing
                    if extension_module_stem(entry.name) != wanted_stem:
                        continue
                    shadows.append(path)
        except OSError:
            continue
    return sorted(set(shadows))


# ---------------------------------------------------------------------------
# Deny-list persistence (merged into SandboxPolicy.unreadable)
# ---------------------------------------------------------------------------


def _deny_path(workspace: str | os.PathLike[str]) -> str:
    return os.path.join(
        os.path.abspath(str(workspace)), ".deepcode", DENY_FILE_NAME
    )


def load_denied_paths(workspace: str | os.PathLike[str]) -> tuple[str, ...]:
    """Persisted Python shadow paths blocked from in-box reads."""

    try:
        with open(_deny_path(workspace), "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return ()
    items = data.get("paths", []) if isinstance(data, dict) else data
    if not isinstance(items, list):
        return ()
    result: list[str] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, str) or not item.strip():
            continue
        key = os.path.normcase(os.path.abspath(item))
        if key in seen:
            continue
        seen.add(key)
        result.append(item)
    return tuple(result)


def register_denied_paths(
    workspace: str | os.PathLike[str], paths: Iterable[str | os.PathLike[str]]
) -> list[str]:
    """Add ``paths`` to the workspace deny store and return the merged list."""

    existing = list(load_denied_paths(workspace))
    seen = {os.path.normcase(os.path.abspath(item)) for item in existing}
    for item in paths:
        path = os.path.abspath(str(item))
        key = os.path.normcase(path)
        if key in seen:
            continue
        seen.add(key)
        existing.append(path)
    target = _deny_path(workspace)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    payload = {"version": 1, "paths": existing}
    with open(target, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    return existing


def clear_denied_paths(workspace: str | os.PathLike[str]) -> None:
    try:
        os.remove(_deny_path(workspace))
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Sweep
# ---------------------------------------------------------------------------


@dataclass
class ShadowSweepReport:
    sandboxed: bool = False
    deleted: list[str] = field(default_factory=list)
    quarantined: list[tuple[str, str]] = field(default_factory=list)
    quarantine_dir: str = ""
    stale_bytecode_deleted: list[str] = field(default_factory=list)
    shadow_warnings: list[str] = field(default_factory=list)
    kept: list[str] = field(default_factory=list)
    denied_paths: list[str] = field(default_factory=list)
    changed_sources: list[str] = field(default_factory=list)
    removed_sources: list[str] = field(default_factory=list)
    messages: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    truncated: bool = False

    @property
    def changed_anything(self) -> bool:
        return bool(
            self.deleted
            or self.quarantined
            or self.stale_bytecode_deleted
            or self.shadow_warnings
            or self.kept
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "sandboxed": self.sandboxed,
            "deleted": list(self.deleted),
            "quarantined": [list(pair) for pair in self.quarantined],
            "quarantine_dir": self.quarantine_dir,
            "stale_bytecode_deleted": list(self.stale_bytecode_deleted),
            "shadow_warnings": list(self.shadow_warnings),
            "kept": list(self.kept),
            "denied_paths": list(self.denied_paths),
            "changed_sources": list(self.changed_sources),
            "removed_sources": list(self.removed_sources),
            "messages": list(self.messages),
            "warnings": list(self.warnings),
            "errors": list(self.errors),
            "truncated": self.truncated,
        }


def _root_for(path: str, roots: tuple[str, ...]) -> str:
    target = os.path.abspath(path)
    best = ""
    for root in roots:
        base = os.path.abspath(root)
        try:
            if os.path.commonpath([base, target]) == base and len(base) > len(best):
                best = base
        except ValueError:
            continue
    return best or (os.path.abspath(roots[0]) if roots else os.path.dirname(target))


def _unlink(path: str) -> str:
    try:
        os.remove(path)
        return ""
    except FileNotFoundError:
        return ""
    except OSError as exc:
        return f"{path}: {exc}"


def _quarantine_path(src: str, root: str, quarantine_dir: str) -> str:
    rel = os.path.relpath(src, root)
    if rel.startswith(".."):
        rel = os.path.basename(src)
    dest = os.path.join(quarantine_dir, rel)
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    stem, suffix = os.path.splitext(dest)
    counter = 1
    while os.path.exists(dest):
        dest = f"{stem}.{counter}{suffix}"
        counter += 1
    shutil.move(src, dest)
    return dest


def sweep_python_shadows(
    snapshot: PythonShadowSnapshot,
    *,
    sandboxed: bool,
    quarantine_dir: str | os.PathLike[str] | None = None,
    time_budget_s: float = _DEFAULT_TIME_BUDGET_S,
    max_files: int = _DEFAULT_MAX_FILES,
) -> ShadowSweepReport:
    """Compare the workspace against ``snapshot`` and act on session shadows."""

    report = ShadowSweepReport(sandboxed=bool(sandboxed))
    if not snapshot.roots:
        return report
    current, truncated = scan_python_files(
        snapshot.roots, time_budget_s=time_budget_s, max_files=max_files
    )
    report.truncated = bool(snapshot.truncated or truncated)
    if report.truncated:
        report.warnings.append(MSG_TRUNCATED)

    prior = snapshot.files
    new_paths = sorted(path for path in current if path not in prior)
    changed_paths = sorted(
        path for path in current if path in prior and _file_changed(prior[path], current[path])
    )
    removed_paths = sorted(path for path in prior if path not in current)
    touched = list(dict.fromkeys(new_paths + changed_paths))
    touched_set = set(touched)

    session_pyc = [p for p in touched if p.lower().endswith(_BYTECODE_SUFFIXES)]
    session_hooks = [p for p in touched if is_startup_hook(p)]
    session_exts = [p for p in touched if is_python_shadow_ext(p)]
    session_exts_set = set(session_exts)

    report.changed_sources = [
        p
        for p in touched
        if p.lower().endswith(".py") and not is_startup_hook(p)
    ]
    report.removed_sources = [
        p
        for p in removed_paths
        if p.lower().endswith(".py") and not is_startup_hook(p)
    ]

    # Pre-existing extensions that now shadow sources the session wrote.
    shadow_exts: list[str] = []
    for source in report.changed_sources:
        shadow_exts.extend(
            _pre_existing_shadow_extensions(
                source, current, prior, session_exts_set
            )
        )
    shadow_exts = sorted(set(shadow_exts))
    report.shadow_warnings = list(shadow_exts)

    # Pre-existing stale bytecode that would run in place of a changed or
    # removed source.
    stale_sources = list(
        dict.fromkeys(
            [
                p
                for p in touched
                if p.lower().endswith(".py") and not is_startup_hook(p)
            ]
            + report.removed_sources
        )
    )
    handled_bytecode = set(session_pyc)
    stale_candidates: list[str] = []
    for source in stale_sources:
        for candidate in bytecode_candidates_for_source(source):
            if candidate in handled_bytecode:
                continue
            if candidate in prior and candidate in current:
                stale_candidates.append(candidate)
    stale_candidates = sorted(set(stale_candidates))

    if not sandboxed:
        # Keep everything; warn about anything Python could run instead of
        # the readable source.
        kept = list(
            dict.fromkeys(
                session_pyc + session_hooks + session_exts + stale_candidates + shadow_exts
            )
        )
        report.kept = sorted(kept)
        if report.kept:
            report.warnings.append(
                MSG_HOST_SHADOW_WARN % (len(report.kept), ", ".join(report.kept))
            )
        if shadow_exts:
            report.shadow_warnings = list(shadow_exts)
            report.warnings.append(
                MSG_PREEXISTING_SHADOW % (len(shadow_exts), ", ".join(shadow_exts))
            )
        return report

    # --- sandboxed session: enforce -------------------------------------
    qdir = (
        os.path.abspath(str(quarantine_dir))
        if quarantine_dir is not None
        else os.path.join(
            os.path.abspath(snapshot.roots[0]),
            ".deepcode",
            QUARANTINE_DIR_NAME,
            uuid.uuid4().hex[:12],
        )
    )
    report.quarantine_dir = qdir

    for path in session_pyc + session_hooks:
        error = _unlink(path)
        if error:
            report.errors.append(error)
        else:
            report.deleted.append(path)

    for path in session_exts:
        root = _root_for(path, snapshot.roots)
        try:
            dest = _quarantine_path(path, root, qdir)
        except OSError as exc:
            report.errors.append(f"{path}: {exc}")
            continue
        report.quarantined.append((path, dest))

    for path in stale_candidates:
        error = _unlink(path)
        if error:
            report.errors.append(error)
        else:
            report.stale_bytecode_deleted.append(path)

    if shadow_exts:
        by_root: dict[str, list[str]] = {}
        for path in shadow_exts:
            by_root.setdefault(_root_for(path, snapshot.roots), []).append(path)
        for root, paths in by_root.items():
            try:
                register_denied_paths(root, paths)
            except OSError as exc:
                report.errors.append(f"deny list {root}: {exc}")
            report.denied_paths.extend(paths)

    if report.deleted:
        report.messages.append(
            MSG_REMOVED_SESSION_FILES
            % (len(report.deleted), ", ".join(report.deleted))
        )
    if report.quarantined:
        report.messages.append(
            MSG_QUARANTINED_EXT
            % (
                len(report.quarantined),
                qdir,
                ", ".join(src for src, _ in report.quarantined),
            )
        )
    if report.stale_bytecode_deleted:
        report.messages.append(
            MSG_REMOVED_STALE_PYC
            % (len(report.stale_bytecode_deleted), ", ".join(report.stale_bytecode_deleted))
        )
    if shadow_exts:
        report.warnings.append(
            MSG_PREEXISTING_SHADOW % (len(shadow_exts), ", ".join(shadow_exts))
        )
        report.warnings.append(
            MSG_BLOCKED_IN_SANDBOX % (len(shadow_exts), ", ".join(shadow_exts))
        )
    return report


# ---------------------------------------------------------------------------
# Session guard
# ---------------------------------------------------------------------------


def shadow_sweep_enabled() -> bool:
    """``DEEPCODE_SANDBOX_SHADOW_SWEEP`` kill switch (default on)."""

    raw = os.environ.get("DEEPCODE_SANDBOX_SHADOW_SWEEP", "").strip().lower()
    if not raw:
        return True
    return raw not in {"0", "false", "off", "no"}


def session_sandboxed() -> bool:
    """Whether commands in this session ran behind a write-fencing backend."""

    try:
        from core.harness.sandbox import fences_writes, sandbox_backend, sandbox_enabled

        return bool(sandbox_enabled()) and bool(fences_writes(sandbox_backend()))
    except Exception:  # noqa: BLE001 - a broken sandbox probe must not break the run
        return False


class PythonShadowGuard:
    """Take a snapshot before a session and sweep its shadows afterwards."""

    def __init__(
        self,
        workspace: str | os.PathLike[str],
        *,
        sandboxed: bool | None = None,
        quarantine_dir: str | os.PathLike[str] | None = None,
        time_budget_s: float = _DEFAULT_TIME_BUDGET_S,
        max_files: int = _DEFAULT_MAX_FILES,
    ) -> None:
        self.workspace = os.path.abspath(str(workspace))
        self.sandboxed = session_sandboxed() if sandboxed is None else bool(sandboxed)
        self.quarantine_dir = (
            os.path.abspath(str(quarantine_dir)) if quarantine_dir is not None else None
        )
        self.time_budget_s = time_budget_s
        self.max_files = max_files
        self.snapshot: PythonShadowSnapshot | None = None

    def start(self) -> PythonShadowGuard:
        self.snapshot = snapshot_python_files(
            [self.workspace],
            time_budget_s=self.time_budget_s,
            max_files=self.max_files,
        )
        return self

    def finish(self) -> ShadowSweepReport | None:
        if self.snapshot is None:
            return None
        report = sweep_python_shadows(
            self.snapshot,
            sandboxed=self.sandboxed,
            quarantine_dir=self.quarantine_dir,
            time_budget_s=self.time_budget_s,
            max_files=self.max_files,
        )
        for message in report.messages:
            logger.info(message)
        for warning in report.warnings:
            logger.warning(warning)
        for error in report.errors:
            logger.warning("python shadow sweep: {}", error)
        return report
