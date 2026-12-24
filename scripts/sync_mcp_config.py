#!/usr/bin/env python3
"""
MCP configuration sync tool -- single source of truth: mcp_servers_canonical.json

Usage:
    python scripts/sync_mcp_config.py          # Sync to settings.json and .mcp.json
    python scripts/sync_mcp_config.py --check  # Check consistency only
"""

import json
import os
import re
import sys

_ENV_REF_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CANONICAL_PATH = os.path.join(PROJECT_ROOT, "mcp_servers_canonical.json")
SETTINGS_PATH = os.path.join(PROJECT_ROOT, "settings.json")
MCP_JSON_PATH = os.path.join(PROJECT_ROOT, ".mcp.json")


def _load_dotenv(path):
    """Load a minimal ``KEY=VALUE`` .env file into ``os.environ``.

    Existing environment variables win (a real shell/CI export overrides the
    file), matching dotenv semantics.  Supports optional surrounding quotes and
    ``#`` comments.  Missing/unreadable .env files are ignored silently so the
    script also works in clean clones where secrets come from the environment.
    """
    if not os.path.isfile(path):
        return
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = f.readlines()
    except OSError as exc:
        print(f"  [WARN] Cannot read .env at {path}: {exc}")
        return
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


def _as_posix(path: str) -> str:
    return path.replace("\\", "/")


def _default_python() -> str:
    """Pick the repository venv interpreter, falling back to the running one."""
    candidates = [
        os.path.join(PROJECT_ROOT, ".venv", "Scripts", "python.exe"),
        os.path.join(PROJECT_ROOT, ".venv", "bin", "python"),
        sys.executable,
    ]
    for candidate in candidates:
        if candidate and os.path.exists(candidate):
            return _as_posix(candidate)
    return _as_posix(sys.executable)


def _builtin_env() -> dict[str, str]:
    """Portable defaults for placeholders used by mcp_servers_canonical.json."""
    return {
        "DEEPCODE_ROOT": _as_posix(PROJECT_ROOT),
        "DEEPCODE_PYTHON": _default_python(),
        "DEEPCODE_USER_HOME": _as_posix(os.path.expanduser("~")),
        "DEEPCODE_GHIDRA_DIR": os.environ.get(
            "DEEPCODE_GHIDRA_DIR", "C:/ghidra_12.1.2_PUBLIC"
        ),
        "DEEPCODE_EDGE_PATH": os.environ.get(
            "DEEPCODE_EDGE_PATH",
            "C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe",
        ),
    }


def _resolve_env_refs(value):
    """Recursively resolve ${VAR} references from env or portable defaults."""
    if isinstance(value, str):

        def _replace(match):
            name = match.group(1)
            val = os.environ.get(name)
            if val is None:
                val = _builtin_env().get(name)
            if val is None:
                print(f"  [WARN] Env var '${{{name}}}' not set, keeping as-is")
                return match.group(0)
            return val

        return _ENV_REF_PATTERN.sub(_replace, value)
    if isinstance(value, dict):
        return {k: _resolve_env_refs(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_resolve_env_refs(item) for item in value]
    return value


def load_canonical():
    with open(CANONICAL_PATH, "r", encoding="utf-8") as f:
        data = json.load(f)
    servers = data["mcpServers"]
    return _resolve_env_refs(servers)


def update_settings(mcp_servers):
    if not os.path.exists(SETTINGS_PATH):
        config = {"mcpServers": mcp_servers}
    else:
        with open(SETTINGS_PATH, "r", encoding="utf-8") as f:
            config = json.load(f)
        config["mcpServers"] = mcp_servers
    with open(SETTINGS_PATH, "w", encoding="utf-8", newline="\n") as f:
        json.dump(config, f, ensure_ascii=False, indent=2)
    print(f"  [OK] Updated: {SETTINGS_PATH}")


def update_mcp_json(mcp_servers):
    config = {"mcpServers": mcp_servers}
    with open(MCP_JSON_PATH, "w", encoding="utf-8", newline="\n") as f:
        json.dump(config, f, ensure_ascii=False, indent=2)
    print(f"  [OK] Updated: {MCP_JSON_PATH}")


def check_consistency(mcp_servers):
    issues = []
    for path, label in [(SETTINGS_PATH, "settings.json"), (MCP_JSON_PATH, ".mcp.json")]:
        if not os.path.exists(path):
            issues.append(f"[X] {label}: missing (run sync to generate)")
            continue
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        actual = data.get("mcpServers", {})
        if actual != mcp_servers:
            issues.append(f"[X] {label}: out of sync with canonical")
        else:
            print(f"  [OK] {label}: consistent")
    return len(issues) == 0


# Commands that resolve to the Microsoft Store stub on Windows ("Python was
# not found") yet look like a working interpreter in config review.
_DEAD_INTERPRETERS = {"python3", "python", "python3.exe", "python.exe"}
HOST_SETTINGS_PATH = os.path.join(PROJECT_ROOT, ".deepcode", "settings.json")


def check_host_settings():
    """Guard the file the host actually reads (`.deepcode/settings.json`).

    Not covered by the canonical sync: this file has its own member set
    (verifier-mcp / fetch / envharness / ...) and hand-maintained env blocks,
    so it must never be overwritten here. But its interpreter commands drift
    exactly like the 2026-10-21 incident: 7 bare `python3` entries that all
    resolve to the WindowsApps store stub while tool-lists looked fine.

    Flags any bare interpreter name (must be absolute) and any command whose
    path does not exist. Evidence, not assumptions: run
    ``py scripts/probe_mcp.py`` for a real handshake.
    """
    issues = []
    if not os.path.exists(HOST_SETTINGS_PATH):
        print(f"  [SKIP] .deepcode/settings.json missing: {HOST_SETTINGS_PATH}")
        return issues
    with open(HOST_SETTINGS_PATH, "r", encoding="utf-8") as f:
        data = json.load(f)
    for name, cfg in (data.get("mcpServers") or {}).items():
        if not isinstance(cfg, dict) or name.startswith("//"):
            continue
        command = str(cfg.get("command", ""))
        if command in _DEAD_INTERPRETERS:
            issues.append(
                f"[X] .deepcode/settings.json:{name}: bare interpreter {command!r} "
                f"(store-stub risk; use absolute path)"
            )
        elif os.path.isabs(command.replace("/", os.sep)) and not os.path.exists(
            command.replace("/", os.sep)
        ):
            issues.append(
                f"[X] .deepcode/settings.json:{name}: command path missing: {command}"
            )
    if not issues:
        print("  [OK] .deepcode/settings.json: no dead interpreters")
    return issues


def main():
    if not os.path.exists(CANONICAL_PATH):
        print(f"[X] Canonical file not found: {CANONICAL_PATH}")
        sys.exit(1)

    _load_dotenv(os.path.join(PROJECT_ROOT, ".env"))
    mcp_servers = load_canonical()
    print(f"[INFO] Canonical config: {len(mcp_servers)} MCP servers")

    if "--check" in sys.argv:
        ok = check_consistency(mcp_servers)
        host_issues = check_host_settings()
        if host_issues:
            ok = False
            for issue in host_issues:
                print(f"  {issue}")
        if ok:
            print("\n[OK] All configs consistent")
        else:
            print("\n[X] Inconsistencies found, run sync")
            sys.exit(1)
    else:
        update_settings(mcp_servers)
        update_mcp_json(mcp_servers)
        print("\n[OK] Sync complete!")
        print("[HINT] Edit mcp_servers_canonical.json then run this script")


if __name__ == "__main__":
    main()
