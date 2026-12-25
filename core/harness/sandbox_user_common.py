"""Shared constants/types for sandbox_user and its split modules."""

from __future__ import annotations


def _su_attr(name: str):
    """Resolve monkeypatchable helpers through core.harness.sandbox_user."""
    import sys

    mod = sys.modules.get("core.harness.sandbox_user")
    if mod is not None and hasattr(mod, name):
        return getattr(mod, name)
    return globals()[name]


import ctypes
import ctypes.wintypes as wt
import json
import os
import re
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any


FIREWALL_GROUP = "DeepCode Sandbox User"


USER_PATH_ENV = "DEEPCODE_SANDBOX_USER_PATH"


_ERROR_INSUFFICIENT_BUFFER = 122


_KEEP_ENV = (
    "SystemRoot",
    "SystemDrive",
    "windir",
    "ComSpec",
    "PATHEXT",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
    "PROCESSOR_IDENTIFIER",
    "PROCESSOR_LEVEL",
    "PROCESSOR_REVISION",
    "OS",
    "COMPUTERNAME",
    "ProgramData",
    "ProgramFiles",
    "ProgramFiles(x86)",
    "ProgramW6432",
    "CommonProgramFiles",
    "CommonProgramFiles(x86)",
    "CommonProgramW6432",
)


_OI_CI_MODIFY = "(OI)(CI)M"


_PASS_THROUGH_ENV = ("PYTHONDONTWRITEBYTECODE",)


_PROXY_ENV = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "FTP_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
    "ftp_proxy",
)


def _free(pointer: Any) -> None:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    kernel32.LocalFree(pointer)


def _network_mode(state: Mapping[str, Any] | None) -> str:
    raw = str((state or {}).get("network_mode") or "").strip().lower()
    if raw in ("online", "offline"):
        return raw
    return (
        "offline"
        if str((state or {}).get("firewall") or "").strip().lower() == "offline"
        else "online"
    )


def acl_has_deny(text: str, sid: str, username: str) -> bool:
    """Whether an ACL dump has any deny ACE for the sandbox identity."""

    for line in (text or "").lower().splitlines():
        if not line.strip():
            continue
        if not acl_line_matches_principal(line, sid, username):
            continue
        compact = "".join(line.split())
        if "(deny)" in compact or "(拒绝)" in compact:
            return True
    return False


def acl_has_grant(
    text: str, sid: str, username: str, *, require: str = "modify"
) -> bool:
    """Whether an ACL dump has an allow ACE for the sandbox identity."""

    for line in (text or "").lower().splitlines():
        if not line.strip():
            continue
        if not acl_line_matches_principal(line, sid, username):
            continue
        compact = "".join(line.split())
        if "(deny)" in compact or "(拒绝)" in compact:
            continue
        if require == "modify":
            if any(mask in compact for mask in ("(m)", "(f)")):
                return True
        elif any(mask in compact for mask in ("(r)", "(rx)", "(m)", "(f)")):
            return True
    return False


def acl_has_low_integrity(text: str) -> bool:
    """Whether an ACL dump carries a Low mandatory label ACE."""

    lowered = (text or "").lower()
    return (
        "low mandatory level" in lowered
        or "低强制级别" in lowered
        or "低完整性" in lowered
    )


def acl_output(path: str) -> str | None:
    """Raw ``icacls`` text for ``path``, or ``None`` when unavailable."""

    if not _su_attr("is_windows")():
        return None
    try:
        proc = subprocess.run(
            ["icacls", str(path)],
            capture_output=True,
            timeout=30,
            stdin=subprocess.DEVNULL,
            creationflags=(subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    text = ((proc.stdout or b"") + (proc.stderr or b"")).decode(
        "utf-8", errors="replace"
    )
    return text if proc.returncode == 0 else None


def credential_acl_hardened(text: str, sid: str, username: str) -> bool:
    """Whether the credential file ACL excludes broad groups and the sandbox."""

    if not text or not text.strip():
        return False
    if not io_dir_acl_hardened(text):
        return False
    if acl_has_grant(text, sid, username, require="read"):
        return False
    return "codexsandbox" not in text.lower()


def credential_path() -> Path:
    return _local_app_data() / _CREDENTIAL_FILE


def io_dir() -> Path:
    return program_data_dir() / _IO_DIR_NAME


def io_dir_acl_hardened(text: str) -> bool:
    """Whether the ACL dump excludes broad Users/Everyone principals."""

    if not text or not text.strip():
        return False
    for line in text.lower().splitlines():
        entry = line.partition(":")[0].strip()
        if entry.startswith(
            (
                "builtin\\users",
                "nt authority\\authenticated users",
                "everyone",
            )
        ):
            return False
    return True


def is_windows() -> bool:
    return os.name == "nt"


def job_limit_settings(env: Mapping[str, str] | None = None) -> dict[str, int]:
    """Job Object limits for sandboxed commands (0 disables one limit)."""

    source = os.environ if env is None else env
    normalized = {str(key).upper(): str(value) for key, value in source.items()}

    def read(name: str, default: int) -> int:
        raw = normalized.get(name.upper(), "").strip()
        if not raw:
            return default
        try:
            value = int(raw)
        except ValueError:
            return default
        return value if value >= 0 else default

    return {
        "processes": read(JOB_PROCESS_LIMIT_ENV, DEFAULT_JOB_PROCESSES),
        "memory_mb": read(JOB_MEMORY_MB_ENV, DEFAULT_JOB_MEMORY_MB),
        "cpu_seconds": read(JOB_CPU_SECONDS_ENV, DEFAULT_JOB_CPU_SECONDS),
    }


def sandbox_username() -> str:
    return os.environ.get(USERNAME_ENV, "").strip() or DEFAULT_USERNAME


def valid_sid(sid: str) -> bool:
    """A literal Windows SID string (no quotes, whitespace or commands)."""

    return isinstance(sid, str) and bool(_SID_PATTERN.match(sid))


DEFAULT_JOB_CPU_SECONDS = 3600


DEFAULT_JOB_MEMORY_MB = 8192


DEFAULT_JOB_PROCESSES = 128


DEFAULT_USERNAME = "DeepCodeSandbox"


JOB_CPU_SECONDS_ENV = "DEEPCODE_SANDBOX_JOB_CPU_SECONDS"


JOB_MEMORY_MB_ENV = "DEEPCODE_SANDBOX_JOB_MEMORY_MB"


JOB_PROCESS_LIMIT_ENV = "DEEPCODE_SANDBOX_JOB_PROCESSES"


USERNAME_ENV = "DEEPCODE_SANDBOX_USER"


_CREDENTIAL_FILE = "sandbox-user.credential"


_IO_DIR_NAME = "sandbox-io"


class _SID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("Sid", ctypes.c_void_p),
        ("Attributes", wt.DWORD),
    ]


_SID_PATTERN = re.compile(r"^S-1-[0-9-]+$")


_STATE_FILE = "sandbox-user.state.json"


def _local_app_data() -> Path:
    base = os.environ.get("LOCALAPPDATA") or os.path.join(
        os.path.expanduser("~"), "AppData", "Local"
    )
    return Path(base) / "DeepCode"


def _validate_state_shape(data: object) -> bool:
    if not isinstance(data, dict):
        return False
    username = data.get("username")
    if username is not None and (
        not isinstance(username, str) or not valid_sandbox_account_name(username)
    ):
        return False
    sid = data.get("sid")
    if sid is not None and (not isinstance(sid, str) or not valid_sid(sid)):
        return False
    io = data.get("io_dir")
    if io is not None:
        if not isinstance(io, str) or not valid_grant_path(io):
            return False
        if not _is_within(Path(io).resolve(), program_data_dir().resolve()):
            return False
    mode = data.get("network_mode")
    if mode is not None and mode not in ("online", "offline"):
        return False
    for key in (
        "workspaces",
        "worktree_roots",
        "runtime_roots",
        "pnpm_store_roots",
        "protected_paths",
    ):
        value = data.get(key)
        if value is None:
            continue
        if not isinstance(value, list):
            return False
        for item in value:
            if not isinstance(item, str) or not valid_grant_path(item):
                return False
    profile_cap = data.get("profile_capability_sid")
    if profile_cap is not None and (
        not isinstance(profile_cap, str) or not valid_sid(profile_cap)
    ):
        return False
    read_only_bash = data.get("read_only_bash")
    if read_only_bash is not None and (
        not isinstance(read_only_bash, str) or not valid_grant_path(read_only_bash)
    ):
        return False
    return True


def acl_line_matches_principal(line: str, sid: str, username: str) -> bool:
    """Whether one ``icacls`` line names ``sid`` or ``username`` exactly.

    Principal names can be prefixes of one another (or appear inside a path on
    the first line of ``icacls`` output); anchor on a token boundary and the
    trailing colon of the principal field instead of a plain substring test.
    """

    lowered = (line or "").lower()
    sid_lower = (sid or "").lower()
    if sid_lower and re.search(r"(?:^|[\s\\*])" + re.escape(sid_lower) + r":", lowered):
        return True
    name_lower = (username or "").lower()
    if name_lower and re.search(
        r"(?:^|[\s\\])" + re.escape(name_lower) + r":", lowered
    ):
        return True
    return False


def legacy_state_path() -> Path:
    """Pre-hardening location, read only for existing installs."""

    return _local_app_data() / _STATE_FILE


def program_data_dir() -> Path:
    base = os.environ.get("ProgramData") or r"C:\ProgramData"
    return Path(base) / "DeepCode"


def state_dir() -> Path:
    return program_data_dir() / _STATE_DIR_NAME


def state_path() -> Path:
    """Canonical setup state: administrator-protected under ProgramData.

    The state names paths an elevated ``uninstall`` deletes and rewrites, so
    it must not live in a user-writable directory (``%LOCALAPPDATA%``).
    """

    return _su_attr("state_dir")() / _STATE_FILE


_STATE_DIR_NAME = "state"


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child_text = os.path.normcase(os.path.abspath(str(child)))
        parent_text = os.path.normcase(os.path.abspath(str(parent)))
        return os.path.commonpath([child_text, parent_text]) == parent_text
    except (OSError, ValueError):
        return False


def valid_grant_path(raw: object) -> bool:
    """A literal absolute directory path safe to pass to ``icacls``."""

    if not isinstance(raw, str):
        return False
    text = raw.strip()
    if not text or "\x00" in text or any(ch in text for ch in "*?\r\n"):
        return False
    path = Path(text)
    if not path.is_absolute() or not path.name or path.parent == path:
        return False
    normalized = os.path.normpath(text)
    drive, root = os.path.splitdrive(normalized)
    if not drive and not root:
        return False
    if path == Path(path.anchor):
        return False  # a drive/filesystem root is never a grant target
    system_root = os.environ.get("SystemRoot") or r"C:\Windows"
    if _is_within(Path(normalized), Path(system_root)):
        return False
    return True


def valid_sandbox_account_name(name: str) -> bool:
    """Whether ``name`` looks like an account this backend manages.

    Elevated uninstall must never be talked into deleting an arbitrary local
    account by a tampered state file, so only the backend's own naming prefix
    is accepted.
    """

    return (
        isinstance(name, str)
        and valid_username(name)
        and name.casefold().startswith("deepcode")
    )


def valid_username(name: str) -> bool:
    """A local account name this backend can create and address in ACLs."""

    return bool(_USERNAME_PATTERN.match(name)) and not name.endswith(".")


_USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,19}$")


class _TOKEN_USER(ctypes.Structure):
    _fields_ = [("User", _SID_AND_ATTRIBUTES)]


def _legacy_state_details() -> tuple[bool, bool, bool]:
    """(canonical exists, legacy exists, legacy diverged from canonical)."""

    path = _su_attr("state_path")()
    canonical = _su_attr("state_dir")() / _STATE_FILE
    legacy = _su_attr("legacy_state_path")()
    default_legacy = _local_app_data() / _STATE_FILE
    canonical_exists = path.is_file()
    same = os.path.normcase(os.path.abspath(str(path))) == os.path.normcase(
        os.path.abspath(str(legacy))
    )
    redirected = os.path.normcase(os.path.abspath(str(path))) != os.path.normcase(
        os.path.abspath(str(canonical))
    )
    legacy_is_machine_default = os.path.normcase(
        os.path.abspath(str(legacy))
    ) == os.path.normcase(os.path.abspath(str(default_legacy)))
    if same or (redirected and legacy_is_machine_default):
        return canonical_exists, False, False
    legacy_exists = legacy.is_file()
    diverged = False
    if canonical_exists and legacy_exists:
        try:
            left = json.loads(path.read_text(encoding="utf-8"))
            right = json.loads(legacy.read_text(encoding="utf-8"))
            diverged = left != right
        except (OSError, ValueError, UnicodeDecodeError):
            diverged = True
    return canonical_exists, legacy_exists, diverged


def read_state() -> dict[str, Any] | None:
    path = _su_attr("state_path")()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        legacy = _su_attr("legacy_state_path")()
        if legacy == path:
            return None
        canonical = _su_attr("state_dir")() / _STATE_FILE
        default_legacy = _local_app_data() / _STATE_FILE
        path_key = os.path.normcase(os.path.abspath(str(path)))
        if path_key != os.path.normcase(
            os.path.abspath(str(canonical))
        ) and os.path.normcase(os.path.abspath(str(legacy))) == os.path.normcase(
            os.path.abspath(str(default_legacy))
        ):
            # ``state_path`` was redirected (tests / custom layouts): do not
            # fall back to the machine's real pre-hardening state file.
            return None
        try:
            data = json.loads(legacy.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            return None
        # Existing installs wrote state under LOCALAPPDATA; accept that file
        # only when its shape passes validation.
        return data if _validate_state_shape(data) else None
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None
