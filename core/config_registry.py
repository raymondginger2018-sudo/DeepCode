"""Single registry and read-only audit for DEEPCODE configuration sources.

DEEPCODE intentionally consumes several established file formats (runtime
``deepcode_config.json``, Claude-compatible ``.claude/settings.json`` /
``.mcp.json``, project ``.deepcode/settings.json``, ``hooks.json``).  The
problem this module solves is not the number of formats but that *who reads
which file* and *which entries are legacy* were only documented in prose.

``config_sources()`` is the authoritative path map; ``audit_config()`` reports
drift and ignored legacy entries without ever writing files.  It is stdlib-only
so ``deepcode doctor`` and offline diagnostics can import it cheaply.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

_RUNTIME_CONFIG = "deepcode_config.json"
_MCP_FILENAME = ".mcp.json"
_CANONICAL_FILENAME = "mcp_servers_canonical.json"


def _deepcode_home(home: str | os.PathLike[str] | None = None) -> Path:
    if home is not None:
        return Path(home).expanduser().resolve(strict=False)
    configured = os.environ.get("DEEPCODE_HOME", "").strip()
    if configured:
        return Path(configured).expanduser().resolve(strict=False)
    return (Path.home() / ".deepcode").resolve(strict=False)


def _workspace_path(workspace: str | os.PathLike[str] | None) -> Path:
    return Path(workspace if workspace is not None else Path.cwd()).expanduser().resolve(
        strict=False
    )


def _project_runtime_config(workspace: Path) -> Path:
    """Nearest ``deepcode_config.json`` walking up from ``workspace``."""

    for candidate in (workspace, *workspace.parents):
        path = candidate / _RUNTIME_CONFIG
        if path.exists():
            return path
    return workspace / _RUNTIME_CONFIG


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def config_sources(
    workspace: str | os.PathLike[str] | None = None,
    *,
    home: str | os.PathLike[str] | None = None,
) -> list[dict[str, Any]]:
    """Return every configuration source DEEPCODE knows how to read.

    ``role`` is the reader's purpose; ``kind`` is the format family.  Paths are
    reported even when absent so callers can tell "missing" from "unused".
    """

    ws = _workspace_path(workspace)
    home_dir = _deepcode_home(home)
    entries = [
        (
            home_dir / _RUNTIME_CONFIG,
            "user",
            "runtime-config",
            "模型/Provider/agent 默认值与用户级 MCP 服务器",
        ),
        (
            _project_runtime_config(ws),
            "project",
            "runtime-config",
            "项目级运行时覆盖（deep-merge 到用户配置）",
        ),
        (
            ws / _MCP_FILENAME,
            "project",
            "claude-mcp",
            "Claude 兼容 MCP 层（需 workspace 受信任）",
        ),
        (
            ws / ".deepcode" / "settings.json",
            "project",
            "deepcode-settings",
            "INK/兼容宿主设置：permissions、notify、mcpServers（hooks 块已废弃）",
        ),
        (
            home_dir / "settings.json",
            "user",
            "deepcode-settings",
            "用户级 INK/兼容宿主设置",
        ),
        (
            ws / ".deepcode" / "hooks.json",
            "project",
            "hooks",
            "项目级 hooks（PreToolUse/PostToolUse 等）",
        ),
        (
            home_dir / "hooks.json",
            "user",
            "hooks",
            "用户级 hooks（不受项目 hook 摘要门控）",
        ),
        (
            ws / ".claude" / "settings.json",
            "project",
            "claude-settings",
            "Claude 兼容权限/hooks 层（需 workspace 受信任）",
        ),
        (
            ws / ".deepcode" / "skills",
            "project",
            "skills-dir",
            "项目 Skills 根目录",
        ),
        (
            home_dir / "skills",
            "user",
            "skills-dir",
            "用户 Skills 根目录",
        ),
        (
            ws / ".deepcode" / "agents",
            "project",
            "agents-dir",
            "项目子代理角色定义",
        ),
        (
            home_dir / "agents",
            "user",
            "agents-dir",
            "用户子代理角色定义",
        ),
        (
            ws / _CANONICAL_FILENAME,
            "project",
            "mcp-canonical",
            "MCP 同步真相源 → workspace settings.json / .mcp.json",
        ),
        (
            ws / "settings.json",
            "project",
            "claude-mcp-flat",
            "由 canonical 同步生成的 Claude 兼容 MCP 配置",
        ),
    ]
    result = []
    for path, scope, kind, role in entries:
        result.append(
            {
                "path": str(path),
                "scope": scope,
                "kind": kind,
                "role": role,
                "exists": path.exists(),
            }
        )
    return result


def _resolve_env_refs(value: Any, env: dict[str, str]) -> Any:
    if isinstance(value, str):
        import re

        return re.sub(
            r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}",
            lambda match: env.get(match.group(1), match.group(0)),
            value,
        )
    if isinstance(value, dict):
        return {k: _resolve_env_refs(v, env) for k, v in value.items()}
    if isinstance(value, list):
        return [_resolve_env_refs(item, env) for item in value]
    return value


def _load_dotenv(path: Path, env: dict[str, str]) -> None:
    try:
        lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key and key not in env:
            env[key] = value


def _canonical_mcp(workspace: Path, canonical: dict[str, Any]) -> dict[str, Any]:
    """Resolve ``${VAR}`` references the same way ``sync_mcp_config.py`` does."""

    env = dict(os.environ)
    _load_dotenv(workspace / ".env", env)
    resolved = _resolve_env_refs(canonical, env)
    return _mcp_container(resolved if isinstance(resolved, dict) else {})


def _mcp_container(data: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(data, dict):
        return {}
    servers = data.get("mcpServers")
    if not isinstance(servers, dict):
        return {}
    return {k: v for k, v in servers.items() if not str(k).startswith("//")}


def _is_link(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        checker = getattr(path, "is_junction", None)
        return bool(checker()) if checker is not None else False
    except OSError:
        return False


def _link_target(path: Path) -> str:
    try:
        return os.readlink(path)
    except OSError:
        return ""


def _skill_digest(root: Path) -> str | None:
    digest = hashlib.sha256()
    try:
        files = sorted(
            (path for path in root.rglob("*") if path.is_file()),
            key=lambda item: item.relative_to(root).as_posix(),
        )
        for path in files:
            digest.update(path.relative_to(root).as_posix().encode("utf-8"))
            digest.update(b"\0")
            digest.update(path.read_bytes())
            digest.update(b"\0")
    except OSError:
        return None
    return digest.hexdigest()


def _file_digest(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _same_file(a: Path, b: Path) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def _audit_catalog_mounts(
    ws: Path,
    home_dir: Path,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Audit user-level skill/agent mounts against project definitions.

    Cross-workspace sharing is normally done with a directory junction (skills)
    or a hard link (agents). Read-only checks: broken links, and overlapping
    names whose contents silently drifted between the project and user copies.
    """

    issues: list[dict[str, Any]] = []
    summary: dict[str, Any] = {"skills": [], "agents": []}

    def audit_dir(
        kind: str,
        project_root: Path,
        user_root: Path,
        *,
        is_dir_entry: bool,
    ) -> None:
        def entries(root: Path) -> dict[str, Path]:
            if not root.is_dir():
                return {}
            result: dict[str, Path] = {}
            try:
                for entry in root.iterdir():
                    name = entry.name
                    if kind == "agent":
                        if not name.endswith(".md") or name == "runs":
                            continue
                    elif name.startswith("."):
                        continue
                    result[name] = entry
            except OSError:
                return {}
            return result

        project_entries = entries(project_root)
        user_entries = entries(user_root)
        digest = _skill_digest if is_dir_entry else _file_digest
        for name, user_path in sorted(user_entries.items()):
            linked = _is_link(user_path)
            status = "ok"
            target = _link_target(user_path) if linked else ""
            if linked and not user_path.exists():
                status = "broken"
                issues.append(
                    _issue(
                        f"{kind}_mount_broken",
                        user_path,
                        f"用户级 {kind} 挂载链接失效（目标不存在）："
                        f"{target or '(无法读取目标)'}；请重建链接或删除悬空项。",
                    )
                )
            project_path = project_entries.get(name)
            if (
                status == "ok"
                and project_path is not None
                and project_path.exists()
                and not _same_file(project_path, user_path)
            ):
                project_hash = digest(project_path)
                user_hash = digest(user_path)
                if (
                    project_hash is not None
                    and user_hash is not None
                    and project_hash != user_hash
                ):
                    status = "drift"
                    issues.append(
                        _issue(
                            f"{kind}_user_copy_drift",
                            user_path,
                            f"用户级 {kind} `{name}` 与项目副本内容不一致"
                            f"（project={project_hash[:12]} user={user_hash[:12]}）；"
                            "请改为 junction/hardlink 或同步副本。",
                        )
                    )
            summary[f"{kind}s"].append(
                {
                    "name": name,
                    "path": str(user_path),
                    "projectPath": (
                        str(project_path) if project_path is not None else None
                    ),
                    "linked": linked,
                    "target": target,
                    "status": status,
                }
            )

    audit_dir(
        "skill",
        ws / ".deepcode" / "skills",
        home_dir / "skills",
        is_dir_entry=True,
    )
    audit_dir(
        "agent",
        ws / ".deepcode" / "agents",
        home_dir / "agents",
        is_dir_entry=False,
    )
    return issues, summary


def _issue(code: str, path: Path, message: str, severity: str = "warning") -> dict[str, Any]:
    return {
        "code": code,
        "severity": severity,
        "path": str(path),
        "message": message,
    }


def audit_config(
    workspace: str | os.PathLike[str] | None = None,
    *,
    home: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Read-only config audit: legacy entries, ignored blocks, canonical drift."""

    ws = _workspace_path(workspace)
    home_dir = _deepcode_home(home)
    issues: list[dict[str, Any]] = []

    project_settings_path = ws / ".deepcode" / "settings.json"
    project_settings = _read_json(project_settings_path)
    if project_settings is not None:
        hooks = project_settings.get("hooks")
        if hooks not in (None, {}, []):
            issues.append(
                _issue(
                    "legacy_hooks_in_settings",
                    project_settings_path,
                    "`.deepcode/settings.json` 中的 `hooks` 块不会被引擎读取"
                    "（引擎只读 hooks.json / .claude/settings.json）；请迁移到 "
                    "`.deepcode/hooks.json` 并删除该块。",
                )
            )
        legacy_hook_keys = [
            str(key) for key in project_settings if str(key).startswith("//hooks-note")
        ]
        if legacy_hook_keys and hooks in (None, {}, []):
            issues.append(
                _issue(
                    "legacy_hooks_note",
                    project_settings_path,
                    "存在已失效的 `//hooks-note` 说明键，可清理。",
                    severity="info",
                )
            )

    # Canonical MCP sync drift (workspace root settings.json / .mcp.json).
    canonical_path = ws / _CANONICAL_FILENAME
    canonical = _read_json(canonical_path)
    if canonical is not None:
        expected = _canonical_mcp(ws, canonical)
        for label, path in (
            ("settings.json", ws / "settings.json"),
            (".mcp.json", ws / _MCP_FILENAME),
        ):
            if not path.exists():
                continue
            actual = _mcp_container(_read_json(path))
            if actual != expected:
                missing = sorted(set(expected) - set(actual))
                extra = sorted(set(actual) - set(expected))
                changed = sorted(
                    name
                    for name in set(expected) & set(actual)
                    if expected[name] != actual[name]
                )
                details = []
                if missing:
                    details.append(f"missing={missing[:5]}")
                if extra:
                    details.append(f"extra={extra[:5]}")
                if changed:
                    details.append(f"changed={changed[:5]}")
                issues.append(
                    _issue(
                        "mcp_canonical_drift",
                        path,
                        f"{label} 与 {_CANONICAL_FILENAME} 不一致（"
                        + "; ".join(details)
                        + "）；运行 `python scripts/sync_mcp_config.py` 同步。",
                    )
                )

    # Server name sets per layer, reported for visibility (aliases are a
    # frequent confusion point: bounty vs bounty-mcp).
    runtime_user_path = home_dir / _RUNTIME_CONFIG
    runtime_user = _read_json(runtime_user_path)
    runtime_project_path = _project_runtime_config(ws)
    runtime_project = _read_json(runtime_project_path)
    settings_servers = sorted(_mcp_container(project_settings))
    runtime_servers = sorted(
        {
            *_mcp_container(runtime_user),
            *_mcp_container(runtime_project),
        }
    )
    effective_servers: list[str] = []
    resolver_diagnostics: list[str] = []
    try:
        from core.mcp import McpConfigResolver

        plan = McpConfigResolver(runtime_user_path).resolve(ws, project_trusted=True)
        effective_servers = sorted(server.server_id for server in plan.servers)
        resolver_diagnostics = list(plan.diagnostics)
    except Exception as exc:  # resolver failure is a diagnostic, never a crash
        resolver_diagnostics = [f"resolver: {type(exc).__name__}: {exc}"]

    unapproved = [
        d
        for d in resolver_diagnostics
        if "from .mcp.json is not approved" in d
    ]
    if unapproved:
        issues.append(
            _issue(
                "mcp_project_json_unapproved",
                ws / _MCP_FILENAME,
                f"{len(unapproved)} 个 .mcp.json server 未获 Claude 批准，不会进入运行时计划"
                "（enableAllProjectMcpServers / enabledMcpjsonServers）；"
                "可用 server 以 mcp.effective_servers 为准。",
            )
        )
    legacy_diags = [
        d for d in resolver_diagnostics if "Legacy .deepcode/settings.json" in d
    ]
    if legacy_diags:
        issues.append(
            _issue(
                "mcp_legacy_host_settings_ignored",
                project_settings_path,
                f"{len(legacy_diags)} 个 .deepcode/settings.json MCP 条目被 fallback 层忽略"
                "（含字面量凭据或不合法定义）；请迁移到 deepcode_config.json / credentialEnv。",
            )
        )

    mount_issues, mounts = _audit_catalog_mounts(ws, home_dir)
    issues.extend(mount_issues)
    sources = config_sources(ws, home=home_dir)
    ok = not any(issue["severity"] == "error" for issue in issues)
    return {
        "ok": ok,
        "workspace": str(ws),
        "home": str(home_dir),
        "sources": sources,
        "issues": issues,
        "mcp": {
            "runtime_servers": runtime_servers,
            "project_settings_servers": settings_servers,
            "canonical_servers": sorted(_mcp_container(canonical)),
            "effective_servers": effective_servers,
            "resolver_diagnostics": resolver_diagnostics,
        },
        "mounts": mounts,
    }


__all__ = ["audit_config", "config_sources"]
