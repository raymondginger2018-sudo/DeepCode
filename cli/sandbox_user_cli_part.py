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

try:
    from .sandbox_user_cli_common import (
        _NERR_USER_NOT_FOUND,
        _SMOKE_MARKER,
        _bash_executable,
        _configure_git,
        _create_or_reset_user,
        _delete_user,
        _ensure_profile_low_integrity,
        _ensure_read_only_bash_mirror,
        _ensure_users_group_membership,
        _ensure_workspace_grant,
        _grant_capability,
        _has_modify_grant,
        _has_read_grant,
        _icacls,
        _install_firewall,
        _install_runtime,
        _interpreter_roots,
        _net_hint,
        _network_probe_argv,
        _password,
        _pnpm_store_probe_file,
        _pnpm_store_roots,
        _powershell_write_argv,
        _protected_control_paths,
        _protected_probe_argv,
        _remove_capability,
        _remove_firewall,
        _remove_profile,
        _runtime_dir,
        _sandbox_run,
        _worktree_roots,
        is_admin,
    )
except ImportError:
    from sandbox_user_cli import (
        _NERR_USER_NOT_FOUND,
        _SMOKE_MARKER,
        _bash_executable,
        _configure_git,
        _create_or_reset_user,
        _delete_user,
        _ensure_profile_low_integrity,
        _ensure_read_only_bash_mirror,
        _ensure_users_group_membership,
        _ensure_workspace_grant,
        _grant_capability,
        _has_modify_grant,
        _has_read_grant,
        _icacls,
        _install_firewall,
        _install_runtime,
        _interpreter_roots,
        _net_hint,
        _network_probe_argv,
        _password,
        _pnpm_store_probe_file,
        _pnpm_store_roots,
        _powershell_write_argv,
        _protected_control_paths,
        _protected_probe_argv,
        _remove_capability,
        _remove_firewall,
        _remove_profile,
        _runtime_dir,
        _sandbox_run,
        _worktree_roots,
        is_admin,
    )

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
