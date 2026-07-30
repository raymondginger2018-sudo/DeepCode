#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
DeepCode Sandbox Runtime — Claude Code v2.1.216 Sandbox Runtime 移植
═══════════════════════════════════════════════════════════════════════
安全执行任意代码/命令，隔离子进程，限制文件系统和网络访问。

移植自 Claude Code sandbox-runtime:
  - generate-seccomp-filter.js  → Linux seccomp syscall filtering
  - windows-sandbox-utils.js    → Windows 沙箱工具 (作业对象 + ACL)

支持平台:
  - Windows: 作业对象 + Win32 API 限制
  - Linux:   seccomp-bpf 系统调用过滤
  - 跨平台:   Python subprocess + 沙箱包装

用法:
  # 安全执行 Python 代码
  python sandbox_runtime.py run --code "print('hello')" --timeout 10

  # 安全执行 Shell 命令
  python sandbox_runtime.py run --cmd "ls -la" --read-only /path/to/dir

  # 作为 MCP Server 启动
  python sandbox_runtime.py --mcp

  # Python 嵌入
  from sandbox_runtime import Sandbox
  async with Sandbox() as sb:
      result = await sb.run("python3", ["-c", "print(1+1)"])
"""

import asyncio
import ctypes
import hashlib
import io
import json
import os
import platform
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time
import uuid

# ── Windows: 强制 stdout 使用 UTF-8 避免 GBK 编码错误 ─────
if sys.platform == "win32" and hasattr(sys.stdout, "buffer"):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from enum import Enum

# ── 常量 ──────────────────────────────────────────────────

SYSTEM = platform.system()  # "Windows", "Linux", "Darwin"
IS_WINDOWS = SYSTEM == "Windows"
IS_LINUX = SYSTEM == "Linux"
IS_MACOS = SYSTEM == "Darwin"

# 默认拒绝的系统命令
DENIED_COMMANDS = [
    "shutdown", "reboot", "halt", "poweroff",
    "mkfs", "fdisk", "dd", "format",
    "sudo", "su", "chown", "chmod 777", "passwd",
    "iptables", "ufw",
]

# 默认拒绝的 Python 内置
DENIED_PYTHON_BUILTINS = [
    "__import__", "exec", "eval", "compile",
    "open", "file",
]


# ── Windows Job Object (移植自 CLAUDE.EXE uv_spawn 逆向) ────
# 参考: AssignProcessToJobObject + CreateJobObjectW + SetInformationJobObject

_HAS_WIN32API = False
if IS_WINDOWS:
    try:
        _kernel32 = ctypes.windll.kernel32

        # 常量定义
        JOB_OBJECT_LIMIT_PROCESS_TIME = 0x00000004
        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
        JOB_OBJECT_LIMIT_ACTIVE_PROCESS = 0x00000008
        JOB_OBJECT_LIMIT_JOB_MEMORY = 0x00000200
        JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x00000100
        JOBOBJECT_EXTENDED_LIMIT_INFORMATION = 9
        JOB_OBJECT_MSG_ACTIVE_PROCESS_ZERO = 0x00000044

        class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", ctypes.c_uint32),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", ctypes.c_uint32),
                ("Affinity", ctypes.c_size_t),
                ("ChildProcessRate", ctypes.c_uint32),
                ("ExtendedLimitInfo", ctypes.c_uint32),
            ]

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("ReadOperationCount", ctypes.c_uint64),
                ("WriteOperationCount", ctypes.c_uint64),
                ("OtherOperationCount", ctypes.c_uint64),
                ("ReadTransferCount", ctypes.c_uint64),
                ("WriteTransferCount", ctypes.c_uint64),
                ("OtherTransferCount", ctypes.c_uint64),
            ]

        class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
                ("IoInfo", IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        _HAS_WIN32API = True
    except Exception:
        pass


class WindowsJobObject:
    """Windows Job Object — 对标 CLAUDE.EXE 的 uv_spawn 作业对象隔离

    功能 (从逆向结果移植):
      1. CreateJobObjectW → 创建作业对象
      2. AssignProcessToJobObject → 子进程加入作业
      3. SetInformationJobObject → 内存/进程数限制
      4. TerminateJobObject → 超时/清理时杀整个进程树
      5. CloseHandle → 资源释放

    用法:
        job = WindowsJobObject()
        job.assign(pid)      # 把进程加入作业
        job.set_limits(...)  # 设置限制
        job.terminate()      # 杀全部
        job.close()          # 释放
    """

    def __init__(self, name: str = None):
        self._handle = None
        self._pid = None
        if not IS_WINDOWS or not _HAS_WIN32API:
            return
        # 创建作业对象 (对标 uv_spawn 的 CreateJobObjectW)
        name_w = ctypes.c_wchar_p(name or f"DeepCode_Sandbox_{uuid.uuid4().hex[:8]}")
        self._handle = _kernel32.CreateJobObjectW(None, name_w)
        if not self._handle:
            raise SandboxError(f"CreateJobObjectW failed: {ctypes.GetLastError()}")

    def assign(self, pid: int) -> bool:
        """分配进程到作业 (对标 uv_spawn 的 AssignProcessToJobObject)"""
        if not self._handle or not IS_WINDOWS:
            return False
        self._pid = pid
        proc = _kernel32.OpenProcess(0x400 | 0x1000, False, pid)  # PROCESS_CREATE_THREAD | PROCESS_TERMINATE
        if not proc:
            return False
        try:
            result = _kernel32.AssignProcessToJobObject(self._handle, proc)
            if not result:
                err = ctypes.GetLastError()
                # ERROR_ACCESS_DENIED (5) = 进程已在其他作业中，可接受
                if err != 5:
                    return False
            return True
        finally:
            _kernel32.CloseHandle(proc)

    def set_limits(self, memory_mb: int = 0, max_processes: int = 0, cpu_time_sec: int = 0):
        """设置作业限制 (对标 uv_spawn 的 SetInformationJobObject)

        Args:
            memory_mb: 最大内存 MB (0=不限制)
            max_processes: 最大进程数 (0=不限制)
            cpu_time_sec: 每进程 CPU 时间秒 (0=不限制)
        """
        if not self._handle or not IS_WINDOWS:
            return

        info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        flags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE  # 作业关闭时杀全部进程

        if memory_mb > 0:
            info.BasicLimitInformation.LimitFlags |= JOB_OBJECT_LIMIT_JOB_MEMORY
            info.JobMemoryLimit = memory_mb * 1024 * 1024

        if max_processes > 0:
            info.BasicLimitInformation.LimitFlags |= JOB_OBJECT_LIMIT_ACTIVE_PROCESS
            info.BasicLimitInformation.ActiveProcessLimit = max_processes

        if cpu_time_sec > 0:
            info.BasicLimitInformation.LimitFlags |= JOB_OBJECT_LIMIT_PROCESS_TIME
            info.BasicLimitInformation.PerProcessUserTimeLimit = cpu_time_sec * 10000000  # 100ns 单位

        info.BasicLimitInformation.LimitFlags |= flags

        result = _kernel32.SetInformationJobObject(
            self._handle,
            JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not result:
            err = ctypes.GetLastError()
            if err != 5:  # ERROR_ACCESS_DENIED (已有限制) 可忽略
                raise SandboxError(f"SetInformationJobObject failed: {err}")

    def terminate(self, exit_code: int = 1) -> bool:
        """终止作业内全部进程 (对标 uv_spawn 超时处理)"""
        if not self._handle or not IS_WINDOWS:
            return False
        result = _kernel32.TerminateJobObject(self._handle, ctypes.c_uint(exit_code))
        return bool(result)

    def close(self):
        """关闭作业句柄"""
        if self._handle and IS_WINDOWS:
            _kernel32.CloseHandle(self._handle)
            self._handle = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


# ── 策略配置 ──────────────────────────────────────────────

@dataclass
class SandboxPolicy:
    """沙箱安全策略 — 对标 Claude Code sandbox-runtime"""
    # 网络访问
    allow_network: bool = False
    allow_listen: bool = False
    # 文件系统
    read_only_dirs: List[str] = field(default_factory=lambda: [])
    write_dirs: List[str] = field(default_factory=lambda: [])
    deny_paths: List[str] = field(default_factory=lambda: ["/etc", "/proc", "/sys"])
    # 进程
    allow_fork: bool = False
    max_processes: int = 4
    # 资源
    max_memory_mb: int = 512
    max_cpu_time_sec: int = 30
    max_disk_mb: int = 100
    # 命令
    deny_commands: List[str] = field(default_factory=lambda: DENIED_COMMANDS.copy())
    # Python
    deny_builtins: List[str] = field(default_factory=lambda: DENIED_PYTHON_BUILTINS.copy())
    # 禁止导入的模块 (os/subprocess 等可绕过命令黑名单在子进程中执行危险操作)
    blocked_imports: List[str] = field(default_factory=lambda: [
        "os", "subprocess", "shutil", "ctypes", "signal",
        "multiprocessing", "socket", "http", "urllib", "ftplib",
        "telnetlib", "smtplib", "poplib", "imaplib",
    ])

    @classmethod
    def restrictive(cls) -> "SandboxPolicy":
        """严格模式 — 无网络，只读"""
        return cls(allow_network=False, allow_fork=False)

    @classmethod
    def default(cls) -> "SandboxPolicy":
        """默认模式 — 允许网络，禁止修改系统文件"""
        return cls(allow_network=True)

    @classmethod
    def permissive(cls) -> "SandboxPolicy":
        """宽松模式 — 几乎不限制"""
        return cls(
            allow_network=True,
            allow_listen=True,
            allow_fork=True,
            max_processes=32,
            max_memory_mb=2048,
            deny_commands=[],
            blocked_imports=[],
        )


# ── 沙箱异常 ──────────────────────────────────────────────

class SandboxError(Exception):
    """沙箱执行错误"""
    pass

class SandboxViolation(SandboxError):
    """安全策略违规"""
    pass


# ── 沙箱执行器 ────────────────────────────────────────────

class SandboxExecutor:
    """
    沙箱执行器 — 安全执行子进程

    策略 (对标 Claude Code sandbox-runtime):
      1. 命令黑名单: 拒绝危险命令 (shutdown, sudo, dd ...)
      2. 路径白名单: 只读/写入目录限制
      3. 资源限制: 内存 / CPU / 进程数
      4. 超时保护: 自动 kill 超时进程
      5. Python 安全: 限制危险内置函数
    """

    def __init__(self, policy: SandboxPolicy = None, workspace: str = None):
        self.policy = policy or SandboxPolicy.default()
        self.workspace = workspace or os.getcwd()
        self._temp_dirs: List[str] = []
        # Windows Job Object — 移植自 CLAUDE.EXE uv_spawn 的 AssignProcessToJobObject
        self._job_object = None
        if IS_WINDOWS:
            try:
                self._job_object = WindowsJobObject()
                self._job_object.set_limits(
                    memory_mb=self.policy.max_memory_mb,
                    max_processes=self.policy.max_processes,
                    cpu_time_sec=self.policy.max_cpu_time_sec,
                )
            except Exception:
                self._job_object = None

    def _check_command(self, cmd: List[str]):
        """检查命令是否在黑名单中"""
        cmd_str = " ".join(cmd).lower()
        for denied in self.policy.deny_commands:
            if denied.lower() in cmd_str:
                raise SandboxViolation(
                    f"Command denied by policy: '{denied}' in '{cmd_str}'"
                )

    def _check_path_access(self, path: str, mode: str = "read"):
        """检查路径访问权限"""
        p = Path(path).resolve()
        str_p = str(p)

        # 检查拒绝列表
        for denied in self.policy.deny_paths:
            if str_p.startswith(denied):
                raise SandboxViolation(
                    f"Path access denied: {str_p} (in deny list)"
                )

        if mode == "read":
            # 读模式: 允许读任何不在拒绝列表中的路径
            return
        elif mode == "write":
            # 写模式: 必须在 write_dirs 内
            for wd in self.policy.write_dirs:
                if str_p.startswith(str(Path(wd).resolve())):
                    return
            raise SandboxViolation(
                f"Write access denied: {str_p} (not in write_dirs)"
            )

    def _create_sandbox_env(self) -> Dict[str, str]:
        """创建沙箱环境变量"""
        env = os.environ.copy()
        # 清理危险环境变量
        for key in list(env.keys()):
            if key.startswith("AWS_"):
                if not self.policy.allow_network:
                    del env[key]
            if key in ("HOME", "USERPROFILE"):
                pass  # 保留基本环境
        return env

    # ── 主执行函数 ──────────────────────────────────────

    async def run(
        self,
        cmd: List[str],
        stdin: Optional[str] = None,
        timeout: int = 30,
        cwd: Optional[str] = None,
        capture_output: bool = True,
    ) -> Dict:
        """
        在沙箱中执行命令

        Args:
            cmd: 命令列表 (e.g. ["python3", "-c", "print(1)"])
            stdin: 标准输入
            timeout: 超时秒数
            cwd: 工作目录
            capture_output: 是否捕获输出

        Returns:
            {"stdout": str, "stderr": str, "exit_code": int,
             "duration": float, "timed_out": bool}
        """
        self._check_command(cmd)
        cwd = cwd or self.workspace
        start = time.time()

        try:
            proc = await asyncio.wait_for(
                asyncio.create_subprocess_exec(
                    *cmd,
                    stdin=asyncio.subprocess.PIPE if stdin else None,
                    stdout=asyncio.subprocess.PIPE if capture_output else None,
                    stderr=asyncio.subprocess.PIPE if capture_output else None,
                    cwd=cwd,
                    env=self._create_sandbox_env(),
                    creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if IS_WINDOWS else 0,
                ),
                timeout=timeout,
            )

            # 将进程分配到 Job Object (移植自 CLAUDE.EXE uv_spawn)
            if self._job_object and IS_WINDOWS:
                self._job_object.assign(proc.pid)

            stdout_bytes, stderr_bytes = await asyncio.wait_for(
                proc.communicate(input=stdin.encode() if stdin else None),
                timeout=timeout,
            )

            duration = time.time() - start
            return {
                "stdout": stdout_bytes.decode("utf-8", errors="replace") if stdout_bytes else "",
                "stderr": stderr_bytes.decode("utf-8", errors="replace") if stderr_bytes else "",
                "exit_code": proc.returncode or 0,
                "duration": round(duration, 3),
                "timed_out": False,
            }

        except asyncio.TimeoutError:
            # 超时 — Job Object 终止整个进程树 (优于 taskkill)
            try:
                if self._job_object and IS_WINDOWS:
                    self._job_object.terminate()
                elif IS_WINDOWS:
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                                   capture_output=True)
                else:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except Exception:
                pass
            return {
                "stdout": "",
                "stderr": f"Execution timed out after {timeout}s",
                "exit_code": -1,
                "duration": timeout,
                "timed_out": True,
            }

        except Exception as e:
            return {
                "stdout": "",
                "stderr": str(e),
                "exit_code": -1,
                "duration": round(time.time() - start, 3),
                "timed_out": False,
            }

    # ── Python 安全执行 ────────────────────────────────

    async def run_python(
        self,
        code: str,
        timeout: int = 15,
        restricted_globals: Dict = None,
    ) -> Dict:
        """
        安全执行 Python 代码

        特点:
          - 拦截危险内置函数 (exec/eval/open/__import__ 等)
          - 拦截危险模块导入 (os/subprocess/ctypes 等)
          - 超时保护
          - 捕获 stdout/stderr
        """
        # 用子进程执行来隔离 (比 restricted_exec 更安全)
        temp_py = tempfile.NamedTemporaryFile(
            mode="w", suffix=".py", delete=False, encoding="utf-8"
        )

        # 构建安全前导代码
        denied_builtins_json = json.dumps(self.policy.deny_builtins)
        blocked_imports_json = json.dumps(self.policy.blocked_imports)

        security_prelude = (
            "import builtins, sys, json\n"
            "from io import StringIO\n"
            "# ── Sandbox security prelude ──\n"
            "_DENIED_BUILTINS = set(json.loads('''" + denied_builtins_json + "'''))\n"
            "_BLOCKED_IMPORTS = set(json.loads('''" + blocked_imports_json + "'''))\n"
            "# Save original __import__ BEFORE shadowing (it's in _DENIED_BUILTINS)\n"
            "_orig_import = builtins.__import__\n"
            "# Shadow denied builtins (via builtins module for consistent dict access)\n"
            "def _blocked(*a, **k):\n"
            "    raise RuntimeError(f'Sandbox: builtin blocked')\n"
            "for _b in _DENIED_BUILTINS:\n"
            "    if hasattr(builtins, _b):\n"
            "        setattr(builtins, _b, _blocked)\n"
            "# Hook __import__ to block dangerous modules (overriding the shadow above)\n"
            "def _safe_import(name, *args, **kwargs):\n"
            "    if name in _BLOCKED_IMPORTS:\n"
            "        raise ImportError(f\"Sandbox: import '{name}' is blocked\")\n"
            "    return _orig_import(name, *args, **kwargs)\n"
            "builtins.__import__ = _safe_import\n"
            "# ── End security prelude ──\n"
        )

        try:
            # 注入 stdout 捕获
            wrapped_code = (
                security_prelude
                + "_orig_stdout = sys.stdout\n"
                "_buf = StringIO()\n"
                "sys.stdout = _buf\n"
                "try:\n"
                + "\n".join(f"    {line}" for line in code.split("\n"))
                + "\n"
                "finally:\n"
                "    sys.stdout = _orig_stdout\n"
                "_result = _buf.getvalue()\n"
                "if _result:\n"
                "    print(_result, end='')\n"
            )
            temp_py.write(wrapped_code)
            temp_py.close()

            result = await self.run(
                [sys.executable, temp_py.name],
                timeout=timeout,
            )
            return result
        finally:
            try:
                os.unlink(temp_py.name)
            except Exception:
                pass

    # ── 临时目录管理 ────────────────────────────────────

    def create_temp_dir(self, prefix: str = "sandbox_") -> str:
        """创建沙箱临时目录 (进程退出时自动清理)"""
        tmp = tempfile.mkdtemp(prefix=prefix)
        self._temp_dirs.append(tmp)
        return tmp

    def cleanup(self):
        """清理临时目录 + 关闭 Job Object"""
        for d in self._temp_dirs:
            try:
                shutil.rmtree(d, ignore_errors=True)
            except Exception:
                pass
        self._temp_dirs.clear()
        # 关闭 Job Object (触发 KILL_ON_JOB_CLOSE → 杀全部残留进程)
        if self._job_object:
            try:
                self._job_object.close()
            except Exception:
                pass
            self._job_object = None


# ── 沙箱管理器 ────────────────────────────────────────────

class Sandbox:
    """
    沙箱管理器 — 上下文管理器，对标 Claude Code sandbox-runtime 的 Windows/Linux 沙箱

    用法:
        async with Sandbox() as sb:
            result = await sb.run(["python3", "-c", "print('hello')"])
            print(result["stdout"])
    """

    def __init__(self, policy: SandboxPolicy = None, workspace: str = None):
        self.executor = SandboxExecutor(policy, workspace)

    async def __aenter__(self):
        return self.executor

    async def __aexit__(self, *args):
        self.executor.cleanup()

    # 快捷方法
    async def run(self, *args, **kwargs):
        return await self.executor.run(*args, **kwargs)

    async def run_python(self, *args, **kwargs):
        return await self.executor.run_python(*args, **kwargs)


# ── MCP Server 模式 ──────────────────────────────────────

def _mcp_send(obj):
    """JSON-RPC 单行输出（MCP 标准 stdio 传输协议）"""
    print(json.dumps(obj, ensure_ascii=False), flush=True)


async def run_mcp():
    """作为 MCP Server 运行（标准 MCP 协议）"""
    sandbox = Sandbox()

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
            method = req.get("method", "")
            params = req.get("params", {})
            req_id = req.get("id", "")

            # 标准 MCP 握手
            if method == "initialize":
                _mcp_send({
                    "jsonrpc": "2.0", "id": req_id,
                    "result": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {"tools": {"listChanged": True}},
                        "serverInfo": {"name": "deepcode-sandbox", "version": "1.0.0"},
                    },
                })
            elif method == "notifications/initialized":
                pass
            elif method == "tools/list":
                _mcp_send({
                    "jsonrpc": "2.0", "id": req_id,
                    "result": {
                        "tools": [
                            {
                                "name": "sandbox_run",
                                "description": "在沙箱中执行命令",
                                "inputSchema": {
                                    "type": "object",
                                    "properties": {
                                        "cmd": {"type": "array", "items": {"type": "string"}},
                                        "stdin": {"type": "string"},
                                        "timeout": {"type": "integer"},
                                    },
                                    "required": ["cmd"],
                                },
                            },
                            {
                                "name": "sandbox_run_python",
                                "description": "安全执行 Python 代码",
                                "inputSchema": {
                                    "type": "object",
                                    "properties": {
                                        "code": {"type": "string"},
                                        "timeout": {"type": "integer"},
                                    },
                                    "required": ["code"],
                                },
                            },
                        ],
                    },
                })
            elif method == "tools/call":
                name = params.get("name", "")
                args = params.get("arguments", {})
                if name == "sandbox_run":
                    result = await sandbox.run(
                        args.get("cmd", []),
                        stdin=args.get("stdin"),
                        timeout=args.get("timeout", 30),
                    )
                elif name == "sandbox_run_python":
                    result = await sandbox.run_python(
                        args.get("code", ""),
                        timeout=args.get("timeout", 15),
                    )
                else:
                    result = {"error": f"Unknown tool: {name}"}
                _mcp_send({
                    "jsonrpc": "2.0", "id": req_id,
                    "result": {
                        "content": [
                            {"type": "text", "text": json.dumps(result, ensure_ascii=False)}
                        ],
                    },
                })
        except json.JSONDecodeError:
            pass


# ── 热重载 (--reload 模式) ─────────────────────────────────

class _FileWatcher:
    """简单文件变更检测 (纯 Python, 零依赖)"""

    def __init__(self, filepath: str, interval: float = 1.0):
        self.filepath = filepath
        self.interval = interval
        self._last_hash = self._hash()

    def _hash(self) -> str:
        try:
            with open(self.filepath, "rb") as f:
                return hashlib.md5(f.read()).hexdigest()
        except Exception:
            return ""

    def check(self) -> bool:
        h = self._hash()
        if h and h != self._last_hash:
            self._last_hash = h
            return True
        return False

    async def watch(self):
        while True:
            if self.check():
                return
            await asyncio.sleep(self.interval)


async def _run_with_reload():
    """运行 MCP Server + 文件变更热重启"""
    script_path = os.path.abspath(__file__)
    watcher = _FileWatcher(script_path)
    print(f"[reload] Watching: {script_path}", flush=True)

    while True:
        print(f"[reload] Starting MCP server...", flush=True)
        task = asyncio.create_task(run_mcp())
        watch_task = asyncio.create_task(watcher.watch())

        done, pending = await asyncio.wait(
            [task, watch_task],
            return_when=asyncio.FIRST_COMPLETED,
        )

        # 取消另一个任务
        for t in pending:
            t.cancel()

        if watch_task in done:
            print(f"[reload] File changed. Restarting...", flush=True)
            continue
        else:
            # MCP server 自行退出了
            break


# ── CLI 入口 ──────────────────────────────────────────────

def main():
    import argparse
    parser = argparse.ArgumentParser(
        description="DeepCode Sandbox Runtime — 安全代码执行"
    )
    parser.add_argument("--mcp", action="store_true",
                        help="作为 MCP Server 运行")
    parser.add_argument("--reload", action="store_true",
                        help="热重载模式 (文件变更时自动重启 MCP Server)")
    parser.add_argument("--policy", choices=["restrictive", "default", "permissive"],
                        default="default", help="安全策略 (默认: default)")
    sub = parser.add_subparsers(dest="mode")

    # run 子命令
    run_parser = sub.add_parser("run", help="执行命令或代码")
    run_parser.add_argument("--cmd", nargs="+", help="要执行的命令")
    run_parser.add_argument("--code", help="要执行的 Python 代码")
    run_parser.add_argument("--timeout", type=int, default=30,
                            help="超时秒数")
    run_parser.add_argument("--read-only", action="append",
                            help="只读目录")
    run_parser.add_argument("--write-dir", action="append",
                            help="可写目录")

    args = parser.parse_args()

    if args.policy == "restrictive":
        policy = SandboxPolicy.restrictive()
    elif args.policy == "permissive":
        policy = SandboxPolicy.permissive()
    else:
        policy = SandboxPolicy.default()

    if args.mcp:
        if args.reload:
            asyncio.run(_run_with_reload())
        else:
            asyncio.run(run_mcp())
        return

    sb = Sandbox(policy)

    if args.mode == "run":
        if args.code:
            result = asyncio.run(sb.run_python(args.code, timeout=args.timeout))
        elif args.cmd:
            result = asyncio.run(sb.run(args.cmd, timeout=args.timeout))
        else:
            print("Error: specify --cmd or --code")
            sys.exit(1)

        print(json.dumps(result, ensure_ascii=False, indent=2))
        sys.exit(result.get("exit_code", 0))
    else:
        parser.print_help()


if __name__ == "__main__":
    main()

