"""Team scratchpad — 免权限的 worker 共享写区 (B3).

对标 OpenHarness `coordinator/coordinator_mode.py:242-247`: 把 scratchpad 目录注入
worker 上下文 — "Workers can read and write here without permission prompts. Use
this for durable cross-worker knowledge"。本模块把该概念落地为 DeepCode
``core/team`` 的目录约定:

    目录约定: <workspace>/.deepcode/scratchpad/<team_id>/
      • workspace 默认取当前工作目录, 调用方也可显式传入
        (如 WorktreeManager 的 base_workspace, 保证与 worker 工作区一致)
      • <team_id> 必须是安全标识符 (字母/数字/._-, 首字符为字母或数字),
        拒绝 ``../`` 逃逸
      • 笔记名 (note name) 拒绝路径分隔符 ``/`` ``\\``、点开头(隐藏文件)与
        ``.`` ``..``, 最终路径 resolve 后必须仍位于 scratchpad 根内 —
        双保险防路径穿越

权限层豁免 (只读引用 ``core/harness/permissions.py``, 本模块不修改它):
  ``PermissionEngine`` 用"工具名 × 参数串"二维 fnmatch 规则
  (last-match-wins, permissions.py:17-24) 做 allow/ask/deny; 敏感路径 denylist
  (permissions.py:66-89) 只拦凭据类 (``*/.deepcode/credentials*`` 等),
  **并不拦** ``.deepcode/scratchpad/``。要让 worker 免确认读写 scratchpad,
  需在权限层为写工具补一条显式 allow 规则, 例如 (供 B5 在 permissions.py
  落实, 本任务不修改 permissions.py):

      {"file_write": {"**/.deepcode/scratchpad/**": "allow"},
       "file_edit":  {"**/.deepcode/scratchpad/**": "allow"},
       "bash":       {"*scratchpad*": "allow"}}

  另注: ``core/team/worktree.py`` 的 ``_TEAM_EXCLUDE`` 已含 ``.deepcode/``,
  故 scratchpad 永远不会被 worker 提交进 git 历史 (天然不污染 merge)。

additive: 纯新增模块, 不影响现有 team/worktree 逻辑。
"""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

# scratchpad 根目录约定 (相对 workspace)
SCRATCHPAD_SUBDIR = ".deepcode/scratchpad"
# team_id 安全字符集: 字母/数字开头, 仅含字母/数字/._- (拒绝路径分隔符与 ../)
_TEAM_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class ScratchpadError(ValueError):
    """scratchpad 参数非法 (team_id / 笔记名含路径逃逸等)"""


def scratchpad_root(workspace: str | Path | None = None) -> Path:
    """scratchpad 根目录: <workspace>/.deepcode/scratchpad (绝对路径)。"""
    ws = Path(workspace).resolve() if workspace else Path.cwd().resolve()
    return ws / SCRATCHPAD_SUBDIR


def _validate_team_id(team_id: str) -> None:
    if not isinstance(team_id, str) or not _TEAM_ID_RE.match(team_id):
        raise ScratchpadError(
            f"非法 team_id: {team_id!r} — 仅允许字母/数字开头, 含字母/数字/._-, "
            "拒绝路径分隔符与 ../ 逃逸"
        )


def scratchpad_dir(team_id: str, workspace: str | Path | None = None) -> Path:
    """team 专属 scratchpad 目录: <workspace>/.deepcode/scratchpad/<team_id>/。"""
    _validate_team_id(team_id)
    return scratchpad_root(workspace) / team_id


def _validate_note_name(team_dir: Path, name: str) -> Path:
    """校验笔记名并返回绝对路径; 任何逃逸 → ScratchpadError。"""
    if not isinstance(name, str) or not name:
        raise ScratchpadError(f"非法笔记名: {name!r} — 不能为空")
    if "/" in name or "\\" in name or name.startswith("."):
        raise ScratchpadError(
            f"非法笔记名: {name!r} — 拒绝路径分隔符、点开头(隐藏文件)与 . / .. 逃逸"
        )
    resolved = (team_dir / name).resolve()
    if not resolved.is_relative_to(team_dir.resolve()):
        raise ScratchpadError(f"笔记路径逃逸出 scratchpad: {name!r}")
    return resolved


def create_scratchpad(team_id: str, workspace: str | Path | None = None) -> Path:
    """创建 team scratchpad 目录 (幂等), 返回目录绝对路径。"""
    d = scratchpad_dir(team_id, workspace)
    d.mkdir(parents=True, exist_ok=True)
    return d


def write_note(
    team_id: str, name: str, content: str, workspace: str | Path | None = None
) -> Path:
    """写一条 scratchpad 笔记 (UTF-8 覆盖写), 返回文件绝对路径。"""
    team_dir = create_scratchpad(team_id, workspace)
    path = _validate_note_name(team_dir, name)
    path.write_text(content, encoding="utf-8")
    return path


def read_note(team_id: str, name: str, workspace: str | Path | None = None) -> str:
    """读一条 scratchpad 笔记; 不存在 → FileNotFoundError。"""
    team_dir = scratchpad_dir(team_id, workspace)
    path = _validate_note_name(team_dir, name)
    return path.read_text(encoding="utf-8")


def list_notes(team_id: str, workspace: str | Path | None = None) -> list[dict]:
    """列出 team scratchpad 的笔记 (名称/路径/大小/修改时间); 目录不存在 → []。"""
    team_dir = scratchpad_dir(team_id, workspace)
    if not team_dir.is_dir():
        return []
    notes = []
    for p in sorted(team_dir.iterdir()):
        if not p.is_file():
            continue
        st = p.stat()
        notes.append(
            {
                "name": p.name,
                "path": str(p),
                "bytes": st.st_size,
                "modified_at": datetime.fromtimestamp(st.st_mtime).isoformat(
                    timespec="seconds"
                ),
            }
        )
    return notes
