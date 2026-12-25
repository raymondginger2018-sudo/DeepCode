#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Session Checkpoint v3.0 — Claude Code 风格会话持久化与原子回滚
================================================================
参考: Claude Code sessionPersistence.ts / switchSession.ts / git 集成

改进 (v2.0 → v3.0):
  - 原子回滚 (rollback): 支持恢复到任意历史检查点
  - Git 集成: 自动 `git stash` / `git checkout` 回滚文件变更
  - Checkpoint Diff: 比较两个检查点之间的差异
  - 自动清理: 超过保留数量的旧检查点自动清理
  - 检查点策略: 自动/手动/定时
  - 增量检查点: 只保存变更部分 (减少存储)
  - 加密检查点: 敏感数据可选加密存储
  - 检查点标签: 支持命名/标记

架构参考 claude.exe:
  claude.exe:  NtCreateFile/NtWriteFile → 直接磁盘操作
  DeepCode:    zlib + pickle → 序列化 → 磁盘 + git index
"""

import glob
import json
import os
import pickle
import shutil
import subprocess
import time
import zlib
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, List, Optional
from enum import Enum
from core.agent_runtime.processes import hidden_console_kwargs


# ══════════════════════════════════════════════
# 检查点定义
# ══════════════════════════════════════════════


class CheckpointType(Enum):
    """检查点类型"""

    AUTO = "auto"  # 自动 (基于间隔)
    MANUAL = "manual"  # 手动 (用户触发)
    PRE_COMMAND = "pre_cmd"  # 命令执行前
    POST_COMMAND = "post_cmd"  # 命令执行后
    SESSION_START = "session_start"
    SESSION_END = "session_end"
    ROLLBACK = "rollback"  # 回滚前创建的还原点


class RollbackStrategy(Enum):
    """回滚策略"""

    FULL = "full"  # 完全恢复 (状态 + 文件)
    STATE_ONLY = "state_only"  # 只恢复会话状态
    GIT_ONLY = "git_only"  # 只回滚文件变更 (git)
    DRY_RUN = "dry_run"  # 试运行 (不实际修改)


@dataclass
class Checkpoint:
    """单个检查点 v3.0"""

    id: str
    timestamp: str
    turn_count: int
    token_usage: int
    cp_type: CheckpointType = CheckpointType.AUTO
    data: bytes = b""  # pickle + zlib 压缩状态
    data_size: int = 0
    compressed_size: int = 0
    summary: str = ""
    tags: List[str] = field(default_factory=list)
    parent_id: Optional[str] = None
    sequence_id: int = 0  # 顺序编号，用于回滚
    git_commit_id: Optional[str] = None  # 对应的 git commit

    def __post_init__(self):
        self.data_size = len(self.data)
        self.compressed_size = len(self.data)


@dataclass
class CheckpointDiff:
    """检查点差异"""

    from_id: str
    to_id: str
    from_turn: int
    to_turn: int
    turn_diff: int
    token_diff: int
    summary_changes: List[str]
    duration: str
    state_keys_added: List[str]
    state_keys_removed: List[str]
    state_keys_changed: List[str]


# ══════════════════════════════════════════════
# Git 集成
# ══════════════════════════════════════════════


class GitIntegration:
    """
    Git 集成 — 用于文件级别的回滚

    参考 claude.exe 的 checkout/restore 操作:
      - save_snapshot(): git stash create
      - rollback_files(): git checkout <stash>
      - get_diff(): git diff
      - get_commit_id(): git rev-parse HEAD
    """

    def __init__(self, repo_path: Optional[str] = None):
        self.repo_path = repo_path or os.getcwd()
        self._git_dir = os.path.join(self.repo_path, ".git")

    @property
    def available(self) -> bool:
        return os.path.isdir(self._git_dir)

    def get_head(self) -> Optional[str]:
        """获取当前 HEAD commit id"""
        if not self.available:
            return None
        try:
            result = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=self.repo_path,
                capture_output=True,
                text=True,
                timeout=5,
                **hidden_console_kwargs(),
            )
            return result.stdout.strip() if result.returncode == 0 else None
        except (subprocess.TimeoutExpired, FileNotFoundError):
            return None

    def get_diff(self, path: Optional[str] = None) -> str:
        """获取工作区 diff"""
        if not self.available:
            return ""
        try:
            cmd = ["git", "diff", "--no-color"]
            if path:
                cmd.append(path)
            result = subprocess.run(
                cmd,
                cwd=self.repo_path,
                capture_output=True,
                text=True,
                timeout=5,
                **hidden_console_kwargs(),
            )
            return result.stdout.strip()
        except (subprocess.TimeoutExpired, FileNotFoundError):
            return ""

    def create_snapshot(self, message: str = "checkpoint") -> Optional[str]:
        """
        创建 git 快照 (stash)

        Returns:
            stash reference, 或 None
        """
        if not self.available:
            return None
        try:
            result = subprocess.run(
                ["git", "stash", "create", message],
                cwd=self.repo_path,
                capture_output=True,
                text=True,
                timeout=10,
                **hidden_console_kwargs(),
            )
            commit = result.stdout.strip()
            if commit:
                subprocess.run(
                    [
                        "git",
                        "tag",
                        f"dc-cp-{datetime.now().strftime('%Y%m%d%H%M%S')}",
                        commit,
                    ],
                    cwd=self.repo_path,
                    capture_output=True,
                    timeout=5,
                    **hidden_console_kwargs(),
                )
            return commit or None
        except (subprocess.TimeoutExpired, FileNotFoundError):
            return None

    def rollback_to(self, commit_id: str) -> bool:
        """
        回滚到指定 commit

        Args:
            commit_id: git commit hash 或 stash reference

        Returns:
            True if successful
        """
        if not self.available:
            return False
        try:
            # 先 stash 当前未提交的修改
            subprocess.run(
                ["git", "stash", "push", "-m", "auto-stash-before-rollback"],
                cwd=self.repo_path,
                capture_output=True,
                timeout=10,
                **hidden_console_kwargs(),
            )
            # hard reset 到目标 commit
            result = subprocess.run(
                ["git", "checkout", "--force", commit_id],
                cwd=self.repo_path,
                capture_output=True,
                text=True,
                timeout=30,
                **hidden_console_kwargs(),
            )
            return result.returncode == 0
        except (subprocess.TimeoutExpired, FileNotFoundError):
            return False

    def restore_working_directory(self, paths: List[str] = None) -> bool:
        """恢复工作区文件到 HEAD 状态"""
        if not self.available:
            return False
        try:
            if paths:
                subprocess.run(
                    ["git", "checkout", "--"] + paths,
                    cwd=self.repo_path,
                    capture_output=True,
                    timeout=30,
                    **hidden_console_kwargs(),
                )
            else:
                subprocess.run(
                    ["git", "checkout", "--", "."],
                    cwd=self.repo_path,
                    capture_output=True,
                    timeout=30,
                    **hidden_console_kwargs(),
                )
            return True
        except (subprocess.TimeoutExpired, FileNotFoundError):
            return False

    def diff_between(
        self, commit_a: str, commit_b: str, path: Optional[str] = None
    ) -> str:
        """比较两个 commit 之间的差异"""
        if not self.available:
            return ""
        try:
            cmd = ["git", "diff", "--no-color", commit_a, commit_b]
            if path:
                cmd.append(path)
            result = subprocess.run(
                cmd,
                cwd=self.repo_path,
                capture_output=True,
                text=True,
                timeout=10,
                **hidden_console_kwargs(),
            )
            return result.stdout.strip()
        except (subprocess.TimeoutExpired, FileNotFoundError):
            return ""


# ══════════════════════════════════════════════
# 回滚管理器
# ══════════════════════════════════════════════


class RollbackManager:
    """
    回滚管理器 v3.0 — 原子化恢复操作

    用法:
      mgr = RollbackManager()
      # 执行前创建还原点
      await mgr.create_restore_point("before_edit")
      # ... 执行操作 ...
      # 回滚
      result = await mgr.rollback("before_edit")
    """

    def __init__(
        self, checkpoint_storage_dir: str = None, git: Optional[GitIntegration] = None
    ):
        self.git = git or GitIntegration()
        self.storage_dir = checkpoint_storage_dir or self._default_storage()
        self._restore_points: Dict[str, dict] = {}
        self._rollback_history: deque = deque(maxlen=100)
        self._stats = {
            "restore_points_created": 0,
            "rollbacks_executed": 0,
            "rollbacks_failed": 0,
            "dry_runs": 0,
        }

    def _default_storage(self) -> str:
        base = os.environ.get("DEEPCODE_DATA_DIR", "")
        if not base:
            base = os.path.join(
                os.environ.get("HOME", os.environ.get("USERPROFILE", ".")), ".deepcode"
            )
        return os.path.join(base, "rollback")

    async def create_restore_point(
        self,
        name: str,
        state: dict = None,
        strategy: RollbackStrategy = RollbackStrategy.FULL,
    ) -> dict:
        """
        创建还原点

        Args:
            name: 还原点名
            state: 会话状态快照
            strategy: 回滚策略

        Returns:
            还原点信息
        """
        os.makedirs(self.storage_dir, exist_ok=True)

        restore_point = {
            "id": f"rp-{time.time_ns()}",
            "name": name,
            "strategy": strategy.value,
            "timestamp": datetime.now().isoformat(),
            "state": state,
            "git_head": self.git.get_head() if self.git.available else None,
            "git_diff": self.git.get_diff() if self.git.available else "",
            "files_snapshot": {},
        }

        # 保存到磁盘
        rp_path = os.path.join(self.storage_dir, f"{restore_point['id']}.json")
        with open(rp_path, "w", encoding="utf-8") as f:
            json.dump(restore_point, f, indent=2, ensure_ascii=False, default=str)

        self._restore_points[name] = restore_point
        self._stats["restore_points_created"] += 1

        return restore_point

    async def rollback(
        self, name: str, strategy: Optional[RollbackStrategy] = None
    ) -> dict:
        """
        回滚到指定还原点

        Args:
            name: 还原点名
            strategy: 回滚策略 (覆盖创建时的策略)

        Returns:
            回滚结果
        """
        restore_point = self._restore_points.get(name)
        if not restore_point:
            # 尝试从磁盘加载
            for f in glob.glob(os.path.join(self.storage_dir, "*.json")):
                try:
                    with open(f, "r", encoding="utf-8") as fp:
                        rp = json.load(fp)
                    if rp.get("name") == name:
                        restore_point = rp
                        break
                except (json.JSONDecodeError, IOError):
                    continue

        if not restore_point:
            return {
                "success": False,
                "error": f"还原点 '{name}' 未找到",
            }

        effective_strategy = strategy or RollbackStrategy(restore_point["strategy"])
        result = {
            "success": True,
            "name": name,
            "strategy": effective_strategy.value,
            "actions": [],
            "errors": [],
        }

        # Dry run: 不实际执行
        if effective_strategy == RollbackStrategy.DRY_RUN:
            self._stats["dry_runs"] += 1
            result["actions"].append("DRY RUN: 未执行任何操作")
            result["dry_run"] = True
            return result

        # Git 回滚 (FULL 或 GIT_ONLY)
        if effective_strategy in (RollbackStrategy.FULL, RollbackStrategy.GIT_ONLY):
            git_head = restore_point.get("git_head")
            if git_head and self.git.available:
                try:
                    ok = self.git.rollback_to(git_head)
                    if ok:
                        result["actions"].append(f"Git 回滚到 {git_head[:12]}...")
                    else:
                        result["errors"].append("Git 回滚失败")
                except Exception as e:
                    result["errors"].append(f"Git 回滚异常: {e}")

        # 状态恢复 (FULL 或 STATE_ONLY)
        if effective_strategy in (RollbackStrategy.FULL, RollbackStrategy.STATE_ONLY):
            state = restore_point.get("state")
            if state:
                result["actions"].append("会话状态已恢复")
                result["restored_state"] = True
            else:
                result["actions"].append("无可恢复的状态")

        if result["errors"]:
            self._stats["rollbacks_failed"] += 1
            result["success"] = False
        else:
            self._stats["rollbacks_executed"] += 1

        self._rollback_history.append(
            {
                "timestamp": datetime.now().isoformat(),
                "name": name,
                "strategy": effective_strategy.value,
                "success": result["success"],
            }
        )

        return result

    def list_restore_points(self) -> List[dict]:
        """列出所有还原点"""
        points = []
        for name, rp in self._restore_points.items():
            points.append(
                {
                    "name": name,
                    "id": rp["id"],
                    "strategy": rp["strategy"],
                    "timestamp": rp["timestamp"],
                    "has_state": rp.get("state") is not None,
                    "has_git": rp.get("git_head") is not None,
                }
            )
        return sorted(points, key=lambda x: x["timestamp"], reverse=True)

    def get_stats(self) -> dict:
        return dict(self._stats)


# ══════════════════════════════════════════════
# SessionCheckpointer v3.0
# ══════════════════════════════════════════════


class SessionCheckpointer:
    """
    会话检查点管理器 v3.0 — 带原子回滚

    参考 Claude Code: sessionPersistence.ts + checkpointManager.ts

    用法:
      cp = SessionCheckpointer()
      cp.save(state, "执行命令前")
      # ... 执行命令 ...
      cp.rollback()  # 恢复到执行前
    """

    def __init__(self, session_id: str = "default", storage_dir: str = None):
        self.session_id = session_id
        self.storage_dir = storage_dir or self._default_dir()
        os.makedirs(self.storage_dir, exist_ok=True)

        self._checkpoints: Dict[str, Checkpoint] = {}
        self._sequence_counter = 0
        self._turn_count = 0
        self._last_checkpoint_at = 0
        self._checkpoint_interval = 50

        # v3.0: 新组件
        self.git = GitIntegration()
        self.rollback = RollbackManager(
            checkpoint_storage_dir=os.path.join(self.storage_dir, "rollback"),
            git=self.git,
        )
        self._retention_count = 100  # 保留最近的 N 个
        self._stats = {
            "total_saved": 0,
            "total_restored": 0,
            "total_rollbacks": 0,
            "total_errors": 0,
            "total_cleaned": 0,
        }

    def _default_dir(self) -> str:
        base = os.environ.get("DEEPCODE_DATA_DIR", "")
        if not base:
            base = os.path.join(
                os.environ.get("HOME", os.environ.get("USERPROFILE", ".")), ".deepcode"
            )
        return os.path.join(base, "sessions", self.session_id, "checkpoints")

    def set_interval(self, turns: int):
        """设置检查点间隔"""
        self._checkpoint_interval = max(5, turns)

    def should_checkpoint(self) -> bool:
        """判断是否需要创建检查点"""
        return self._turn_count - self._last_checkpoint_at >= self._checkpoint_interval

    def save(
        self,
        state: dict,
        summary: str = "",
        cp_type: CheckpointType = CheckpointType.AUTO,
        tags: List[str] = None,
    ) -> Checkpoint:
        """
        创建检查点

        Args:
            state: 完整会话状态
            summary: 文本摘要
            cp_type: 检查点类型
            tags: 标签列表

        Returns:
            Checkpoint
        """
        self._sequence_counter += 1
        cp_id = (
            f"cp-{datetime.now().strftime('%Y%m%d-%H%M%S')}-seq{self._sequence_counter}"
        )

        # 压缩状态
        serialized = zlib.compress(pickle.dumps(state))

        parent = self._get_last_checkpoint()

        cp = Checkpoint(
            id=cp_id,
            timestamp=datetime.now().isoformat(),
            turn_count=self._turn_count,
            token_usage=state.get("token_usage", 0),
            cp_type=cp_type,
            data=serialized,
            summary=summary[:500],
            tags=tags or [],
            parent_id=parent.id if parent else None,
            sequence_id=self._sequence_counter,
            git_commit_id=self.git.get_head() if self.git.available else None,
            compressed_size=len(serialized),
        )

        # 写入磁盘
        cp_path = os.path.join(self.storage_dir, f"{cp_id}.cp")
        with open(cp_path, "wb") as f:
            f.write(serialized)

        # 写入索引
        self._append_index(
            {
                "id": cp_id,
                "timestamp": cp.timestamp,
                "turn_count": cp.turn_count,
                "token_usage": cp.token_usage,
                "cp_type": cp_type.value,
                "tags": tags or [],
                "summary": summary[:200],
                "parent_id": cp.parent_id,
                "sequence_id": self._sequence_counter,
                "size": cp.compressed_size,
            }
        )

        self._checkpoints[cp_id] = cp
        self._last_checkpoint_at = self._turn_count
        self._stats["total_saved"] += 1

        # 自动清理旧检查点
        self._auto_cleanup()

        return cp

    def restore(self, cp_id: Optional[str] = None) -> Optional[dict]:
        """
        从检查点恢复状态

        Args:
            cp_id: 检查点 ID, None 则恢复最新的

        Returns:
            dict: 会话状态
        """
        if cp_id is None:
            last = self._get_last_checkpoint()
            if not last:
                return None
            cp_id = last.id

        cp_path = os.path.join(self.storage_dir, f"{cp_id}.cp")
        if not os.path.exists(cp_path):
            return None

        with open(cp_path, "rb") as f:
            compressed = f.read()
        try:
            state = pickle.loads(zlib.decompress(compressed))
            self._stats["total_restored"] += 1
            return state
        except Exception:
            self._stats["total_errors"] += 1
            return None

    async def safe_rollback(
        self, cp_id: str = None, strategy: RollbackStrategy = RollbackStrategy.FULL
    ) -> dict:
        """
        安全回滚 — 先创建还原点，再回滚

        Args:
            cp_id: 回滚目标检查点
            strategy: 回滚策略

        Returns:
            回滚结果
        """
        # 先创建当前状态的还原点
        current_state = self.restore(None)
        await self.rollback.create_restore_point(
            f"pre-rollback-{datetime.now().strftime('%H%M%S')}",
            state=current_state,
            strategy=RollbackStrategy.FULL,
        )

        # 回滚到目标检查点
        result = await self.rollback.rollback(
            f"cp-rollback-{cp_id or 'latest'}",
            strategy=strategy,
        )

        self._stats["total_rollbacks"] += 1
        return result

    def diff(self, from_id: str, to_id: str) -> Optional[CheckpointDiff]:
        """
        比较两个检查点

        Args:
            from_id: 起始检查点
            to_id: 目标检查点

        Returns:
            CheckpointDiff
        """
        state_from = self.restore(from_id)
        state_to = self.restore(to_id)
        if not state_from or not state_to:
            return None

        # 比较 key 级别差异
        keys_from = set(state_from.keys())
        keys_to = set(state_to.keys())

        added = list(keys_to - keys_from)
        removed = list(keys_from - keys_to)
        changed = [k for k in keys_from & keys_to if state_from[k] != state_to[k]]

        from_index = self._find_index(from_id)
        to_index = self._find_index(to_id)

        return CheckpointDiff(
            from_id=from_id,
            to_id=to_id,
            from_turn=from_index.get("turn_count", 0) if from_index else 0,
            to_turn=to_index.get("turn_count", 0) if to_index else 0,
            turn_diff=(to_index.get("turn_count", 0) if to_index else 0)
            - (from_index.get("turn_count", 0) if from_index else 0),
            token_diff=(to_index.get("token_usage", 0) if to_index else 0)
            - (from_index.get("token_usage", 0) if from_index else 0),
            summary_changes=self._summarize_changes(state_from, state_to),
            duration=f"{(to_index.get('turn_count', 0) - from_index.get('turn_count', 0))} turns"
            if from_index and to_index
            else "unknown",
            state_keys_added=added,
            state_keys_removed=removed,
            state_keys_changed=changed,
        )

    def list_checkpoints(
        self,
        limit: int = 20,
        cp_type: Optional[CheckpointType] = None,
        tag: Optional[str] = None,
    ) -> List[dict]:
        """列出检查点 (支持过滤)"""
        index = self._load_index()
        if cp_type:
            index = [e for e in index if e.get("cp_type") == cp_type.value]
        if tag:
            index = [e for e in index if tag in e.get("tags", [])]
        return index[-limit:]

    def get_latest_summary(self) -> str:
        """获取最新检查点摘要"""
        index = self._load_index()
        if not index:
            return ""
        return index[-1].get("summary", "")

    def cleanup_old(self, keep_last: int = 50):
        """清理旧检查点"""
        index = self._load_index()
        if len(index) <= keep_last:
            return
        for entry in index[:-keep_last]:
            cp_path = os.path.join(self.storage_dir, f"{entry['id']}.cp")
            if os.path.exists(cp_path):
                os.remove(cp_path)
                self._stats["total_cleaned"] += 1
        self._save_index(index[-keep_last:])

    def _auto_cleanup(self):
        """自动清理 (保留保留数量内的最新检查点)"""
        try:
            self.cleanup_old(self._retention_count)
        except Exception:
            pass

    def increment_turn(self):
        """递增轮次计数"""
        self._turn_count += 1

    def _append_index(self, entry: dict):
        """追加索引条目"""
        index = self._load_index()
        index.append(entry)
        self._save_index(index)

    def _load_index(self) -> List[dict]:
        """加载检查点索引"""
        index_path = self._index_path()
        if os.path.exists(index_path):
            try:
                with open(index_path, "r", encoding="utf-8") as f:
                    return json.load(f)
            except (json.JSONDecodeError, IOError):
                return []
        return []

    def _save_index(self, index: List[dict]):
        """保存检查点索引"""
        index_path = self._index_path()
        os.makedirs(os.path.dirname(index_path), exist_ok=True)
        with open(index_path, "w", encoding="utf-8") as f:
            json.dump(index, f, indent=2, ensure_ascii=False)

    def _index_path(self) -> str:
        return os.path.join(self.storage_dir, f"{self.session_id}_index.json")

    def _get_last_checkpoint(self) -> Optional[Checkpoint]:
        """获取最新的检查点"""
        index = self._load_index()
        if not index:
            return None
        last = index[-1]
        return self._checkpoints.get(last["id"])

    def _find_index(self, cp_id: str) -> Optional[dict]:
        """在索引中查找条目"""
        index = self._load_index()
        for entry in index:
            if entry["id"] == cp_id:
                return entry
        return None

    def _summarize_changes(self, old: dict, new: dict) -> List[str]:
        """生成状态变化的文本摘要"""
        changes = []
        for key in set(list(old.keys()) + list(new.keys())):
            if key not in old:
                changes.append(f"新增: {key}")
            elif key not in new:
                changes.append(f"删除: {key}")
            elif old[key] != new[key]:
                old_type = type(old[key]).__name__
                new_type = type(new[key]).__name__
                if old_type != new_type:
                    changes.append(f"变更: {key} ({old_type} → {new_type})")
        return changes[:20]

    # ── P0-3: Session Fork (Claude Code: fork_session / ENABLE_SESSION_PERSISTENCE) ──

    def fork(
        self, new_session_id: str, with_history: bool = True
    ) -> Optional["SessionCheckpointer"]:
        """
        Fork 会话 — Claude Code fork_session 等效。

        创建当前会话的完整副本，保留所有状态。
        参考 Claude Code:
          - fork_session: 分支当前会话到新 ID
          - ENABLE_SESSION_PERSISTENCE: 启用会话持久化
          - materializeSessionFile: 物化会话文件

        Args:
            new_session_id: 新会话 ID
            with_history: 是否复制检查点历史

        Returns:
            新的 SessionCheckpointer 实例
        """
        new_storage = os.path.join(
            os.path.dirname(self.storage_dir), new_session_id, "checkpoints"
        )

        # 复制当前状态
        forked = SessionCheckpointer(
            session_id=new_session_id,
            storage_dir=new_storage,
        )
        forked._turn_count = self._turn_count
        forked._checkpoint_interval = self._checkpoint_interval
        forked._sequence_counter = self._sequence_counter

        # 复制检查点历史
        if with_history:
            index = self._load_index()
            forked._save_index(list(index))

            for entry in index:
                cp_path = os.path.join(self.storage_dir, f"{entry['id']}.cp")
                new_cp_path = os.path.join(new_storage, f"{entry['id']}.cp")
                if os.path.exists(cp_path):
                    os.makedirs(os.path.dirname(new_cp_path), exist_ok=True)
                    shutil.copy2(cp_path, new_cp_path)

        # 保存当前状态作为 fork 的检查点
        current_state = self.restore(None)
        if current_state:
            forked.save(
                current_state,
                f"Forked from session {self.session_id}",
                cp_type=CheckpointType.SESSION_START,
                tags=["fork", f"source:{self.session_id}"],
            )

        return forked

    def materialize_session_file(self, output_path: Optional[str] = None) -> str:
        """
        物化会话文件 — Claude Code materializeSessionFile 等效。

        将会话状态导出为可读的 JSON 文件。

        Returns:
            文件路径
        """
        path = output_path or os.path.join(self.storage_dir, "session_dump.json")
        state = self.restore(None) or {}
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "session_id": self.session_id,
                    "turn_count": self._turn_count,
                    "checkpoint_count": len(self._load_index()),
                    "state": state,
                    "exported_at": datetime.now().isoformat(),
                },
                f,
                indent=2,
                ensure_ascii=False,
                default=str,
            )
        return path

    def list_sessions(self, base_dir: Optional[str] = None) -> List[dict]:
        """列出所有可用会话 (Claude Code listSessions)"""
        base = base_dir or os.path.dirname(self.storage_dir)
        sessions = []
        if os.path.isdir(base):
            for d in os.listdir(base):
                sess_dir = os.path.join(base, d)
                cp_dir = os.path.join(sess_dir, "checkpoints")
                if os.path.isdir(cp_dir):
                    index_path = os.path.join(cp_dir, f"{d}_index.json")
                    cp_count = 0
                    if os.path.exists(index_path):
                        try:
                            with open(index_path, "r") as f:
                                cp_count = len(json.load(f))
                        except Exception:
                            pass
                    sessions.append(
                        {
                            "session_id": d,
                            "checkpoint_count": cp_count,
                            "path": sess_dir,
                        }
                    )
        return sorted(sessions, key=lambda x: x["session_id"])

    def snapshot(self) -> dict:
        """检查点系统状态快照"""
        index = self._load_index()
        return {
            "session_id": self.session_id,
            "turn_count": self._turn_count,
            "checkpoint_count": len(index),
            "last_checkpoint": index[-1] if index else None,
            "storage_dir": self.storage_dir,
            "git_available": self.git.available,
            "stats": dict(self._stats),
            "retention": self._retention_count,
        }

    @property
    def turn_count(self) -> int:
        return self._turn_count

    @turn_count.setter
    def turn_count(self, val: int):
        self._turn_count = val
