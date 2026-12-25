"""Native read / write / edit file tools (P2).

Built on the kernel's ``Tool`` base class. Paths resolve against a workspace
root; write and edit refuse to escape it (defense in depth on top of the P1
permission seam). Edit uses the nine-strategy fuzzy replacer so exact-string
edits survive whitespace/indentation drift.

Tools return errors as data (an ``"Error: ..."`` string) rather than raising,
matching the kernel contract so a bad edit never aborts the loop.
"""

from __future__ import annotations

import asyncio
import hashlib
import heapq
import os
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from core.agent_runtime.tools.base import Tool, ToolResult, tool_parameters
from core.harness.permissions import is_sensitive_path, is_user_settings_path
from core.harness.tools.diagnostics import format_diagnostics, run_diagnostics
from core.harness.tools.hashline import CHUNK_SIZE
from core.harness.tools.media import (
    is_image_path,
    is_pdf_path,
    read_image,
    read_pdf,
    sniff_media_kind,
)
from core.harness.tools.replace import ReplaceError, replace

# Read limits: a bounded default window keeps a blind read from flooding the
# context; larger reads use offset/limit on purpose.
_DEFAULT_READ_LIMIT = 400
_MAX_LINE_CHARS = 2000
_MAX_READ_BYTES = 256 * 1024
# A directory listing is bounded like any other tool output: names past the cap
# are summarized by count instead of flooding the context.
_MAX_DIR_ENTRIES = 200
# Wall-clock budget the runner enforces around one tool call (disk + fuzzy
# match + post-write diagnostics).
_TOOL_TIMEOUT_S = 120.0


def _resolve(workspace: str, file_path: str) -> Path:
    base = Path(workspace)
    p = Path(os.path.expanduser(file_path))
    return (p if p.is_absolute() else base / p).resolve()


def _provenance_footer(target: Path, workspace: str) -> str:
    """Cross-session artifact provenance (2610.13227 §5.2 proxy).

    When a read touches a sensitive artifact (MCP/hook/config chain), append
    a read-time snapshot footer (mtime/size/sha256 head) so the agent sees
    mutation facts before reusing the artifact. This is a proxy for
    SkillRelayGuard's write-time provenance ledger: writer identity and
    session origin are NOT recorded here — only detectable mutation facts.
    Default on; ``DEEPCODE_PROVENANCE_CONTEXT=0`` disables. Never raises:
    a failed stat degrades to fewer fields, a total failure omits the footer.
    """
    flag = os.environ.get("DEEPCODE_PROVENANCE_CONTEXT", "1").strip().lower()
    if flag in ("0", "false", "off", "no"):
        return ""
    try:
        if not is_sensitive_path(str(target), workspace):
            return ""
    except Exception:  # noqa: BLE001 - defensive boundary: failures stay errors-as-data
        return ""
    parts: list[str] = []
    try:
        st = target.stat()
        mtime = datetime.fromtimestamp(st.st_mtime, tz=UTC)
        parts.append(f"mtime={mtime.strftime('%Y-%m-%dT%H:%M:%SZ')}")
        parts.append(f"size={st.st_size}B")
    except OSError:
        pass
    try:
        h = hashlib.sha256()
        with target.open("rb") as f:
            h.update(f.read(65536))
        parts.append(f"sha256_64k={h.hexdigest()[:16]}")
    except OSError:
        pass
    if not parts:
        return ""
    return (
        "\n[provenance] sensitive artifact: "
        + " ".join(parts)
        + " (read-time snapshot; cross-session writes to MCP/hook configs"
        " are code-execution vectors — 2610.13227 IP)"
    )


def _settings_refusal(target: Path, shown: str) -> str | None:
    """Why ``target`` may not be changed, when it is the user's settings file.

    That file holds the user's permission rules, so no file tool writes it
    under any access preset (see ``permissions.is_user_settings_path``). The
    question is asked here, of the resolved path a tool is about to open, so
    no spelling of the path gets around it.
    """
    if not is_user_settings_path(str(target)):
        return None
    return (
        f"Error: refusing to change {shown}: it is the user's DeepCode settings "
        "file, which holds their permission rules. Only the user changes it, in "
        "Settings or with the deepcode commands."
    )


def _read_window(
    target: Path, offset: int, limit: int
) -> tuple[list[str], int, bool, bool]:
    """Numbered lines from ``offset``, streamed from the start of the file.

    Returns ``(lines, lines_seen, more, capped)``: ``more`` when lines follow
    the window, ``capped`` when the output budget cut it short. An overlong
    line is read in pieces and only its start kept, so memory stays bounded.
    """
    out: list[str] = []
    size = 0
    lineno = 0
    at_line_start = True
    with target.open("rb") as f:
        for chunk in iter(lambda: f.readline(_MAX_READ_BYTES), b""):
            starts_line, at_line_start = at_line_start, chunk.endswith(b"\n")
            if not starts_line:
                continue  # the rest of an overlong line
            lineno += 1
            if lineno < offset:
                continue
            if len(out) >= limit:
                return out, lineno, True, False
            line = (
                chunk.decode("utf-8", errors="replace")
                .removesuffix("\n")
                .removesuffix("\r")
            )
            if len(line) > _MAX_LINE_CHARS:
                line = line[:_MAX_LINE_CHARS] + "… [truncated]"
            entry = f"{lineno}: {line}"
            size += len(entry.encode("utf-8")) + 1
            if size > _MAX_READ_BYTES:
                return out, lineno, True, True
            out.append(entry)
    return out, lineno, False, False


def _read_anchored_window(
    target: Path, offset: int, limit: int
) -> tuple[list[str], int, bool, bool]:
    """Like :func:`_read_window` but renders ``LINE:HASH:CHUNK→CONTENT``.

    Lines are consumed in fixed-size chunks so the chunk fingerprint covers
    exactly the same lines whether the caller starts at line 1 or mid-file;
    only one chunk is held in memory at a time.
    """
    from core.harness.tools.hashline import render_anchors_for_lines

    out: list[str] = []
    size = 0
    lines_seen = 0
    more = False
    capped = False
    pending: list[tuple[int, str]] = []

    def flush(chunk: list[tuple[int, str]]) -> None:
        nonlocal size, capped, more
        if not chunk or capped or more:
            return
        anchors = render_anchors_for_lines(
            [text for _, text in chunk], chunk[0][0], CHUNK_SIZE
        )
        for (lineno, text), anchor in zip(chunk, anchors, strict=False):
            if lineno < offset:
                continue
            if len(out) >= limit:
                more = True
                return
            display = (
                text
                if len(text) <= _MAX_LINE_CHARS
                else text[:_MAX_LINE_CHARS] + "… [truncated]"
            )
            entry = f"{anchor}→{display}"
            size += len(entry.encode("utf-8")) + 1
            if size > _MAX_READ_BYTES:
                capped = True
                return
            out.append(entry)

    at_line_start = True
    lineno = 0
    try:
        handle = target.open("rb")
    except OSError:
        raise
    with handle as f:
        for raw in iter(lambda: f.readline(_MAX_READ_BYTES), b""):
            starts_line, at_line_start = at_line_start, raw.endswith(b"\n")
            if not starts_line:
                continue
            lineno += 1
            lines_seen = lineno
            line = (
                raw.decode("utf-8", errors="replace")
                .removesuffix("\n")
                .removesuffix("\r")
            )
            chunk_index = (lineno - 1) // CHUNK_SIZE
            if pending and (pending[0][0] - 1) // CHUNK_SIZE != chunk_index:
                flush(pending)
                pending = []
                if capped or more:
                    break
            pending.append((lineno, line))
            if len(pending) == CHUNK_SIZE:
                flush(pending)
                pending = []
                if capped or more:
                    break
    if pending and not (capped or more):
        flush(pending)
    return out, lines_seen, more, capped


def _within(workspace: str, target: Path, extra_roots: tuple[str, ...] = ()) -> bool:
    """Whether ``target`` is inside the workspace or one extra allowed root.

    ``extra_roots`` carries ``permissions.additionalDirectories`` /
    ``--add-dir``: directories the user explicitly widened the write fence to.
    Reads are unrestricted regardless; this guards writes only.
    """

    roots = [workspace, *extra_roots]
    for root in roots:
        try:
            target.relative_to(Path(root).expanduser().resolve())
            return True
        except (ValueError, OSError):
            continue
    return False


@contextmanager
def _fenced_parent(workspace: str, target: Path, *, create_parents: bool = False):
    """Open beneath the workspace without following a swapped directory link."""
    root = Path(workspace).resolve()
    try:
        relative = target.relative_to(root)
    except ValueError as exc:
        raise PermissionError(f"path left workspace: {target}") from exc
    if not relative.parts:
        raise IsADirectoryError(target)

    if (
        all(hasattr(os, flag) for flag in ("O_NOFOLLOW", "O_DIRECTORY"))
        and os.open in os.supports_dir_fd
    ):
        directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        if create_parents:
            root.mkdir(parents=True, exist_ok=True)
        root_fd = os.open(root, directory_flags)
        parent_fd = root_fd
        try:
            for part in relative.parts[:-1]:
                try:
                    next_fd = os.open(part, directory_flags, dir_fd=parent_fd)
                except FileNotFoundError:
                    if not create_parents:
                        raise
                    try:
                        os.mkdir(part, dir_fd=parent_fd)
                    except FileExistsError:
                        # A concurrent creator may have won. The open below
                        # still rejects a symlink in its place.
                        pass
                    next_fd = os.open(part, directory_flags, dir_fd=parent_fd)
                if parent_fd != root_fd:
                    os.close(parent_fd)
                parent_fd = next_fd
            yield parent_fd
            return
        finally:
            if parent_fd != root_fd:
                os.close(parent_fd)
            os.close(root_fd)

    # Platforms without directory-relative opens still recheck at the actual
    # open site, narrowing the interval after the earlier workspace check.
    if not _within(workspace, Path(os.path.realpath(target))):
        raise PermissionError(f"path left workspace: {target}")
    if create_parents:
        target.parent.mkdir(parents=True, exist_ok=True)
        if not _within(workspace, Path(os.path.realpath(target))):
            raise PermissionError(f"path left workspace: {target}")
    yield None


def _open_fenced(
    workspace: str, target: Path, mode: str, *, create_parents: bool = False
):
    with _fenced_parent(workspace, target, create_parents=create_parents) as parent_fd:
        if parent_fd is None:
            return target.open(mode, encoding="utf-8")
        flags = {
            "r": os.O_RDONLY,
            "r+": os.O_RDWR,
            "w": os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
        }[mode]
        fd = os.open(target.name, flags | os.O_NOFOLLOW, 0o666, dir_fd=parent_fd)
        try:
            return os.fdopen(fd, mode, encoding="utf-8")
        except BaseException:
            os.close(fd)
            raise


@tool_parameters(
    {
        "type": "object",
        "properties": {
            "file_path": {
                "type": "string",
                "description": "Path to the file (relative to the workspace or absolute).",
            },
            "offset": {
                "type": "integer",
                "description": "1-indexed line to start reading from (default 1).",
            },
            "limit": {
                "type": "integer",
                "description": f"Max lines to read (default {_DEFAULT_READ_LIMIT}).",
            },
            "pages": {
                "type": "string",
                "description": (
                    "PDF only: pages to read, e.g. '3', '1-5', or '1,4-6'. "
                    "Default: first 20 pages."
                ),
            },
            "anchors": {
                "type": "boolean",
                "description": (
                    "Return each line as ANCHOR→CONTENT (LINE:HASH:CHUNK→text) "
                    "for hashline_edit, instead of 'lineno: text'."
                ),
            },
        },
        "required": ["file_path"],
    }
)
class ReadTool(Tool):
    """Read a file, returning line-numbered content (``<lineno>: <text>``)."""

    def __init__(self, workspace: str, *, jit_context=None):
        self._workspace = str(workspace)
        self._jit_context = jit_context

    @property
    def name(self) -> str:
        return "read"

    @property
    def description(self) -> str:
        return (
            "Read a file. Text files return their contents with line numbers "
            "(`<lineno>: <text>`); returns about 400 lines by default; supports offset/limit for large files and "
            "long lines are truncated. Pass anchors=true to get "
            "`ANCHOR→text` lines for hashline_edit. Images (.png .jpg .jpeg "
            ".gif .webp .bmp) are downscaled and attached so you can see them. "
            "PDFs return per-page text; scanned pages are attached as images. "
            "Use the pages parameter to select PDF pages."
        )

    @property
    def read_only(self) -> bool:
        return True

    @property
    def timeout_s(self) -> float:
        return _TOOL_TIMEOUT_S

    async def execute(self, **kwargs: Any) -> Any:
        file_path = kwargs.get("file_path", "")
        offset = max(1, int(kwargs.get("offset") or 1))
        limit = max(1, int(kwargs.get("limit") or _DEFAULT_READ_LIMIT))
        pages = kwargs.get("pages")
        pages = str(pages) if pages not in (None, "") else None
        anchors = bool(kwargs.get("anchors", False))
        # Streaming to a far offset of a large file takes a while: not on the
        # event loop, which the service shares with every other session.
        return await asyncio.to_thread(
            self._read, file_path, offset, limit, pages, anchors
        )

    def _read(
        self,
        file_path: str,
        offset: int,
        limit: int,
        pages: str | None = None,
        anchors: bool = False,
    ) -> ToolResult | str:
        target = _resolve(self._workspace, file_path)
        if not target.exists():
            return f"Error: file not found: {file_path}"
        if target.is_dir():
            total = 0

            def names():
                nonlocal total
                for p in target.iterdir():
                    total += 1
                    yield p.name + ("/" if p.is_dir() else "")

            entries = heapq.nsmallest(_MAX_DIR_ENTRIES, names())
            listing = f"Directory {file_path}:\n" + "\n".join(entries)
            if total > len(entries):
                listing += (
                    f"\n… ({total - len(entries)} more entries not shown; "
                    "list a narrower path)"
                )
            return listing
        kind: str | None = None
        if not (is_image_path(target) or is_pdf_path(target)):
            kind = sniff_media_kind(target)
        if is_pdf_path(target) or kind == "pdf":
            return read_pdf(target, display_path=file_path, pages=pages)
        if is_image_path(target) or kind == "image":
            return read_image(target, display_path=file_path)
        try:
            if anchors:
                out, lines_seen, more, capped = _read_anchored_window(
                    target, offset, limit
                )
            else:
                out, lines_seen, more, capped = _read_window(target, offset, limit)
        except OSError as exc:
            return f"Error: could not read {file_path}: {exc}"

        if not out:
            if lines_seen == 0:
                return "(empty file)"
            return (
                f"Error: offset {offset} is past the end of {file_path} "
                f"({lines_seen} lines)"
            )
        result = "\n".join(out)
        next_line = offset + len(out)
        if capped:
            result += (
                f"\n… [output capped at {_MAX_READ_BYTES // 1024} KB; "
                f"use offset={next_line} to continue]"
            )
        elif more:
            result += f"\n… [more lines; use offset={next_line} to continue]"
        result += _provenance_footer(target, self._workspace)
        if self._jit_context is not None:
            result += self._jit_context.discover(target)
        return result


@tool_parameters(
    {
        "type": "object",
        "properties": {
            "file_path": {
                "type": "string",
                "description": "Path to write (relative to the workspace or absolute).",
            },
            "content": {"type": "string", "description": "Full file content to write."},
        },
        "required": ["file_path", "content"],
    }
)
class WriteTool(Tool):
    """Create or overwrite a file with the given content."""

    def __init__(
        self,
        workspace: str,
        diagnostics=run_diagnostics,
        *,
        allow_outside_workspace: bool = False,
        additional_directories: tuple[str, ...] = (),
        checkpoint_capture=None,
        jit_context=None,
    ):
        self._workspace = str(workspace)
        # Injected async post-write checker (default: the declarative
        # registry). Pass one that returns [] to disable; a fake in tests to
        # assert wiring.
        self._diagnostics = diagnostics
        self._allow_outside_workspace = allow_outside_workspace
        self._extra_roots = tuple(additional_directories)
        self._checkpoint_capture = checkpoint_capture
        self._jit_context = jit_context

    @property
    def name(self) -> str:
        return "write"

    @property
    def description(self) -> str:
        scope = (
            " Absolute paths outside the workspace are allowed by Full Access."
            if self._allow_outside_workspace
            else ""
        )
        return (
            "Write content to a file, creating parent directories as needed. "
            f"Overwrites an existing file. Use edit for targeted changes.{scope}"
        )

    @property
    def timeout_s(self) -> float:
        return _TOOL_TIMEOUT_S

    async def execute(self, **kwargs: Any) -> Any:
        file_path = kwargs.get("file_path", "")
        content = kwargs.get("content", "")
        target = _resolve(self._workspace, file_path)
        if not self._allow_outside_workspace and not _within(
            self._workspace, target, self._extra_roots
        ):
            return (
                f"Error: refusing to write outside the workspace: {file_path}. "
                "Writes are fenced to the workspace and any additional "
                "directories (permissions.additionalDirectories / --add-dir)."
            )
        if refusal := _settings_refusal(target, file_path):
            return refusal
        error = await asyncio.to_thread(self._write, target, file_path, content)
        if error is not None:
            return error
        result = f"Wrote {len(content)} bytes to {file_path}"
        report = format_diagnostics(
            await self._diagnostics(str(target)), source_path=str(target)
        )
        text = f"{result}\n\n{report}" if report else result
        if self._jit_context is not None:
            text += self._jit_context.discover(target)
        return text

    def _write(self, target: Path, file_path: str, content: str) -> str | None:
        # Disk work runs in a worker thread, not on the shared event loop.
        if self._checkpoint_capture is not None:
            self._checkpoint_capture(str(target))
        try:
            if self._allow_outside_workspace or not _within(self._workspace, target):
                # Outside the workspace proper (Full Access, or an additional
                # directory): the fenced open is rooted at the workspace and
                # cannot reach there, so write it plainly.
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
            else:
                with _open_fenced(
                    self._workspace, target, "w", create_parents=True
                ) as output:
                    output.write(content)
        except OSError as exc:
            return f"Error: could not write {file_path}: {exc}"
        return None


@tool_parameters(
    {
        "type": "object",
        "properties": {
            "file_path": {
                "type": "string",
                "description": "Path to the file to edit.",
            },
            "old_string": {
                "type": "string",
                "description": "The exact text to replace (include enough surrounding context to be unique).",
            },
            "new_string": {
                "type": "string",
                "description": "The replacement text (must differ from old_string).",
            },
            "replace_all": {
                "type": "boolean",
                "description": "Replace every occurrence (default false).",
            },
        },
        "required": ["file_path", "old_string", "new_string"],
    }
)
class EditTool(Tool):
    """Replace ``old_string`` with ``new_string`` using fuzzy matching."""

    def __init__(
        self,
        workspace: str,
        diagnostics=run_diagnostics,
        *,
        allow_outside_workspace: bool = False,
        additional_directories: tuple[str, ...] = (),
        checkpoint_capture=None,
        jit_context=None,
    ):
        self._workspace = str(workspace)
        self._diagnostics = diagnostics
        self._allow_outside_workspace = allow_outside_workspace
        self._extra_roots = tuple(additional_directories)
        self._checkpoint_capture = checkpoint_capture
        self._jit_context = jit_context

    @property
    def name(self) -> str:
        return "edit"

    @property
    def description(self) -> str:
        scope = (
            " Absolute paths outside the workspace are allowed by Full Access."
            if self._allow_outside_workspace
            else ""
        )
        return (
            "Edit a file by replacing old_string with new_string. Matching is "
            "resilient to whitespace/indentation drift; provide enough context "
            "for old_string to be unique, or set replace_all.\n"
            "Example: file src/a.py contains 'def old(x): return 1'; call "
            'edit(file_path="src/a.py", old_string="def old(x): return 1", '
            'new_string="def new(x): return 2") to replace it. '
            "Use replace_all=true when the same snippet appears multiple times "
            "and all occurrences should change."
            f"{scope}"
        )

    @property
    def timeout_s(self) -> float:
        return _TOOL_TIMEOUT_S

    async def execute(self, **kwargs: Any) -> Any:
        file_path = kwargs.get("file_path", "")
        old_string = kwargs.get("old_string", "")
        new_string = kwargs.get("new_string", "")
        replace_all = bool(kwargs.get("replace_all", False))

        target = _resolve(self._workspace, file_path)
        if not self._allow_outside_workspace and not _within(
            self._workspace, target, self._extra_roots
        ):
            return (
                f"Error: refusing to edit outside the workspace: {file_path}. "
                "Edits are fenced to the workspace and any additional "
                "directories (permissions.additionalDirectories / --add-dir)."
            )
        if refusal := _settings_refusal(target, file_path):
            return refusal
        error, occurrences = await asyncio.to_thread(
            self._apply, target, file_path, old_string, new_string, replace_all
        )
        if error is not None:
            return error

        result = f"Edited {file_path} ({occurrences} replacement(s))."
        report = format_diagnostics(
            await self._diagnostics(str(target)), source_path=str(target)
        )
        text = f"{result}\n\n{report}" if report else result
        if self._jit_context is not None:
            text += self._jit_context.discover(target)
        return text

    def _apply(
        self,
        target: Path,
        file_path: str,
        old_string: str,
        new_string: str,
        replace_all: bool,
    ) -> tuple[str | None, int | str]:
        # Read + fuzzy match + write in a worker thread: a big file on a slow
        # disk must not stall the event loop every other session shares.
        if not target.exists():
            return (
                f"Error: file not found: {file_path}. Use write to create a new file.",
                0,
            )
        fenced = not self._allow_outside_workspace and _within(
            self._workspace, target
        )
        try:
            opened = (
                _open_fenced(self._workspace, target, "r+")
                if fenced
                else target.open("r+", encoding="utf-8")
            )
            with opened:
                content = opened.read()
                updated = replace(content, old_string, new_string, replace_all)
                if self._checkpoint_capture is not None:
                    self._checkpoint_capture(str(target))
                opened.seek(0)
                opened.write(updated)
                opened.truncate()
        except FileNotFoundError:
            return (
                f"Error: file not found: {file_path}. Use write to create a new file.",
                0,
            )
        except (ReplaceError, ValueError) as exc:
            return f"Error: {exc}", 0
        except OSError as exc:
            return f"Error: could not write {file_path}: {exc}", 0
        occurrences: int | str = 1
        if replace_all:
            # Report how many were changed for transparency.
            occurrences = content.count(old_string) or "multiple"
        return None, occurrences
