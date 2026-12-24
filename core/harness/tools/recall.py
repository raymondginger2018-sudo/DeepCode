"""Read back tool output the runner spilled to ``.deepcode/tool-results``.

Oversized tool results never sit in the context in full: the runner writes
them to disk and leaves a short reference (path + preview) in the history.
That keeps prompts small, but the model then has no way back to the omitted
middle once even the preview is pruned or the task needs a detail that fell
outside it. This tool is that way back, and it only reads inside the spill
root, so it can never become a general-purpose file reader.
"""

from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path
from typing import Any

from core.agent_runtime.helpers import _TOOL_RESULTS_DIR
from core.agent_runtime.tools.base import Tool, tool_parameters

_DEFAULT_LIMIT = 400
_MAX_LIMIT = 2000
_DEFAULT_MAX_CHARS = 20_000
_MAX_MAX_CHARS = 50_000
_RECENT_FILES = 10
# The spill directory is pruned by the runner, but a missing file's "Recent
# spills" hint must still be bounded: cap how many entries the scan visits.
_RECENT_SCAN_LIMIT = 2_000
_TOOL_TIMEOUT_S = 60.0
_DEFAULT_QUERY_MATCHES = 50
_MAX_QUERY_MATCHES = 200
_QUERY_SNIPPET_MAX = 400


def _relative_to_root(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


@tool_parameters(
    {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": (
                    "Spill file path from a `[tool output persisted]` reference "
                    "(absolute or relative to the workspace)."
                ),
            },
            "offset": {
                "type": "integer",
                "description": "1-indexed line to start reading from (default 1).",
            },
            "limit": {
                "type": "integer",
                "description": (
                    f"Max lines to return (default {_DEFAULT_LIMIT}, max {_MAX_LIMIT})."
                ),
            },
            "max_chars": {
                "type": "integer",
                "description": (
                    "Max characters to return (default "
                    f"{_DEFAULT_MAX_CHARS:,}, max {_MAX_MAX_CHARS:,})."
                ),
            },
            "query": {
                "type": "string",
                "description": (
                    "Optional case-insensitive regular expression to search "
                    "for in the spill file. Returns matching line numbers "
                    "with snippets instead of paging lines. `limit` caps the "
                    f"number of matches (default {_DEFAULT_QUERY_MATCHES}, "
                    f"max {_MAX_QUERY_MATCHES})."
                ),
            },
        },
        "required": ["path"],
    }
)
class RecallToolResultTool(Tool):
    """Page through a spilled tool result, confined to the spill directory."""

    def __init__(self, workspace: str):
        self._workspace = Path(workspace)
        self._root = (self._workspace / _TOOL_RESULTS_DIR).resolve()

    @property
    def name(self) -> str:
        return "recall_tool_result"

    @property
    def description(self) -> str:
        return (
            "Read the full body of a tool result that was too large for the "
            "context and got saved under .deepcode/tool-results (the harness "
            "replaces such results with a `[tool output persisted]` reference "
            "containing the path). Use offset/limit to page through it when "
            "the preview or surviving head/tail is not enough, or pass "
            "`query` (a case-insensitive regex) to jump straight to matching "
            "lines with snippets. Only files inside the spill directory are "
            "readable."
        )

    @property
    def read_only(self) -> bool:
        return True

    @property
    def timeout_s(self) -> float:
        return _TOOL_TIMEOUT_S

    async def execute(self, **kwargs: Any) -> Any:
        path = str(kwargs.get("path") or "").strip()
        query = str(kwargs.get("query") or "").strip()
        if query:
            limit = max(
                1,
                min(
                    int(kwargs.get("limit") or _DEFAULT_QUERY_MATCHES),
                    _MAX_QUERY_MATCHES,
                ),
            )
            max_chars = max(
                1,
                min(
                    int(kwargs.get("max_chars") or _DEFAULT_MAX_CHARS),
                    _MAX_MAX_CHARS,
                ),
            )
            return await asyncio.to_thread(self._search, path, query, limit, max_chars)
        offset = max(1, int(kwargs.get("offset") or 1))
        limit = max(1, min(int(kwargs.get("limit") or _DEFAULT_LIMIT), _MAX_LIMIT))
        max_chars = max(
            1, min(int(kwargs.get("max_chars") or _DEFAULT_MAX_CHARS), _MAX_MAX_CHARS)
        )
        return await asyncio.to_thread(self._read, path, offset, limit, max_chars)

    def _resolve(self, raw: str) -> Path | None:
        if not raw:
            return None
        candidate = Path(raw)
        if not candidate.is_absolute():
            candidate = self._workspace / candidate
        try:
            return candidate.resolve()
        except OSError:
            return None

    def _recent_files(self) -> list[str]:
        if not self._root.is_dir():
            return []
        found: list[tuple[float, str]] = []
        scanned = 0
        for dirpath, _dirnames, filenames in os.walk(self._root):
            for name in filenames:
                if scanned >= _RECENT_SCAN_LIMIT:
                    break
                scanned += 1
                path = Path(dirpath) / name
                try:
                    mtime = path.stat().st_mtime
                except OSError:
                    continue
                found.append((mtime, _relative_to_root(path, self._root)))
            if scanned >= _RECENT_SCAN_LIMIT:
                break
        found.sort(key=lambda item: item[0], reverse=True)
        return [rel for _mtime, rel in found[:_RECENT_FILES]]

    @staticmethod
    def _count_lines(path: Path) -> int:
        # Count separators in C-speed chunks so paging can stop early in the
        # Python loop below while still reporting the exact total line count.
        total = 0
        last = b""
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 16), b""):
                total += chunk.count(b"\n")
                last = chunk[-1:]
        if last and last != b"\n":
            total += 1
        return total

    def _search(self, raw: str, query: str, limit: int, max_chars: int) -> str:
        target = self._resolve(raw)
        if target is None:
            return "Error: path is required"
        if self._root not in target.parents:
            return (
                "Error: recall_tool_result only reads inside the spill "
                f"directory ({_TOOL_RESULTS_DIR}). Use read for other files."
            )
        if not target.is_file():
            recent = self._recent_files()
            hint = (
                "\nRecent spills:\n" + "\n".join(f"  {name}" for name in recent)
                if recent
                else "\n(no spilled results exist in this workspace yet)"
            )
            return f"Error: spill file not found: {raw}{hint}"
        try:
            pattern = re.compile(query, re.IGNORECASE)
        except re.error as exc:
            return f"Error: invalid query pattern: {exc}"

        matches: list[str] = []
        used = 0
        more = False
        try:
            with target.open("r", encoding="utf-8", errors="replace") as handle:
                for line_no, line in enumerate(handle, start=1):
                    if pattern.search(line) is None:
                        continue
                    if len(matches) >= limit or used >= max_chars:
                        more = True
                        break
                    text = line.rstrip("\r\n")
                    if len(text) > _QUERY_SNIPPET_MAX:
                        text = text[:_QUERY_SNIPPET_MAX] + "…"
                    entry = f"{line_no}: {text}"
                    remaining = max_chars - used
                    if len(entry) > remaining:
                        if matches:
                            more = True
                            break
                        entry = entry[:remaining]
                    matches.append(entry)
                    used += len(entry) + 1
        except OSError as exc:
            return f"Error: could not read {raw}: {exc}"

        header = (
            f"[recall_tool_result] {_relative_to_root(target, self._root)}\n"
            f"Matches for /{query}/"
        )
        if not matches:
            return f"{header}: 0 matches"
        header += f": showing {len(matches)}"
        if more:
            header += " (more matches; narrow the query or raise limit)"
        return f"{header}\n" + "\n".join(matches)

    def _read(self, raw: str, offset: int, limit: int, max_chars: int) -> str:
        target = self._resolve(raw)
        if target is None:
            return "Error: path is required"
        if self._root not in target.parents:
            return (
                "Error: recall_tool_result only reads inside the spill "
                f"directory ({_TOOL_RESULTS_DIR}). Use read for other files."
            )
        if not target.is_file():
            recent = self._recent_files()
            hint = (
                "\nRecent spills:\n" + "\n".join(f"  {name}" for name in recent)
                if recent
                else "\n(no spilled results exist in this workspace yet)"
            )
            return f"Error: spill file not found: {raw}{hint}"

        shown: list[str] = []
        used = 0
        clipped_line = False
        more = False
        try:
            total_lines = self._count_lines(target)
            with target.open("r", encoding="utf-8", errors="replace") as handle:
                for line_no, line in enumerate(handle, start=1):
                    if line_no < offset:
                        continue
                    if len(shown) >= limit or used >= max_chars:
                        more = True
                        break
                    remaining = max_chars - used
                    if len(line) > remaining:
                        # Keep what fits, drop the rest of this one line, and
                        # continue on the next line so paging always advances.
                        shown.append(line[:remaining])
                        used += remaining
                        clipped_line = True
                        continue
                    shown.append(line.rstrip("\r\n"))
                    used += len(line)
        except OSError as exc:
            return f"Error: could not read {raw}: {exc}"

        if not shown:
            if total_lines < offset:
                return (
                    f"Error: offset {offset} is past the end of {raw} "
                    f"({total_lines} lines)"
                )
            return f"(empty file: {raw})"

        body = "\n".join(shown)
        end_line = offset + len(shown) - 1
        header = (
            f"[recall_tool_result] {_relative_to_root(target, self._root)}\n"
            f"Lines {offset}-{end_line} of {total_lines}"
        )
        if clipped_line:
            header += "\n… [line clipped at max_chars]"
        if more:
            header += f"\n… [more lines; use offset={end_line + 1} to continue]"
        return f"{header}\n{body}"
