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

from .sandbox_user_cli_common import _NERR_USER_NOT_FOUND, _SMOKE_MARKER, _bash_executable, _configure_git, _create_or_reset_user, _delete_user, _ensure_profile_low_integrity, _ensure_read_only_bash_mirror, _ensure_users_group_membership, _ensure_workspace_grant, _grant_capability, _has_modify_grant, _has_read_grant, _icacls, _install_firewall, _install_runtime, _interpreter_roots, _net_hint, _network_probe_argv, _password, _pnpm_store_probe_file, _pnpm_store_roots, _powershell_write_argv, _protected_control_paths, _protected_probe_argv, _remove_capability, _remove_firewall, _remove_profile, _runtime_dir, _sandbox_run, _worktree_roots, is_admin, _FIREWALL_GROUP, _NERR_SUCCESS, _NERR_USER_EXISTS, _POWERSHELL, _READ_ONLY_BASH_MARKER, _RUNTIME_DIR_NAME, _UF_DONT_EXPIRE_PASSWD, _UF_SCRIPT, _USER_INFO_1, _USER_INFO_1003, _USER_PRIV_USER, _default_pnpm_store_root, _git_root_for_bash, _host_git_identity, _link_or_copy_tree, _mirror_source_signature, _netapi32, _run_ps, _runtime_python, _runtime_works, _workspace_store_dirs, _PNPM_SCAN_SKIP, _modules_store_dir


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



# ── Local account API (netapi32) ────────────────────────────────────────




















































# ── Relay runtime ───────────────────────────────────────────────────────










# ── Firewall ────────────────────────────────────────────────────────────






# ── Smoke tests ─────────────────────────────────────────────────────────
































# ── Commands ────────────────────────────────────────────────────────────














__all__ = ["run"]




from .sandbox_user_cli_part import _smoke, _setup, _workspace_acl, _status, _uninstall, _yes_no, run

if __name__ == "__main__":
    raise SystemExit(run())
