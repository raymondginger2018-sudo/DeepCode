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
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from core.agent_runtime.tools.base import Tool, ToolResult, tool_parameters
from core.harness.permissions import is_sensitive_path
from core.harness.tools.diagnostics import format_diagnostics, run_diagnostics
from core.harness.tools.media import (
    is_image_path,
    is_pdf_path,
    read_image,
    read_pdf,
    sniff_media_kind,
)
from core.harness.tools.replace import ReplaceError, replace

# Read limits (mirror the proven opencode defaults).
_DEFAULT_READ_LIMIT = 2000
_MAX_LINE_CHARS = 2000
_MAX_READ_BYTES = 256 * 1024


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


def _within(
    workspace: str, target: Path, extra_roots: tuple[str, ...] = ()
) -> bool:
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
        },
        "required": ["file_path"],
    }
)
class ReadTool(Tool):
    """Read a file, returning line-numbered content (``<lineno>: <text>``)."""

    def __init__(self, workspace: str):
        self._workspace = str(workspace)

    @property
    def name(self) -> str:
        return "read"

    @property
    def description(self) -> str:
        return (
            "Read a file. Text files return their contents with line numbers "
            "(`<lineno>: <text>`); supports offset/limit for large files and "
            "long lines are truncated. Images (.png .jpg .jpeg .gif .webp "
            ".bmp) are downscaled and attached so you can see them. PDFs "
            "return per-page text; scanned pages are attached as images. Use "
            "the pages parameter to select PDF pages."
        )

    @property
    def read_only(self) -> bool:
        return True

    async def execute(self, **kwargs: Any) -> Any:
        file_path = kwargs.get("file_path", "")
        offset = max(1, int(kwargs.get("offset") or 1))
        limit = max(1, int(kwargs.get("limit") or _DEFAULT_READ_LIMIT))
        pages = kwargs.get("pages")
        pages = str(pages) if pages not in (None, "") else None
        # Streaming to a far offset of a large file takes a while: not on the
        # event loop, which the service shares with every other session.
        return await asyncio.to_thread(self._read, file_path, offset, limit, pages)

    def _read(
        self, file_path: str, offset: int, limit: int, pages: str | None = None
    ) -> ToolResult | str:
        target = _resolve(self._workspace, file_path)
        if not target.exists():
            return f"Error: file not found: {file_path}"
        if target.is_dir():
            entries = sorted(
                p.name + ("/" if p.is_dir() else "") for p in target.iterdir()
            )
            return f"Directory {file_path}:\n" + "\n".join(entries)
        kind: str | None = None
        if not (is_image_path(target) or is_pdf_path(target)):
            kind = sniff_media_kind(target)
        if is_pdf_path(target) or kind == "pdf":
            return read_pdf(target, display_path=file_path, pages=pages)
        if is_image_path(target) or kind == "image":
            return read_image(target, display_path=file_path)
        try:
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
    ):
        self._workspace = str(workspace)
        # Injected async post-write checker (default: the declarative
        # registry). Pass one that returns [] to disable; a fake in tests to
        # assert wiring.
        self._diagnostics = diagnostics
        self._allow_outside_workspace = allow_outside_workspace
        self._extra_roots = tuple(additional_directories)
        self._checkpoint_capture = checkpoint_capture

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
        if self._checkpoint_capture is not None:
            self._checkpoint_capture(str(target))
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        except OSError as exc:
            return f"Error: could not write {file_path}: {exc}"
        result = f"Wrote {len(content)} bytes to {file_path}"
        report = format_diagnostics(await self._diagnostics(str(target)))
        return f"{result}\n\n{report}" if report else result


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
    ):
        self._workspace = str(workspace)
        self._diagnostics = diagnostics
        self._allow_outside_workspace = allow_outside_workspace
        self._extra_roots = tuple(additional_directories)
        self._checkpoint_capture = checkpoint_capture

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
        if not target.exists():
            return (
                f"Error: file not found: {file_path}. Use write to create a new file."
            )
        try:
            content = target.read_text(encoding="utf-8")
        except OSError as exc:
            return f"Error: could not read {file_path}: {exc}"

        try:
            updated = replace(content, old_string, new_string, replace_all)
        except ReplaceError as exc:
            return f"Error: {exc}"
        except ValueError as exc:
            return f"Error: {exc}"

        if self._checkpoint_capture is not None:
            self._checkpoint_capture(str(target))
        try:
            target.write_text(updated, encoding="utf-8")
        except OSError as exc:
            return f"Error: could not write {file_path}: {exc}"

        occurrences = 1
        if replace_all:
            # Report how many were changed for transparency.
            occurrences = content.count(old_string) or "multiple"
        result = f"Edited {file_path} ({occurrences} replacement(s))."
        report = format_diagnostics(await self._diagnostics(str(target)))
        return f"{result}\n\n{report}" if report else result
