"""调度 outbox —— 已提交任务的持久化记录与防重发租约（E8）。

对标 Vibe-Trading ``scheduled_research/`` 的"确认 + 交付 outbox"：
- 两段式提交：``prepare`` 只登记（prepared），确认门放行后 ``commit`` 才进入
  待发送（pending）。同 id 二次提交被拒（防重发门）。
- 发送前必须 ``claim`` 租约：租约未过期（他方在途）时 claim 被拒 → 不重发。
- 状态机：prepared → pending → sent → done。
- Hermes Delivery Claim 扩展：claim_delivery (带 max_attempts 的投递认领)、
  reclaim_stale (进程重启后恢复在途/超限投递)、mark_dropped (放弃)，
  新增 dropped 状态与 max_attempts 上限。
- SQLite 幂等建表（``CREATE TABLE IF NOT EXISTS``），零外部依赖。

存储位置：``C:/DEEPCODE/data/schedule_outbox.db``（可用 ``db_path`` 覆盖，
便于测试与多实例隔离）。
"""

from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

STATUS_PREPARED = "prepared"  # 已 PREPARE，等待确认门 COMMIT
STATUS_PENDING = "pending"  # 已 COMMIT，待发送（可 claim）
STATUS_SENT = "sent"  # 已发送
STATUS_DONE = "done"  # 已完成
STATUS_DROPPED = "dropped"  # 已放弃（Hermes Delivery Claim）

_COMMITTED_STATUSES = (STATUS_PENDING, STATUS_SENT, STATUS_DONE, STATUS_DROPPED)

# -- Hermes Delivery Claim 常量 ---------------------------------------------

DEFAULT_MAX_DELIVERY_ATTEMPTS = 8  # 单条投递最多尝试次数，超限置 dropped
DEFAULT_CLAIM_LEASE_SECONDS = 300.0  # 默认投递租约时长（5 分钟）

CLAIM_CLAIMED = "claimed"  # 租约到手且 attempts+1，可安全发送
CLAIM_BUSY = "busy"  # 条目仍 pending，但租约被他方持有（在途）→ 不重发
CLAIM_EXHAUSTED = "exhausted"  # attempts 已达 max_attempts → 原子置 dropped
CLAIM_NOT_PENDING = "not_pending"  # 已 sent/done/dropped 等，不参与投递
CLAIM_MISSING = "missing"  # 条目不存在

_DEFAULT_DB_PATH = Path(__file__).resolve().parents[2] / "data" / "schedule_outbox.db"


class OutboxError(Exception):
    """outbox 操作失败基类。"""


class DuplicateCommitError(OutboxError):
    """同一任务被二次提交（PREPARE/COMMIT 防重门）。"""


class LeaseConflictError(OutboxError):
    """租约被其他发送方持有，本次不发送（防重发）。"""


def _now_iso() -> str:
    """当前 UTC 时间（ISO-8601，毫秒精度），用于租约与时间戳比较。"""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


class OutboxStore:
    """SQLite 持久化的调度 outbox。

    线程安全：每次操作使用独立连接（sqlite3 连接不可跨线程共享），
    claim/commit 等写操作用 ``BEGIN IMMEDIATE`` 保证原子性。

    Hermes Delivery Claim 扩展：
    - claim_delivery(): 投递认领，返回 CLAIM_* 状态（claimed/busy/exhausted/...）
    - reclaim_stale(): 进程重启后恢复在途/超限投递（restored/dropped）
    - mark_dropped(): 标记为 dropped（放弃发送）
    - stats(): 统计视图（含 max_attempts / claim_lease_seconds）
    """

    SCHEMA_VERSION = 2  # v1: 原始 4 态; v2: 新增 dropped/max_attempts

    def __init__(self, db_path: str | Path | None = None):
        self._db_path = Path(db_path) if db_path else _DEFAULT_DB_PATH
        self._lock = threading.Lock()  # 进程内串行化；跨进程由 SQLite 锁兜底
        self._init_db()

    # -- 内部工具 ------------------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._db_path), timeout=10.0)
        conn.execute("PRAGMA busy_timeout = 10000")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        """幂等建表 + 迁移：目录与表不存在时自动创建，旧表自动补齐新列。"""
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS outbox_entries (
                        id               TEXT PRIMARY KEY,
                        payload          TEXT NOT NULL,
                        status           TEXT NOT NULL DEFAULT 'prepared',
                        created_at       TEXT NOT NULL,
                        committed_at     TEXT,
                        sent_at          TEXT,
                        lease_owner      TEXT,
                        lease_expires_at TEXT,
                        attempts         INTEGER NOT NULL DEFAULT 0,
                        dropped_at       TEXT,
                        max_attempts     INTEGER NOT NULL DEFAULT 8
                    )
                    """
                )
                # 迁移：旧库补齐 dropped_at / max_attempts 列 (Hermes Delivery Claim)
                for col, ddl in (
                    ("dropped_at", "TEXT"),
                    ("max_attempts", "INTEGER NOT NULL DEFAULT 8"),
                ):
                    try:
                        conn.execute(
                            f"ALTER TABLE outbox_entries ADD COLUMN {col} {ddl}"
                        )
                    except Exception:
                        pass  # 列已存在
                conn.commit()
            finally:
                conn.close()

    def _update_status(
        self,
        task_id: str,
        from_statuses: tuple[str, ...],
        to_status: str,
        timestamp_col: str | None,
    ) -> bool:
        task_id = (task_id or "").strip()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                placeholders = ",".join("?" * len(from_statuses))
                if timestamp_col:
                    cur = conn.execute(
                        f"UPDATE outbox_entries SET status=?, {timestamp_col}=? "
                        f"WHERE id=? AND status IN ({placeholders})",
                        (to_status, _now_iso(), task_id, *from_statuses),
                    )
                else:
                    cur = conn.execute(
                        f"UPDATE outbox_entries SET status=? "
                        f"WHERE id=? AND status IN ({placeholders})",
                        (to_status, task_id, *from_statuses),
                    )
                ok = cur.rowcount == 1
                conn.commit()
            finally:
                conn.close()
        return ok

    # -- 两段式提交（E8 确认门） ---------------------------------------------

    def prepare(self, task_id: str, payload: str) -> str:
        """两段式第一段：登记任务（prepared）。

        同 id 已存在（任意状态）→ 拒绝重复 PREPARE。
        """
        task_id = (task_id or "").strip()
        if not task_id:
            raise OutboxError("task_id 不能为空")
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT status FROM outbox_entries WHERE id=?", (task_id,)
                ).fetchone()
                if row is not None:
                    conn.rollback()
                    raise DuplicateCommitError(
                        f"任务 {task_id} 已登记（status={row['status']}），拒绝重复 PREPARE"
                    )
                conn.execute(
                    "INSERT INTO outbox_entries (id, payload, status, created_at) "
                    "VALUES (?, ?, ?, ?)",
                    (task_id, str(payload), STATUS_PREPARED, _now_iso()),
                )
                conn.commit()
            finally:
                conn.close()
        return STATUS_PREPARED

    def commit(self, task_id: str) -> str:
        """两段式第二段（确认门放行）：prepared → pending。

        同 id 二次 COMMIT（状态已是 pending/sent/done/dropped）或任务不存在 →
        拒绝（防重发门）。
        """
        task_id = (task_id or "").strip()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT status FROM outbox_entries WHERE id=?", (task_id,)
                ).fetchone()
                if row is None or row["status"] != STATUS_PREPARED:
                    conn.rollback()
                    raise DuplicateCommitError(
                        f"任务 {task_id} 无法 COMMIT："
                        f"状态为 {row['status'] if row is not None else '不存在'}"
                    )
                conn.execute(
                    "UPDATE outbox_entries SET status=?, committed_at=? WHERE id=?",
                    (STATUS_PENDING, _now_iso(), task_id),
                )
                conn.commit()
            finally:
                conn.close()
        return STATUS_PENDING

    # -- 防重发租约 ----------------------------------------------------------

    def claim(self, task_id: str, owner: str, lease_seconds: float = 300.0) -> bool:
        """发送前获取租约：仅对 pending 且租约空闲/已过期的条目放行。

        租约未过期（他方在途）→ 返回 False（不重发）。成功则占用租约并
        累加 ``attempts``。
        """
        task_id = (task_id or "").strip()
        owner = (owner or "").strip() or "default"
        lease_seconds = max(1.0, float(lease_seconds))
        expires = (
            datetime.now(timezone.utc) + timedelta(seconds=lease_seconds)
        ).isoformat(timespec="milliseconds")
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    """
                    UPDATE outbox_entries
                       SET lease_owner=?, lease_expires_at=?, attempts=attempts+1
                     WHERE id=? AND status=?
                       AND (lease_owner IS NULL OR lease_expires_at IS NULL
                            OR lease_expires_at < ?)
                    """,
                    (owner, expires, task_id, STATUS_PENDING, _now_iso()),
                )
                acquired = cur.rowcount == 1
                conn.commit()
            finally:
                conn.close()
        return acquired

    def release(self, task_id: str, owner: str) -> bool:
        """释放租约（发送失败回滚用）：仅租约持有者可释放，状态回到 pending。"""
        task_id = (task_id or "").strip()
        owner = (owner or "").strip() or "default"
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    "UPDATE outbox_entries SET lease_owner=NULL, lease_expires_at=NULL "
                    "WHERE id=? AND lease_owner=?",
                    (task_id, owner),
                )
                ok = cur.rowcount == 1
                conn.commit()
            finally:
                conn.close()
        return ok

    # -- Hermes Delivery Claim 扩展 -----------------------------------------

    def claim_delivery(
        self,
        task_id: str,
        owner: str,
        *,
        lease_seconds: float = DEFAULT_CLAIM_LEASE_SECONDS,
        max_attempts: int = DEFAULT_MAX_DELIVERY_ATTEMPTS,
    ) -> str:
        """认领一次投递，带最大尝试次数（默认 8）。

        返回 ``CLAIM_*`` 常量之一：
        - ``claimed``：租约到手且 attempts+1，可安全发送。
        - ``busy``：条目仍 pending，但租约被他方持有（在途）→ 不重发。
        - ``exhausted``：attempts 已达 max_attempts → 原子置为 ``dropped`` 终态。
        - ``not_pending``：条目已 sent/done/dropped 等，不参与投递。
        - ``missing``：条目不存在。
        """
        task_id = (task_id or "").strip()
        owner = (owner or "").strip() or "default"
        lease_seconds = max(0.001, float(lease_seconds))
        max_attempts = max(1, int(max_attempts))
        expires = (
            datetime.now(timezone.utc) + timedelta(seconds=lease_seconds)
        ).isoformat(timespec="milliseconds")
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT status, attempts FROM outbox_entries WHERE id=?",
                    (task_id,),
                ).fetchone()
                if row is None:
                    conn.rollback()
                    return CLAIM_MISSING
                if row["status"] != STATUS_PENDING:
                    conn.rollback()
                    return CLAIM_NOT_PENDING
                if int(row["attempts"] or 0) >= max_attempts:
                    # 尝试耗尽 → 终态 dropped（不再无限重投）
                    conn.execute(
                        "UPDATE outbox_entries SET status=?, dropped_at=? "
                        "WHERE id=? AND status=?",
                        (STATUS_DROPPED, _now_iso(), task_id, STATUS_PENDING),
                    )
                    conn.commit()
                    return CLAIM_EXHAUSTED
                cur = conn.execute(
                    """
                    UPDATE outbox_entries
                       SET lease_owner=?, lease_expires_at=?, attempts=attempts+1
                     WHERE id=? AND status=?
                       AND (lease_owner IS NULL OR lease_expires_at IS NULL
                            OR lease_expires_at < ?)
                    """,
                    (owner, expires, task_id, STATUS_PENDING, _now_iso()),
                )
                acquired = cur.rowcount == 1
                conn.commit()
            finally:
                conn.close()
        return CLAIM_CLAIMED if acquired else CLAIM_BUSY

    def reclaim_stale(
        self,
        *,
        max_attempts: int = DEFAULT_MAX_DELIVERY_ATTEMPTS,
        lease_seconds: float = DEFAULT_CLAIM_LEASE_SECONDS,
    ) -> dict[str, list[str]]:
        """进程重启后的投递恢复（对标 Hermes restore_undelivered_completions）。

        扫描全部 pending 条目：
        - 租约已过期（上一进程崩溃/在途超时）→ 清空租约，回到可 claim 状态，
          计入 ``restored``。
        - attempts 已达 max_attempts → 直接置为 dropped，计入 ``dropped``。

        返回 ``{"restored": [...], "dropped": [...]}``。
        """
        max_attempts = max(1, int(max_attempts))
        lease_seconds = max(0.001, float(lease_seconds))
        restored: list[str] = []
        dropped: list[str] = []
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                rows = conn.execute(
                    "SELECT id, lease_owner, lease_expires_at, attempts "
                    "FROM outbox_entries WHERE status=?",
                    (STATUS_PENDING,),
                ).fetchall()
                now = _now_iso()
                for row in rows:
                    expires = _parse_iso(row["lease_expires_at"])
                    lease_held = (
                        row["lease_owner"] is not None
                        and expires is not None
                        and expires > _parse_iso(now)
                    )
                    if int(row["attempts"] or 0) >= max_attempts:
                        conn.execute(
                            "UPDATE outbox_entries SET status=?, dropped_at=? WHERE id=?",
                            (STATUS_DROPPED, now, row["id"]),
                        )
                        dropped.append(row["id"])
                    elif lease_held:
                        continue  # 租约仍在途，不动
                    else:
                        conn.execute(
                            "UPDATE outbox_entries SET lease_owner=NULL, "
                            "lease_expires_at=NULL WHERE id=?",
                            (row["id"],),
                        )
                        restored.append(row["id"])
                conn.commit()
            finally:
                conn.close()
        return {"restored": restored, "dropped": dropped}

    def mark_dropped(self, task_id: str, reason: str = "") -> bool:
        """pending/sent → dropped，记录 dropped_at。

        对标 Hermes ``outbox.mark_dropped()``。放弃任务的后续投递，保留记录
        用于审计。
        """
        task_id = (task_id or "").strip()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    "UPDATE outbox_entries SET status=?, dropped_at=? "
                    "WHERE id=? AND status IN (?, ?)",
                    (STATUS_DROPPED, _now_iso(), task_id, STATUS_PENDING, STATUS_SENT),
                )
                ok = cur.rowcount == 1
                conn.commit()
            finally:
                conn.close()
        return ok

    # -- 状态推进 ------------------------------------------------------------

    def mark_sent(self, task_id: str) -> bool:
        """pending → sent。"""
        return self._update_status(task_id, (STATUS_PENDING,), STATUS_SENT, "sent_at")

    def mark_done(self, task_id: str) -> bool:
        """pending/sent → done。"""
        return self._update_status(
            task_id, (STATUS_PENDING, STATUS_SENT), STATUS_DONE, None
        )

    # -- 统计（Hermes Delivery Claim）----------------------------------------

    def stats(self) -> dict[str, Any]:
        """outbox 统计：各类状态计数 + 租约活性。

        对标 Hermes ``outbox.stats()``。
        """
        with self._lock:
            conn = self._connect()
            try:
                status_counts: dict[str, int] = {}
                for row in conn.execute(
                    "SELECT status, COUNT(*) FROM outbox_entries GROUP BY status"
                ).fetchall():
                    status_counts[row["status"]] = row[1]

                total = conn.execute("SELECT COUNT(*) FROM outbox_entries").fetchone()[
                    0
                ]
                pending = status_counts.get(STATUS_PENDING, 0)
                sent = status_counts.get(STATUS_SENT, 0)
                done = status_counts.get(STATUS_DONE, 0)
                dropped = status_counts.get(STATUS_DROPPED, 0)
                prepared = status_counts.get(STATUS_PREPARED, 0)

                # 活性租约
                now_iso = _now_iso()
                active_leases = conn.execute(
                    "SELECT COUNT(*) FROM outbox_entries "
                    "WHERE lease_expires_at IS NOT NULL AND lease_expires_at >= ? "
                    "AND status=?",
                    (now_iso, STATUS_PENDING),
                ).fetchone()[0]

                # 枯败待回收 (pending 且租约过期)
                stale_leasable = conn.execute(
                    "SELECT COUNT(*) FROM outbox_entries "
                    "WHERE status=? AND lease_expires_at IS NOT NULL "
                    "AND lease_expires_at < ?",
                    (STATUS_PENDING, now_iso),
                ).fetchone()[0]

                # 超限待丢弃 (pending 且 attempts >= default max_attempts)
                over_max = conn.execute(
                    "SELECT COUNT(*) FROM outbox_entries "
                    "WHERE status=? AND attempts >= ?",
                    (STATUS_PENDING, DEFAULT_MAX_DELIVERY_ATTEMPTS),
                ).fetchone()[0]

                return {
                    "total": total,
                    "prepared": prepared,
                    "pending": pending,
                    "sent": sent,
                    "done": done,
                    "dropped": dropped,
                    "by_status": {
                        STATUS_PREPARED: prepared,
                        STATUS_PENDING: pending,
                        STATUS_SENT: sent,
                        STATUS_DONE: done,
                        STATUS_DROPPED: dropped,
                    },
                    "active_leases": active_leases,
                    "stale_leasable": stale_leasable,
                    "over_max_attempts": over_max,
                    "max_attempts": DEFAULT_MAX_DELIVERY_ATTEMPTS,
                    "claim_lease_seconds": DEFAULT_CLAIM_LEASE_SECONDS,
                    "db_path": str(self._db_path),
                }
            finally:
                conn.close()

    # -- 读取 ----------------------------------------------------------------

    def status(self, task_id: str) -> str | None:
        """查询任务当前状态；不存在返回 None。"""
        task_id = (task_id or "").strip()
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT status FROM outbox_entries WHERE id=?", (task_id,)
                ).fetchone()
            finally:
                conn.close()
        return row["status"] if row is not None else None

    def get(self, task_id: str) -> dict[str, Any] | None:
        """读取一条完整记录（含 payload）；不存在返回 None。"""
        task_id = (task_id or "").strip()
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM outbox_entries WHERE id=?", (task_id,)
                ).fetchone()
            finally:
                conn.close()
        return dict(row) if row is not None else None

    def list_entries(self, status: str | None = None) -> list[dict[str, Any]]:
        """按状态列出记录（按 created_at 升序）；status=None 列出全部。"""
        with self._lock:
            conn = self._connect()
            try:
                if status is None:
                    rows = conn.execute(
                        "SELECT * FROM outbox_entries ORDER BY created_at"
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM outbox_entries WHERE status=? ORDER BY created_at",
                        (status,),
                    ).fetchall()
            finally:
                conn.close()
        return [dict(r) for r in rows]

    def close(self) -> None:
        """空操作占位：连接均为短连接，无需显式关闭。"""
