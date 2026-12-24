"""A Windows sandbox user: a real filesystem write fence with a normal token.

Why this backend exists. The Job Object backend on Windows isolates a process
tree but does not confine writes: a command can modify any file the invoking
user can. The AppContainer backend *does* fence writes, but its lowbox token
breaks ordinary toolchains (inherited pipes are filtered, the package SID must
be present on every path the tool touches, and ``C:\\Program Files`` cannot be
granted without elevation) — a sandbox that silently loses output or hangs is
worse than an honest one. This backend takes the third route, the one Windows
sandboxing tools settle on: run the command as a *separate local user* whose
ACL grants cover only the workspace. The token is a normal one, so pipes,
PowerShell, node and git behave exactly as they do for a human; confinement
comes from NTFS permissions, not from a restricted token.

How it works, in four pieces:

* This module — shared, side-effect-free helpers: where the credential and
  state live, DPAPI protect/unprotect, a clean environment for the sandbox
  user, account lookup.
* :mod:`core.harness.windows_sandbox_user` — the subprocess launcher. It
  decrypts the credential, starts the relay in a new logon session, keeps it
  in a KILL_ON_JOB_CLOSE Job Object, streams the relay's output file to its
  own stdout, and forwards the exit code. It never falls back to running the
  command unconfined: a failure is an error.
* :mod:`core.harness.sandbox_user_relay` — runs *as the sandbox user* with
  only the standard library. It executes the real argv against a file-backed
  stdout, so nothing depends on handles crossing the logon boundary.
* :mod:`cli.sandbox_user_cli` — ``deepcode sandbox-user setup|status|uninstall``.
  Setup is the one elevated step; afterwards everything runs at normal
  privilege.

What is deliberately absent from the sandbox environment: the invoking user's
variables (model keys, Python environment, per-user toolchains), their profile
and credentials. The child gets machine-wide facts, a machine PATH, and the
proxy variables the harness's egress gate contributes. A command that needs a
per-user toolchain must have it installed machine-wide or named through
``DEEPCODE_SANDBOX_USER_PATH``.
"""

from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes as wt
import json
import os
import re
import secrets
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any

#: Backend name reported by ``sandbox_backend()`` and used in
#: ``DEEPCODE_SANDBOX_BACKEND``. The aliases are accepted because an operator
#: typing the name from memory should not have to match punctuation.
BACKEND_NAME = "sandbox-user"
BACKEND_ALIASES = frozenset({"sandbox-user", "sandbox_user", "sandboxuser", "user"})

USERNAME_ENV = "DEEPCODE_SANDBOX_USER"
USER_PATH_ENV = "DEEPCODE_SANDBOX_USER_PATH"

JOB_PROCESS_LIMIT_ENV = "DEEPCODE_SANDBOX_JOB_PROCESSES"
JOB_MEMORY_MB_ENV = "DEEPCODE_SANDBOX_JOB_MEMORY_MB"
JOB_CPU_SECONDS_ENV = "DEEPCODE_SANDBOX_JOB_CPU_SECONDS"
DEFAULT_JOB_PROCESSES = 128
DEFAULT_JOB_MEMORY_MB = 8192
DEFAULT_JOB_CPU_SECONDS = 3600
FIREWALL_GROUP = "DeepCode Sandbox User"

DEFAULT_USERNAME = "DeepCodeSandbox"
STATE_VERSION = 3

#: Low mandatory integrity level. A restricted read-only token lowered to this
#: level cannot write Medium-integrity files regardless of their DACL, which is
#: what lets it carry the sandbox account SID (Cygwin/MSYS signal pipe needs it)
#: without re-granting workspace writes. Its own profile is relabeled Low so
#: temp/cache writes still work.
READ_ONLY_INTEGRITY_SID = "S-1-16-4096"

_CREDENTIAL_FILE = "sandbox-user.credential"
_STATE_FILE = "sandbox-user.state.json"
_STATE_DIR_NAME = "state"
_IO_DIR_NAME = "sandbox-io"
_RUNTIME_DIR_NAME = "python"
_READ_ONLY_BASH_DIR_NAME = "git-bash-ro"

#: Variables the child keeps from the machine, not from the invoking user.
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

#: The egress gate communicates with the child through these; they carry no
#: secret of their own and breaking them would silently discard the policy.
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

#: Harmless per-run switches the harness may contribute.
_PASS_THROUGH_ENV = ("PYTHONDONTWRITEBYTECODE",)

_USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,19}$")
_SID_PATTERN = re.compile(r"^S-1-[0-9-]+$")

# ── Win32 constants ─────────────────────────────────────────────────────
_CRYPTPROTECT_UI_FORBIDDEN = 0x1
_OI_CI_MODIFY = "(OI)(CI)M"
_ERROR_INSUFFICIENT_BUFFER = 122


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", wt.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


def is_windows() -> bool:
    return os.name == "nt"


def _local_app_data() -> Path:
    base = os.environ.get("LOCALAPPDATA") or os.path.join(
        os.path.expanduser("~"), "AppData", "Local"
    )
    return Path(base) / "DeepCode"


def config_dir() -> Path:
    return _local_app_data()


def credential_path() -> Path:
    return _local_app_data() / _CREDENTIAL_FILE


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

    return state_dir() / _STATE_FILE


def legacy_state_path() -> Path:
    """Pre-hardening location, read only for existing installs."""

    return _local_app_data() / _STATE_FILE


def io_dir() -> Path:
    return program_data_dir() / _IO_DIR_NAME


def read_only_bash_dir() -> Path:
    """Hardlink mirror of Git for read-only Bash.

    Cygwin names its shared directory object after a hash of the installation
    path alone. A Low-integrity read-only shell cannot write into the
    Medium-integrity object held by any other Git Bash in the session (host
    tools included); a distinct mirror path gives it its own namespace that is
    only ever created at Low integrity.
    """

    return program_data_dir() / _READ_ONLY_BASH_DIR_NAME


def sandbox_username() -> str:
    return os.environ.get(USERNAME_ENV, "").strip() or DEFAULT_USERNAME


def default_profile_path(username: str | None = None) -> Path:
    name = username or sandbox_username()
    return Path(os.environ.get("SystemDrive", "C:") + "\\Users") / name


def valid_username(name: str) -> bool:
    """A local account name this backend can create and address in ACLs."""

    return bool(_USERNAME_PATTERN.match(name)) and not name.endswith(".")


def valid_sandbox_account_name(name: str) -> bool:
    """Whether ``name`` looks like an account this backend manages.

    Elevated uninstall must never be talked into deleting an arbitrary local
    account by a tampered state file, so only the backend's own naming prefix
    is accepted.
    """

    return isinstance(name, str) and valid_username(name) and name.casefold().startswith("deepcode")


def valid_sid(sid: str) -> bool:
    """A literal Windows SID string (no quotes, whitespace or commands)."""

    return isinstance(sid, str) and bool(_SID_PATTERN.match(sid))


def new_capability_sid() -> str:
    """A per-grant synthetic capability SID for restricted-token writes.

    Not an account: no Windows object resolves it except ACLs that explicitly
    list it. Granting it Modify on a root lets a WRITE_RESTRICTED token carrying
    that SID write there and nowhere else (the Codex Windows sandbox pattern).
    """

    return "S-1-5-21-{}-{}-{}-{}".format(
        *(secrets.randbelow(0xFFFFFFFF) + 1 for _ in range(4))
    )


def restricted_token_sids(
    state: Mapping[str, Any] | None, *, read_only: bool = False
) -> list[str] | None:
    """Restricted SIDs for a WRITE_RESTRICTED token, or ``None`` if not installed.

    Workspace-write carries the sandbox account's SID, Authenticated Users (for
    inherited grants), and the sandbox profile's capability SID.

    Read-only carries the account SID plus the profile capability. The account
    SID must stay in the list because Cygwin/MSYS (Git Bash) creates its signal
    pipe with an explicit DACL naming the account; without it every bash start
    dies with "couldn't create signal pipe". The workspace's account Modify ACE
    is still present (workspace-write needs it), so read-only confinement does
    not come from that DACL: the relay lowers the read-only token to Low
    mandatory integrity, which blocks writes to the Medium-integrity workspace
    and IO dir while its Low-labeled profile stays writable.
    """

    if not isinstance(state, Mapping):
        return None
    profile_cap = state.get("profile_capability_sid")
    if not valid_sid(profile_cap or ""):
        return None
    account_sid = state.get("sid")
    if not valid_sid(account_sid or ""):
        return None
    result = [str(account_sid)]
    if not read_only and "S-1-5-11" not in result:
        result.append("S-1-5-11")
    if profile_cap not in result:
        result.append(str(profile_cap))
    return result


# ── DPAPI ───────────────────────────────────────────────────────────────


def _free(pointer: Any) -> None:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    kernel32.LocalFree(pointer)


def _crypt32():
    if not is_windows():
        raise OSError("DPAPI is only available on Windows")
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        wt.LPCWSTR,
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wt.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    crypt32.CryptProtectData.restype = wt.BOOL
    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        ctypes.POINTER(wt.LPWSTR),
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wt.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    crypt32.CryptUnprotectData.restype = wt.BOOL
    return crypt32


def _blob(data: bytes) -> tuple[_DATA_BLOB, ctypes.Array]:
    buffer = ctypes.create_string_buffer(data)
    return (
        _DATA_BLOB(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char))),
        buffer,
    )


def dpapi_protect(data: bytes) -> bytes:
    """Encrypt ``data`` for the current user (DPAPI, local machine scope)."""

    crypt32 = _crypt32()
    incoming, _keep = _blob(data)
    outgoing = _DATA_BLOB()
    if not crypt32.CryptProtectData(
        ctypes.byref(incoming),
        "DeepCode sandbox-user credential",
        None,
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(outgoing),
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(outgoing.pbData, outgoing.cbData)
    finally:
        _free(outgoing.pbData)


def dpapi_unprotect(blob: bytes) -> bytes:
    """Decrypt a blob :func:`dpapi_protect` produced for this user."""

    crypt32 = _crypt32()
    incoming, _keep = _blob(blob)
    outgoing = _DATA_BLOB()
    if not crypt32.CryptUnprotectData(
        ctypes.byref(incoming),
        None,
        None,
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(outgoing),
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(outgoing.pbData, outgoing.cbData)
    finally:
        _free(outgoing.pbData)


def write_credential(username: str, password: str) -> Path:
    """Persist ``username``/``password`` DPAPI-encrypted; never log them."""

    payload = json.dumps(
        {"version": 1, "username": username, "password": password}
    ).encode("utf-8")
    path = credential_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(dpapi_protect(payload))
    return path


def read_credential() -> dict[str, str] | None:
    """The stored credential, or ``None`` when absent or undecryptable.

    A foreign DPAPI blob (set up by another Windows account) is treated as
    absent: only the invoking user can decrypt it, and it would fail anyway.
    """

    try:
        raw = credential_path().read_bytes()
    except OSError:
        return None
    try:
        data = json.loads(dpapi_unprotect(raw).decode("utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict) or not data.get("username"):
        return None
    if not isinstance(data.get("password"), str):
        return None
    return {"username": str(data["username"]), "password": data["password"]}


# ── State ───────────────────────────────────────────────────────────────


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


def safe_rmtree_path(path: str | Path) -> bool:
    """Only the known ProgramData subtrees may be recursively removed."""

    try:
        candidate = Path(path).resolve()
        base = program_data_dir().resolve()
        allowed = {
            (base / _IO_DIR_NAME).resolve(),
            (base / _RUNTIME_DIR_NAME).resolve(),
            (base / _READ_ONLY_BASH_DIR_NAME).resolve(),
        }
    except (OSError, ValueError):
        return False
    return candidate in allowed and candidate != base and _is_within(candidate, base)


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
    for key in ("workspaces", "worktree_roots", "runtime_roots", "pnpm_store_roots", "protected_paths"):
        value = data.get(key)
        if value is None:
            continue
        if not isinstance(value, list):
            return False
        for item in value:
            if not isinstance(item, str) or not valid_grant_path(item):
                return False
    profile_cap = data.get("profile_capability_sid")
    if profile_cap is not None and (not isinstance(profile_cap, str) or not valid_sid(profile_cap)):
        return False
    read_only_bash = data.get("read_only_bash")
    if read_only_bash is not None and (
        not isinstance(read_only_bash, str) or not valid_grant_path(read_only_bash)
    ):
        return False
    return True


def validate_uninstall_state(
    state: object, *, lookup=None
) -> dict[str, Any]:
    """Validate a state record before elevated uninstall acts on it.

    Checks the account name naming convention, the SID format, that the SID is
    still the SID Windows resolves for that account, and that every path is a
    literal absolute path eligible for grant removal. Raises ``ValueError`` on
    any mismatch (callers must fail closed and remove nothing).
    """

    if not isinstance(state, Mapping):
        raise ValueError("sandbox-user setup state is missing or corrupt")
    username = state.get("username")
    if not isinstance(username, str) or not valid_sandbox_account_name(username):
        raise ValueError("state names an account that is not a DeepCode sandbox user")
    sid = state.get("sid")
    if not isinstance(sid, str) or not valid_sid(sid):
        raise ValueError("state contains an invalid SID")
    if lookup is None:
        lookup = lookup_sid
    actual = lookup(username)
    if not actual:
        raise ValueError(
            f"the sandbox account {username!r} does not exist or its SID "
            "cannot be resolved"
        )
    if actual != sid:
        raise ValueError("state SID does not match the local account's SID")

    result: dict[str, Any] = {"username": username, "sid": sid}
    for key in ("workspaces", "worktree_roots", "runtime_roots", "pnpm_store_roots", "protected_paths"):
        value = state.get(key)
        if value is None:
            items: list[str] = []
        elif isinstance(value, (list, tuple)):
            items = []
            for item in value:
                if not isinstance(item, str) or not valid_grant_path(item):
                    raise ValueError(f"state contains an invalid path in {key!r}")
                items.append(item)
        else:
            raise ValueError(f"state field {key!r} must be a list")
        result[key] = items
    io = state.get("io_dir")
    if io is not None:
        if not isinstance(io, str) or not valid_grant_path(io):
            raise ValueError("state contains an invalid io_dir")
        if not _is_within(Path(io).resolve(), program_data_dir().resolve()):
            raise ValueError("state io_dir is outside the ProgramData tree")
    result["io_dir"] = io
    profile_cap = state.get("profile_capability_sid")
    if profile_cap is not None and (
        not isinstance(profile_cap, str) or not valid_sid(profile_cap)
    ):
        raise ValueError("state contains an invalid profile capability SID")
    result["profile_capability_sid"] = profile_cap
    return result


def protect_state_location() -> tuple[bool, str]:
    """Restrict the state directory to SYSTEM/Administrators write access."""

    if not is_windows():
        return True, ""
    directory = state_path().parent
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return False, str(exc)
    try:
        proc = subprocess.run(
            [
                "icacls",
                str(directory),
                "/inheritance:r",
                "/grant:r",
                "*S-1-5-18:(OI)(CI)F",
                "/grant:r",
                "*S-1-5-32-544:(OI)(CI)F",
                "/grant:r",
                "*S-1-5-32-545:(OI)(CI)RX",
            ],
            capture_output=True,
            timeout=60,
        stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"{type(exc).__name__}: {exc}"
    text = ((proc.stdout or b"") + (proc.stderr or b"")).decode(
        "utf-8", errors="replace"
    ).strip()
    return proc.returncode == 0, text


def credential_acl_command(path: str, host_sid: str) -> list[str]:
    """Restrict the DPAPI credential blob to SYSTEM/Administrators/host."""

    return [
        "icacls",
        str(path),
        "/inheritance:r",
        "/grant:r",
        "*S-1-5-18:F",
        "/grant:r",
        "*S-1-5-32-544:F",
        "/grant:r",
        f"*{host_sid}:F",
    ]


def protect_credential_location() -> tuple[bool, str]:
    """Apply credential_acl_command to the existing credential file."""

    if not is_windows():
        return True, ""
    path = credential_path()
    if not path.is_file():
        return True, ""
    host_sid = current_user_sid()
    if not host_sid:
        return False, "could not resolve the invoking user SID"
    try:
        proc = subprocess.run(
            credential_acl_command(str(path), host_sid),
            capture_output=True,
            timeout=60,
        stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"{type(exc).__name__}: {exc}"
    text = ((proc.stdout or b"") + (proc.stderr or b"")).decode(
        "mbcs", errors="replace"
    ).strip()
    return proc.returncode == 0, text


def read_state() -> dict[str, Any] | None:
    path = state_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        legacy = legacy_state_path()
        if legacy == path:
            return None
        canonical = state_dir() / _STATE_FILE
        default_legacy = _local_app_data() / _STATE_FILE
        path_key = os.path.normcase(os.path.abspath(str(path)))
        if (
            path_key != os.path.normcase(os.path.abspath(str(canonical)))
            and os.path.normcase(os.path.abspath(str(legacy)))
            == os.path.normcase(os.path.abspath(str(default_legacy)))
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


def write_state(state: dict[str, Any]) -> Path:
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    os.replace(temporary, path)
    return path


def sandbox_user_ready() -> bool:
    """Whether the middleware can run commands as the sandbox user *now*.

    Checked on every backend probe, so it stays cheap: two small files. The
    account itself is validated by the launcher (which fails closed) and by
    ``deepcode sandbox-user status`` (which can afford a lookup).
    """

    if not is_windows():
        return False
    state = read_state()
    if not state or state.get("ready") is not True:
        return False
    if not credential_path().is_file():
        return False
    return True


def sandbox_user_status() -> dict[str, Any]:
    """A credential-free status record for ``doctor`` and the CLI.

    Never includes the password or the decrypted blob. ``account_exists`` is
    a SID lookup, not a logon; a missing account means the setup was removed
    outside DEEPCODE.
    """

    state = read_state()
    username = (state or {}).get("username") or sandbox_username()
    canonical_exists, legacy_exists, legacy_diverged = _legacy_state_details()
    state_sid = (state or {}).get("sid")
    status: dict[str, Any] = {
        "backend_requested": os.environ.get(
            "DEEPCODE_SANDBOX_BACKEND", ""
        ).strip().lower()
        in BACKEND_ALIASES,
        "username": username,
        "state_present": state is not None,
        "canonical_state_present": canonical_exists,
        "legacy_state_present": legacy_exists,
        "legacy_state_diverged": legacy_diverged,
        "state_source": (
            "canonical" if canonical_exists else ("legacy" if state is not None else None)
        ),
        "credential_present": credential_path().is_file(),
        "ready": False,
        "account_exists": None,
        "sid": state_sid,
        "sid_matches_account": None,
        "profile": (state or {}).get("profile"),
        "io_dir": (state or {}).get("io_dir"),
        "relay_python": (state or {}).get("relay_python"),
        "workspaces": list((state or {}).get("workspaces") or []),
        "worktree_roots": list((state or {}).get("worktree_roots") or []),
        "runtime_roots": list((state or {}).get("runtime_roots") or []),
        "pnpm_store_roots": list((state or {}).get("pnpm_store_roots") or []),
        "protected_paths": list((state or {}).get("protected_paths") or []),
        "network_mode": _network_mode(state),
        "restricted_token_ready": restricted_token_sids(state, read_only=True)
        is not None,
        "profile_capability_sid": (state or {}).get("profile_capability_sid"),
        "job_limits": job_limit_settings(),
        "firewall": (state or {}).get("firewall"),
        "smoke": (state or {}).get("smoke"),
        "git": (state or {}).get("git"),
    }
    if is_windows():
        try:
            found = lookup_sid(username)
        except OSError:
            found = None
        status["account_exists"] = found is not None
        if found:
            status["sid"] = found
            if state_sid:
                status["sid_matches_account"] = found == state_sid
    profile_path = (state or {}).get("profile")
    if profile_path and is_windows():
        raw_profile = acl_output(profile_path)
        if raw_profile is not None:
            status["profile_low_integrity"] = acl_has_low_integrity(raw_profile)
        else:
            # The profile ACL is not readable without elevation; setup's smoke
            # test already proved a Low-integrity child can write its temp dir.
            smoke = (state or {}).get("smoke") or {}
            status["profile_low_integrity"] = (
                bool(smoke.get("read_only_temp_write")) if smoke else None
            )
    else:
        status["profile_low_integrity"] = None
    status["ready"] = (
        status["state_present"]
        and status["credential_present"]
        and status["account_exists"] is not False
        and status["sid_matches_account"] is not False
        and bool((state or {}).get("ready") is True)
    )
    return status


# -- Sandbox hardening helpers ------------------------------------------


def _network_mode(state: Mapping[str, Any] | None) -> str:
    raw = str((state or {}).get("network_mode") or "").strip().lower()
    if raw in ("online", "offline"):
        return raw
    return (
        "offline"
        if str((state or {}).get("firewall") or "").strip().lower() == "offline"
        else "online"
    )


def _legacy_state_details() -> tuple[bool, bool, bool]:
    """(canonical exists, legacy exists, legacy diverged from canonical)."""

    path = state_path()
    canonical = state_dir() / _STATE_FILE
    legacy = legacy_state_path()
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


def io_dir_acl_command(
    path: str, host_sid: str, sandbox_sid: str
) -> list[str]:
    """Replace inherited ACLs on the shared IO dir with a minimal allow list.

    The relay runs with the sandbox account's normal token and writes the spec,
    output and status files here; a read-only restricted child is confined by
    its Low integrity level instead of by removing this account grant.
    """

    return [
        "icacls",
        str(path),
        "/inheritance:r",
        "/grant:r",
        "*S-1-5-18:(OI)(CI)F",
        "/grant:r",
        "*S-1-5-32-544:(OI)(CI)F",
        "/grant:r",
        f"*{host_sid}:(OI)(CI)M",
        "/grant:r",
        f"*{sandbox_sid}:(OI)(CI)M",
    ]


def protected_path_deny_command(path: str, sid: str) -> list[str]:
    """``icacls`` argv denying the sandbox user writes/deletes on a path.

    Uses specific rights (WD/AD/WEA/WA/DC/DE) instead of the simple W/D
    shorthands: on Windows those shorthands also deny SYNCHRONIZE, which makes
    ordinary read opens fail (git could no longer read .git/config).
    """

    perms = (
        "(OI)(CI)(WD,AD,WEA,WA,DC,DE)"
        if Path(path).is_dir()
        else "(WD,AD,WEA,WA,DE)"
    )
    return ["icacls", str(path), "/deny", f"*{sid}:{perms}"]


def protected_path_remove_command(path: str, sid: str) -> list[str]:
    return ["icacls", str(path), "/remove:d", f"*{sid}"]


def acl_output(path: str) -> str | None:
    """Raw ``icacls`` text for ``path``, or ``None`` when unavailable."""

    if not is_windows():
        return None
    try:
        proc = subprocess.run(
            ["icacls", str(path)], capture_output=True, timeout=30
        , stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None
    text = ((proc.stdout or b"") + (proc.stderr or b"")).decode(
        "utf-8", errors="replace"
    )
    return text if proc.returncode == 0 else None


def acl_line_matches_principal(line: str, sid: str, username: str) -> bool:
    """Whether one ``icacls`` line names ``sid`` or ``username`` exactly.

    Principal names can be prefixes of one another (or appear inside a path on
    the first line of ``icacls`` output); anchor on a token boundary and the
    trailing colon of the principal field instead of a plain substring test.
    """

    lowered = (line or "").lower()
    sid_lower = (sid or "").lower()
    if sid_lower and re.search(
        r"(?:^|[\s\\*])" + re.escape(sid_lower) + r":", lowered
    ):
        return True
    name_lower = (username or "").lower()
    if name_lower and re.search(
        r"(?:^|[\s\\])" + re.escape(name_lower) + r":", lowered
    ):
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


def acl_has_low_integrity(text: str) -> bool:
    """Whether an ACL dump carries a Low mandatory label ACE."""

    lowered = (text or "").lower()
    return (
        "low mandatory level" in lowered
        or "低强制级别" in lowered
        or "低完整性" in lowered
    )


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


def credential_acl_hardened(text: str, sid: str, username: str) -> bool:
    """Whether the credential file ACL excludes broad groups and the sandbox."""

    if not text or not text.strip():
        return False
    if not io_dir_acl_hardened(text):
        return False
    if acl_has_grant(text, sid, username, require="read"):
        return False
    return "codexsandbox" not in text.lower()


def firewall_rule_present(sid: str) -> bool | None:
    """Probe whether the per-SID offline outbound block rule is present."""

    if not is_windows() or not valid_sid(sid or ""):
        return None
    system_root = os.environ.get("SystemRoot", r"C:\Windows")
    powershell = os.path.join(
        system_root,
        "System32",
        "WindowsPowerShell",
        "v1.0",
        "powershell.exe",
    )
    script = (
        f"$rule = Get-NetFirewallRule -Group '{FIREWALL_GROUP}' "
        "-ErrorAction SilentlyContinue | Where-Object { "
        f"$_.DisplayName -eq 'deepcode-sandbox-offline-out-{sid}' "
        "-and $_.Enabled -eq 'True' -and $_.Action -eq 'Block' }; "
        "if ($rule) { Write-Output 'deepcode-firewall-present' } "
        "else { Write-Output 'deepcode-firewall-missing' }"
    )
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    try:
        proc = subprocess.run(
            [
                powershell,
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-EncodedCommand",
                encoded,
            ],
            capture_output=True,
            timeout=30,
        stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None
    # stderr carries PowerShell CLIXML progress records that echo the script
    # text itself, so only stdout may be searched for the result marker.
    text = (proc.stdout or b"").decode("utf-8", errors="replace")
    if "deepcode-firewall-present" in text:
        return True
    if "deepcode-firewall-missing" in text:
        return False
    return None


def sandbox_user_diagnostics(
    state: dict[str, Any] | None = None,
    *,
    acl_reader: Any = None,
    firewall_checker: Any = None,
) -> dict[str, Any]:
    """Drift checks for ACLs, state files, account, firewall and job limits."""

    if state is None:
        state = read_state()
    result: dict[str, Any] = {"ok": True, "issues": [], "checks": {}}
    if not isinstance(state, Mapping):
        result["ok"] = False
        result["issues"].append("sandbox state is missing or unreadable")
        return result
    checks = result["checks"]
    issues: list[str] = result["issues"]
    username = str(state.get("username") or sandbox_username())
    sid = str(state.get("sid") or "")
    canonical_exists, legacy_exists, legacy_diverged = _legacy_state_details()
    checks["canonical_state_present"] = canonical_exists
    checks["legacy_state_present"] = legacy_exists
    checks["legacy_state_diverged"] = legacy_diverged
    if legacy_exists:
        issues.append(
            "legacy state file still present beside canonical state; re-run setup"
        )
    elif legacy_diverged:
        issues.append("canonical and legacy sandbox state files differ")
    sid_ok: bool | None = None
    if is_windows():
        try:
            actual = lookup_sid(username)
        except OSError:
            actual = None
        if actual is not None:
            sid_ok = bool(sid) and actual == sid
            if not sid_ok:
                issues.append(
                    f"sandbox account SID {actual} does not match state SID {sid or '(none)'}"
                )
    checks["sid_matches_account"] = sid_ok
    reader = acl_reader or acl_output

    def read(path: Any) -> str | None:
        try:
            return reader(str(path))
        except Exception:
            return None

    profile_path = state.get("profile")
    if profile_path:
        profile_text = read(profile_path)
        if profile_text is not None:
            profile_low = acl_has_low_integrity(profile_text)
        else:
            # Non-elevated callers cannot read the sandbox profile ACL; the
            # setup smoke test (a Low-IL child writing its temp dir) is the
            # verifiable evidence available here.
            smoke = state.get("smoke") or {}
            profile_low = bool(smoke.get("read_only_temp_write"))
        checks["profile_low_integrity"] = profile_low
        if not profile_low:
            issues.append(
                f"sandbox profile is not Low integrity (read-only runs cannot "
                f"write its temp files): {profile_path}"
            )
    else:
        checks["profile_low_integrity"] = False
        issues.append("sandbox profile path is missing; re-run setup")
    if valid_sid(sid):
        for key, require, label in (
            ("workspaces", "modify", "workspace"),
            ("worktree_roots", "modify", "worktree"),
            ("runtime_roots", "read", "runtime"),
            ("pnpm_store_roots", "read", "pnpm store"),
        ):
            results: dict[str, bool] = {}
            for path in state.get(key) or []:
                text = read(path) or ""
                ok = acl_has_grant(text, sid, username, require=require)
                if not ok:
                    issues.append(f"{label} grant missing: {path}")
                results[str(path)] = ok
            checks[key] = results
        protected: dict[str, bool] = {}
        for path in state.get("protected_paths") or []:
            ok = acl_has_deny(read(path) or "", sid, username)
            protected[str(path)] = ok
            if not ok:
                issues.append(f"control-plane path is not write-protected: {path}")
        checks["protected_paths"] = protected
        profile_cap = str(state.get("profile_capability_sid") or "")
        capability_ok = valid_sid(profile_cap)
        checks["restricted_token_ready"] = capability_ok
        if not capability_ok:
            issues.append(
                "profile capability SID is missing; re-run setup to enable "
                "read-only enforcement"
            )
        io_path = state.get("io_dir")
        if io_path:
            io_text = read(io_path) or ""
            ok = io_dir_acl_hardened(io_text)
            if not ok:
                issues.append(
                    f"IO directory ACL is missing or grants broad Users access: {io_path}"
                )
            if not acl_has_grant(io_text, sid, username, require="modify"):
                issues.append(
                    f"IO directory ACL is missing the sandbox account Modify grant: {io_path}"
                )
                ok = False
            checks["io_dir_acl_protected"] = ok
    credential = credential_path()
    if credential.is_file():
        credential_text = read(credential)
        if credential_text:
            credential_ok = credential_acl_hardened(
                credential_text, sid, username
            )
            checks["credential_acl_protected"] = credential_ok
            if not credential_ok:
                issues.append(
                    "credential file ACL grants broad groups or the sandbox user"
                )
    mode = _network_mode(state)
    checks["network_mode"] = mode
    if valid_sid(sid):
        checker = firewall_checker or firewall_rule_present
        try:
            present = checker(sid)
        except Exception:
            present = None
        checks["firewall_rule_present"] = present
        if mode == "offline":
            if present is False:
                issues.append(
                    "network_mode is offline but the sandbox firewall rule is missing"
                )
            elif present is None:
                issues.append("could not verify the offline firewall rule")
        elif present is True:
            issues.append(
                "network_mode is online but the offline firewall rule is still active"
            )
    checks["job_limits"] = job_limit_settings()
    result["ok"] = not issues
    return result


# ── Account helpers ─────────────────────────────────────────────────────


def lookup_sid(username: str) -> str | None:
    """The account's SID in string form, or ``None`` if it does not exist."""

    if not is_windows():
        return None
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi32.LookupAccountNameW.argtypes = [
        wt.LPCWSTR,
        wt.LPCWSTR,
        ctypes.c_void_p,
        ctypes.POINTER(wt.DWORD),
        wt.LPWSTR,
        ctypes.POINTER(wt.DWORD),
        ctypes.POINTER(ctypes.c_int),
    ]
    advapi32.LookupAccountNameW.restype = wt.BOOL

    sid_size = wt.DWORD(0)
    domain_size = wt.DWORD(0)
    use = ctypes.c_int()
    advapi32.LookupAccountNameW(
        None,
        username,
        None,
        ctypes.byref(sid_size),
        None,
        ctypes.byref(domain_size),
        ctypes.byref(use),
    )
    if ctypes.get_last_error() != _ERROR_INSUFFICIENT_BUFFER:
        # ERROR_NONE_MAPPED for an unknown account; anything else is an error.
        return None
    sid = ctypes.create_string_buffer(sid_size.value)
    domain = ctypes.create_unicode_buffer(max(domain_size.value, 1))
    if not advapi32.LookupAccountNameW(
        None,
        username,
        sid,
        ctypes.byref(sid_size),
        domain,
        ctypes.byref(domain_size),
        ctypes.byref(use),
    ):
        return None
    advapi32.ConvertSidToStringSidW.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_wchar_p),
    ]
    advapi32.ConvertSidToStringSidW.restype = wt.BOOL
    text = ctypes.c_wchar_p()
    if not advapi32.ConvertSidToStringSidW(sid, ctypes.byref(text)):
        return None
    try:
        return text.value
    finally:
        _free(text)


def workspace_grant_command(workspace: str, sid: str) -> list[str]:
    """``icacls`` argv granting the sandbox user modify on ``workspace``.

    The ACE is inheritable, so the system propagates it to existing children
    without ``/T`` — walking a large checkout recursively at setup time would
    be minutes of I/O for the same result (except behind protected ACLs, which
    the smoke test catches).
    """

    return ["icacls", workspace, "/grant", f"*{sid}:{_OI_CI_MODIFY}"]


def workspace_read_grant_command(path: str, sid: str) -> list[str]:
    return ["icacls", path, "/grant", f"*{sid}:(OI)(CI)RX"]


def grant_remove_command(path: str, sid: str) -> list[str]:
    return ["icacls", path, "/remove", f"*{sid}"]


class _SID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("Sid", ctypes.c_void_p),
        ("Attributes", wt.DWORD),
    ]


class _TOKEN_USER(ctypes.Structure):
    _fields_ = [("User", _SID_AND_ATTRIBUTES)]


def current_user_sid() -> str | None:
    """The invoking process's user SID, for ACL grants to the harness's user."""

    if not is_windows():
        return None
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32.OpenProcessToken.argtypes = [
        wt.HANDLE,
        wt.DWORD,
        ctypes.POINTER(wt.HANDLE),
    ]
    advapi32.OpenProcessToken.restype = wt.BOOL
    advapi32.GetTokenInformation.argtypes = [
        wt.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wt.DWORD,
        ctypes.POINTER(wt.DWORD),
    ]
    advapi32.GetTokenInformation.restype = wt.BOOL
    kernel32.GetCurrentProcess.restype = wt.HANDLE
    kernel32.CloseHandle.argtypes = [wt.HANDLE]

    token = wt.HANDLE()
    if not advapi32.OpenProcessToken(
        kernel32.GetCurrentProcess(), 0x0008, ctypes.byref(token)
    ):
        return None
    try:
        size = wt.DWORD(0)
        advapi32.GetTokenInformation(token, 1, None, 0, ctypes.byref(size))
        buffer = ctypes.create_string_buffer(size.value)
        if not advapi32.GetTokenInformation(
            token, 1, buffer, size.value, ctypes.byref(size)
        ):
            return None
        sid = _TOKEN_USER.from_buffer(buffer).User.Sid
    finally:
        kernel32.CloseHandle(token)

    advapi32.ConvertSidToStringSidW.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_wchar_p),
    ]
    advapi32.ConvertSidToStringSidW.restype = wt.BOOL
    text = ctypes.c_wchar_p()
    if not advapi32.ConvertSidToStringSidW(sid, ctypes.byref(text)):
        return None
    try:
        return text.value
    finally:
        _free(text)


# ── Environment ─────────────────────────────────────────────────────────


def _machine_path() -> str:
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment",
        ) as key:
            value, _kind = winreg.QueryValueEx(key, "Path")
    except (OSError, ImportError):
        value = (
            "%SystemRoot%\\system32;%SystemRoot%;%SystemRoot%\\System32\\Wbem;"
            "%SystemRoot%\\System32\\WindowsPowerShell\\v1.0\\"
        )
    return os.path.expandvars(str(value))


def build_env(
    profile: str | Path,
    *,
    username: str,
    host_env: dict[str, str] | None = None,
    machine_path: str | None = None,
) -> dict[str, str]:
    """The environment the sandbox user's command receives.

    Built from machine facts, not copied from the invoking user: no model
    keys, no Python environment, no per-user profile paths. The egress gate's
    proxy variables (and one harmless run flag) are the only carried-over
    entries, because dropping them would silently disable the network policy.
    """

    # Windows env names are case-insensitive, and ``os.environ`` on Windows
    # lists them upper-cased (``SYSTEMROOT``). A plain dict lookup is
    # case-sensitive, so normalize the source before reading the allowlists —
    # otherwise SystemRoot/ComSpec/windir silently vanish and programs that
    # need them (PowerShell's CLR host) fail to start.
    host = {
        key.upper(): value
        for key, value in (host_env if host_env is not None else dict(os.environ)).items()
    }
    env: dict[str, str] = {
        name: host[name.upper()] for name in _KEEP_ENV if host.get(name.upper())
    }
    root = Path(profile)
    env["USERNAME"] = username
    env["USERDOMAIN"] = host.get("COMPUTERNAME") or host.get("USERDOMAIN") or ""
    env["USERPROFILE"] = str(root)
    env["HOME"] = str(root)
    env["HOMEDRIVE"] = str(root.drive)
    env["HOMEPATH"] = str(root)[len(root.drive):] or "\\"
    env["APPDATA"] = str(root / "AppData" / "Roaming")
    env["LOCALAPPDATA"] = str(root / "AppData" / "Local")
    env["TEMP"] = str(root / "AppData" / "Local" / "Temp")
    env["TMP"] = env["TEMP"]

    path = machine_path if machine_path is not None else _machine_path()
    extra_paths = [
        entry.strip()
        for entry in os.environ.get(USER_PATH_ENV, "").split(os.pathsep)
        if entry.strip()
    ]
    env["PATH"] = os.pathsep.join(
        [p for p in (path, *extra_paths) if p]
    )
    for name in (*_PROXY_ENV, *_PASS_THROUGH_ENV):
        value = host.get(name.upper())
        if value:
            env[name] = value
    return env


def extend_path_with_interpreter(path_value: str, argv0: str | None) -> str:
    """Prepend the inner command's directory to PATH when it is a real path.

    A shell started by absolute path does not put its own directory on PATH
    the way an interactive launcher does (Git Bash's coreutils live beside
    ``bash.exe``), so ``sed``/``grep``/``head`` would vanish from sandboxed
    commands. Only an explicit path counts; a bare ``cmd.exe`` must keep
    resolving through the PATH it already has.
    """

    directory = os.path.dirname(str(argv0 or ""))
    if not directory:
        return path_value
    directory = os.path.abspath(directory)
    if not os.path.isdir(directory):
        return path_value
    entries = [entry for entry in path_value.split(os.pathsep) if entry]
    folded = {entry.rstrip("\\/").lower() for entry in entries}
    if directory.rstrip("\\/").lower() in folded:
        return path_value
    return os.pathsep.join([directory, *entries])


def encode_environment_block(env: dict[str, str]) -> bytes:
    """A CREATE_UNICODE_ENVIRONMENT block: ``K=V\\0`` sorted, double-NUL end."""

    pairs = sorted(
        (
            (key, value)
            for key, value in env.items()
            if key and "=" not in key and "\0" not in key and "\0" not in value
        ),
        key=lambda pair: pair[0].upper(),
    )
    text = "".join(f"{key}={value}\0" for key, value in pairs) + "\0"
    return text.encode("utf-16-le")


def spec_paths(
    run_id: str, base: str | Path | None = None
) -> tuple[Path, Path, Path]:
    """(spec, output, status) files for one launch inside the shared IO dir."""

    root = Path(base) if base is not None else io_dir()
    return (
        root / f"{run_id}.spec.json",
        root / f"{run_id}.out",
        root / f"{run_id}.status.json",
    )


__all__ = [
    "BACKEND_ALIASES",
    "BACKEND_NAME",
    "DEFAULT_JOB_CPU_SECONDS",
    "DEFAULT_JOB_MEMORY_MB",
    "DEFAULT_JOB_PROCESSES",
    "DEFAULT_USERNAME",
    "FIREWALL_GROUP",
    "JOB_CPU_SECONDS_ENV",
    "JOB_MEMORY_MB_ENV",
    "JOB_PROCESS_LIMIT_ENV",
    "READ_ONLY_INTEGRITY_SID",
    "USERNAME_ENV",
    "USER_PATH_ENV",
    "acl_has_deny",
    "acl_has_grant",
    "acl_has_low_integrity",
    "acl_line_matches_principal",
    "acl_output",
    "build_env",
    "config_dir",
    "credential_path",
    "credential_acl_command",
    "credential_acl_hardened",
    "current_user_sid",
    "default_profile_path",
    "dpapi_protect",
    "dpapi_unprotect",
    "encode_environment_block",
    "firewall_rule_present",
    "grant_remove_command",
    "io_dir",
    "io_dir_acl_command",
    "io_dir_acl_hardened",
    "job_limit_settings",
    "legacy_state_path",
    "lookup_sid",
    "new_capability_sid",
    "program_data_dir",
    "protect_credential_location",
    "protect_state_location",
    "protected_path_deny_command",
    "protected_path_remove_command",
    "read_credential",
    "read_only_bash_dir",
    "read_state",
    "restricted_token_sids",
    "sandbox_user_diagnostics",
    "sandbox_user_ready",
    "sandbox_user_status",
    "sandbox_username",
    "safe_rmtree_path",
    "spec_paths",
    "state_dir",
    "state_path",
    "valid_grant_path",
    "valid_sandbox_account_name",
    "valid_sid",
    "valid_username",
    "validate_uninstall_state",
    "workspace_grant_command",
    "workspace_read_grant_command",
    "write_credential",
    "write_state",
]
