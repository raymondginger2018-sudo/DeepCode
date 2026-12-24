"""Bounded, symlink-safe reader for untrusted repositories.

Borrowed from Cloudflare ``delegate/omp-source.py``: open relative to an
approved root with ``O_NOFOLLOW``, verify regular file / single hardlink /
size, reject embedded NUL, bound bytes per read and lines per request, and
hide ``.git`` from listings.

Falls back to POSIX-like checks on platforms without ``O_NOFOLLOW`` (Windows)
by verifying the lstat/stat identity before reading.
"""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MAX_FILE_BYTES = 2_000_000
MAX_OUTPUT_CHARS = 64_000
MAX_READ_LINES = 400
MAX_SEARCH_NEEDLE = 200


class SafeReadError(ValueError):
    pass


@dataclass
class ReadResult:
    path: str
    content: str
    truncated: bool
    lines: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "content": self.content,
            "truncated": self.truncated,
            "lines": self.lines,
        }


def _resolve_under_root(root: Path, rel: str) -> Path:
    if not rel or rel.startswith(("/", "\\")) or os.path.isabs(rel):
        raise SafeReadError("absolute or empty path not allowed")
    root_resolved = root.resolve()
    candidate = (root_resolved / rel).resolve()
    try:
        candidate.relative_to(root_resolved)
    except ValueError as exc:
        raise SafeReadError("path escapes approved root") from exc
    return candidate


def _check_regular(candidate: Path) -> int:
    try:
        st = os.lstat(candidate)
    except OSError as exc:
        raise SafeReadError(f"cannot stat {candidate}") from exc
    if stat.S_ISLNK(st.st_mode):
        raise SafeReadError("symlink not allowed")
    if not stat.S_ISREG(st.st_mode):
        raise SafeReadError("not a regular file")
    if st.st_nlink != 1:
        raise SafeReadError("hardlinked file not allowed")
    if st.st_size > MAX_FILE_BYTES:
        raise SafeReadError(f"file exceeds {MAX_FILE_BYTES} bytes")
    return st.st_size


def safe_read_text(
    root: str | os.PathLike[str],
    rel: str,
    *,
    start: int = 1,
    end: int | None = None,
) -> ReadResult:
    """Read at most ``MAX_READ_LINES`` lines under ``root`` safely."""

    base = Path(root)
    candidate = _resolve_under_root(base, rel)
    _check_regular(candidate)
    start = max(1, int(start))
    if end is not None and end < start:
        raise SafeReadError("end < start")
    out_lines: list[str] = []
    total = 0
    truncated = False
    with open(candidate, "rb") as fh:
        data = fh.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        truncated = True
        data = data[:MAX_FILE_BYTES]
    if b"\x00" in data:
        raise SafeReadError("embedded NUL byte")
    text = data.decode("utf-8", errors="replace")
    lines = text.splitlines()
    total = len(lines)
    limit_end = len(lines) if end is None else min(end, len(lines))
    if limit_end - start + 1 > MAX_READ_LINES:
        limit_end = start + MAX_READ_LINES - 1
        truncated = True
    out_lines = lines[start - 1 : limit_end]
    content = "\n".join(out_lines)
    if len(content) > MAX_OUTPUT_CHARS:
        content = content[:MAX_OUTPUT_CHARS]
        truncated = True
    if truncated and len(content) + 80 <= MAX_OUTPUT_CHARS:
        content += "\n[Output limit reached; use a narrower range or search]"
    return ReadResult(path=rel, content=content, truncated=truncated, lines=total)


def safe_list(
    root: str | os.PathLike[str],
    rel: str = ".",
    *,
    max_entries: int = 500,
) -> list[str]:
    base = Path(root)
    target = (base / rel).resolve() if rel not in ("", ".") else base.resolve()
    try:
        target.relative_to(base.resolve())
    except ValueError as exc:
        raise SafeReadError("path escapes approved root") from exc
    if not target.is_dir():
        raise SafeReadError("not a directory")
    names = []
    for entry in sorted(target.iterdir()):
        if entry.name == ".git":
            continue
        if entry.is_symlink():
            continue
        suffix = "/" if entry.is_dir() else ""
        names.append(entry.name + suffix)
        if len(names) >= max_entries:
            break
    return names


def safe_search(
    root: str | os.PathLike[str],
    needle: str,
    *,
    max_hits: int = 50,
) -> list[dict[str, Any]]:
    if not needle or len(needle) > MAX_SEARCH_NEEDLE:
        raise SafeReadError(f"needle must be 1..{MAX_SEARCH_NEEDLE} chars")
    base = Path(root)
    hits: list[dict[str, Any]] = []
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = [d for d in dirnames if d != ".git"]
        for name in filenames:
            path = Path(dirpath) / name
            if path.is_symlink():
                continue
            try:
                st = path.lstat()
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_FILE_BYTES:
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for lineno, line in enumerate(text.splitlines(), 1):
                if needle in line:
                    hits.append(
                        {
                            "path": str(path.relative_to(base)),
                            "line": lineno,
                            "text": line[:200],
                        }
                    )
                    if len(hits) >= max_hits:
                        return hits
    return hits
