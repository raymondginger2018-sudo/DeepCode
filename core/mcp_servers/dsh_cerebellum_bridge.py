#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
dsh ↔ cerebellum 自动记忆桥接适配器（方案 B）

把 deepseek-harness (dsh) 的 hooks-claude-code 事件翻译为 cerebellum_cli.py 子命令：

    SessionStart  →  cerebellum_cli.py session_start        （设置快照 + vault 索引 + 简报）
    Stop          →  解压 dsh 会话 zstd → 提取对话文本
                     → 前缀标记（防 JSON 误判）→ stdin 管道传给
                     cerebellum_cli.py session_end --session-id <uuid>

用法（由 dsh hooks.json 调用，payload 从 stdin JSON 传入）：
    python dsh_cerebellum_bridge.py SessionStart
    python dsh_cerebellum_bridge.py Stop

设计要点：
- dsh 的 hook command 是静态字符串，payload 走 stdin JSON（hook_event_name/session_id/transcript_path/cwd）
- cerebellum 的 _read_session_context 对「非 JSON stdin」直接当对话文本返回；
  但对话文本可能是合法 JSON，必须加非 JSON 前缀标记（# dsh-session-transcript）避免误判
- dsh 会话文件是 zstd 压缩事件日志（session.jsonl.zstd），对话在
  user/message + assistant/message + tool/call + tool/result 事件中
- 任何异常 → 打印到 stderr 并退出 0（hook 非阻塞，绝不拖垮 dsh 会话）
"""

import json
import os
import subprocess
import sys
from pathlib import Path

# cerebellum 统一调度器入口 (DSH 资产区 — 2026-08-14 起所有提交者经此收口)
CEREBELLUM_CLI = Path(r"C:/DEEPCODE/.dsh/cerebellum-scheduler/scheduler.py")

# dsh 会话根目录（$DSH_HOME/sessions）
DSH_HOME = Path(os.environ.get("DSH_HOME", str(Path.home() / ".dsh")))
DSH_SESSIONS_DIR = DSH_HOME / "sessions"

# 非 JSON 前缀标记：确保传给 cerebellum 的 stdin 不是合法 JSON
# （对话文本若恰好是 JSON 会触发 payload 误判分支）
PREFIX_MARKER = "# dsh-session-transcript v1\n"

# 头尾采样时插入的中段省略标记
_OMITTED = "\n...[中段省略]...\n"

# cerebellum 对话上下文上限（与其 _read_session_context max_chars 一致）
MAX_CONTEXT_CHARS = 4000

# 单条消息截断
MAX_MSG_CHARS = 600

# dsh 会话转录文件名（按新→旧优先级）。
# 2026-09-14 修复: dsh 已改用带版本号的 session.v3.jsonl.zstd / session.v2.jsonl.zstd,
# 旧代码只认 session.jsonl.zstd ⇒ 活跃工作区 0 命中, 兜底抓到跨工作区的陈旧会话。
SESSION_FILE_NAMES = (
    "session.v3.jsonl.zstd",
    "session.v2.jsonl.zstd",
    "session.jsonl.zstd",
    "session.jsonl",
)


# ════════════════════════════════════════════════════════════════
# payload 读取
# ════════════════════════════════════════════════════════════════


def read_payload() -> dict:
    """读取 dsh hook 传入的 stdin JSON payload；失败返回空 dict。"""
    try:
        if sys.stdin.isatty():
            return {}
        data = sys.stdin.read()
        if not data or not data.strip():
            return {}
        obj = json.loads(data)
        return obj if isinstance(obj, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


# ════════════════════════════════════════════════════════════════
# dsh 会话 zstd 解压 + 对话提取
# ════════════════════════════════════════════════════════════════


def decompress_zstd(path: Path) -> str:
    """解压 zstd 文件为文本；优先 zstandard 库，回退 zstd CLI。"""
    try:
        import zstandard

        with open(path, "rb") as fh:
            dctx = zstandard.ZstdDecompressor()
            reader = dctx.stream_reader(fh)
            return reader.read().decode("utf-8", errors="replace")
    except ImportError:
        try:
            result = subprocess.run(
                ["zstd", "-dc", str(path)],
                capture_output=True,
                timeout=30,
                check=False,
                stdin=subprocess.DEVNULL,
                creationflags=(
                    getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
                ),
            )
            return result.stdout.decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            return ""
    except Exception:  # noqa: BLE001
        return ""


def _collect_text(value, out: list) -> None:
    """递归收集 dict 中的 text 字符串字段（user/assistant 消息内容）。"""
    if isinstance(value, dict):
        if isinstance(value.get("text"), str):
            out.append(value["text"])
        for v in value.values():
            _collect_text(v, out)
    elif isinstance(value, list):
        for v in value:
            _collect_text(v, out)


def _truncate(text: str, limit: int = MAX_MSG_CHARS) -> str:
    text = text.strip()
    if len(text) > limit:
        return text[: limit - 20] + "\n...[截断]..."
    return text


def extract_dialogue(text: str) -> str:
    """从 dsh 事件日志 JSONL 中提取对话，格式化为 [user]/[assistant]/[tool] 行。"""
    lines_out: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(obj, dict):
            continue
        etype = obj.get("type", "")
        data = obj.get("data") or {}
        if not isinstance(data, dict):
            continue

        if etype == "user/message":
            parts: list[str] = []
            _collect_text(data.get("content"), parts)
            if parts:
                lines_out.append(f"[user] {_truncate(' '.join(parts))}")

        elif etype == "assistant/message":
            msg = data.get("message") or {}
            parts = []
            _collect_text(msg.get("content"), parts)
            if parts:
                lines_out.append(f"[assistant] {_truncate(' '.join(parts))}")

        elif etype == "tool/call":
            name = data.get("name", "?")
            args = data.get("arguments", "")
            if isinstance(args, (dict, list)):
                args = json.dumps(args, ensure_ascii=False)
            lines_out.append(f"[tool] 调用: {name}({_truncate(str(args)[:200])})")

        elif etype == "tool/result":
            msg = data.get("message") or {}
            parts = []
            _collect_text(msg.get("content"), parts)
            _collect_text(data.get("content"), parts)
            if parts:
                lines_out.append(f"[tool] 结果: {_truncate(' '.join(parts))}")

    joined = "\n".join(lines_out).strip()
    if len(joined) <= MAX_CONTEXT_CHARS:
        return joined
    # 头尾采样: 原实现只取开头 ⇒ 长会话仅沉淀到开场白, 中后段全丢。
    # 保持总长 <= MAX_CONTEXT_CHARS(小脑侧读取上限), 让结论/收尾也进记忆。
    head = int(MAX_CONTEXT_CHARS * 0.65)
    tail = MAX_CONTEXT_CHARS - head - len(_OMITTED)
    return (
        joined[:head] + _OMITTED + joined[-tail:]
        if tail > 0
        else joined[:MAX_CONTEXT_CHARS]
    )


def _pick_in_dir(d: Path) -> Path | None:
    """在目录内按 SESSION_FILE_NAMES 优先级挑转录文件。"""
    for name in SESSION_FILE_NAMES:
        cand = d / name
        if cand.exists():
            return cand
    return None


def locate_transcript(payload: dict) -> Path | None:
    """定位 dsh 会话转录文件。

    优先级：
      1. payload.transcript_path（文件或目录）
      2. ~/.dsh/sessions 按 session_id **精确匹配目录名**（次选：文件名含 sid）
      3. 兜底：最新的候选文件

    2026-09-14 修复: 原实现只 rglob "session.jsonl.zstd" 且用 `sid in str(cand)` 模糊匹配。
    dsh 改名后该模式 0 命中, 必然掉进兜底分支抓到无关旧会话。
    """
    tp = payload.get("transcript_path") or ""
    if tp:
        p = Path(tp)
        if p.is_dir():
            hit = _pick_in_dir(p)
            if hit:
                return hit
        elif p.exists():
            return p

    sid = payload.get("session_id") or ""
    if sid:
        # 2a) 目录名精确匹配（dsh 为每个会话建 <session_id>/ 目录）
        for d in DSH_SESSIONS_DIR.rglob(sid):
            if d.is_dir():
                hit = _pick_in_dir(d)
                if hit:
                    return hit
        # 2b) 文件名/路径含 sid（兼容旧布局）
        for name in SESSION_FILE_NAMES:
            for cand in DSH_SESSIONS_DIR.rglob(name):
                if sid in str(cand):
                    return cand

    # 兜底：取最新的候选文件（仅在所有定向查找都失败时）
    all_files = []
    for name in SESSION_FILE_NAMES:
        all_files.extend(DSH_SESSIONS_DIR.rglob(name))
    all_files.sort(key=lambda f: f.stat().st_mtime, reverse=True)
    return all_files[0] if all_files else None


# ════════════════════════════════════════════════════════════════
# cerebellum 调用
# ════════════════════════════════════════════════════════════════


def run_cerebellum(args: list[str], input_text: str = "") -> int:
    """调用 cerebellum_cli.py，透传退出码；异常返回 0（非阻塞）。

    2026-09-14 修复: 子进程原先继承控制台 GBK 编码, 而这里强制按 utf-8 解码,
    读到中文输出即 UnicodeDecodeError → 读取线程崩溃 → result.stdout 变 None
    → 再抛 'NoneType' has no attribute 'strip'。两处一起治:
      1) 给子进程注入 PYTHONIOENCODING/PYTHONUTF8, 让它自己就吐 UTF-8;
      2) errors="replace" 兜底, 保证解码永不硬失败。
    """
    cmd = [sys.executable, str(CEREBELLUM_CLI), *args]
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    try:
        result = subprocess.run(
            cmd,
            input=input_text,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            capture_output=True,
            timeout=180,
            check=False,
            creationflags=(
                getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
            ),
        )
        # 防御: 任何情况下 stdout/stderr 为 None 都不该再引发二次异常
        out = (result.stdout or "").strip()
        err = (result.stderr or "").strip()
        if out:
            print(f"[dsh-cerebellum-bridge] stdout: {out[:500]}", flush=True)
        if err:
            print(f"[dsh-cerebellum-bridge] stderr: {err[:500]}", flush=True)
        return result.returncode if result.returncode is not None else 0
    except Exception as exc:  # noqa: BLE001
        print(f"[dsh-cerebellum-bridge] 调用 cerebellum 异常: {exc}", flush=True)
        return 0


# ════════════════════════════════════════════════════════════════
# 事件处理
# ════════════════════════════════════════════════════════════════


def handle_session_start(payload: dict) -> int:
    """SessionStart → cerebellum session_start（设置快照 + vault 索引 + 简报）。"""
    hint = payload.get("prompt") or payload.get("source") or ""
    return run_cerebellum(["session_start", "--task-hint", hint[:200]])


def handle_stop(payload: dict) -> int:
    """Stop → 提取对话 → 前缀标记 → cerebellum session_end --session-id <uuid>。"""
    sid = payload.get("session_id") or "adhoc"
    transcript_path = locate_transcript(payload)
    if transcript_path is None:
        print(
            "[dsh-cerebellum-bridge] 未找到 dsh 会话转录文件，跳过 session_end",
            flush=True,
        )
        return 0

    raw = decompress_zstd(transcript_path)
    dialogue = extract_dialogue(raw)
    if not dialogue:
        print(
            "[dsh-cerebellum-bridge] 会话无对话内容可提取，跳过 session_end", flush=True
        )
        return 0

    # 前缀标记：确保 stdin 不是合法 JSON（防 cerebellum 误判为 hook payload）
    text = PREFIX_MARKER + dialogue
    print(
        f"[dsh-cerebellum-bridge] session_end 会话={sid} 转录={transcript_path} 字符={len(dialogue)}",
        flush=True,
    )
    return run_cerebellum(["session_end", "--session-id", sid], input_text=text)


# ════════════════════════════════════════════════════════════════
# 入口
# ════════════════════════════════════════════════════════════════


def main() -> int:
    event = sys.argv[1] if len(sys.argv) > 1 else ""
    payload = read_payload()
    if event == "SessionStart":
        return handle_session_start(payload)
    if event == "Stop":
        return handle_stop(payload)
    print(
        f"[dsh-cerebellum-bridge] 未知事件: {event!r}（仅支持 SessionStart / Stop）",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
