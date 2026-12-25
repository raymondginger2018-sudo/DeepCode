"""Content-addressed snapshot ids for structural/audit indexes."""

from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path
from core.agent_runtime.processes import hidden_console_kwargs


def compute_snapshot_id(root: str | os.PathLike[str]) -> str:
    """Content-addressed snapshot id: git commit [+ content hash] or content.

    Matches the Mantis ladder: clean git → ``commit``; dirty git →
    ``commit:contenthash``; no VCS → ``content:<hash>``.
    """

    base = Path(root).resolve()
    commit = ""
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(base),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
            stdin=subprocess.DEVNULL,
            **hidden_console_kwargs(),
        )
        if proc.returncode == 0:
            commit = proc.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        commit = ""
    digest = hashlib.sha256()
    for relative in sorted(
        p.relative_to(base).as_posix()
        for p in base.rglob("*")
        if p.is_file()
        and ".git" not in p.relative_to(base).parts
        and not p.is_symlink()
    ):
        digest.update(relative.encode("utf-8"))
        digest.update(b"\x00")
        try:
            digest.update(hashlib.sha256((base / relative).read_bytes()).digest())
        except OSError:
            continue
    content_hash = digest.hexdigest()
    if commit:
        clean = True
        try:
            status = subprocess.run(
                ["git", "status", "--porcelain"],
                cwd=str(base),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                check=False,
                stdin=subprocess.DEVNULL,
                **hidden_console_kwargs(),
            )
            clean = status.returncode == 0 and not status.stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            clean = False
        return commit if clean else f"{commit}:{content_hash}"
    return f"content:{content_hash}"
