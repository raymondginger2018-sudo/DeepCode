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

try:
    from .sandbox_user_common import (
        FIREWALL_GROUP,
        USER_PATH_ENV,
        _ERROR_INSUFFICIENT_BUFFER,
        _KEEP_ENV,
        _OI_CI_MODIFY,
        _PASS_THROUGH_ENV,
        _PROXY_ENV,
        _TOKEN_USER,
        _free,
        _legacy_state_details,
        _network_mode,
        acl_has_deny,
        acl_has_grant,
        acl_has_low_integrity,
        acl_output,
        credential_acl_hardened,
        credential_path,
        io_dir,
        io_dir_acl_hardened,
        is_windows,
        job_limit_settings,
        read_state,
        sandbox_username,
        valid_sid,
        DEFAULT_JOB_CPU_SECONDS,
        DEFAULT_JOB_MEMORY_MB,
        DEFAULT_JOB_PROCESSES,
        DEFAULT_USERNAME,
        JOB_CPU_SECONDS_ENV,
        JOB_MEMORY_MB_ENV,
        JOB_PROCESS_LIMIT_ENV,
        USERNAME_ENV,
        _CREDENTIAL_FILE,
        _IO_DIR_NAME,
        _SID_AND_ATTRIBUTES,
        _SID_PATTERN,
        _STATE_FILE,
        _local_app_data,
        _validate_state_shape,
        acl_line_matches_principal,
        legacy_state_path,
        program_data_dir,
        state_dir,
        state_path,
        _STATE_DIR_NAME,
        _is_within,
        valid_grant_path,
        valid_sandbox_account_name,
        valid_username,
        _USERNAME_PATTERN,
    )
except ImportError:  # script execution via windows_sandbox_user
    from sandbox_user_common import (
        FIREWALL_GROUP,
        USER_PATH_ENV,
        _ERROR_INSUFFICIENT_BUFFER,
        _KEEP_ENV,
        _OI_CI_MODIFY,
        _PASS_THROUGH_ENV,
        _PROXY_ENV,
        _TOKEN_USER,
        _free,
        _legacy_state_details,
        _network_mode,
        acl_has_deny,
        acl_has_grant,
        acl_has_low_integrity,
        acl_output,
        credential_acl_hardened,
        credential_path,
        io_dir,
        io_dir_acl_hardened,
        is_windows,
        job_limit_settings,
        read_state,
        sandbox_username,
        valid_sid,
        DEFAULT_JOB_CPU_SECONDS,
        DEFAULT_JOB_MEMORY_MB,
        DEFAULT_JOB_PROCESSES,
        DEFAULT_USERNAME,
        JOB_CPU_SECONDS_ENV,
        JOB_MEMORY_MB_ENV,
        JOB_PROCESS_LIMIT_ENV,
        USERNAME_ENV,
        _CREDENTIAL_FILE,
        _IO_DIR_NAME,
        _SID_AND_ATTRIBUTES,
        _SID_PATTERN,
        _STATE_FILE,
        _local_app_data,
        _validate_state_shape,
        acl_line_matches_principal,
        legacy_state_path,
        program_data_dir,
        state_dir,
        state_path,
        _STATE_DIR_NAME,
        _is_within,
        valid_grant_path,
        valid_sandbox_account_name,
        valid_username,
        _USERNAME_PATTERN,
    )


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


STATE_VERSION = 3

#: Low mandatory integrity level. A restricted read-only token lowered to this
#: level cannot write Medium-integrity files regardless of their DACL, which is
#: what lets it carry the sandbox account SID (Cygwin/MSYS signal pipe needs it)
#: without re-granting workspace writes. Its own profile is relabeled Low so
#: temp/cache writes still work.
READ_ONLY_INTEGRITY_SID = "S-1-16-4096"

_RUNTIME_DIR_NAME = "python"
_READ_ONLY_BASH_DIR_NAME = "git-bash-ro"

#: Variables the child keeps from the machine, not from the invoking user.

#: The egress gate communicates with the child through these; they carry no
#: secret of their own and breaking them would silently discard the policy.

#: Harmless per-run switches the harness may contribute.


# ── Win32 constants ─────────────────────────────────────────────────────
_CRYPTPROTECT_UI_FORBIDDEN = 0x1


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", wt.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


def config_dir() -> Path:
    return _local_app_data()


def read_only_bash_dir() -> Path:
    """Hardlink mirror of Git for read-only Bash.

    Cygwin names its shared directory object after a hash of the installation
    path alone. A Low-integrity read-only shell cannot write into the
    Medium-integrity object held by any other Git Bash in the session (host
    tools included); a distinct mirror path gives it its own namespace that is
    only ever created at Low integrity.
    """

    return program_data_dir() / _READ_ONLY_BASH_DIR_NAME


def default_profile_path(username: str | None = None) -> Path:
    name = username or sandbox_username()
    return Path(os.environ.get("SystemDrive", "C:") + "\\Users") / name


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


def validate_uninstall_state(state: object, *, lookup=None) -> dict[str, Any]:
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
    for key in (
        "workspaces",
        "worktree_roots",
        "runtime_roots",
        "pnpm_store_roots",
        "protected_paths",
    ):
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
            stdin=subprocess.DEVNULL,
            creationflags=(subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"{type(exc).__name__}: {exc}"
    text = (
        ((proc.stdout or b"") + (proc.stderr or b""))
        .decode("utf-8", errors="replace")
        .strip()
    )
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
            stdin=subprocess.DEVNULL,
            creationflags=(subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"{type(exc).__name__}: {exc}"
    text = (
        ((proc.stdout or b"") + (proc.stderr or b""))
        .decode("mbcs", errors="replace")
        .strip()
    )
    return proc.returncode == 0, text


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
        "backend_requested": os.environ.get("DEEPCODE_SANDBOX_BACKEND", "")
        .strip()
        .lower()
        in BACKEND_ALIASES,
        "username": username,
        "state_present": state is not None,
        "canonical_state_present": canonical_exists,
        "legacy_state_present": legacy_exists,
        "legacy_state_diverged": legacy_diverged,
        "state_source": (
            "canonical"
            if canonical_exists
            else ("legacy" if state is not None else None)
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


def io_dir_acl_command(path: str, host_sid: str, sandbox_sid: str) -> list[str]:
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
        "(OI)(CI)(WD,AD,WEA,WA,DC,DE)" if Path(path).is_dir() else "(WD,AD,WEA,WA,DE)"
    )
    return ["icacls", str(path), "/deny", f"*{sid}:{perms}"]


def protected_path_remove_command(path: str, sid: str) -> list[str]:
    return ["icacls", str(path), "/remove:d", f"*{sid}"]


# ── Account helpers ─────────────────────────────────────────────────────


# ── Environment ─────────────────────────────────────────────────────────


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


try:
    from .sandbox_user_part import (
        firewall_rule_present,
        sandbox_user_diagnostics,
        lookup_sid,
        workspace_grant_command,
        workspace_read_grant_command,
        grant_remove_command,
        current_user_sid,
        _machine_path,
        build_env,
        extend_path_with_interpreter,
        encode_environment_block,
        spec_paths,
    )
except ImportError:
    from sandbox_user_part import (
        firewall_rule_present,
        sandbox_user_diagnostics,
        lookup_sid,
        workspace_grant_command,
        workspace_read_grant_command,
        grant_remove_command,
        current_user_sid,
        _machine_path,
        build_env,
        extend_path_with_interpreter,
        encode_environment_block,
        spec_paths,
    )
