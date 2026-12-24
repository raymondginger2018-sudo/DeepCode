"""Launch the DEEPCODE TUI.

``deepcode`` is the product's front door: with no subcommand it opens the
TUI, the Node client (absorbed from lessweb/deepcode-cli) that speaks the
app-server protocol. The classic Python TUI stays reachable as
``deepcode classic-tui`` (alias: ``deepcode chat``). This module both
classifies ``deepcode`` argv into "TUI" or "classic TUI" and spawns the bundled
Node entry with the console attached.

The bundle lives in this repo under ``tui/`` and is built with
``cd tui && npm run build``. It is not installed into site-packages, so
resolution is relative to this file, with environment overrides for
non-standard layouts:

* ``DEEPCODE_TUI_ENTRY`` -- path to the built ``cli.js``
* ``DEEPCODE_NODE`` -- node executable (defaults to ``node`` on PATH)

``DEEPCODE_CLASSIC_TUI=1`` restores the pre-integration behaviour where bare
``deepcode`` opened the classic Python TUI (the legacy spelling
``DEEPCODE_DEFAULT_TUI`` is still accepted).
"""

from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import sys
from pathlib import Path

TUI_ENTRY_RELATIVE = (
    Path("tui") / "packages" / "hku-client" / "dist" / "cli.js"
)

# Classic TUI Session ids are UUIDs; TUI thread ids are short hex (8 chars in
# the current kernel). Resume routing keys off that, so a copied TUI hint
# (`deepcode --resume bc7cafcb`) reaches the TUI and a classic UUID keeps working.
_SESSION_UUID = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)

_RESUME_FLAGS = frozenset({"--resume", "-r"})

# Flags only the TUI accepts. Seeing one proves the user is talking to the TUI.
_TUI_ONLY_FLAGS = frozenset(
    {
        "--project",
        "--prompt",
        "--once",
        "--database",
        "--repo",
        "--cold-start",
        "--no-cold-start",
        "--output-format",
        "--input-format",
        "--allowedTools",
        "--disallowedTools",
        "--append-system-prompt",
        "--settings",
        "--turn-timeout",
        "--last",
        "--continue",
    }
)

# Flags both clients accept. Under the unified entry they select the TUI; the
# classic TUI remains available explicitly as `deepcode classic-tui --trust`.
_SHARED_TUI_FLAGS = frozenset({"--trust", "--add-dir"})

# Flags the classic TUI owns (the TUI spells these differently: --project, and
# the model is picked in the UI). Their presence means the invocation is
# Python's even when a shared flag like --trust rides along.
_PYTHON_ONLY_FLAGS = frozenset(
    {
        "--workspace",
        "-w",
        "--model",
        "-m",
        "--connection",
        "-c",
        "--access",
        "--effort",
        "--reasoning-effort",
        "--max-iterations",
    }
)


def repo_root() -> Path:
    """The checkout that owns this launcher (``.../cli/tui_launcher.py``)."""
    return Path(__file__).resolve().parent.parent


def resolve_tui_entry(root: Path | None = None) -> Path:
    override = os.environ.get("DEEPCODE_TUI_ENTRY") or os.environ.get(
        "DEEPCODE_INK_ENTRY"
    )
    if override:
        return Path(override).expanduser().resolve()
    return (root or repo_root()) / TUI_ENTRY_RELATIVE


def resolve_node() -> str | None:
    override = os.environ.get("DEEPCODE_NODE")
    if override:
        return override
    return shutil.which("node")


def prefers_classic_tui() -> bool:
    for name in ("DEEPCODE_CLASSIC_TUI", "DEEPCODE_DEFAULT_TUI"):
        value = os.environ.get(name, "").strip().lower()
        if value in {"1", "true", "yes", "on"}:
            return True
    return False


def _split_flag(arg: str) -> tuple[str, str | None]:
    """``--resume=x`` -> (``--resume``, ``x``); a bare flag -> (arg, None)."""
    name, sep, value = arg.partition("=")
    return name, value if sep else None


def should_route_to_tui(argv: list[str]) -> bool:
    """Classify a flag-first invocation for the unified ``deepcode`` entry.

    Resolution order:

    1. No arguments -> TUI (the product default).
    2. ``classic-tui`` / ``chat`` or any other non-flag word -> not this
       function's call (subcommands live on the Python side).
    3. A TUI-only flag -> TUI.
    4. ``--resume`` / ``-r``: a classic UUID stays with the classic TUI;
       anything else (TUI thread id, picker) goes to the TUI.
    5. A classic-TUI-only flag (``-w``, ``-m``, ``-c``, ``--access``, ...)
       -> classic TUI, even alongside ``--trust``/``--add-dir``.
    6. Flags both clients accept -> TUI.
    7. Everything else (unknown flags) -> classic TUI, i.e. the
       pre-integration behaviour.
    """

    if not argv:
        return True
    first = argv[0]
    if not first.startswith("-"):
        return False

    resume_value: str | None = None
    has_resume = False
    tui_only = False
    python_only = False
    shared = False

    index = 0
    while index < len(argv):
        name, inline = _split_flag(argv[index])
        if name in _RESUME_FLAGS:
            has_resume = True
            if inline is not None:
                resume_value = inline
            elif index + 1 < len(argv) and not argv[index + 1].startswith("-"):
                resume_value = argv[index + 1]
                index += 1
        elif name in _TUI_ONLY_FLAGS:
            tui_only = True
        elif name in _PYTHON_ONLY_FLAGS:
            python_only = True
        elif name in _SHARED_TUI_FLAGS:
            shared = True
        index += 1

    if tui_only:
        return True
    if has_resume:
        return not (resume_value and _SESSION_UUID.match(resume_value))
    if python_only:
        return False
    return shared


def _tui_not_built_message(entry: Path) -> str:
    return (
        f"deepcode: TUI entry not found at {entry}\n"
        "Build it with: cd tui && npm install && npm run build\n"
        "Or point DEEPCODE_TUI_ENTRY at a built cli.js.\n"
        "The classic TUI is still available: deepcode classic-tui (alias: chat)"
    )


def run_tui(argv: list[str] | None = None, root: Path | None = None) -> int:
    """Spawn the TUI bundle with inherited stdio and return its exit code."""

    args = list(argv or [])
    entry = resolve_tui_entry(root)
    if not entry.is_file():
        print(_tui_not_built_message(entry), file=sys.stderr)
        return 1

    node = resolve_node()
    if not node:
        print(
            "deepcode: Node.js ('node') was not found on PATH, and the TUI is a "
            "Node client.\n"
            "Install Node.js or set DEEPCODE_NODE to node.exe.\n"
            "The classic TUI is still available: deepcode classic-tui (alias: chat)",
            file=sys.stderr,
        )
        return 1

    # The child shares this console, so it already receives Ctrl+C. Ignore it
    # in the Python parent or the wrapper would die first and could take the
    # console down while the TUI is still restoring the terminal.
    previous_handler = None
    try:
        previous_handler = signal.signal(signal.SIGINT, signal.SIG_IGN)
    except (ValueError, OSError, AttributeError):
        previous_handler = None

    try:
        completed = subprocess.run([node, str(entry), *args], check=False)
        return completed.returncode
    except KeyboardInterrupt:  # pragma: no cover - only if SIG_IGN failed
        return 130
    except OSError as exc:
        print(f"deepcode: could not start TUI: {exc}", file=sys.stderr)
        return 1
    finally:
        if previous_handler is not None:
            try:
                signal.signal(signal.SIGINT, previous_handler)
            except (ValueError, OSError):
                pass


__all__ = [
    "TUI_ENTRY_RELATIVE",
    "prefers_classic_tui",
    "repo_root",
    "resolve_node",
    "resolve_tui_entry",
    "run_tui",
    "should_route_to_tui",
]
