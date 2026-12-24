"""Windows sandbox-user launcher (real filesystem write fence).

Invoked as a subprocess wrapper (same contract as the Job Object launcher):

    python core/harness/windows_sandbox_user.py -- <inner argv...>

It runs the inner argv as a dedicated local user through
``CreateProcessWithLogonW``. That user's NTFS grants cover the workspace and
the sandbox profile only, so a write anywhere else fails with access denied —
an OS fence, not a policy hint. The token is an ordinary user token, so pipes,
PowerShell, node, git and every other tool behave normally; this is the
difference from the AppContainer approach, whose lowbox token broke them.

Output path: the relay (:mod:`core.harness.sandbox_user_relay`) runs as the
sandbox user and writes the command's merged stdout/stderr to a file in the
shared IO directory. This wrapper tails that file to its own stdout, so no
handle has to cross the logon boundary. The IO directory is granted to the
invoking user (write specs, read output) and the sandbox user (write output)
at setup time; both the spec and the output are removed afterwards.

Fail-closed: every precondition (setup state, credential, account, launch)
turns into a non-zero exit with a ``deepcode-sandbox-user:`` diagnostic. It
never retries the command unconfined — a sandbox that silently degrades to
no sandbox is the failure this backend exists to prevent.

Timeouts and cancellation are handled by the caller killing this wrapper; the
KILL_ON_JOB_CLOSE Job Object then takes the relay and every descendant with
it. The credential never leaves this process: the relay receives only argv,
cwd and environment.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

_LAUNCHER_DIR = os.path.dirname(os.path.abspath(__file__))
if __package__ in (None, "") and _LAUNCHER_DIR not in sys.path:
    sys.path.insert(0, _LAUNCHER_DIR)

try:
    from .sandbox_user import (
        READ_ONLY_INTEGRITY_SID,
        build_env,
        default_profile_path,
        encode_environment_block,
        extend_path_with_interpreter,
        io_dir,
        job_limit_settings,
        read_credential,
        read_state,
        restricted_token_sids,
        spec_paths,
        valid_sid,
    )
except ImportError:  # script execution: launcher directory is on sys.path
    from sandbox_user import (
        READ_ONLY_INTEGRITY_SID,
        build_env,
        default_profile_path,
        encode_environment_block,
        extend_path_with_interpreter,
        io_dir,
        job_limit_settings,
        read_credential,
        read_state,
        restricted_token_sids,
        spec_paths,
        valid_sid,
    )

# ── Win32 constants ─────────────────────────────────────────────────────
_CREATE_SUSPENDED = 0x00000004
_CREATE_UNICODE_ENVIRONMENT = 0x00000400
_CREATE_NO_WINDOW = 0x08000000
_LOGON_WITH_PROFILE = 0x00000001
_JOB_OBJECT_LIMIT_JOB_TIME = 0x00000004
_JOB_OBJECT_LIMIT_ACTIVE_PROCESS = 0x00000008
_JOB_OBJECT_LIMIT_JOB_MEMORY = 0x00000200
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JobObjectExtendedLimitInformation = 9
_WAIT_TIMEOUT = 0x00000102
_WAIT_OBJECT_0 = 0x00000000
_INFINITE = 0xFFFFFFFF


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wt.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wt.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wt.DWORD),
        ("SchedulingClass", wt.DWORD),
    ]


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def job_object_limits(settings: dict[str, int] | None = None) -> dict[str, int]:
    """Map ``job_limit_settings`` into Job Object flags/values.

    Values are in Win32 units: CPU seconds become 100ns 64-bit ticks, memory
    MB becomes bytes. Zero disables an individual limit.
    """

    values = dict(settings or job_limit_settings())
    processes = max(0, int(values.get("processes", 0) or 0))
    memory_mb = max(0, int(values.get("memory_mb", 0) or 0))
    cpu_seconds = max(0, int(values.get("cpu_seconds", 0) or 0))
    flags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if processes:
        flags |= _JOB_OBJECT_LIMIT_ACTIVE_PROCESS
    if memory_mb:
        flags |= _JOB_OBJECT_LIMIT_JOB_MEMORY
    if cpu_seconds:
        flags |= _JOB_OBJECT_LIMIT_JOB_TIME
    return {
        "flags": flags,
        "active_process_limit": processes,
        "job_memory_limit": memory_mb * 1024 * 1024,
        "per_job_user_time_limit": cpu_seconds * 10_000_000,
    }


def apply_job_limits(
    limits: "_JOBOBJECT_EXTENDED_LIMIT_INFORMATION",
    settings: dict[str, int] | None = None,
) -> None:
    values = job_object_limits(settings)
    basic = limits.BasicLimitInformation
    basic.LimitFlags = values["flags"]
    basic.ActiveProcessLimit = values["active_process_limit"]
    basic.PerJobUserTimeLimit = values["per_job_user_time_limit"]
    limits.JobMemoryLimit = values["job_memory_limit"]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", wt.HANDLE),
        ("hThread", wt.HANDLE),
        ("dwProcessId", wt.DWORD),
        ("dwThreadId", wt.DWORD),
    ]


class _STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", wt.DWORD),
        ("lpReserved", wt.LPWSTR),
        ("lpDesktop", wt.LPWSTR),
        ("lpTitle", wt.LPWSTR),
        ("dwX", wt.DWORD),
        ("dwY", wt.DWORD),
        ("dwXSize", wt.DWORD),
        ("dwYSize", wt.DWORD),
        ("dwXCountChars", wt.DWORD),
        ("dwYCountChars", wt.DWORD),
        ("dwFillAttribute", wt.DWORD),
        ("dwFlags", wt.DWORD),
        ("wShowWindow", wt.WORD),
        ("cbReserved2", wt.WORD),
        ("lpReserved2", ctypes.POINTER(ctypes.c_byte)),
        ("hStdInput", wt.HANDLE),
        ("hStdOutput", wt.HANDLE),
        ("hStdError", wt.HANDLE),
    ]


def _fail(message: str, code: int = 126) -> int:
    print(f"deepcode-sandbox-user: {message}", file=sys.stderr, flush=True)
    return code


def _emit(data: bytes) -> None:
    stream = getattr(sys.stdout, "buffer", None)
    if stream is not None:
        stream.write(data)
        stream.flush()
    else:  # extremely defensive: binary stream replaced by a text wrapper
        sys.stdout.write(data.decode("utf-8", errors="replace"))
        sys.stdout.flush()


def _tail(
    output_path: Path,
    *,
    stop=None,
    interval: float = 0.05,
) -> None:
    """Forward bytes appended to ``output_path`` until ``stop()`` is true."""

    stream = None
    try:
        while True:
            try:
                if stream is None and output_path.is_file():
                    stream = output_path.open("rb")
                if stream is not None:
                    chunk = stream.read()
                    if chunk:
                        _emit(chunk)
            except OSError:
                pass
            if stop is not None and stop():
                break
            time.sleep(interval)
        # Final drain after the writer has definitely exited.
        if stream is None and output_path.is_file():
            stream = output_path.open("rb")
        if stream is not None:
            chunk = stream.read()
            if chunk:
                _emit(chunk)
    finally:
        if stream is not None:
            stream.close()


def _launch(
    *,
    username: str,
    password: str,
    command_line: str,
    environment: dict[str, str],
    cwd: str,
) -> tuple[wt.HANDLE, wt.HANDLE] | None:
    """Start ``command_line`` as ``username`` suspended inside a job.

    Returns ``(job, process)`` handles on success. ``None`` after printing a
    diagnostic — the caller must not run anything unconfined.
    """

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    # CreateProcessWithLogonW is exported by advapi32, not kernel32 (Windows
    # only forwards the process APIs from advapi32 on modern builds).
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wt.LPCWSTR]
    kernel32.CreateJobObjectW.restype = wt.HANDLE
    kernel32.SetInformationJobObject.argtypes = [
        wt.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wt.DWORD,
    ]
    kernel32.SetInformationJobObject.restype = wt.BOOL
    kernel32.AssignProcessToJobObject.argtypes = [wt.HANDLE, wt.HANDLE]
    kernel32.AssignProcessToJobObject.restype = wt.BOOL
    kernel32.ResumeThread.argtypes = [wt.HANDLE]
    kernel32.ResumeThread.restype = wt.DWORD
    kernel32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
    kernel32.WaitForSingleObject.restype = wt.DWORD
    kernel32.GetExitCodeProcess.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]
    kernel32.GetExitCodeProcess.restype = wt.BOOL
    kernel32.CloseHandle.argtypes = [wt.HANDLE]
    advapi32.CreateProcessWithLogonW.argtypes = [
        wt.LPCWSTR,
        wt.LPCWSTR,
        wt.LPCWSTR,
        wt.DWORD,
        wt.LPCWSTR,
        wt.LPWSTR,
        wt.DWORD,
        ctypes.c_void_p,
        wt.LPCWSTR,
        ctypes.POINTER(_STARTUPINFOW),
        ctypes.POINTER(_PROCESS_INFORMATION),
    ]
    advapi32.CreateProcessWithLogonW.restype = wt.BOOL

    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        _fail("could not create the job object", 126)
        return None
    try:
        limits = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        apply_job_limits(limits)
        if not kernel32.SetInformationJobObject(
            job,
            _JobObjectExtendedLimitInformation,
            ctypes.byref(limits),
            ctypes.sizeof(limits),
        ):
            raise ctypes.WinError(ctypes.get_last_error())
    except OSError as exc:
        kernel32.CloseHandle(job)
        _fail(f"could not configure the job object: {exc}", 126)
        return None

    environment_block = encode_environment_block(environment)
    environment_buffer = ctypes.create_string_buffer(environment_block)
    startup = _STARTUPINFOW()
    startup.cb = ctypes.sizeof(_STARTUPINFOW)
    process_info = _PROCESS_INFORMATION()
    command_buffer = ctypes.create_unicode_buffer(command_line)

    ok = advapi32.CreateProcessWithLogonW(
        username,
        ".",  # a local account on this machine
        password,
        _LOGON_WITH_PROFILE,
        None,
        command_buffer,
        _CREATE_SUSPENDED | _CREATE_UNICODE_ENVIRONMENT | _CREATE_NO_WINDOW,
        ctypes.cast(environment_buffer, ctypes.c_void_p),
        cwd,
        ctypes.byref(startup),
        ctypes.byref(process_info),
    )
    if not ok:
        error = ctypes.get_last_error()
        kernel32.CloseHandle(job)
        hint = {
            1326: "check that the stored credential matches the sandbox account "
            "(re-run `deepcode sandbox-user setup` while elevated)",
            1058: "the Secondary Logon service is disabled; enable it",
            1314: "the account lacks the 'Log on as a batch job' or 'Log on "
            "locally' right",
            5: "access denied: the workspace or IO directory is not granted to "
            "the sandbox user (re-run setup)",
        }.get(error, "run `deepcode sandbox-user status` for the setup state")
        _fail(f"CreateProcessWithLogonW failed ({error}): {hint}", 126)
        return None

    assigned = kernel32.AssignProcessToJobObject(job, process_info.hProcess)
    if not assigned:
        # The process is still CREATE_SUSPENDED: kill it before it ever runs
        # a single instruction, so a command that cannot be placed in the job
        # never executes outside the lifetime/termination guarantee.
        kernel32.TerminateProcess.argtypes = [wt.HANDLE, wt.UINT]
        kernel32.TerminateProcess(process_info.hProcess, 1)
        kernel32.CloseHandle(process_info.hThread)
        kernel32.CloseHandle(process_info.hProcess)
        kernel32.CloseHandle(job)
        _fail("could not add the sandbox process to its job object", 126)
        return None
    kernel32.ResumeThread(process_info.hThread)
    kernel32.CloseHandle(process_info.hThread)
    return job, process_info.hProcess


def _build_spec(
    *,
    argv: list[str],
    cwd: str,
    environment: dict[str, str],
    output_path: Path,
    status_path: Path,
    restricted_sids: list[str] | None,
    capability_sid: str | None,
    integrity_sid: str | None = None,
) -> dict:
    """Command spec handed to the sandbox-user relay."""

    spec: dict = {
        "argv": argv,
        "cwd": cwd,
        "env": environment,
        "out": str(output_path),
        "status": str(status_path),
    }
    if restricted_sids:
        # The relay mints a WRITE_RESTRICTED token carrying these capability
        # SIDs and spawns the real command under it (Codex-style per-run write
        # capability); a state without capability SIDs keeps the legacy
        # normal-token workspace fence.
        spec["restricted_sids"] = restricted_sids
        if capability_sid:
            # Grant this shared capability SID in the restricted token's
            # default DACL. Cygwin/MSYS (Git Bash) creates named shared-memory
            # mappings at startup with a DACL inherited from the token default
            # DACL. Each command gets a fresh logon session and logon SID, so
            # without the stable profile capability SID a later bash cannot
            # open an earlier command's mapping. (The signal pipe is separate:
            # Cygwin names the account SID explicitly, so read-only restricted
            # SIDs keep the account SID; the workspace write fence then comes
            # from the Low mandatory integrity level below, not from removing
            # the account's DACL grant.)
            spec["capability_sid"] = capability_sid
        if integrity_sid:
            spec["integrity_sid"] = integrity_sid
    return spec


def main() -> int:
    if os.name != "nt":
        return _fail("only runs on Windows", 2)
    argv = sys.argv[1:]
    if argv and argv[0] == "--":
        argv = argv[1:]
    if not argv:
        return _fail("usage: windows_sandbox_user.py -- <cmd> [args...]", 2)

    state = read_state()
    if not state or state.get("ready") is not True:
        return _fail(
            "the sandbox user is not set up (or failed its smoke test); run "
            "`deepcode sandbox-user setup` from an elevated terminal, then "
            "restart the service",
            126,
        )
    raw_mode = (
        os.environ.get("DEEPCODE_SANDBOX_MODE", "workspace-write").strip().lower()
    )
    read_only_mode = raw_mode in {"readonly", "read-only", "read_only"}
    restricted_sids = restricted_token_sids(state, read_only=read_only_mode)
    if read_only_mode and restricted_sids is None:
        return _fail(
            "read-only mode needs the profile capability SID and Low-integrity "
            "profile installed by a newer setup; re-run `deepcode sandbox-user "
            "setup` from an elevated terminal",
            126,
        )
    credential = read_credential()
    if credential is None:
        return _fail(
            "the stored sandbox credential cannot be read by this Windows "
            "account; re-run `deepcode sandbox-user setup` as this user",
            126,
        )
    username = credential["username"]
    if state.get("username") and state["username"] != username:
        return _fail(
            "the setup state and the stored credential name different accounts; "
            "re-run `deepcode sandbox-user setup`",
            126,
        )

    profile = state.get("profile") or str(default_profile_path(username))
    shared = Path(state.get("io_dir") or io_dir())
    try:
        shared.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return _fail(f"the sandbox IO directory is unusable ({exc})", 126)

    run_id = f"{os.getpid()}-{uuid.uuid4().hex}"
    spec_path, output_path, status_path = spec_paths(run_id, shared)
    environment = build_env(profile, username=username, host_env=dict(os.environ))
    environment["PATH"] = extend_path_with_interpreter(
        environment.get("PATH", ""), argv[0]
    )
    profile_cap = str(state.get("profile_capability_sid") or "")
    spec = _build_spec(
        argv=argv,
        cwd=os.getcwd(),
        environment=environment,
        output_path=output_path,
        status_path=status_path,
        restricted_sids=restricted_sids,
        capability_sid=profile_cap if valid_sid(profile_cap) else None,
        integrity_sid=READ_ONLY_INTEGRITY_SID if read_only_mode else None,
    )
    # The relay runs as the sandbox user, so it cannot use the harness's venv
    # Python (that runtime lives under the invoking user's profile). Setup
    # copies a minimal stdlib runtime to ProgramData and records it here.
    relay_python = state.get("relay_python")
    if not relay_python or not os.path.isfile(relay_python):
        return _fail(
            "the sandbox relay runtime is missing; re-run "
            "`deepcode sandbox-user setup`",
            126,
        )
    relay = os.path.join(_LAUNCHER_DIR, "sandbox_user_relay.py")
    try:
        spec_path.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
    except OSError as exc:
        return _fail(f"could not write the command spec ({exc})", 126)

    command_line = subprocess.list2cmdline([relay_python, relay, str(spec_path)])
    launched = _launch(
        username=username,
        password=credential["password"],
        command_line=command_line,
        environment=environment,
        cwd=os.getcwd(),
    )
    if launched is None:
        _cleanup(spec_path, output_path, status_path)
        return 126
    job, process = launched

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
    kernel32.WaitForSingleObject.restype = wt.DWORD
    kernel32.GetExitCodeProcess.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]
    kernel32.CloseHandle.argtypes = [wt.HANDLE]
    exit_code = 126
    try:
        _tail(
            output_path,
            stop=lambda: kernel32.WaitForSingleObject(process, 0) != _WAIT_TIMEOUT,
        )
        kernel32.WaitForSingleObject(process, _INFINITE)
        code = wt.DWORD()
        kernel32.GetExitCodeProcess(process, ctypes.byref(code))
        exit_code = int(code.value)
        payload = _read_status(status_path)
        if payload is None:
            _emit(
                b"\ndeepcode-sandbox-user: the relay wrote no status file "
                b"(it may have been killed); reporting its exit code\n"
            )
        else:
            exit_code = int(payload.get("exit", exit_code))
            if payload.get("error"):
                _emit(
                    f"\ndeepcode-sandbox-user: relay error: {payload['error']}\n".encode(
                        "utf-8", errors="replace"
                    )
                )
    finally:
        kernel32.CloseHandle(process)
        kernel32.CloseHandle(job)
        _cleanup(spec_path, output_path, status_path)
    return exit_code


def _read_status(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _cleanup(*paths: Path) -> None:
    for path in paths:
        try:
            path.unlink()
        except OSError:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
