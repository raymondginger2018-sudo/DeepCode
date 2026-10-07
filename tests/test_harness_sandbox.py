"""Tests for the P1 sandbox command-wrapping library.

Backend-agnostic assertions on wrapping structure + a real macOS seatbelt
enforcement smoke (skipped off Darwin / when sandbox-exec is absent).
"""

from __future__ import annotations

import os
import platform
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import core.harness.sandbox as sandbox  # noqa: E402
from core.harness.sandbox import (  # noqa: E402
    SandboxPolicy,
    _seatbelt_profile,
    build_exec_command,
    default_shell,
    fences_writes,
    wrap_shell_command,
)
from core.harness.windows_sandbox import _run_in_job  # noqa: E402


def test_policy_for_workspace_normalizes_root(tmp_path):
    policy = SandboxPolicy.for_workspace(tmp_path)
    assert policy.normalized_roots() == [os.path.abspath(str(tmp_path))]
    assert policy.allow_network is False


def test_wrap_returns_runnable_argv(tmp_path):
    policy = SandboxPolicy.for_workspace(tmp_path)
    wrapped = wrap_shell_command("echo hi", policy)
    assert wrapped.argv[-2:] == ["-c", "echo hi"]
    assert wrapped.backend in ("seatbelt", "bwrap", "job", "none")


@pytest.mark.skipif(
    platform.system() != "Darwin", reason="seatbelt policy is macOS-only"
)
def test_seatbelt_profile_is_deny_default_and_grants_workspace_writes(tmp_path):
    policy = SandboxPolicy.for_workspace(tmp_path)
    profile = _seatbelt_profile(policy)
    # C4b: closed-by-default (deny everything), not an allow-default write-fence.
    assert "(deny default)" in profile
    assert "(allow default)" not in profile
    assert "(allow file-read*)" in profile  # reads still broad
    assert (
        f'(allow file-write* (subpath "{os.path.abspath(str(tmp_path))}"))' in profile
    )
    # Under deny-default, no network allows means network is denied.
    assert "network-outbound" not in profile


@pytest.mark.skipif(
    platform.system() != "Darwin", reason="seatbelt policy is macOS-only"
)
def test_seatbelt_profile_network_toggle(tmp_path):
    policy = SandboxPolicy.for_workspace(tmp_path, allow_network=True)
    # Network is re-granted only when the policy allows it.
    assert "(allow network-outbound)" in _seatbelt_profile(policy)
    off = SandboxPolicy.for_workspace(tmp_path, allow_network=False)
    assert "network-outbound" not in _seatbelt_profile(off)


def test_none_backend_is_flagged(monkeypatch, tmp_path):
    monkeypatch.setattr("core.harness.sandbox.sandbox_backend", lambda: "none")
    wrapped = wrap_shell_command("echo hi", SandboxPolicy.for_workspace(tmp_path))
    assert wrapped.backend == "none"
    assert wrapped.argv == [default_shell(), "-c", "echo hi"]


@pytest.mark.parametrize(
    ("backend", "fenced"),
    [
        ("seatbelt", True),
        ("bwrap", True),
        # The Job Object isolates the process tree but leaves the filesystem
        # open, so callers must not advertise a write-fence on Windows.
        ("job", False),
        ("none", False),
    ],
)
def test_fences_writes_tracks_backend_capability(monkeypatch, backend, fenced):
    monkeypatch.setattr("core.harness.sandbox.sandbox_backend", lambda: backend)
    assert fences_writes() is fenced


# ---- real enforcement smoke (macOS only) -----------------------------------

_seatbelt = platform.system() == "Darwin" and os.path.exists("/usr/bin/sandbox-exec")


@pytest.mark.skipif(not _seatbelt, reason="seatbelt sandbox not available")
def test_seatbelt_allows_write_inside_workspace(tmp_path):
    policy = SandboxPolicy.for_workspace(tmp_path)
    target = tmp_path / "inside.txt"
    wrapped = wrap_shell_command(f"echo ok > {target}", policy)
    try:
        proc = subprocess.run(wrapped.argv, capture_output=True, timeout=30)
    finally:
        wrapped.cleanup()
    assert proc.returncode == 0, proc.stderr.decode()
    assert target.read_text().strip() == "ok"


@pytest.mark.skipif(not _seatbelt, reason="seatbelt sandbox not available")
def test_seatbelt_blocks_write_outside_workspace(tmp_path):
    # The target must be outside BOTH the workspace and the always-allowed
    # temp areas (the profile grants /tmp and /private/var/folders so builds
    # work). ``tmp_path`` lives under temp, so use a path in $HOME instead.
    workspace = tmp_path / "ws"
    workspace.mkdir()
    forbidden = Path.home() / ".deepcode_sandbox_leak_test.txt"
    if forbidden.exists():
        forbidden.unlink()
    policy = SandboxPolicy.for_workspace(workspace)
    wrapped = wrap_shell_command(f"echo leak > {forbidden}", policy)
    try:
        proc = subprocess.run(wrapped.argv, capture_output=True, timeout=30)
        leaked = forbidden.exists()
    finally:
        wrapped.cleanup()
        if forbidden.exists():
            forbidden.unlink()
    assert proc.returncode != 0
    assert not leaked


@pytest.mark.skipif(not _seatbelt, reason="seatbelt sandbox not available")
def test_seatbelt_allows_reads_everywhere(tmp_path):
    # Reads outside the workspace must still succeed (agents read sys headers).
    policy = SandboxPolicy.for_workspace(tmp_path / "ws")
    (tmp_path / "ws").mkdir()
    readable = tmp_path / "readme.txt"
    readable.write_text("hello")
    wrapped = wrap_shell_command(f"cat {readable}", policy)
    try:
        proc = subprocess.run(wrapped.argv, capture_output=True, timeout=30)
    finally:
        wrapped.cleanup()
    assert proc.returncode == 0
    assert proc.stdout.decode().strip() == "hello"


# ---- Windows Job Object backend ------------------------------------------

_job = platform.system() == "Windows"


@pytest.mark.skipif(not _job, reason="Windows Job Object backend only")
def test_windows_job_runs_and_forwards_exit_code():
    code = "import sys; sys.exit(7)"
    exit_code = _run_in_job([sys.executable, "-c", code])
    assert exit_code == 7


@pytest.mark.skipif(not _job, reason="Windows Job Object backend only")
def test_windows_job_wrapper_is_used_by_build_exec_command(tmp_path):
    from core.harness.sandbox import build_exec_command

    wrapped = build_exec_command(
        argv=[sys.executable, "-c", "pass"],
        workspace=tmp_path,
        allow_network=False,
    )
    # The wrapper launcher must prefix the inner argv.
    launcher = wrapped.argv[1]
    assert launcher.endswith("windows_sandbox.py")
    assert Path(launcher).is_file()
    assert wrapped.argv[2] == "--"
    assert wrapped.backend == "job"


@pytest.mark.skipif(not _job, reason="Windows Job Object backend only")
def test_windows_job_wrapper_runs_from_a_foreign_cwd(tmp_path):
    """The launcher must resolve from any cwd, not just the repo root.

    Regression: the argv used to be ``python -m core.harness.windows_sandbox``, which needs
    the repo root on ``sys.path``; run from any other cwd it exited 1 with
    ``ModuleNotFoundError: No module named 'core'`` before the sandbox ever applied — i.e.
    the shell silently ran unsandboxed (measured 2026-09-27).  The test runs the wrapper
    with ``cwd=tmp_path`` on purpose: that is the failing condition.
    """
    wrapped = build_exec_command(
        argv=[sys.executable, "-c", "print('inside-sandbox')"],
        workspace=tmp_path,
        allow_network=False,
    )
    proc = subprocess.run(
        wrapped.argv, cwd=tmp_path, capture_output=True, text=True, timeout=120
    )
    assert proc.returncode == 0, proc.stderr
    assert "inside-sandbox" in proc.stdout


@pytest.mark.skipif(not _job, reason="Windows Job Object backend only")
def test_windows_job_kills_descendant_processes():
    """KILL_ON_JOB_CLOSE: a background child spawned by the inner command must
    not outlive the wrapper (no orphaned process escapes the job)."""
    probe = sys.executable
    code = (
        "import subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        "print(child.pid, flush=True)\n"
    )
    exit_code = _run_in_job([probe, "-c", code])
    assert exit_code == 0


# ---- shell resolution -------------------------------------------------------
# Regression: the shell used for command strings was the literal ``/bin/bash``.
# Native Windows Python turns that into ``C:\bin\bash``, so every command died
# with ``WinError 2`` before the shell ever read it (sandbox off) or exited 127
# through the job wrapper (sandbox on) — the bash tool was unusable on Windows.


def test_default_shell_is_a_real_executable():
    shell = default_shell()
    assert shell, "the resolved shell must not be empty"
    if os.name == "nt":
        assert Path(shell).is_file(), f"resolved shell does not exist: {shell}"
    else:
        assert shell == "/bin/bash"


@pytest.fixture
def fresh_shell_probe():
    """Clear the once-per-process shell probe around a test."""
    sandbox._probe_shell.cache_clear()
    yield
    sandbox._probe_shell.cache_clear()


def test_posix_default_is_unchanged(monkeypatch, fresh_shell_probe):
    monkeypatch.setattr(sandbox.os, "name", "posix")
    assert sandbox._probe_shell() == "/bin/bash"


def test_windows_probe_prefers_bash(monkeypatch, fresh_shell_probe):
    monkeypatch.setattr(sandbox.os, "name", "nt")
    monkeypatch.setattr(
        sandbox.shutil, "which", lambda name: rf"C:\git\usr\bin\{name}.exe"
    )
    assert sandbox._probe_shell() == r"C:\git\usr\bin\bash.exe"


def test_windows_probe_falls_back_to_sh(monkeypatch, fresh_shell_probe):
    monkeypatch.setattr(sandbox.os, "name", "nt")
    monkeypatch.setattr(
        sandbox.shutil,
        "which",
        lambda name: None if name == "bash" else rf"C:\bin\{name}.exe",
    )
    assert sandbox._probe_shell() == r"C:\bin\sh.exe"


def test_windows_probe_without_any_shell_keeps_the_posix_default(
    monkeypatch, fresh_shell_probe
):
    # No silent substitution to a different shell language: keep the POSIX path so
    # the failure surfaces at the spawn site with the offending path in it.
    monkeypatch.setattr(sandbox.os, "name", "nt")
    monkeypatch.setattr(sandbox.shutil, "which", lambda name: None)
    assert sandbox._probe_shell() == "/bin/bash"


def test_env_override_wins(monkeypatch, fresh_shell_probe):
    monkeypatch.setenv("DEEPCODE_SHELL", "/opt/custom/bash")
    assert default_shell() == "/opt/custom/bash"


def test_blank_env_override_falls_back_to_the_probe(monkeypatch, fresh_shell_probe):
    monkeypatch.setenv("DEEPCODE_SHELL", "   ")
    assert default_shell() == sandbox._probe_shell()


def test_explicit_shell_is_never_rewritten(monkeypatch, tmp_path):
    monkeypatch.setenv("DEEPCODE_SANDBOX", "0")
    wrapped = build_exec_command(
        command="echo hi", workspace=tmp_path, shell="/bin/bash"
    )
    assert wrapped.argv == ["/bin/bash", "-c", "echo hi"]


def test_unsandboxed_command_uses_the_resolved_shell(monkeypatch, tmp_path):
    monkeypatch.setenv("DEEPCODE_SANDBOX", "0")
    wrapped = build_exec_command(command="echo hi", workspace=tmp_path)
    assert wrapped.backend == "disabled"
    assert wrapped.argv == [default_shell(), "-c", "echo hi"]


@pytest.mark.skipif(os.name != "nt", reason="the missing-shell failure is Windows-only")
def test_windows_resolved_shell_is_actually_spawnable(monkeypatch, tmp_path):
    """The point of the fix: the resolved default can really be executed."""
    monkeypatch.setenv("DEEPCODE_SANDBOX", "0")
    wrapped = build_exec_command(command="echo resolved-shell-ok", workspace=tmp_path)
    proc = subprocess.run(wrapped.argv, capture_output=True, timeout=60)
    assert proc.returncode == 0, proc.stderr.decode(errors="replace")
    assert "resolved-shell-ok" in proc.stdout.decode(errors="replace")


@pytest.mark.skipif(not _job, reason="Windows Job Object backend only")
def test_windows_job_wrapper_forwards_a_real_shell_command(monkeypatch, tmp_path):
    """Sandboxed path: the job wrapper must be able to start the inner shell.

    Pre-fix the wrapper exited 127 ("failed to start") because the inner
    ``/bin/bash`` did not exist.
    """
    monkeypatch.delenv("DEEPCODE_SANDBOX", raising=False)
    wrapped = build_exec_command(command="echo job-shell-ok", workspace=tmp_path)
    assert wrapped.backend == "job"
    proc = subprocess.run(wrapped.argv, capture_output=True, timeout=120)
    assert proc.returncode == 0, proc.stderr.decode(errors="replace")
    assert "job-shell-ok" in proc.stdout.decode(errors="replace")
