"""User-level DeepCode home path helper shared across lower layers."""

from __future__ import annotations

import os
from pathlib import Path


def deepcode_home() -> Path:
    """The fixed user config directory, independent of the cwd.

    ``$DEEPCODE_HOME`` if set, else ``~/.deepcode``. This is where a user keeps
    one config (with provider keys) so ``deepcode`` runs in *any* directory —
    the same idea as Codex's ``CODEX_HOME`` / Claude Code's ``~/.claude``.
    """
    env = os.environ.get(DEEPCODE_HOME_ENV)
    base = Path(env).expanduser() if env else Path.home() / ".deepcode"
    try:
        return base.resolve()
    except OSError:
        # Resolving walks the path from the cwd on Windows; a deleted working
        # directory must not hide a home the caller named absolutely.
        return base


DEEPCODE_HOME_ENV = "DEEPCODE_HOME"
