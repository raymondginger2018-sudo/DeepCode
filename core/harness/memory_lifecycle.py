"""Write-side lifecycle for memory notes (TTL, dedupe, usage, soft disable).

A note that goes stale should be visible as stale, not silently trusted; the
same fact written twice should not become two files. Everything here is
opt-in: a note without frontmatter behaves exactly as before.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

USAGE_FILE = ".memory-usage.json"
_FRONTMATTER_RE = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*\r?\n?", re.DOTALL)


@dataclass(frozen=True)
class MemoryMeta:
    ttl_days: int | None = None
    importance: int = 0
    disabled: bool = False
    supersedes: tuple[str, ...] = ()
    updated_at: float | None = None
    extra: dict[str, Any] = field(default_factory=dict)


def split_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Return ``(frontmatter, body)``; plain notes yield ``({}, text)``."""
    match = _FRONTMATTER_RE.match(text)
    if match is None:
        return {}, text
    fields: dict[str, str] = {}
    for line in match.group(1).splitlines():
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        fields[key.strip()] = value.strip()
    return fields, text[match.end() :]


def render_frontmatter(fields: dict[str, Any], body: str) -> str:
    lines = ["---"]
    for key, value in fields.items():
        if value is None:
            continue
        if isinstance(value, (list, tuple)):
            value = ",".join(str(item) for item in value)
        lines.append(f"{key}: {value}")
    lines.append("---")
    return "\n".join(lines) + "\n" + body


def parse_meta(text: str) -> MemoryMeta:
    fields, _ = split_frontmatter(text)
    ttl: int | None = None
    if fields.get("ttl_days", "").isdigit():
        ttl = int(fields["ttl_days"])
    importance = 0
    try:
        importance = int(fields.get("importance") or 0)
    except ValueError:
        importance = 0
    disabled = fields.get("disabled", "").strip().lower() in {"1", "true", "yes", "on"}
    supersedes = tuple(
        item.strip() for item in fields.get("supersedes", "").split(",") if item.strip()
    )
    updated: float | None = None
    raw = fields.get("updated_at")
    if raw:
        try:
            updated = float(raw)
        except ValueError:
            updated = None
    known = {"ttl_days", "importance", "disabled", "supersedes", "updated_at"}
    return MemoryMeta(
        ttl_days=ttl,
        importance=importance,
        disabled=disabled,
        supersedes=supersedes,
        updated_at=updated,
        extra={key: value for key, value in fields.items() if key not in known},
    )


def is_active(meta: MemoryMeta, *, now: float | None = None) -> tuple[bool, str]:
    if meta.disabled:
        return False, "disabled"
    if meta.ttl_days is not None and meta.updated_at is not None:
        age_days = ((now if now is not None else time.time()) - meta.updated_at) / 86400
        if age_days > meta.ttl_days:
            return False, "expired"
    return True, ""


def normalized_signature(body: str) -> str:
    collapsed = re.sub(r"\s+", " ", body.strip().lower())
    return hashlib.sha256(collapsed.encode("utf-8")).hexdigest()


def _note_files(directory: Path) -> list[Path]:
    if not directory.is_dir():
        return []
    return [
        path
        for path in directory.iterdir()
        if path.is_file()
        and not path.name.startswith(".")
        and path.name != "MEMORY.md"
        and path.suffix.lower() in {".md", ".txt"}
    ]


def find_duplicate(directory: Path, body: str) -> Path | None:
    signature = normalized_signature(body)
    for path in _note_files(directory):
        try:
            _, existing = split_frontmatter(
                path.read_text(encoding="utf-8", errors="replace")
            )
        except OSError:
            continue
        if normalized_signature(existing) == signature:
            return path
    return None


def _load_usage(directory: Path) -> dict[str, dict[str, Any]]:
    path = directory / USAGE_FILE
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def record_use(directory: Path, name: str) -> None:
    usage = _load_usage(directory)
    entry = usage.get(name) or {}
    entry["use_count"] = int(entry.get("use_count") or 0) + 1
    entry["last_used"] = time.time()
    usage[name] = entry
    try:
        directory.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(
            prefix=f"{USAGE_FILE}.", suffix=".tmp", dir=str(directory)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(usage, ensure_ascii=False, indent=2))
            os.replace(temp_name, directory / USAGE_FILE)
        except BaseException:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise
    except OSError:
        pass


def usage_for(directory: Path, name: str) -> dict[str, Any]:
    return _load_usage(directory).get(name) or {}


def stale_candidates(
    directory: Path,
    *,
    days: int = 60,
    max_importance: int = 1,
    now: float | None = None,
) -> list[Path]:
    """Unused, low-importance notes — candidates for review, never deletion."""
    current = now if now is not None else time.time()
    usage = _load_usage(directory)
    stale: list[Path] = []
    for path in _note_files(directory):
        try:
            meta = parse_meta(path.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
        if meta.importance > max_importance:
            continue
        last = (usage.get(path.name) or {}).get("last_used")
        reference = float(last) if isinstance(last, (int, float)) else path.stat().st_mtime
        if (current - reference) / 86400 >= days:
            stale.append(path)
    return stale


def annotate_disabled(path: Path) -> bool:
    """Mark a note disabled while keeping its bytes for review."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    fields, body = split_frontmatter(text)
    fields["disabled"] = "true"
    try:
        path.write_text(render_frontmatter(fields, body), encoding="utf-8")
    except OSError:
        return False
    return True


__all__ = [
    "USAGE_FILE",
    "MemoryMeta",
    "annotate_disabled",
    "find_duplicate",
    "is_active",
    "normalized_signature",
    "parse_meta",
    "record_use",
    "render_frontmatter",
    "split_frontmatter",
    "stale_candidates",
    "usage_for",
]
