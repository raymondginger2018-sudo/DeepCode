"""Session write-scope gates (ported from CodeMender's ``tools`` package).

CodeMender's write tools run four gates before any file write; DEEPCODE's
permission engine previously carried only the generic ``PermissionEngine``
(sensitive paths, hook configs, mode ladder) and had no notion of *where in
the workspace this session may write*.  This module ports the four gates as
pure predicates returning a structured :class:`DenyDecision` whose ``reason``
is the CodeMender message verbatim (so model behaviour aligns) and whose
``audit_event`` is the CodeMender audit line:

* :func:`check_write_scope_path` — resolved path outside the session write
  scope (``write denied: %q resolves to %s, outside this session's write
  scope %s/. Write it to %s instead.``);
* :func:`check_fix_write_scope` — protected CI/CD / static-analysis / build /
  repository configuration file that is not itself the fix target;
* :func:`check_denied_write_path` — the read-only task description file;
* :func:`check_protected_metadata_write` — inside ``.git`` / ``.hg`` (and the
  control-plane entries of ``.deepcode``).

Scope shapes, mirroring CodeMender's session constructors:

* ``WriteScope.session(root)`` — any path under the workspace root (the
  default shape: a thin containment fence);
* ``WriteScope.verify(root)`` — only the artifact directory (``.exploit/``);
* ``WriteScope.fix(root, allowed_paths=...)`` — the target file + dataflow /
  call-path source files + focused regression tests, plus artifact dirs.

One deliberate divergence from CodeMender: CodeMender protects its whole
``.codemender`` directory as metadata.  DEEPCODE's workspace ``.deepcode/``
doubles as agent scratch space (``progress.md``, ``memory/``, ``tool-results``,
``workflows/runs``), so only its control-plane entries — hooks, settings,
credentials, command policy, agent definitions, output styles, skills — are
treated as protected metadata; the data entries stay writable.

Paths are compared after ``os.path.realpath`` + ``os.path.normcase`` so a
symlink or ``..`` cannot smuggle a write out of scope, and Windows path
case-folding cannot split the comparison.  Callers wire this into
:class:`core.harness.permissions.PermissionEngine` via its ``write_scope``
field; shell writes are not fenced here (the OS sandbox and the protected
config reconcile pass cover those).
"""

from __future__ import annotations

import fnmatch
import json
import os
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

__all__ = [
    "DenyDecision",
    "PROTECTED_METADATA_DIRS",
    "WriteScope",
    "canonical_path",
    "check_denied_write_path",
    "check_fix_write_scope",
    "check_protected_metadata_write",
    "check_write_path",
    "check_write_scope_path",
    "go_quote",
    "is_protected_metadata_path",
    "is_protected_repo_config",
    "resolve_path",
]


def go_quote(value: object) -> str:
    """Approximate Go's ``%q`` (double-quoted, escaped) for path displays."""

    return json.dumps(str(value), ensure_ascii=False)


def resolve_path(raw: str, root: str) -> str:
    """Resolve ``raw`` against ``root`` to an absolute real path.

    Symlinks and ``..`` are resolved before any scope comparison, so containment
    checks cannot be fooled by a link placed inside the workspace. Nonexistent
    targets still resolve (``realpath`` is non-strict), which is what a
    pre-write check needs.
    """

    base = Path(root)
    candidate = Path(os.path.expanduser(str(raw)))
    if not candidate.is_absolute():
        candidate = base / candidate
    try:
        return os.path.realpath(candidate)
    except OSError:
        return os.path.normpath(str(candidate))


def canonical_path(path: str) -> str:
    """Case-folded comparison form (Windows and macOS are case-insensitive)."""

    return os.path.normcase(os.path.normpath(path))


def _is_within(child_real: str, parent_real: str) -> bool:
    child = canonical_path(child_real)
    parent = canonical_path(parent_real).rstrip(os.sep)
    return child == parent or child.startswith(parent + os.sep)


def _posix_rel(raw_path: str, root: str) -> str | None:
    """Workspace-relative POSIX path if ``raw_path`` resolves inside ``root``."""

    real_root = resolve_path(root, root)
    real = resolve_path(raw_path, root)
    if not _is_within(real, real_root):
        return None
    rel = os.path.relpath(real, real_root)
    if rel == ".":
        return ""
    return rel.replace(os.sep, "/")


# -- protected repository configuration --------------------------------------

# CI/CD, static-analysis, build and repository configuration.  Mirrors
# CodeMender's IsProtectedRepoConfigPath list (Jenkinsfile,
# sonar-project.properties, .github/**, .gitlab-ci.yml, .travis.yaml, Makefile,
# Dockerfile, docker-compose*) plus the common siblings of each family.
_PROTECTED_CONFIG_DIRS: frozenset[str] = frozenset(
    {
        ".github",
        ".gitlab",
        ".circleci",
        ".buildkite",
        ".azure-pipelines",
    }
)
_PROTECTED_CONFIG_BASENAMES: frozenset[str] = frozenset(
    {
        "jenkinsfile",
        "sonar-project.properties",
        ".gitlab-ci.yml",
        ".gitlab-ci.yaml",
        ".travis.yml",
        ".travis.yaml",
        "makefile",
        "gnumakefile",
        "dockerfile",
        "containerfile",
        "azure-pipelines.yml",
        "azure-pipelines.yaml",
        ".codecov.yml",
        "codecov.yml",
    }
)
_PROTECTED_CONFIG_PREFIXES: tuple[str, ...] = ("docker-compose", "compose.")


def is_protected_repo_config(
    rel_path: str, extra_patterns: Iterable[str] = ()
) -> bool:
    """Whether ``rel_path`` names a protected CI/build/repository config file.

    ``rel_path`` is a workspace-relative path (forward or back slashes).  The
    check is case-insensitive.  ``extra_patterns`` lets a project add its own
    protected files (fnmatch against the relative path and the basename, the
    way CodeMender's ``appendProtectedFiles`` extends the built-in list).
    """

    rel = str(rel_path or "").replace("\\", "/").strip("/")
    if not rel:
        return False
    lowered = rel.casefold()
    parts = [part.casefold() for part in lowered.split("/") if part]
    if not parts:
        return False
    if any(part in _PROTECTED_CONFIG_DIRS for part in parts[:-1]):
        return True
    basename = parts[-1]
    if basename in _PROTECTED_CONFIG_BASENAMES:
        return True
    if basename.startswith(_PROTECTED_CONFIG_PREFIXES):
        return True
    for pattern in extra_patterns or ():
        pat = str(pattern).replace("\\", "/").casefold()
        if fnmatch.fnmatchcase(lowered, pat) or fnmatch.fnmatchcase(basename, pat):
            return True
    return False


# -- protected metadata directories -------------------------------------------

PROTECTED_METADATA_DIRS: tuple[str, ...] = (".git", ".hg", ".codemender")

# Inside ``.deepcode`` only the control plane is protected; the rest is the
# agent's own scratch space (see module docstring).
_DEEPCODE_CONTROL_ENTRIES: tuple[str, ...] = (
    "hooks.json",
    "settings.json",
    "credentials",
    "credentials.*",
    "credentials*",
    "command_policy.yaml",
    "command_policy.yml",
    "agents",
    "output-styles",
    "skills",
    "mcp_servers*",
    "hooks",
)


def _is_deepcode_control_path(parts: list[str]) -> bool:
    """Whether ``parts`` (casefolded) name a protected ``.deepcode`` entry."""

    for index, part in enumerate(parts):
        if part != ".deepcode" or index == len(parts) - 1:
            continue
        rest = parts[index + 1 :]
        if not rest:
            return True  # the directory entry itself
        head = rest[0]
        for pattern in _DEEPCODE_CONTROL_ENTRIES:
            if fnmatch.fnmatchcase(head, pattern):
                return True
    return False


# Workspace ``.claude`` control-plane entries DEEPCODE loads and trusts: the
# Claude-compatible settings files (permission rules + hooks) and the hook
# directory. Borrowed from Grok Build's write-deny on its own hook/config
# sources: a session must not rewrite the declarations that a later trusted
# session will execute (sandbox write-deny / protected metadata). They stay
# readable so the agent can inspect them.
_CLAUDE_CONTROL_ENTRIES: tuple[str, ...] = (
    "settings.json",
    "settings.local.json",
    "hooks",
)


def _is_claude_control_path(parts: list[str]) -> bool:
    for index, part in enumerate(parts):
        if part != ".claude" or index == len(parts) - 1:
            continue
        rest = parts[index + 1 :]
        if not rest:
            return True
        if rest[0] in _CLAUDE_CONTROL_ENTRIES:
            return True
    return False


def is_protected_metadata_path(
    raw_path: str, root: str | None = None
) -> bool:
    """Whether ``raw_path`` lies inside protected VCS / harness metadata.

    ``.git`` and ``.hg`` are blanket-protected (VCS internals; a session must
    never rewrite history through them).  ``.codemender`` is protected as in
    CodeMender.  ``.deepcode`` protects its control-plane entries only, so
    ``.deepcode/progress.md`` and ``.deepcode/memory/*`` stay writable.
    """

    if root is not None:
        probe = _posix_rel(raw_path, root)
        if probe is None:
            probe = str(raw_path)
    else:
        probe = str(raw_path)
    lowered = probe.replace("\\", "/").casefold()
    parts = [part for part in lowered.split("/") if part and part != "."]
    if any(part in PROTECTED_METADATA_DIRS for part in parts):
        return True
    if _is_deepcode_control_path(parts):
        return True
    return _is_claude_control_path(parts)


# -- decisions -----------------------------------------------------------------


@dataclass(frozen=True)
class DenyDecision:
    """Structured write-gate refusal: model-facing reason + audit line."""

    reason: str
    audit_event: str
    violation: str  # "write_scope" | "fix_scope" | "denied_path" | "protected_metadata"


def _audit_suffix(tool_name: str, session_label: str) -> str:
    parts = [str(tool_name or "").strip(), str(session_label or "").strip()]
    return " ".join(part for part in parts if part)


def check_protected_metadata_write(
    raw_path: str,
    resolved: str,
    *,
    tool_name: str = "",
    session_label: str = "",
) -> DenyDecision:
    reason = (
        f"write denied: {go_quote(raw_path)} is inside a protected .git, .hg, "
        "or .deepcode directory"
    )
    audit = (
        "PROTECTED PATH VIOLATION: Agent attempted to modify protected "
        f"directory {go_quote(raw_path)} (resolved: {resolved}) "
        f"{_audit_suffix(tool_name, session_label)}"
    ).rstrip()
    return DenyDecision(reason=reason, audit_event=audit, violation="protected_metadata")


def check_denied_write_path(
    raw_path: str,
    resolved: str,
    *,
    tool_name: str = "",
    session_label: str = "",
) -> DenyDecision:
    reason = (
        f"write denied: {go_quote(raw_path)} is the read-only task "
        "description file for this fix session"
    )
    audit = (
        "FIX SCOPE VIOLATION: Agent attempted to modify locked task file "
        f"{go_quote(raw_path)} (resolved: {resolved}) "
        f"{_audit_suffix(tool_name, session_label)}"
    ).rstrip()
    return DenyDecision(reason=reason, audit_event=audit, violation="denied_path")


def check_fix_write_scope(
    raw_path: str,
    resolved: str,
    *,
    target: str | None = None,
    tool_name: str = "",
    session_label: str = "",
) -> DenyDecision:
    """Refuse a protected config write that is not part of the fix target."""

    if target:
        reason = (
            f"write denied: {go_quote(raw_path)} is a CI/CD, static analysis, "
            "build, or repository configuration file outside the target "
            f"finding ({target}); only modify files directly involved in the "
            "vulnerability dataflow"
        )
        audit_target = target
    else:
        reason = (
            f"write denied: {go_quote(raw_path)} is a CI/CD, static analysis, "
            "build, or repository configuration file outside the fix scope; "
            "only modify source files directly involved in remediating the "
            "vulnerability"
        )
        audit_target = "fix scope"
    audit = (
        "FIX SCOPE VIOLATION: Agent attempted to modify protected "
        f"configuration file {go_quote(raw_path)} (resolved: {resolved}, "
        f"target: {audit_target}) {_audit_suffix(tool_name, session_label)}"
    ).rstrip()
    return DenyDecision(reason=reason, audit_event=audit, violation="fix_scope")


def check_write_scope_path(
    raw_path: str,
    resolved: str,
    *,
    scope_display: str,
    suggestion: str,
    tool_name: str = "",
    session_label: str = "",
) -> DenyDecision:
    reason = (
        f"write denied: {go_quote(raw_path)} resolves to {resolved}, outside "
        f"this session's write scope {scope_display}/. Write it to "
        f"{suggestion}/ instead."
    )
    audit = (
        "WRITE SCOPE VIOLATION: Agent attempted to write "
        f"{go_quote(raw_path)} (resolved: {resolved}, write scope: "
        f"{scope_display}/) {_audit_suffix(tool_name, session_label)}"
    ).rstrip()
    return DenyDecision(reason=reason, audit_event=audit, violation="write_scope")


@dataclass
class WriteScope:
    """Where this session may write, plus the gates protecting everything else.

    ``mode`` selects the scope shape:

    * ``"session"`` — any path inside ``root``; only the metadata and
      denied-path gates apply (no protected-config gate, because a plain
      coding session legitimately edits its own CI files);
    * ``"verify"`` — only ``artifact_dirs`` (default ``.exploit/``);
    * ``"fix"`` — ``allowed_paths`` plus ``artifact_dirs``; protected config
      files are refused unless they are themselves in ``allowed_paths``.
    """

    root: str
    allowed_paths: tuple[str, ...] = ()
    artifact_dirs: tuple[str, ...] = ()
    denied_write_paths: tuple[str, ...] = ()
    target_finding: str | None = None
    mode: str = "session"
    extra_protected_config_patterns: tuple[str, ...] = ()
    session_label: str = ""

    def __post_init__(self) -> None:
        self.root = str(self.root)
        self.allowed_paths = tuple(self.allowed_paths or ())
        self.artifact_dirs = tuple(self.artifact_dirs or ())
        self.denied_write_paths = tuple(self.denied_write_paths or ())
        self.extra_protected_config_patterns = tuple(
            self.extra_protected_config_patterns or ()
        )

    # -- constructors -------------------------------------------------------

    @classmethod
    def session(cls, root: str, **kwargs: object) -> WriteScope:
        return cls(root=root, mode="session", **kwargs)  # type: ignore[arg-type]

    @classmethod
    def verify(
        cls,
        root: str,
        *,
        artifact_dirs: Iterable[str] = (".exploit",),
        **kwargs: object,
    ) -> WriteScope:
        return cls(
            root=root,
            mode="verify",
            artifact_dirs=tuple(artifact_dirs),
            **kwargs,  # type: ignore[arg-type]
        )

    @classmethod
    def fix(
        cls,
        root: str,
        allowed_paths: Iterable[str],
        *,
        target_finding: str | None = None,
        artifact_dirs: Iterable[str] = (".exploit",),
        **kwargs: object,
    ) -> WriteScope:
        return cls(
            root=root,
            mode="fix",
            allowed_paths=tuple(allowed_paths),
            artifact_dirs=tuple(artifact_dirs),
            target_finding=target_finding,
            **kwargs,  # type: ignore[arg-type]
        )

    # -- path queries -------------------------------------------------------

    def resolved_root(self) -> str:
        return resolve_path(self.root, self.root)

    def relative(self, raw_path: str) -> str | None:
        """Workspace-relative POSIX path, or ``None`` when outside the root."""

        return _posix_rel(raw_path, self.root)

    def _real_allowed(self, entries: Iterable[str]) -> list[str]:
        return [resolve_path(entry, self.root) for entry in entries if str(entry).strip()]

    def allowed_entries(self) -> list[str]:
        """Entry points (real paths) this scope permits."""

        entries: list[str] = []
        if self.mode == "verify":
            entries.extend(self._real_allowed(self.artifact_dirs))
        elif self.mode == "fix":
            entries.extend(self._real_allowed(self.allowed_paths))
            entries.extend(self._real_allowed(self.artifact_dirs))
        return entries

    def scope_display(self) -> str:
        """The scope root shown in deny messages (``%s/`` in the CM text)."""

        root = self.resolved_root()
        if self.mode == "verify" and len(self.artifact_dirs) == 1:
            return f"{root.rstrip(os.sep)}{os.sep}{self.artifact_dirs[0]}"
        return root.rstrip(os.sep)

    def suggestion_for(self, raw_path: str) -> str:
        """Preferred legal destination to name in the deny message."""

        if self.mode == "verify":
            if self.artifact_dirs:
                return f"{self.resolved_root().rstrip(os.sep)}{os.sep}{self.artifact_dirs[0]}"
            return self.scope_display()
        if self.allowed_paths:
            first = resolve_path(self.allowed_paths[0], self.root).rstrip(os.sep)
            # A file target suggests its directory; a directory target itself.
            candidate = Path(first)
            if candidate.suffix:
                return str(candidate.parent)
            return first
        if self.artifact_dirs:
            return f"{self.resolved_root().rstrip(os.sep)}{os.sep}{self.artifact_dirs[0]}"
        return self.scope_display()

    def is_allowed(self, raw_path: str) -> bool:
        """Whether ``raw_path`` may be written under this scope (no deny text)."""

        real = resolve_path(raw_path, self.root)
        root_real = self.resolved_root()
        if self.mode == "session":
            # The scope root is the workspace; ``allowed_paths`` in session
            # mode are extra roots (Claude Code ``--add-dir`` parity).
            if _is_within(real, root_real):
                return True
            return any(
                _is_within(real, entry)
                for entry in self._real_allowed(self.allowed_paths)
            )
        if not _is_within(real, root_real):
            return False
        entries = self.allowed_entries()
        if not entries:
            # verify with no artifact dirs: nothing is writable.
            return False
        return any(_is_within(real, entry) for entry in entries)

    def check(self, raw_path: str, *, tool_name: str = "") -> DenyDecision | None:
        """Apply all four gates to one write target; ``None`` means allowed."""

        real = resolve_path(raw_path, self.root)
        rel = _posix_rel(raw_path, self.root)

        if is_protected_metadata_path(rel if rel is not None else real, self.root):
            return check_protected_metadata_write(
                raw_path,
                real,
                tool_name=tool_name,
                session_label=self.session_label,
            )

        if self.denied_write_paths:
            for denied in self.denied_write_paths:
                if _is_within(real, resolve_path(denied, self.root)):
                    return check_denied_write_path(
                        raw_path,
                        real,
                        tool_name=tool_name,
                        session_label=self.session_label,
                    )

        if self.mode == "fix" and rel is not None:
            allowed_real = self._real_allowed(self.allowed_paths)
            explicitly_allowed = any(
                _is_within(real, entry) for entry in allowed_real
            )
            if (
                not explicitly_allowed
                and is_protected_repo_config(
                    rel, self.extra_protected_config_patterns
                )
            ):
                return check_fix_write_scope(
                    raw_path,
                    real,
                    target=self.target_finding,
                    tool_name=tool_name,
                    session_label=self.session_label,
                )

        if not self.is_allowed(raw_path):
            return check_write_scope_path(
                raw_path,
                real,
                scope_display=self.scope_display(),
                suggestion=self.suggestion_for(raw_path),
                tool_name=tool_name,
                session_label=self.session_label,
            )
        return None


def check_write_path(
    raw_path: str, scope: WriteScope, *, tool_name: str = ""
) -> DenyDecision | None:
    """Module-level convenience wrapper around :meth:`WriteScope.check`."""

    return scope.check(raw_path, tool_name=tool_name)
