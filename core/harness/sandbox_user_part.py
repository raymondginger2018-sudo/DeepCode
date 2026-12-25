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
    )
except ImportError:
    from sandbox_user import (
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
    )

import base64
import ctypes
import ctypes.wintypes as wt
import os
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any


def _part_su_attr(name: str):
    """Resolve monkeypatchable helpers through core.harness.sandbox_user."""
    module = sys.modules.get("core.harness.sandbox_user")
    if module is not None and hasattr(module, name):
        return getattr(module, name)
    return globals()[name]


def firewall_rule_present(sid: str) -> bool | None:
    """Probe whether the per-SID offline outbound block rule is present."""

    if not _part_su_attr("is_windows")() or not valid_sid(sid or ""):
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
            stdin=subprocess.DEVNULL,
            creationflags=(subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0),
        )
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
    if _part_su_attr("is_windows")():
        try:
            actual = _part_su_attr("lookup_sid")(username)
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
            credential_ok = credential_acl_hardened(credential_text, sid, username)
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
        for key, value in (
            host_env if host_env is not None else dict(os.environ)
        ).items()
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
    env["HOMEPATH"] = str(root)[len(root.drive) :] or "\\"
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
    env["PATH"] = os.pathsep.join([p for p in (path, *extra_paths) if p])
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


def spec_paths(run_id: str, base: str | Path | None = None) -> tuple[Path, Path, Path]:
    """(spec, output, status) files for one launch inside the shared IO dir."""

    root = Path(base) if base is not None else io_dir()
    return (
        root / f"{run_id}.spec.json",
        root / f"{run_id}.out",
        root / f"{run_id}.status.json",
    )
