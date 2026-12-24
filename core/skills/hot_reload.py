#!/usr/bin/env python3
"""Skills Hot Reload — 技能目录热加载 (借鉴 Cursor CursorRulesService/AgentSkillsFingerprint, 2026-10-12 逆向).

Cursor 证据:
  - AgentSkillsService + AgentSkillsFingerprint + agentSkills.currentFingerprint (指纹比对)
  - CursorRulesService: fileWatcher.subscribe → reloadAtPath → 变更即重载不重启

落地 (DEEPCODE):
  SkillsHotReloader.watch():
    1. 扫描技能根目录 (.deepcode/skills/*、core/skills/builtin/*) 下的 SKILL.md
    2. 指纹 = sha256(path + size + mtime_ns + content_head) — 便宜且足够
    3. 轮询对比指纹 (stdlib-only, 不依赖 watchdog):
         变更/新增 → on_reload(added_or_changed)
         删除     → on_removed
    4. 配合 LocalSkillProvider.invalidate() 即可实现「改技能立即生效」

用法:
    reloader = SkillsHotReloader(
        roots=['.deepcode/skills'],
        on_change=lambda changed: provider.invalidate(),
    )
    reloader.scan_once()   # 首次建基线
    reloader.watch(interval_s=2.0)  # 阻塞轮询; 或自行线程调 scan_once()
"""

from __future__ import annotations

import hashlib
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

SKILL_MARKER = "SKILL.md"


@dataclass(frozen=True)
class SkillFingerprint:
    """单个技能文件的指纹 (AgentSkillsFingerprint 对应物)."""

    path: str
    size: int
    mtime_ns: int
    digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "size": self.size,
            "mtime_ns": self.mtime_ns,
            "digest": self.digest,
        }


@dataclass
class ReloadEvent:
    """一次变更事件."""

    changed: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    timestamp: float = 0.0

    def __post_init__(self) -> None:
        if not self.timestamp:
            self.timestamp = time.time()

    @property
    def empty(self) -> bool:
        return not self.changed and not self.removed

    def to_dict(self) -> dict[str, Any]:
        return {
            "changed": list(self.changed),
            "removed": list(self.removed),
            "timestamp": self.timestamp,
        }


def _fingerprint_file(path: Path) -> SkillFingerprint | None:
    try:
        st = path.stat()
        head = path.read_bytes()[:4096]
    except OSError:
        return None
    h = hashlib.sha256()
    h.update(str(path).encode("utf-8", errors="replace"))
    h.update(str(st.st_size).encode())
    h.update(str(st.st_mtime_ns).encode())
    h.update(head)
    return SkillFingerprint(
        path=str(path),
        size=st.st_size,
        mtime_ns=st.st_mtime_ns,
        digest=h.hexdigest()[:24],
    )


class SkillsHotReloader:
    """技能目录指纹监视器 (轮询式, 纯 stdlib)."""

    def __init__(
        self,
        roots: list[str | os.PathLike[str]],
        on_change: Callable[[ReloadEvent], None] | None = None,
        marker: str = SKILL_MARKER,
    ) -> None:
        self._roots = [Path(r) for r in roots]
        self._on_change = on_change
        self._marker = marker
        self._baseline: dict[str, SkillFingerprint] = {}
        self._events: list[ReloadEvent] = []

    # ── 扫描 ────────────────────────────────────────────────

    def _discover(self) -> dict[str, SkillFingerprint]:
        found: dict[str, SkillFingerprint] = {}
        for root in self._roots:
            if not root.exists():
                continue
            for marker in root.rglob(self._marker):
                fp = _fingerprint_file(marker)
                if fp is not None:
                    found[fp.path] = fp
        return found

    def scan_once(self) -> ReloadEvent:
        """扫描一次, 与基线对比, 返回变更事件并更新基线."""
        current = self._discover()
        changed = tuple(
            sorted(
                p
                for p, fp in current.items()
                if p not in self._baseline or self._baseline[p].digest != fp.digest
            )
        )
        removed = tuple(sorted(p for p in self._baseline if p not in current))
        self._baseline = current

        event = ReloadEvent(changed=changed, removed=removed)
        if not event.empty:
            self._events.append(event)
            if self._on_change is not None:
                self._on_change(event)
        return event

    def watch(self, interval_s: float = 2.0, max_iterations: int | None = None) -> None:
        """阻塞轮询监视. max_iterations=None 时无限 (Ctrl-C 退出)."""
        if not self._baseline:
            self.scan_once()  # 建基线
        n = 0
        while max_iterations is None or n < max_iterations:
            time.sleep(interval_s)
            self.scan_once()
            n += 1

    # ── 内省 ────────────────────────────────────────────────

    def current_fingerprint(self) -> str:
        """全局指纹: 所有技能文件 digest 的聚合 hash (Cursor currentFingerprint 对应物)."""
        agg = hashlib.sha256()
        for path in sorted(self._baseline):
            agg.update(self._baseline[path].digest.encode())
        return agg.hexdigest()[:32]

    def skill_count(self) -> int:
        return len(self._baseline)

    def events(self) -> tuple[ReloadEvent, ...]:
        return tuple(self._events)

    def summary(self) -> dict[str, Any]:
        return {
            "roots": [str(r) for r in self._roots],
            "skill_count": len(self._baseline),
            "current_fingerprint": self.current_fingerprint(),
            "event_count": len(self._events),
            "skills": [fp.path for fp in self._baseline.values()],
        }
