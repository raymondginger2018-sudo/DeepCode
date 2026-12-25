"""Opt-in Docker sandbox backend (OpenHarness' docker_backend, minimal form).

Selected only with ``DEEPCODE_SANDBOX_BACKEND=docker`` (or automatically when
Docker is available on a platform with no native backend). It runs the wrapped
argv in a throwaway container with the writable roots bind-mounted and the
network disabled unless the policy allows it.

Hardening (2026-12-21, mirrors the container-hardening ideas from
``openai/codex-security`` docker/ — Apache-2.0): drop all capabilities,
``no-new-privileges``, a seccomp profile that denies ptrace / process_vm_* /
module loading / mount (``sandbox_seccomp.json``), a pids limit, and a helper
that keeps credentials out of git URLs.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
from core.agent_runtime.processes import hidden_console_kwargs

DEFAULT_IMAGE = "python:3.12-slim"
SECCOMP_PROFILE = Path(__file__).resolve().with_name("sandbox_seccomp.json")
DEFAULT_PIDS_LIMIT = 512


def docker_binary() -> str | None:
    return shutil.which("docker")


def docker_available() -> bool:
    binary = docker_binary()
    if binary is None:
        return False
    try:
        result = subprocess.run(
            [binary, "info", "--format", "{{.ServerVersion}}"],
            capture_output=True,
            timeout=5,
            stdin=subprocess.DEVNULL,
            check=False,
            **hidden_console_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def credential_safe_git_url(url: str) -> str:
    """Strip any userinfo (``user:token@``) from a git URL; tokens never go in URLs."""

    text = str(url or "").strip()
    if not text or "://" not in text:
        return text
    parts = urlsplit(text)
    if "@" not in parts.netloc:
        return text
    host = parts.netloc.rsplit("@", 1)[-1]
    return urlunsplit((parts.scheme, host, parts.path, parts.query, parts.fragment))


def build_docker_argv(
    inner_argv: list[str],
    *,
    workspace: str | Path,
    writable_roots: tuple[str, ...] = (),
    read_only_roots: tuple[str, ...] = (),
    allow_network: bool = False,
    image: str | None = None,
    seccomp_profile: str | Path | None = None,
) -> list[str]:
    """Build ``docker run`` for one command inside the workspace."""

    binary = docker_binary() or "docker"
    image = (
        image or os.environ.get("DEEPCODE_DOCKER_IMAGE", "").strip() or DEFAULT_IMAGE
    )
    workdir = str(Path(workspace).resolve())
    argv = [
        binary,
        "run",
        "--rm",
        "-i",
        "--init",
        "--workdir",
        workdir,
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
    ]
    profile = Path(seccomp_profile) if seccomp_profile else SECCOMP_PROFILE
    if profile.is_file():
        argv += ["--security-opt", f"seccomp={profile}"]
    pids_limit = os.environ.get("DEEPCODE_DOCKER_PIDS_LIMIT", "").strip()
    argv += [
        "--pids-limit",
        pids_limit if pids_limit.isdigit() else str(DEFAULT_PIDS_LIMIT),
    ]
    # The workdir is writable only when the policy actually grants a writable
    # root; a read-only profile gets a read-only mount.
    mounts: list[tuple[str, bool]] = [(workdir, not writable_roots)]
    for root in writable_roots:
        mounts.append((str(Path(root).resolve()), False))
    for root in read_only_roots:
        mounts.append((str(Path(root).resolve()), True))
    seen: set[str] = set()
    for root, read_only in mounts:
        if root in seen:
            continue
        seen.add(root)
        argv += ["--volume", f"{root}:{root}" + (":ro" if read_only else "")]
    if not allow_network:
        argv += ["--network", "none"]
    argv += [image, *inner_argv]
    return argv


__all__ = [
    "DEFAULT_IMAGE",
    "DEFAULT_PIDS_LIMIT",
    "SECCOMP_PROFILE",
    "build_docker_argv",
    "credential_safe_git_url",
    "docker_available",
    "docker_binary",
]
