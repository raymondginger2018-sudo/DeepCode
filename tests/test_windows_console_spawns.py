"""Repo guard: Windows child processes must not allocate a visible console.

The app-server runs without a visible console (it is started with
``CREATE_NO_WINDOW``), and so does the detached service. On Windows a
console-less parent that starts a console program without
``CREATE_NO_WINDOW`` makes Windows allocate a fresh console, which shows up as
a Windows Terminal flash — one per shell call, hook command, or MCP launch.
Every spawn site therefore uses ``hidden_console_kwargs()`` /
``subprocess_group_kwargs()`` (or sets ``CREATE_NO_WINDOW`` itself).

This test scans spawn call sites statically, so a new ``subprocess`` or
``asyncio`` spawn added without the flag fails here instead of at runtime.
The allowlist below only holds sites that cannot flash, each with the reason.
"""

from __future__ import annotations

import ast
import fnmatch
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCANNED_DIRS = ("core", "cli", "app_server")
SUBPROCESS_SPAWN_ATTRS = frozenset(
    {"run", "call", "check_output", "check_call", "Popen"}
)
ASYNCIO_SPAWN_ATTRS = frozenset({"create_subprocess_exec", "create_subprocess_shell"})
# Wrapper calls that carry the Windows guard flags.
GUARD_WRAPPERS = frozenset({"hidden_console_kwargs", "subprocess_group_kwargs"})
GUARD_FLAG_TEXT = "CREATE_NO_WINDOW"

# Sites that are allowed to spawn without the guard flag.
_ALLOWLIST: dict[str, str] = {
    "core/application/terminal_service.py": (
        "Spawns the user's interactive shell on the POSIX pty branch "
        "only (openpty/start_new_session); unreachable on Windows."
    ),
    "core/harness/windows_sandbox.py": (
        "The sandbox helper re-execs its own argv. It is itself started by a "
        "hidden-console parent, so the re-exec inherits the hidden console."
    ),
    "core/engine/auto_fixes/pipeline.py": (
        "Packaged legacy DeepCode Engine subsystem; not on the default agent path."
    ),
    "deepcode_security/mcp_servers/*": (
        "Security MCP servers are stdio children of a hidden-console host and "
        "inherit that console, so their own children share it instead of allocating."
    ),
    "core/skills/builtin/*": (
        "Bundled skill scripts run as agent shell commands inside a shell "
        "that was already started with the hidden console."
    ),
    "core/pentools/launch.py": (
        "Launches interactive GUI pentest tools (CyberChef, ZAP); a visible "
        "window is the point of the launch."
    ),
    "core/retools/launch.py": (
        "Launches interactive GUI reverse-engineering tools; a visible window "
        "is the point of the launch."
    ),
    "cli/tui_launcher.py": (
        "Launched from the CLI, which owns the user's console; the Node TUI "
        "attaches to that console instead of allocating a new window."
    ),
    "cli/feishu_cli.py": (
        "Launched from the CLI, which owns a user console; the child attaches "
        "to it rather than allocating a new window."
    ),
    "cli/desktop_cli.py": (
        "Launched from the CLI, which owns a user console; npm/app children "
        "attach to it rather than allocating a new window."
    ),
    "app_server/launchd.py": "POSIX-only launch manager (macOS launchd).",
    "app_server/systemd_user.py": "POSIX-only launch manager (systemd --user).",
}


def _call_name(node: ast.Call) -> str | None:
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    if isinstance(node.func, ast.Name):
        return node.func.id
    return None


def _is_module(node: ast.Call, module: str) -> bool:
    func = node.func
    return (
        isinstance(func, ast.Attribute)
        and isinstance(func.value, ast.Name)
        and func.value.id == module
    )


def _guard_in_keywords(node: ast.Call) -> bool:
    for keyword in node.keywords:
        if keyword.arg is None:
            value = keyword.value
            if isinstance(value, ast.Call) and _call_name(value) in GUARD_WRAPPERS:
                return True
            continue
        if keyword.arg == "creationflags":
            try:
                rendered = ast.unparse(keyword.value)
            except Exception:  # noqa: BLE001 - treat unrenderable flags as unguarded
                continue
            if GUARD_FLAG_TEXT in rendered:
                return True
    return False


def _spawn_kind(node: ast.Call) -> str | None:
    if _is_module(node, "subprocess") and _call_name(node) in SUBPROCESS_SPAWN_ATTRS:
        return "subprocess"
    if _is_module(node, "asyncio") and _call_name(node) in ASYNCIO_SPAWN_ATTRS:
        return "asyncio"
    return None


def _allowlisted(relative: str) -> bool:
    return any(fnmatch.fnmatch(relative, pattern) for pattern in _ALLOWLIST)


def _scan_file(path: Path) -> list[tuple[int, str]]:
    try:
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
    except (OSError, SyntaxError, UnicodeDecodeError) as exc:  # pragma: no cover
        raise AssertionError(f"could not parse {path}: {exc}") from exc
    violations: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        kind = _spawn_kind(node)
        if kind is None or _guard_in_keywords(node):
            continue
        violations.append((node.lineno, ast.unparse(node)))
    return violations


def _spawn_sites() -> list[tuple[str, int, str]]:
    sites: list[tuple[str, int, str]] = []
    for directory in SCANNED_DIRS:
        base = REPO_ROOT / directory
        for path in sorted(base.rglob("*.py")):
            relative = path.relative_to(REPO_ROOT).as_posix()
            if "__pycache__" in path.parts or _allowlisted(relative):
                continue
            sites.extend((relative, line, source) for line, source in _scan_file(path))
    return sites


def test_spawn_sites_use_hidden_console_flags() -> None:
    violations = _spawn_sites()
    assert not violations, (
        "Windows spawn sites missing CREATE_NO_WINDOW. Route the call through "
        "core.agent_runtime.processes.hidden_console_kwargs() (or "
        "subprocess_group_kwargs(), or set creationflags=CREATE_NO_WINDOW), "
        "or add the file to _ALLOWLIST with the reason it cannot flash:\n"
        + "\n".join(
            f"  {relative}:{line}: {source[:160]}"
            for relative, line, source in violations
        )
    )


def test_allowlist_reasons_are_documented() -> None:
    for pattern, reason in _ALLOWLIST.items():
        assert reason.strip(), f"allowlist entry {pattern} needs a reason"
