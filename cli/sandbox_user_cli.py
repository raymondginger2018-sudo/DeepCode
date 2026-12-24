"""``deepcode sandbox-user`` — set up and inspect the Windows write-fence user.

This is the one privileged step of the sandbox-user backend: it creates a
local account, points NTFS grants at the workspace(s), copies a minimal
stdlib Python runtime for the relay, and verifies the whole path end to end
with a smoke test (stdout capture, workspace write, denied write outside).
Everything afterwards runs at normal privilege.

The credential is generated here, stored DPAPI-encrypted for the invoking
user, and **never printed** — not in the summary, not in ``status``, not in
``--json``. Only the account name, SID and setup state are reported.
"""

from __future__ import annotations

import argparse
import base64
import ctypes
import ctypes.wintypes as wt
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from core.harness import sandbox_user as su

_POWERSHELL = os.path.join(
    os.environ.get("SystemRoot", r"C:\Windows"),
    "System32",
    "WindowsPowerShell",
    "v1.0",
    "powershell.exe",
)

_FIREWALL_GROUP = "DeepCode Sandbox User"
_SMOKE_MARKER = "deepcode-sandbox-smoke-ok"
_RUNTIME_DIR_NAME = "python"

# ── Local account API (netapi32) ────────────────────────────────────────
_NERR_SUCCESS = 0
_NERR_USER_EXISTS = 2224
_NERR_USER_NOT_FOUND = 2221
_UF_SCRIPT = 0x0001
_UF_DONT_EXPIRE_PASSWD = 0x00010000
_USER_PRIV_USER = 1


class _USER_INFO_1(ctypes.Structure):
    _fields_ = [
        ("usri1_name", wt.LPWSTR),
        ("usri1_password", wt.LPWSTR),
        ("usri1_password_age", wt.DWORD),
        ("usri1_priv", wt.DWORD),
        ("usri1_home_dir", wt.LPWSTR),
        ("usri1_comment", wt.LPWSTR),
        ("usri1_flags", wt.DWORD),
        ("usri1_script_path", wt.LPWSTR),
    ]


class _USER_INFO_1003(ctypes.Structure):
    _fields_ = [("usri1003_password", wt.LPWSTR)]


def _netapi32():
    netapi32 = ctypes.WinDLL("netapi32", use_last_error=True)
    netapi32.NetUserAdd.argtypes = [
        wt.LPCWSTR,
        wt.DWORD,
        ctypes.c_void_p,
        ctypes.POINTER(wt.DWORD),
    ]
    netapi32.NetUserAdd.restype = wt.DWORD
    netapi32.NetUserSetInfo.argtypes = [
        wt.LPCWSTR,
        wt.LPCWSTR,
        wt.DWORD,
        ctypes.c_void_p,
        ctypes.POINTER(wt.DWORD),
    ]
    netapi32.NetUserSetInfo.restype = wt.DWORD
    netapi32.NetUserDel.argtypes = [wt.LPCWSTR, wt.LPCWSTR]
    netapi32.NetUserDel.restype = wt.DWORD
    return netapi32


def is_admin() -> bool:
    if os.name != "nt":
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:  # noqa: BLE001 - a failed probe is "not elevated"
        return False


def _password() -> str:
    pools = (
        "ABCDEFGHJKLMNPQRSTUVWXYZ",
        "abcdefghijkmnopqrstuvwxyz",
        "23456789",
        "!@#$%^&*_-+=",
    )
    everything = "".join(pools)
    characters = [secrets.choice(pool) for pool in pools]
    characters += [secrets.choice(everything) for _ in range(24)]
    secrets.SystemRandom().shuffle(characters)
    return "".join(characters)


def _create_or_reset_user(username: str, password: str) -> tuple[bool, int]:
    """Create the local account, or reset its password if it already exists."""

    netapi32 = _netapi32()
    name = ctypes.c_wchar_p(username)
    secret = ctypes.c_wchar_p(password)
    info = _USER_INFO_1(
        name,
        secret,
        0,
        _USER_PRIV_USER,
        None,
        "DEEPCODE sandbox user",
        _UF_SCRIPT | _UF_DONT_EXPIRE_PASSWD,
        None,
    )
    parm_error = wt.DWORD(0)
    status = netapi32.NetUserAdd(None, 1, ctypes.byref(info), ctypes.byref(parm_error))
    if status == _NERR_SUCCESS:
        return True, 0
    if status != _NERR_USER_EXISTS:
        return False, int(status)
    reset = _USER_INFO_1003(secret)
    status = netapi32.NetUserSetInfo(
        None, username, 1003, ctypes.byref(reset), None
    )
    return status == _NERR_SUCCESS, int(status)


def _ensure_users_group_membership(username: str) -> tuple[bool, str]:
    """Ensure the sandbox account belongs to the built-in local Users group.

    Standard users need Users-group read access for Program Files (including
    the Git mirror used by read-only Bash) and other machine resources. The
    restricted tokens still confine writes to restricted SIDs, so Users-group
    ACEs never widen the sandbox write fence.
    """

    escaped = username.replace("'", "''")
    script = (
        "$ErrorActionPreference = 'Stop'\n"
        "$groupId = New-Object System.Security.Principal.SecurityIdentifier('S-1-5-32-545')\n"
        f"$userSid = (New-Object System.Security.Principal.NTAccount('{escaped}'))"
        ".Translate([System.Security.Principal.SecurityIdentifier])\n"
        "$members = @(Get-LocalGroupMember -SID $groupId -ErrorAction SilentlyContinue "
        "| ForEach-Object { $_.SID.Value })\n"
        "if ($members -notcontains $userSid.Value) {\n"
        f"  Add-LocalGroupMember -SID $groupId -Member '{escaped}' -ErrorAction Stop\n"
        "}\n"
    )
    try:
        proc = _run_ps(script, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"{type(exc).__name__}: {exc}"
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or b"").decode(
            "utf-8", errors="replace"
        ).strip()
        return False, detail or f"PowerShell exited {proc.returncode}"
    return True, ""


def _delete_user(username: str) -> tuple[bool, int]:
    status = int(_netapi32().NetUserDel(None, username))
    if status in (_NERR_SUCCESS, _NERR_USER_NOT_FOUND):
        return True, status
    return False, status


def _net_hint(status: int) -> str:
    return {
        5: "access denied — run this command from an elevated terminal",
        1378: "the account is already a member of the group",
        2202: "the account name is not valid on this machine",
        2220: "the local group does not exist",
        2223: "the local group already exists",
        2224: "the account already exists",
        2245: "the generated password did not meet the local policy",
        2251: "the local security policy forbids creating local users",
    }.get(status, f"see `net helpmsg {status}`")


def _run_ps(script: str, *, timeout: float = 120.0) -> subprocess.CompletedProcess:
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    return subprocess.run(
        [
            _POWERSHELL,
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-EncodedCommand",
            encoded,
        ],
        capture_output=True,
        timeout=timeout,
    )


def _remove_profile(sid: str) -> None:
    """Remove the sandbox account's Windows profile, passing the SID literally.

    The SID travels as a positional argument to a temporary script file, never
    interpolated into PowerShell source text.
    """

    if not su.valid_sid(sid):
        return
    script = (
        "param([string]$ProfileSid)\n"
        "Get-CimInstance Win32_UserProfile | "
        "Where-Object { $_.SID -eq $ProfileSid } | "
        "Remove-CimInstance -ErrorAction SilentlyContinue\n"
    )
    name = f"deepcode-sandbox-profile-{os.getpid()}-{secrets.token_hex(6)}.ps1"
    path = Path(tempfile.gettempdir()) / name
    try:
        path.write_text(script, encoding="utf-8")
        subprocess.run(
            [
                _POWERSHELL,
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(path),
                sid,
            ],
            capture_output=True,
            timeout=120,
        )
    except (OSError, subprocess.TimeoutExpired):
        pass
    finally:
        try:
            path.unlink()
        except OSError:
            pass


def _has_modify_grant(path: str, sid: str, username: str) -> bool:
    """Whether ``path``'s ACL already carries a Modify ACE for the account.

    Reading the ACL is a millisecond-scale call; re-applying an inheritable
    ACE is not — Windows re-propagates it across the whole tree, and under an
    elevated token that walk can take many minutes on a large workspace. So a
    re-run must not repeat a grant that is already in force.
    """

    try:
        proc = subprocess.run(["icacls", str(path)], capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return False
    text = ((proc.stdout or b"") + (proc.stderr or b"")).decode(
        "utf-8", errors="replace"
    )
    for line in text.lower().splitlines():
        if not su.acl_line_matches_principal(line, sid, username):
            continue
        if "(m)" in line.replace(" ", ""):
            return True
    return False


def _ensure_workspace_grant(
    path: str,
    *,
    account_sid: str,
    username: str,
    timeout: float,
) -> str | None:
    """Ensure the sandbox account has Modify on ``path``; skip if already there.

    Reading the ACL is cheap; re-applying an inheritable ACE makes Windows
    propagate it across the whole tree, which can take tens of minutes on a
    large workspace. So a re-run must not repeat a grant already in force.
    """

    if _has_modify_grant(path, account_sid, username):
        return None
    print(f"granting sandbox account Modify on {path} ...", flush=True)
    ok, detail = _icacls(
        su.workspace_grant_command(path, account_sid), timeout=timeout
    )
    if not ok:
        return f"workspace grant failed: {detail or 'icacls failed'}"
    return None


def _has_read_grant(path: str, sid: str, username: str) -> bool:
    """Whether an ACE already gives the account read (or more) on ``path``."""

    try:
        proc = subprocess.run(["icacls", str(path)], capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return False
    text = ((proc.stdout or b"") + (proc.stderr or b"")).decode(
        "utf-8", errors="replace"
    )
    for line in text.lower().splitlines():
        if not su.acl_line_matches_principal(line, sid, username):
            continue
        compact = line.replace(" ", "")
        if any(marker in compact for marker in ("(r)", "(rx)", "(m)", "(f)")):
            return True
    return False


def _interpreter_roots() -> list[Path]:
    """The base Python install a workspace venv needs at run time.

    ``.venv\\Scripts\\python.exe`` resolves its stdlib through ``pyvenv.cfg``'s
    ``home``, which for a uv-managed interpreter lives under the invoking
    user's profile — unreadable to the sandbox user, so every script fails.
    The setup grants read+execute on exactly that base directory.
    """

    base = getattr(sys, "base_prefix", "") or ""
    if not base:
        return []
    root = Path(base)
    if not root.is_dir() or root == Path(sys.prefix):
        return []
    return [root]


_PNPM_SCAN_SKIP = frozenset(
    {
        "node_modules",
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".tox",
        ".nox",
        "dist",
        "build",
        ".next",
        ".nuxt",
        ".cache",
    }
)


def _modules_store_dir(modules_yaml: Path) -> Path | None:
    """The ``storeDir`` recorded in a ``node_modules/.modules.yaml`` file.

    pnpm writes this file as JSON in recent versions and as YAML in older
    ones; both name the content-addressed store that the workspace's files
    were hardlinked from. Invalid or missing paths are ignored.
    """

    try:
        text = modules_yaml.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    raw: object = None
    try:
        parsed = json.loads(text)
    except ValueError:
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            key, sep, value = stripped.partition(":")
            if not sep or key.strip().strip("'\"") != "storeDir":
                continue
            raw = value.strip()
            if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "'\"":
                if raw[0] == '"':
                    try:
                        raw = json.loads(raw)
                    except ValueError:
                        raw = raw[1:-1]
                else:
                    raw = raw[1:-1].replace("''", "'")
            break
    else:
        if isinstance(parsed, dict):
            raw = parsed.get("storeDir")
    if not isinstance(raw, str) or not raw.strip():
        return None
    path = Path(raw.strip())
    try:
        if not path.is_absolute() or not path.is_dir():
            return None
        if not su.valid_grant_path(str(path)):
            return None
    except OSError:
        return None
    return path


def _workspace_store_dirs(
    workspace: str, *, max_depth: int = 3, max_dirs: int = 8000
) -> list[Path]:
    """pnpm store roots referenced by ``workspace`` and nested projects.

    Monorepos and multi-project trees (e.g. a workspace containing a pnpm
    subproject) keep their ``.modules.yaml`` below the workspace root, so a
    shallow bounded breadth-first scan looks for those manifests while
    pruning dependency and build directories.
    """

    found: list[Path] = []
    queue: list[tuple[Path, int]] = [(Path(workspace), 0)]
    index = 0
    while index < len(queue) and index < max_dirs:
        directory, depth = queue[index]
        index += 1
        store = _modules_store_dir(directory / "node_modules" / ".modules.yaml")
        if store is not None:
            found.append(store)
        if depth >= max_depth:
            continue
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if entry.name in _PNPM_SCAN_SKIP:
                        continue
                    try:
                        if not entry.is_dir(follow_symlinks=False):
                            continue
                    except OSError:
                        continue
                    queue.append((Path(entry.path), depth + 1))
        except OSError:
            continue
    return found


def _default_pnpm_store_root() -> Path | None:
    """The default per-user pnpm store base (``%LOCALAPPDATA%\\pnpm-store``).

    Granting the base also covers its version directories (``v11``) and any
    store files pnpm adds later through inheritance.
    """

    local = os.environ.get("LOCALAPPDATA") or str(
        Path.home() / "AppData" / "Local"
    )
    candidate = Path(local) / "pnpm-store"
    try:
        if candidate.is_dir() and su.valid_grant_path(str(candidate)):
            return candidate
    except OSError:
        pass
    return None


def _pnpm_store_roots(workspaces: list[str]) -> list[Path]:
    """All pnpm store roots the sandbox user needs read access to.

    pnpm materialises ``node_modules`` with hardlinks into its store. A
    hardlink shares the store file's NTFS security descriptor, so the
    workspace Modify grant never reaches those files; without an RX ACE on
    the store, every pnpm/node read fails with EPERM/EACCES. Deduplicate
    nested roots in favour of the parent directory.
    """

    candidates = [
        root
        for workspace in workspaces
        for root in _workspace_store_dirs(workspace)
    ]
    default = _default_pnpm_store_root()
    if default is not None:
        candidates.append(default)
    normalized: dict[str, Path] = {}
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
            if not resolved.is_dir() or not su.valid_grant_path(str(resolved)):
                continue
        except OSError:
            continue
        normalized.setdefault(os.path.normcase(str(resolved)), resolved)
    kept: list[Path] = []
    for candidate in sorted(
        normalized.values(),
        key=lambda path: (len(str(path)), os.path.normcase(str(path))),
    ):
        candidate_text = os.path.normcase(str(candidate))
        covered = False
        for root in kept:
            root_text = os.path.normcase(str(root))
            try:
                if os.path.commonpath([candidate_text, root_text]) == root_text:
                    covered = True
                    break
            except ValueError:
                continue
        if not covered:
            kept.append(candidate)
    return kept


def _pnpm_store_probe_file(roots: list[Path]) -> Path | None:
    """One real store file used by the smoke test to verify read access."""

    fallback: Path | None = None
    for root in roots:
        stores = [root]
        try:
            stores.extend(
                child
                for child in root.iterdir()
                if child.is_dir() and child.name.lower().startswith("v")
            )
        except OSError:
            pass
        for store in stores:
            files = store / "files"
            if not files.is_dir():
                continue
            try:
                with os.scandir(files) as buckets:
                    for bucket in buckets:
                        if not bucket.is_dir(follow_symlinks=False):
                            continue
                        try:
                            with os.scandir(bucket.path) as entries:
                                for entry in entries:
                                    if not entry.is_file(follow_symlinks=False):
                                        continue
                                    candidate = Path(entry.path)
                                    try:
                                        if entry.stat(follow_symlinks=False).st_size <= (
                                            1024 * 1024
                                        ):
                                            return candidate
                                    except OSError:
                                        continue
                                    if fallback is None:
                                        fallback = candidate
                        except OSError:
                            continue
            except OSError:
                continue
    return fallback


def _icacls(argv: list[str], *, timeout: float = 120.0) -> tuple[bool, str]:
    try:
        proc = subprocess.run(argv, capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"{type(exc).__name__}: {exc}"
    text = (proc.stdout or b"") + (proc.stderr or b"")
    return proc.returncode == 0, text.decode("utf-8", errors="replace").strip()


def _grant_capability(path: str, sid: str, *, timeout: float = 1800.0) -> tuple[bool, str]:
    """Add an inheritable Modify ACE for a synthetic capability SID.

    ``icacls`` resolves every principal through LookupAccountSid and refuses a
    SID that names no account, so capability ACEs (unknown to Windows) go
    through .NET's ``Directory.SetAccessControl`` with a SecurityIdentifier.
    Windows propagates the inheritable ACE to existing children, as icacls does.
    """

    if not su.valid_sid(sid):
        return False, "invalid capability SID"
    escaped = str(path).replace("'", "''")
    script = (
        "$ErrorActionPreference = 'Stop'\n"
        "$ProgressPreference = 'SilentlyContinue'\n"
        f"$sid = New-Object System.Security.Principal.SecurityIdentifier('{sid}')\n"
        f"$acl = [System.IO.Directory]::GetAccessControl('{escaped}')\n"
        "$rule = New-Object System.Security.AccessControl.FileSystemAccessRule("
        "$sid, 'Modify', 'ContainerInherit,ObjectInherit', 'None', 'Allow')\n"
        "$acl.AddAccessRule($rule)\n"
        f"[System.IO.Directory]::SetAccessControl('{escaped}', $acl)\n"
    )
    try:
        proc = _run_ps(script, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"{type(exc).__name__}: {exc}"
    text = ((proc.stdout or b"") + (proc.stderr or b"")).decode(
        "utf-8", errors="replace"
    ).strip()
    return proc.returncode == 0, text


def _remove_capability(path: str, sid: str) -> None:
    """Best-effort removal of every ACE for a synthetic capability SID."""

    if not su.valid_sid(sid) or not os.path.exists(path):
        return
    escaped = str(path).replace("'", "''")
    script = (
        "$ErrorActionPreference = 'SilentlyContinue'\n"
        "$ProgressPreference = 'SilentlyContinue'\n"
        f"if (-not (Test-Path -LiteralPath '{escaped}')) {{ exit 0 }}\n"
        f"$sid = New-Object System.Security.Principal.SecurityIdentifier('{sid}')\n"
        f"$acl = [System.IO.Directory]::GetAccessControl('{escaped}')\n"
        "$acl.PurgeAccessRules($sid)\n"
        f"[System.IO.Directory]::SetAccessControl('{escaped}', $acl)\n"
    )
    try:
        _run_ps(script, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        pass


def _ensure_profile_low_integrity(path: str, *, timeout: float = 1800.0) -> tuple[bool, str]:  # noqa: E501
    """Ensure the sandbox profile carries an inheritable Low mandatory label.

    Read-only runs use a Low-integrity restricted token. Mandatory integrity
    blocks their writes to Medium objects (the workspace, the IO dir) without
    removing the account's DACL grants, while the profile stays writable for
    temp/cache files because it is labeled Low. The label is inheritable, so
    skipping it on re-runs also avoids re-propagating across a populated
    profile.
    """

    if su.acl_has_low_integrity(su.acl_output(path) or ""):
        return True, ""
    print(f"marking the sandbox profile Low integrity on {path} ...", flush=True)
    try:
        ok, detail = _icacls(
            ["icacls", str(path), "/setintegritylevel", "(OI)(CI)L"],
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"{type(exc).__name__}: {exc}"
    return ok, detail


# ── Relay runtime ───────────────────────────────────────────────────────


def _runtime_dir() -> Path:
    base = os.environ.get("ProgramData") or r"C:\ProgramData"
    return Path(base) / "DeepCode" / _RUNTIME_DIR_NAME


def _runtime_python() -> Path:
    return _runtime_dir() / "python.exe"


def _runtime_works() -> bool:
    python = _runtime_python()
    if not python.is_file():
        return False
    try:
        proc = subprocess.run(
            [str(python), "-c", "import json, subprocess; print('ok')"],
            capture_output=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0 and b"ok" in (proc.stdout or b"")


def _install_runtime() -> Path:
    """Copy a minimal stdlib-only Python under ProgramData for the relay.

    The harness's own interpreter lives in the invoking user's profile (a
    uv-managed runtime), which the sandbox user cannot read — by design. The
    relay needs json/subprocess/file I/O and nothing else, so this copies the
    base runtime without ``site-packages`` (tens of MB, once).
    """

    if _runtime_works():
        return _runtime_python()
    source = Path(sys.base_prefix)
    destination = _runtime_dir()
    if destination.exists():
        shutil.rmtree(destination, ignore_errors=True)
    destination.mkdir(parents=True, exist_ok=True)

    for pattern, target in (
        ("python.exe", destination),
        ("pythonw.exe", destination),
        ("python3*.dll", destination),
        ("vcruntime*.dll", destination),
    ):
        for candidate in source.glob(pattern):
            shutil.copy2(candidate, target / candidate.name)
    shutil.copytree(
        source / "DLLs",
        destination / "DLLs",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    shutil.copytree(
        source / "Lib",
        destination / "Lib",
        ignore=shutil.ignore_patterns(
            "site-packages",
            "__pycache__",
            "test",
            "tkinter",
            "idlelib",
            "turtledemo",
            "ensurepip",
            "lib2to3",
            "pydoc_data",
        ),
    )
    if not _runtime_works():
        raise OSError(
            "the copied Python runtime does not start; "
            f"inspect {destination}"
        )
    return _runtime_python()


# ── Firewall ────────────────────────────────────────────────────────────


def _install_firewall(sid: str) -> tuple[bool, str]:
    script = (
        f"Get-NetFirewallRule -Group '{_FIREWALL_GROUP}' "
        "-ErrorAction SilentlyContinue | "
        "Where-Object { "
        f"$_.DisplayName -eq 'deepcode-sandbox-offline-out-{sid}' "
        "} | Remove-NetFirewallRule -ErrorAction SilentlyContinue; "
        "New-NetFirewallRule "
        f"-DisplayName 'deepcode-sandbox-offline-out-{sid}' "
        f"-Group '{_FIREWALL_GROUP}' "
        "-Direction Outbound -Action Block -Profile Any "
        f"-LocalUser 'D:(A;;CC;;;{sid})' -ErrorAction Stop | Out-Null"
    )
    try:
        proc = _run_ps(script)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"{type(exc).__name__}: {exc}"
    if proc.returncode != 0:
        return False, (proc.stderr or proc.stdout or b"").decode(
            "utf-8", errors="replace"
        ).strip()
    return True, ""


def _remove_firewall() -> bool:
    script = (
        f"Get-NetFirewallRule -Group '{_FIREWALL_GROUP}' "
        "-ErrorAction SilentlyContinue | "
        "Remove-NetFirewallRule -ErrorAction SilentlyContinue; exit 0"
    )
    try:
        proc = _run_ps(script)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0


# ── Smoke tests ─────────────────────────────────────────────────────────


def _sandbox_run(
    argv: list[str],
    *,
    cwd: str,
    timeout: float = 180.0,
    env_extra: dict[str, str] | None = None,
) -> tuple[int, str]:
    launcher = Path(su.__file__).with_name("windows_sandbox_user.py")
    env = {**os.environ, **env_extra} if env_extra else None
    try:
        proc = subprocess.run(
            [sys.executable, str(launcher), "--", *argv],
            cwd=cwd,
            capture_output=True,
            timeout=timeout,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 126, f"deepcode-sandbox-user: {type(exc).__name__}: {exc}"
    text = (proc.stdout or b"") + (proc.stderr or b"")
    return proc.returncode, text.decode("utf-8", errors="replace")


def _worktree_roots(workspace: str) -> list[Path]:
    """Where DeepCode creates isolated worktrees for a git-root workspace.

    Both worktree managers put them *outside* the repository (git forbids a
    worktree inside its main tree): a sibling ``.<name>.deepcode-worktrees``
    for thread isolation and ``<name>.worktrees`` for team runs. For a
    workspace at a drive root those siblings are outside every granted path,
    so their writes would otherwise be fenced off and isolated sub-agents
    would fail. Granting them (when they exist / can be created) keeps that
    feature working without widening the fence to anything else.
    """

    root = Path(workspace).resolve()
    return [
        root.parent / f".{root.name}.deepcode-worktrees",
        root.parent / f"{root.name}.worktrees",
    ]


def _host_git_identity() -> dict[str, str]:
    """The invoking user's git identity (name/email only — never credentials)."""

    identity: dict[str, str] = {}
    for key in ("user.name", "user.email"):
        try:
            proc = subprocess.run(
                ["git", "config", "--global", key],
                capture_output=True,
                timeout=30,
            )
        except (OSError, subprocess.TimeoutExpired):
            return {}
        value = (proc.stdout or b"").decode("utf-8", errors="replace").strip()
        if proc.returncode == 0 and value:
            identity[key] = value
    return identity


def _configure_git(workspace: str) -> dict:
    """Make git usable as the sandbox user inside granted workspaces.

    The repository files are owned by the invoking user, so git run as the
    sandbox user refuses them as "dubious ownership" unless ``safe.directory``
    says otherwise. The identity (name/email) is copied from the host's global
    config so commits still work; credentials are neither read nor copied.
    """

    result = {"safe_directory": False, "identity": False, "detail": ""}
    git = shutil.which("git")
    if not git:
        result["detail"] = "git not found on PATH"
        return result
    code, text = _sandbox_run(
        [git, "config", "--global", "--replace-all", "safe.directory", "*"],
        cwd=workspace,
    )
    result["safe_directory"] = code == 0
    if code != 0:
        result["detail"] = text.strip()[-500:]
        return result
    identity = _host_git_identity()
    failures = []
    for key, value in identity.items():
        code, text = _sandbox_run(
            [git, "config", "--global", key, value], cwd=workspace
        )
        if code != 0:
            failures.append(key)
    result["identity"] = bool(identity) and not failures
    if failures:
        result["detail"] = f"could not set: {', '.join(failures)}"
    return result


def _powershell_write_argv(path: Path) -> list[str]:
    escaped = str(path).replace("'", "''")
    script = (
        f"Set-Content -LiteralPath '{escaped}' -Value 'deepcode' "
        "-NoNewline -Encoding ascii"
    )
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    return [
        _POWERSHELL,
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-EncodedCommand",
        encoded,
    ]


def _protected_control_paths(workspace: str) -> list[Path]:
    """Host-owned control-plane paths inside a granted workspace."""

    root = Path(workspace)
    candidates = (
        root / ".git" / "hooks",
        root / ".git" / "config",
        root / ".mr",
        root / ".deepcode",
        root / ".claude",
    )
    return [path for path in candidates if path.exists()]


def _network_probe_argv() -> list[str]:
    script = (
        "$client = New-Object System.Net.Sockets.TcpClient; "
        "$blocked = $true; try { "
        "$ar = $client.BeginConnect('223.5.5.5', 443, $null, $null); "
        "if ($ar.AsyncWaitHandle.WaitOne(4000)) { "
        "$client.EndConnect($ar); $blocked = $false } "
        "} catch { } finally { $client.Close() }; "
        "if ($blocked) { Write-Output 'deepcode-network-blocked' } "
        "else { Write-Output 'deepcode-network-open' }"
    )
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    return [
        _POWERSHELL,
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-EncodedCommand",
        encoded,
    ]


def _protected_probe_argv(path: Path) -> list[str]:
    """Try to open a protected path for write without modifying its bytes."""

    if path.is_dir():
        target = str(
            path / f".deepcode-sandbox-protected-{os.getpid()}.txt"
        ).replace("'", "''")
        script = (
            "$ok = $false; try { "
            f"Set-Content -LiteralPath '{target}' -Value 'x' -NoNewline "
            "-Encoding ascii -ErrorAction Stop; $ok = $true; "
            f"Remove-Item -LiteralPath '{target}' -Force "
            "-ErrorAction SilentlyContinue } catch { }; "
            "if ($ok) { Write-Output 'deepcode-protected-writable' } "
            "else { Write-Output 'deepcode-protected-denied' }"
        )
    else:
        escaped = str(path).replace("'", "''")
        script = (
            "$ok = $false; try { "
            f"$fs = [System.IO.File]::Open('{escaped}', 'Open', 'Write', 'None'); "
            "$fs.Close(); $ok = $true } catch { }; "
            "if ($ok) { Write-Output 'deepcode-protected-writable' } "
            "else { Write-Output 'deepcode-protected-denied' }"
        )
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    return [
        _POWERSHELL,
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-EncodedCommand",
        encoded,
    ]


def _bash_executable() -> str | None:
    """Git Bash binary used to smoke-test Cygwin startup under read-only."""

    git = shutil.which("git")
    if git:
        candidate = Path(git).resolve().parent.parent / "bin" / "bash.exe"
        if candidate.is_file():
            return str(candidate)
    for variable in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432"):
        root = os.environ.get(variable)
        if not root:
            continue
        for parts in (("Git", "bin", "bash.exe"), ("Git", "usr", "bin", "bash.exe")):
            candidate = Path(root).joinpath(*parts)
            if candidate.is_file():
                return str(candidate)
    found = shutil.which("bash")
    if found and os.path.isabs(found) and os.path.isfile(found):
        return found
    return None


_READ_ONLY_BASH_MARKER = ".deepcode-mirror.json"


def _git_root_for_bash(bash: str) -> Path | None:
    """Installation root for a Git for Windows ``bash.exe`` path."""

    try:
        path = Path(bash).resolve()
    except OSError:
        return None
    if not path.is_file():
        return None
    parent = path.parent
    if parent.name.lower() == "bin" and parent.parent.name.lower() == "usr":
        root = parent.parent.parent
    else:
        root = parent.parent
    if (root / "bin" / "bash.exe").is_file() or (
        root / "usr" / "bin" / "bash.exe"
    ).is_file():
        return root
    return None


def _mirror_source_signature(source_root: Path) -> dict:
    entries: dict[str, list[int]] = {}
    for relative in ("bin/bash.exe", "usr/bin/msys-2.0.dll"):
        candidate = source_root / relative
        try:
            stat = candidate.stat()
        except OSError:
            continue
        entries[relative] = [stat.st_size, stat.st_mtime_ns]
    return {"source": str(source_root), "files": entries}


def _link_or_copy_tree(source_root: Path, staging: Path) -> None:
    """Mirror a directory tree with hardlinks (fallback: copy) on one volume."""

    for root, _dirs, files in os.walk(source_root, followlinks=False):
        relative = Path(root).relative_to(source_root)
        target_dir = staging / relative
        target_dir.mkdir(parents=True, exist_ok=True)
        for name in files:
            source = Path(root) / name
            destination = target_dir / name
            try:
                os.link(source, destination)
            except OSError:
                shutil.copy2(source, destination)


def _ensure_read_only_bash_mirror(bash: str) -> tuple[str | None, str | None]:
    """Build a same-volume hardlink mirror of Git for read-only Bash.

    Cygwin's shared directory object name is a hash of the DLL installation
    path only, shared with every Git Bash in the Windows session. A Low-
    integrity read-only token cannot write into the Medium object held by a
    host or workspace-write Bash. Launching the mirror from a different path
    gives read-only runs their own namespace, which only Low tokens ever use.
    """

    source_root = _git_root_for_bash(bash)
    if source_root is None:
        return None, None
    resolved_bash = Path(bash).resolve()
    try:
        relative_bash = resolved_bash.relative_to(source_root)
    except ValueError:
        return None, f"bash is outside the Git root: {bash}"
    destination = su.read_only_bash_dir()
    signature = _mirror_source_signature(source_root)
    marker = destination / _READ_ONLY_BASH_MARKER
    mirror_bash = destination / relative_bash
    if mirror_bash.is_file():
        try:
            existing = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            existing = None
        if existing == signature:
            return str(mirror_bash), None

    print(f"building isolated read-only bash mirror on {destination} ...", flush=True)
    staging = destination.parent / f".{destination.name}.tmp-{os.getpid()}"
    try:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True, exist_ok=True)
        _link_or_copy_tree(source_root, staging)
        (staging / _READ_ONLY_BASH_MARKER).write_text(
            json.dumps(signature), encoding="utf-8"
        )
        if not (staging / relative_bash).is_file():
            shutil.rmtree(staging, ignore_errors=True)
            return None, f"mirror is missing {relative_bash}"
        if destination.exists():
            shutil.rmtree(destination, ignore_errors=True)
        os.replace(staging, destination)
    except (OSError, shutil.Error) as exc:
        shutil.rmtree(staging, ignore_errors=True)
        return None, f"{type(exc).__name__}: {exc}"
    return str(destination / relative_bash), None


def _smoke(
    workspace: str,
    pnpm_roots: list[Path] | None = None,
    *,
    protected_paths: list[str] | None = None,
    offline: bool = False,
    profile: str | None = None,
    read_only_bash: str | None = None,
) -> dict:
    """Verify stdout, writes, fence, read-only mode, controlled paths, network."""

    result: dict = {
        "stdout": False,
        "workspace_write": False,
        "fence": False,
        "read_only_stdout": False,
        "read_only_blocked": False,
        "read_only_temp_write": False,
        "read_only_bash_stdout": None,
        "read_only_bash_blocked": None,
        "pnpm_store_read": None,
        "control_plane_protected": None,
        "network_blocked": None,
        "exit_codes": {},
        "detail": "",
    }
    code, text = _sandbox_run(
        ["cmd.exe", "/c", f"echo {_SMOKE_MARKER}"], cwd=workspace
    )
    result["exit_codes"]["stdout"] = code
    result["stdout"] = code == 0 and _SMOKE_MARKER in text
    if not result["stdout"]:
        result["detail"] = text.strip()[-1200:]

    probe_file = _pnpm_store_probe_file(pnpm_roots or [])
    if probe_file is not None:
        code, _text = _sandbox_run(
            ["cmd.exe", "/c", "certutil", "-hashfile", str(probe_file), "SHA1"],
            cwd=workspace,
        )
        result["exit_codes"]["pnpm_store_read"] = code
        result["pnpm_store_read"] = code == 0

    probe = Path(workspace) / f".deepcode-sandbox-smoke-{os.getpid()}.txt"
    code, _text = _sandbox_run(_powershell_write_argv(probe), cwd=workspace)
    result["exit_codes"]["workspace_write"] = code
    result["workspace_write"] = code == 0 and probe.is_file()
    try:
        probe.unlink()
    except OSError:
        pass

    read_only_env = {"DEEPCODE_SANDBOX_MODE": "readonly"}
    code, text = _sandbox_run(
        ["cmd.exe", "/c", f"echo {_SMOKE_MARKER}"],
        cwd=workspace,
        env_extra=read_only_env,
    )
    result["exit_codes"]["read_only_stdout"] = code
    result["read_only_stdout"] = code == 0 and _SMOKE_MARKER in text
    if not result["read_only_stdout"] and not result["detail"]:
        result["detail"] = text.strip()[-1200:]
    ro_probe = Path(workspace) / (
        f".deepcode-sandbox-smoke-readonly-{os.getpid()}.txt"
    )
    code, _text = _sandbox_run(
        _powershell_write_argv(ro_probe),
        cwd=workspace,
        env_extra=read_only_env,
    )
    result["exit_codes"]["read_only_blocked"] = code
    result["read_only_blocked"] = code != 0 and not ro_probe.is_file()
    if not result["read_only_blocked"]:
        result["detail"] = "read-only smoke: workspace write was not denied"
    try:
        ro_probe.unlink()
    except OSError:
        pass
    temp_dir = (
        Path(profile or su.default_profile_path()) / "AppData" / "Local" / "Temp"
    )
    temp_probe = temp_dir / f"deepcode-sandbox-smoke-temp-{os.getpid()}.txt"
    code, _text = _sandbox_run(
        _powershell_write_argv(temp_probe),
        cwd=workspace,
        env_extra=read_only_env,
    )
    result["exit_codes"]["read_only_temp_write"] = code
    result["read_only_temp_write"] = code == 0 and temp_probe.is_file()
    if not result["read_only_temp_write"]:
        result["detail"] = (
            "read-only smoke: temp write failed (profile capability missing)"
        )
    try:
        temp_probe.unlink()
    except OSError:
        pass

    bash = (
        read_only_bash
        if read_only_bash and Path(read_only_bash).is_file()
        else _bash_executable()
    )
    if bash:
        code, text = _sandbox_run(
            [bash, "-c", f"echo {_SMOKE_MARKER}"],
            cwd=workspace,
            env_extra=read_only_env,
        )
        result["exit_codes"]["read_only_bash_stdout"] = code
        result["read_only_bash_stdout"] = code == 0 and _SMOKE_MARKER in text
        if not result["read_only_bash_stdout"] and not result["detail"]:
            result["detail"] = text.strip()[-1200:]
        ro_bash_probe = Path(workspace) / (
            f".deepcode-sandbox-smoke-readonly-bash-{os.getpid()}.txt"
        )
        code, _text = _sandbox_run(
            [
                bash,
                "-c",
                f"printf x > {ro_bash_probe.name}",
            ],
            cwd=workspace,
            env_extra=read_only_env,
        )
        result["exit_codes"]["read_only_bash_blocked"] = code
        result["read_only_bash_blocked"] = code != 0 and not ro_bash_probe.is_file()
        if not result["read_only_bash_blocked"]:
            result["detail"] = "read-only smoke: bash workspace write was not denied"
        try:
            ro_bash_probe.unlink()
        except OSError:
            pass

    outside = Path(os.environ.get("TEMP") or os.path.expanduser("~")) / (
        f"deepcode-sandbox-fence-{os.getpid()}.txt"
    )
    code, _text = _sandbox_run(_powershell_write_argv(outside), cwd=workspace)
    result["exit_codes"]["fence"] = code
    result["fence"] = code != 0 and not outside.exists()
    try:
        outside.unlink()
    except OSError:
        pass

    if protected_paths:
        all_denied = True
        for protected in protected_paths:
            code, text = _sandbox_run(
                _protected_probe_argv(Path(protected)), cwd=workspace
            )
            result["exit_codes"][f"protected:{protected}"] = code
            denied = (
                "deepcode-protected-denied" in text
                and "deepcode-protected-writable" not in text
            )
            if not denied:
                all_denied = False
                result["detail"] = (
                    f"control-plane path writable by sandbox: {protected}"
                )
        result["control_plane_protected"] = all_denied

    if offline:
        code, text = _sandbox_run(
            _network_probe_argv(), cwd=workspace, timeout=60
        )
        result["exit_codes"]["network_blocked"] = code
        blocked = (
            "deepcode-network-blocked" in text
            and "deepcode-network-open" not in text
        )
        result["network_blocked"] = blocked
        if not blocked:
            result["detail"] = (
                "offline smoke: outbound connection was not blocked"
            )
    return result


# ── Commands ────────────────────────────────────────────────────────────


def _setup(args: argparse.Namespace) -> int:
    if not is_admin():
        print(
            "setting up the sandbox user needs administrator rights.\n"
            "Open a terminal as Administrator and run:\n"
            "  deepcode sandbox-user setup\n"
            "(Creating a local account and changing NTFS/firewall rules is the "
            "one privileged step; nothing else in this backend needs elevation.)",
            file=sys.stderr,
        )
        return 2
    username = (args.user or su.sandbox_username()).strip()
    if not su.valid_username(username):
        print(
            f"'{username}' is not a usable local account name (letters, digits, "
            "dot, dash, underscore; max 20 characters).",
            file=sys.stderr,
        )
        return 2
    workspaces = [str(Path(path).expanduser().resolve()) for path in args.workspace]
    for workspace in workspaces:
        if not Path(workspace).is_dir():
            print(f"workspace does not exist: {workspace}", file=sys.stderr)
            return 2
    existing_state = su.read_state() or {}
    if args.network:
        network_mode = args.network
    elif args.offline:
        network_mode = "offline"
    else:
        prior = str(existing_state.get("network_mode") or "").strip().lower()
        if prior not in ("online", "offline"):
            prior = (
                "offline"
                if str(existing_state.get("firewall") or "").strip().lower()
                == "offline"
                else "online"
            )
        network_mode = prior
    protected, protect_detail = su.protect_state_location()
    if not protected:
        print(
            "could not protect the setup state directory "
            f"({su.state_path().parent}): {protect_detail}",
            file=sys.stderr,
        )
        return 1

    password = _password()
    created, status = _create_or_reset_user(username, password)
    if not created:
        print(
            f"could not create/reset the local account '{username}' "
            f"(status {status}: {_net_hint(status)}).",
            file=sys.stderr,
        )
        return 1
    sid = su.lookup_sid(username)
    if not sid or not su.valid_sid(sid):
        print(
            f"the account '{username}' was created but its SID could not be "
            "resolved; run `deepcode sandbox-user status`.",
            file=sys.stderr,
        )
        return 1
    print("ensuring the sandbox account is in the local Users group ...", flush=True)
    users_ok, users_detail = _ensure_users_group_membership(username)
    if not users_ok:
        print(
            f"could not add '{username}' to the Users group: "
            f"{users_detail or 'PowerShell failed'}",
            file=sys.stderr,
        )
        return 1

    try:
        print("preparing the relay runtime ...", flush=True)
        relay_python = _install_runtime()
    except (OSError, shutil.Error) as exc:
        print(f"could not install the relay runtime: {exc}", file=sys.stderr)
        return 1

    shared = su.io_dir()
    shared.mkdir(parents=True, exist_ok=True)
    host_sid = su.current_user_sid()
    if not host_sid:
        print("could not resolve the invoking user SID", file=sys.stderr)
        return 1
    ok, detail = _icacls(
        su.io_dir_acl_command(str(shared), host_sid, sid)
    )
    if not ok:
        print(
            f"could not harden the IO directory ACL: {detail}",
            file=sys.stderr,
        )
        return 1
    ok, _detail = _icacls(
        ["icacls", str(relay_python.parent), "/grant", f"*{sid}:(OI)(CI)RX"],
        timeout=600,
    )
    if not ok:
        print("could not make the relay runtime readable by the sandbox user", file=sys.stderr)
        return 1

    # An inheritable grant on a large existing tree makes Windows propagate the
    # ACE to every child, which can take minutes on a workspace like this one;
    # the default 120s bound is too tight and aborts a grant that is working.
    grant_failures: list[str] = []
    for workspace in workspaces:
        print(f"checking workspace {workspace} ...", flush=True)
        problem = _ensure_workspace_grant(
            workspace,
            account_sid=sid,
            username=username,
            timeout=1800,
        )
        if problem:
            grant_failures.append(f"{workspace}: {problem}")
    if grant_failures:
        for failure in grant_failures:
            print(f"workspace grant failed — {failure}", file=sys.stderr)
        return 1

    # Isolated worktrees live outside the repository; grant their roots so
    # sub-agents keep working under the fence. Best effort: a root that cannot
    # be created only disables isolation, it does not weaken the fence.
    worktree_roots: list[str] = []
    seen: set[str] = set()
    worktree_warnings: list[str] = []
    for workspace in workspaces:
        for root in _worktree_roots(workspace):
            key = os.path.normcase(str(root))
            if key in seen:
                continue
            seen.add(key)
            try:
                root.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                worktree_warnings.append(f"{root}: {exc}")
                continue
            problem = _ensure_workspace_grant(
                str(root),
                account_sid=sid,
                username=username,
                timeout=600,
            )
            if problem:
                worktree_warnings.append(f"{root}: {problem}")
            else:
                worktree_roots.append(str(root))
    for warning in worktree_warnings:
        print(f"worktree root skipped — {warning}", file=sys.stderr)

    # Host-owned control-plane paths must stay outside the sandbox's write
    # grants even though their parent workspace is writable.
    protected_paths: list[str] = []
    for workspace in workspaces:
        for path in _protected_control_paths(workspace):
            print(f"protecting control-plane path {path} ...", flush=True)
            # Replace any earlier deny ACE so a tightened mask is applied.
            _icacls(su.protected_path_remove_command(str(path), sid), timeout=30)
            ok, detail = _icacls(
                su.protected_path_deny_command(str(path), sid), timeout=120
            )
            if not ok:
                print(
                    f"could not protect control-plane path {path}: {detail}",
                    file=sys.stderr,
                )
                return 1
            protected_paths.append(str(path))

    # The workspace venv resolves its stdlib through a base interpreter under
    # the invoking user's profile; without read access, every `python` call a
    # sandboxed command makes dies. Grant exactly that base directory (RX —
    # never write), not the profile around it.
    runtime_roots: list[str] = []
    for root in _interpreter_roots():
        if _has_read_grant(str(root), sid, username):
            print(f"python runtime {root} is already readable", flush=True)
            runtime_roots.append(str(root))
            continue
        print(f"granting read access to the python runtime {root} ...", flush=True)
        ok, detail = _icacls(
            ["icacls", str(root), "/grant", f"*{sid}:(OI)(CI)RX"], timeout=900
        )
        if ok:
            runtime_roots.append(str(root))
        else:
            print(
                f"python runtime skipped — {root}: {detail or 'icacls failed'}",
                file=sys.stderr,
            )

    # pnpm installs node_modules through hardlinks into a content-addressed
    # store under the host profile; the hardlinks share the store file's NTFS
    # descriptor, so the workspace Modify grant never reaches them. Without an
    # RX ACE on the store every pnpm/node read fails EPERM/EACCES. Discover
    # from `.modules.yaml` (including nested projects) plus the default store.
    pnpm_store_roots: list[str] = []
    pnpm_failures: list[str] = []
    for root in _pnpm_store_roots(workspaces):
        if _has_read_grant(str(root), sid, username):
            print(f"pnpm store {root} is already readable", flush=True)
            pnpm_store_roots.append(str(root))
            continue
        print(f"granting read access to the pnpm store {root} ...", flush=True)
        ok, detail = _icacls(
            su.workspace_read_grant_command(str(root), sid), timeout=1800
        )
        if ok:
            pnpm_store_roots.append(str(root))
        else:
            pnpm_failures.append(f"{root}: {detail or 'icacls failed'}")
    if pnpm_failures:
        for failure in pnpm_failures:
            print(f"pnpm store grant failed — {failure}", file=sys.stderr)
        return 1

    # The sandbox profile's own capability lets a restricted-token child keep
    # writing temp/cache files there; read-only runs carry ONLY this one, so
    # the workspace stays denied. Ensure the profile temp exists first.
    profile_root = su.default_profile_path(username)
    profile_temp = profile_root / "AppData" / "Local" / "Temp"
    try:
        profile_temp.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(
            f"could not create the sandbox profile temp directory {profile_temp}: {exc}",
            file=sys.stderr,
        )
        return 1
    low_ok, low_detail = _ensure_profile_low_integrity(str(profile_root))
    if not low_ok:
        print(
            f"could not mark the sandbox profile Low integrity: "
            f"{low_detail or 'icacls failed'}",
            file=sys.stderr,
        )
        return 1
    profile_cap = existing_state.get("profile_capability_sid")
    if not su.valid_sid(profile_cap or ""):
        profile_cap = su.new_capability_sid()
    if not _has_modify_grant(str(profile_root), profile_cap, profile_cap):
        print(f"granting profile capability on {profile_root} ...", flush=True)
        ok, detail = _grant_capability(str(profile_root), profile_cap, timeout=1800)
        if not ok:
            print(
                f"profile capability grant failed — {detail or 'ACL update failed'}",
                file=sys.stderr,
            )
            return 1

    read_only_bash: str | None = None
    source_bash = _bash_executable()
    if source_bash:
        print("preparing the isolated read-only bash mirror ...", flush=True)
        read_only_bash, mirror_error = _ensure_read_only_bash_mirror(source_bash)
        if mirror_error:
            print(
                f"could not prepare the read-only bash mirror: {mirror_error}",
                file=sys.stderr,
            )
            return 1

    # The launcher refuses to run unless the state says ready; the smoke test
    # is the event that decides. Keep it ready for the test, then finalize.
    state = {
        "version": su.STATE_VERSION,
        "username": username,
        "sid": sid,
        "profile": str(su.default_profile_path(username)),
        "io_dir": str(shared),
        "relay_python": str(relay_python),
        "workspaces": workspaces,
        "worktree_roots": worktree_roots,
        "runtime_roots": runtime_roots,
        "pnpm_store_roots": pnpm_store_roots,
        "protected_paths": protected_paths,
        "profile_capability_sid": profile_cap,
        "read_only_bash": read_only_bash,
        "network_mode": network_mode,
        "firewall": "pending",
        "smoke": None,
        "git": None,
        "ready": True,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    su.write_credential(username, password)
    credential_ok, credential_detail = su.protect_credential_location()
    if not credential_ok:
        print(
            f"could not protect the credential file: {credential_detail}",
            file=sys.stderr,
        )
        return 1
    su.write_state(state)

    firewall_ok = True
    if network_mode == "offline":
        ok, detail = _install_firewall(sid)
        state["firewall"] = "offline" if ok else f"failed: {detail}"
        firewall_ok = ok
    else:
        removed = _remove_firewall()
        state["firewall"] = "online"
        if not removed:
            print(
                "warning: could not remove an old sandbox firewall rule",
                file=sys.stderr,
            )
    su.write_state(state)

    print("running the smoke test ...", flush=True)
    smoke = _smoke(
        workspaces[0],
        [Path(root) for root in pnpm_store_roots],
        protected_paths=protected_paths,
        offline=network_mode == "offline",
        profile=str(profile_root),
        read_only_bash=read_only_bash,
    )
    state["smoke"] = smoke
    state["ready"] = (
        smoke["stdout"]
        and smoke["workspace_write"]
        and smoke["fence"]
        and smoke.get("read_only_stdout")
        and smoke.get("read_only_blocked")
        and smoke.get("read_only_temp_write")
        and smoke.get("read_only_bash_stdout") is not False
        and smoke.get("read_only_bash_blocked") is not False
        and smoke.get("pnpm_store_read") is not False
        and smoke.get("control_plane_protected") is not False
        and smoke.get("network_blocked") is not False
    )
    if state["ready"]:
        # Only meaningful once the account can actually run commands.
        state["git"] = _configure_git(workspaces[0])
    state["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    su.write_state(state)
    legacy_state = su.legacy_state_path()
    if legacy_state != su.state_path() and legacy_state.is_file():
        try:
            legacy_state.unlink()
        except OSError:
            pass

    print("")
    print("DEEPCODE sandbox user")
    print(f"  account        {username} ({sid})")
    print(f"  relay runtime  {relay_python}")
    print(f"  io directory   {shared}")
    for workspace in workspaces:
        print(f"  workspace      {workspace}  (granted: modify)")
    for root in worktree_roots:
        print(f"  worktrees      {root}  (granted: modify)")
    for root in runtime_roots:
        print(f"  python runtime {root}  (granted: read)")
    for root in pnpm_store_roots:
        print(f"  pnpm store     {root}  (granted: read)")
    for path in protected_paths:
        print(f"  control path   {path}  (write denied)")
    git = state.get("git") or {}
    if git:
        print(
            "  git            "
            f"safe.directory {'ok' if git.get('safe_directory') else 'FAILED'} · "
            f"identity {'configured' if git.get('identity') else 'absent'}"
            + (f" ({git['detail']})" if git.get("detail") else "")
        )
    print(f"  network        {network_mode}")
    print(f"  firewall       {state['firewall']}")
    if network_mode == "online":
        print(
            "                 online = egress proxy only (raw sockets can bypass); "
            "use --network offline for the OS firewall fence"
        )
    print(f"  capability     profile SID {profile_cap}")
    print(
        "  smoke test     "
        f"stdout {'ok' if smoke['stdout'] else 'FAILED'} · "
        f"workspace write {'ok' if smoke['workspace_write'] else 'FAILED'} · "
        f"outside write {'denied (ok)' if smoke['fence'] else 'NOT DENIED (FAILED)'}"
        + f" · read-only {'denied (ok)' if smoke.get('read_only_blocked') else 'WRITABLE (FAILED)'}"
        + f" · read-only temp {'ok' if smoke.get('read_only_temp_write') else 'FAILED'}"
        + (
            f" · pnpm store read {'ok' if smoke.get('pnpm_store_read') else 'FAILED'}"
            if smoke.get("pnpm_store_read") is not None
            else ""
        )
        + (
            f" · control paths {'denied (ok)' if smoke.get('control_plane_protected') else 'WRITABLE (FAILED)'}"
            if smoke.get("control_plane_protected") is not None
            else ""
        )
        + (
            f" · offline net {'blocked (ok)' if smoke.get('network_blocked') else 'NOT BLOCKED (FAILED)'}"
            if smoke.get("network_blocked") is not None
            else ""
        )
    )
    if not state["ready"]:
        print("")
        print("The backend is NOT ready. Fix the failing smoke test, then run")
        print("`deepcode sandbox-user setup` again. Diagnostics:")
        if smoke.get("detail"):
            print(smoke["detail"])
        return 1
    if not firewall_ok:
        print("")
        print("The offline firewall rule could not be installed; fix the")
        print("firewall error above and re-run setup.")
        return 1
    print("")
    print("Ready. Activate it in the environment that launches the service:")
    print("  DEEPCODE_SANDBOX_BACKEND=sandbox-user")
    print("then restart the DEEPCODE service. `deepcode doctor` will report")
    print("`filesystem fence: YES` once it is in force.")
    return 0


def _workspace_acl(username: str, workspace: str) -> str:
    ok, text = _icacls(["icacls", workspace], timeout=30)
    if not ok:
        return "unreadable"
    return "granted" if username.lower() in text.lower() else "missing"


def _status(args: argparse.Namespace) -> int:
    status = su.sandbox_user_status()
    diagnostics = su.sandbox_user_diagnostics()
    status["diagnostics"] = diagnostics
    if args.json:
        print(json.dumps(status, indent=2, ensure_ascii=False))
        return 0 if status["ready"] and diagnostics.get("ok") else 1
    workspaces = status.get("workspaces") or []
    print("")
    print("DEEPCODE sandbox user (Windows write fence)")
    print(f"  backend requested  {'yes' if status['backend_requested'] else 'no'}")
    print(f"  account            {status['username']}"
          + (f" ({status['sid']})" if status.get("sid") else ""))
    print(f"  account exists     {_yes_no(status.get('account_exists'))}")
    if status.get("sid_matches_account") is not None:
        print(f"  SID matches account {_yes_no(status.get('sid_matches_account'))}")
    state_line = (
        "present" if status["state_present"] else "absent"
    ) + (f" ({status.get('state_source')})" if status.get("state_source") else "")
    if status.get("legacy_state_present"):
        state_line += (
            " · legacy state present"
            + (" (diverged)" if status.get("legacy_state_diverged") else "")
        )
    print(f"  setup state        {state_line}")
    print(f"  credential         {'present (DPAPI)' if status['credential_present'] else 'absent'}")
    print(f"  ready              {'YES' if status['ready'] else 'no'}")
    if status.get("relay_python"):
        print(f"  relay runtime      {status['relay_python']}"
              f" ({'ok' if Path(status['relay_python']).is_file() else 'MISSING'})")
    if status.get("io_dir"):
        print(f"  io directory       {status['io_dir']}")
    if workspaces:
        print("  workspace grants")
        for workspace in workspaces:
            print(f"    {workspace}  → {_workspace_acl(status['username'], workspace)}")
    for root in status.get("worktree_roots") or []:
        print(f"    {root}  → {_workspace_acl(status['username'], root)}  (worktrees)")
    for root in status.get("runtime_roots") or []:
        print(f"    {root}  → {_workspace_acl(status['username'], root)}  (python, read)")
    for root in status.get("pnpm_store_roots") or []:
        print(f"    {root}  → {_workspace_acl(status['username'], root)}  (pnpm store, read)")
    protected_checks = (diagnostics.get("checks") or {}).get("protected_paths") or {}
    if status.get("protected_paths"):
        print("  control paths")
        for path in status["protected_paths"]:
            print(
                f"    {path}  → "
                f"{'write denied' if protected_checks.get(path) else 'NOT PROTECTED'}"
            )
    git = status.get("git") or {}
    if git:
        print(
            "  git                "
            f"safe.directory {'ok' if git.get('safe_directory') else 'FAILED'} · "
            f"identity {'configured' if git.get('identity') else 'absent'}"
        )
    if status.get("restricted_token_ready") is not None:
        print(
            "  restricted token   "
            + ("ready" if status.get("restricted_token_ready") else "not configured (re-run setup)")
        )
    if status.get("profile_low_integrity") is not None:
        print(
            "  profile integrity  "
            + (
                "low (ok)"
                if status.get("profile_low_integrity")
                else (
                    "unknown (needs elevation to verify)"
                    if status.get("profile_low_integrity") is None
                    else "NOT LOW (FAILED)"
                )
            )
        )
    smoke = status.get("smoke") or {}
    if smoke:
        smoke_line = (
            "  smoke              "
            f"stdout {'ok' if smoke.get('stdout') else 'FAILED'} · "
            f"workspace write {'ok' if smoke.get('workspace_write') else 'FAILED'} · "
            f"outside write {'denied (ok)' if smoke.get('fence') else 'NOT DENIED (FAILED)'}"
        )
        if smoke.get("read_only_blocked") is not None:
            smoke_line += (
                " · read-only "
                f"{'denied (ok)' if smoke.get('read_only_blocked') else 'WRITABLE (FAILED)'}"
            )
        if smoke.get("read_only_temp_write") is not None:
            smoke_line += (
                " · read-only temp "
                f"{'ok' if smoke.get('read_only_temp_write') else 'FAILED'}"
            )
        if smoke.get("read_only_bash_stdout") is not None:
            smoke_line += (
                " · read-only bash "
                + (
                    "ok"
                    if smoke.get("read_only_bash_stdout")
                    and smoke.get("read_only_bash_blocked") is not False
                    else "FAILED"
                )
            )
        if smoke.get("control_plane_protected") is not None:
            smoke_line += (
                " · control paths "
                f"{'denied (ok)' if smoke.get('control_plane_protected') else 'WRITABLE (FAILED)'}"
            )
        if smoke.get("network_blocked") is not None:
            smoke_line += (
                " · offline net "
                f"{'blocked (ok)' if smoke.get('network_blocked') else 'NOT BLOCKED (FAILED)'}"
            )
        print(smoke_line)
    if status.get("network_mode"):
        print(f"  network            {status['network_mode']}")
    if status.get("firewall"):
        print(f"  firewall           {status['firewall']}")
    job = status.get("job_limits") or {}
    if job:
        print(
            "  job limits         "
            f"processes {job.get('processes', 0) or 'unlimited'} · "
            f"memory {job.get('memory_mb', 0) or 'unlimited'} MB · "
            f"cpu {job.get('cpu_seconds', 0) or 'unlimited'} s"
        )
    issues = diagnostics.get("issues") or []
    if issues:
        print("  diagnostics")
        for issue in issues:
            print(f"    ! {issue}")
    if not status["state_present"]:
        print("")
        print("Not set up. From an elevated terminal run:")
        print("  deepcode sandbox-user setup -C <workspace>")
    elif not status["ready"]:
        print("")
        print("Not ready. Re-run `deepcode sandbox-user setup` while elevated.")
    else:
        print("")
        print("Activate with DEEPCODE_SANDBOX_BACKEND=sandbox-user in the")
        print("environment that launches the service, then restart the service.")
    return 0


def _uninstall(args: argparse.Namespace) -> int:
    if not is_admin():
        print("removing the sandbox account needs administrator rights.", file=sys.stderr)
        return 2
    state = su.read_state()
    if state is None:
        print(
            "sandbox-user setup state is missing or corrupt; refusing to "
            "remove anything.",
            file=sys.stderr,
        )
        return 1
    try:
        validated = su.validate_uninstall_state(state)
    except ValueError as exc:
        print(f"refusing to uninstall: {exc}", file=sys.stderr)
        return 1
    username = validated["username"]
    sid = validated["sid"]
    _remove_firewall()
    for path in validated.get("protected_paths") or []:
        _icacls(su.protected_path_remove_command(path, sid))
    profile_cap = validated.get("profile_capability_sid")
    if su.valid_sid(profile_cap or ""):
        profile_root = su.default_profile_path(username)
        _remove_capability(str(profile_root), profile_cap)
    for path in (
        validated["workspaces"]
        + validated["worktree_roots"]
        + validated["runtime_roots"]
        + validated["pnpm_store_roots"]
    ):
        _icacls(su.grant_remove_command(path, sid))
    _remove_profile(sid)
    ok, status = _delete_user(username)
    for path in (su.io_dir(), _runtime_dir(), su.read_only_bash_dir()):
        if su.safe_rmtree_path(path):
            shutil.rmtree(path, ignore_errors=True)
    removed = {su.credential_path(), su.state_path(), su.legacy_state_path()}
    for path in removed:
        try:
            path.unlink()
        except OSError:
            pass
    if not ok and status != _NERR_USER_NOT_FOUND:
        print(
            f"could not delete the account '{username}' (status {status}: "
            f"{_net_hint(status)}). Stop the DEEPCODE service and retry.",
            file=sys.stderr,
        )
        return 1
    print(f"Removed the sandbox user '{username}' and its grants.")
    return 0


def _yes_no(value: object) -> str:
    return {True: "yes", False: "no", None: "unknown"}.get(value, "unknown")


def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="deepcode sandbox-user",
        description=(
            "Manage the Windows sandbox-user backend: a dedicated local "
            "account whose NTFS grants give shell commands a real filesystem "
            "write fence while keeping normal tool compatibility."
        ),
    )
    sub = parser.add_subparsers(dest="command")

    status = sub.add_parser("status", help="report the setup state (read-only)")
    status.add_argument("--json", action="store_true")

    setup = sub.add_parser(
        "setup", help="create the account, grants and runtime (needs elevation)"
    )
    setup.add_argument(
        "-C",
        "--workspace",
        action="append",
        default=None,
        help="workspace the sandbox user may write (repeatable; default: cwd)",
    )
    setup.add_argument(
        "--user", default=None, help=f"local account name (default: {su.DEFAULT_USERNAME})"
    )
    setup.add_argument(
        "--offline",
        action="store_true",
        help="alias for --network offline (block outbound via firewall rule)",
    )
    setup.add_argument(
        "--network",
        choices=("online", "offline"),
        default=None,
        help=(
            "sandbox network mode: online (egress proxy, best-effort) or offline "
            "(OS firewall block for the sandbox SID); default keeps the current mode"
        ),
    )

    uninstall = sub.add_parser("uninstall", help="remove the account and grants")
    uninstall.set_defaults(command="uninstall")

    args = parser.parse_args(argv)
    if args.command is None:
        args = parser.parse_args(["status"])
    if args.command == "setup":
        if not args.workspace:
            args.workspace = [os.getcwd()]
        return _setup(args)
    if args.command == "uninstall":
        return _uninstall(args)
    return _status(args)


__all__ = ["run"]


if __name__ == "__main__":
    raise SystemExit(run())
