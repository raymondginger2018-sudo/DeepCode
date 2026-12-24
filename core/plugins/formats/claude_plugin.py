"""Claude Code plugin manifest (``.claude-plugin/plugin.json``) adapter.

Claude Code plugins keep their manifest under ``.claude-plugin/`` and discover
components from conventional directories: ``commands/``, ``agents/``,
``skills/``, ``hooks/hooks.json``, and ``.mcp.json``. The manifest may override
the commands/agents/hooks/MCP locations with string or array values.

Discovery is inert: this module only statistics manifests and component files.
It never imports plugin code, executes hooks, or starts MCP servers.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from core.plugins.domain import (
    PluginComponent,
    PluginComponentKind,
    PluginComponentStatus,
    PluginDiagnostic,
    PluginDiagnosticSeverity,
    PluginMetadata,
    PluginResourceReference,
    PluginValidationError,
)
from core.plugins.formats.agent_plugins_v1 import validate_plugin_name

CLAUDE_PLUGIN_SCHEMA = "claude-code-plugin/1"
CLAUDE_MANIFEST_RESOURCE = PluginResourceReference(".claude-plugin/plugin.json")
DEFAULT_COMMANDS_RESOURCE = PluginResourceReference("commands")
DEFAULT_AGENTS_RESOURCE = PluginResourceReference("agents")
DEFAULT_SKILLS_RESOURCE = PluginResourceReference("skills")
DEFAULT_HOOKS_RESOURCE = PluginResourceReference("hooks/hooks.json")
DEFAULT_MCP_RESOURCE = PluginResourceReference(".mcp.json")
MAX_COMPONENT_FILE_BYTES = 256 * 1024
MAX_COMPONENT_ITEMS = 1000

_KNOWN_FIELDS = frozenset(
    {
        "$schema",
        "name",
        "version",
        "description",
        "author",
        "homepage",
        "repository",
        "license",
        "keywords",
        "commands",
        "agents",
        "hooks",
        "mcpServers",
    }
)
_UNSAFE_PATH_PART = re.compile(r"^(?:\.{1,2}|)$")


class ClaudePluginAdapter:
    """Translate a Claude Code plugin directory into core domain models."""

    schema = CLAUDE_PLUGIN_SCHEMA
    manifest_resource = CLAUDE_MANIFEST_RESOURCE

    def parse_metadata(
        self,
        raw: dict[str, Any],
    ) -> tuple[PluginMetadata, tuple[PluginDiagnostic, ...]]:
        name = _required_string(raw, "name")
        try:
            validate_plugin_name(name)
        except PluginValidationError as exc:
            raise PluginValidationError(
                "Claude plugin name must be 1-64 lowercase letters, numbers, "
                "dots, or hyphens and must not contain '..' or '--'"
            ) from exc

        diagnostics = [
            PluginDiagnostic(
                code="claude_plugin.unknown_manifest_field",
                severity=PluginDiagnosticSeverity.WARNING,
                message=f"Ignored unknown Claude plugin manifest field: {key}",
                resource=CLAUDE_MANIFEST_RESOURCE.value,
            )
            for key in sorted(raw.keys() - _KNOWN_FIELDS)
        ]
        return (
            PluginMetadata(
                name=name,
                version=_optional_string(raw, "version"),
                description=_optional_string(raw, "description") or "",
                author_name=_author_name(raw),
                homepage=_optional_string(raw, "homepage"),
                repository=_optional_string(raw, "repository"),
                license=_optional_string(raw, "license"),
                keywords=_keywords(raw),
            ),
            tuple(diagnostics),
        )

    def discover_components(self, root: Path) -> tuple[PluginComponent, ...]:
        manifest = read_claude_manifest(root)
        components: list[PluginComponent] = []

        for kind, field, default in (
            (PluginComponentKind.COMMANDS, "commands", DEFAULT_COMMANDS_RESOURCE),
            (PluginComponentKind.AGENTS, "agents", DEFAULT_AGENTS_RESOURCE),
        ):
            component = _markdown_component(root, manifest, kind, field, default)
            if component is not None:
                components.append(component)

        skills = _directory_component(
            root, DEFAULT_SKILLS_RESOURCE, PluginComponentKind.SKILLS
        )
        if skills is not None:
            components.append(skills)

        hooks = _hooks_component(root, manifest)
        if hooks is not None:
            components.append(hooks)

        mcp = _mcp_component(root, manifest)
        if mcp is not None:
            components.append(mcp)
        return tuple(components)


def read_claude_manifest(root: Path) -> dict[str, Any]:
    """Read the Claude manifest with duplicate-key detection."""

    path = root / CLAUDE_MANIFEST_RESOURCE.value
    try:
        resolved = path.resolve(strict=True)
        resolved.relative_to(root)
        payload = resolved.read_bytes()
    except (OSError, ValueError) as exc:
        raise PluginValidationError(
            f".claude-plugin/plugin.json is unavailable or outside the plugin root: {exc}"
        ) from exc
    try:
        raw = json.loads(payload.decode("utf-8"), object_pairs_hook=_unique_object)
    except UnicodeDecodeError as exc:
        raise PluginValidationError(
            "Claude plugin manifest must be UTF-8 text"
        ) from exc
    except json.JSONDecodeError as exc:
        raise PluginValidationError(f"Invalid Claude plugin manifest: {exc}") from exc
    if not isinstance(raw, dict):
        raise PluginValidationError(
            "Claude plugin manifest must contain a JSON object"
        )
    return raw


def _markdown_component(
    root: Path,
    manifest: dict[str, Any],
    kind: PluginComponentKind,
    field: str,
    default: PluginResourceReference,
) -> PluginComponent | None:
    declared = manifest.get(field)
    if declared is None:
        resolved = _safe_default(root, default)
    else:
        resolved = _declared_paths(root, field, declared)
    if resolved is None:
        return None
    paths, diagnostic = resolved
    if diagnostic is not None:
        return PluginComponent(
            kind=kind,
            status=PluginComponentStatus.INVALID,
            diagnostics=(diagnostic,),
        )
    count = 0
    resources: list[str] = []
    errors: list[PluginDiagnostic] = []
    for path, resource in paths:
        try:
            item_count = _count_markdown(path, root)
        except ValueError as exc:
            errors.append(
                PluginDiagnostic(
                    code="claude_plugin.invalid_component_path",
                    severity=PluginDiagnosticSeverity.ERROR,
                    message=f"Invalid Claude plugin {field} component: {exc}",
                    component=kind,
                    resource=resource,
                )
            )
            continue
        count += item_count
        if item_count:
            resources.append(resource)
    if errors:
        return PluginComponent(
            kind=kind,
            status=PluginComponentStatus.INVALID,
            resource=(PluginResourceReference(resources[0]) if resources else None),
            item_count=None,
            diagnostics=tuple(errors),
        )
    resource = resources[0] if resources else paths[0][1]
    return PluginComponent(
        kind=kind,
        status=PluginComponentStatus.READY,
        resource=PluginResourceReference(resource),
        item_count=min(count, MAX_COMPONENT_ITEMS),
    )


def _directory_component(
    root: Path,
    resource: PluginResourceReference,
    kind: PluginComponentKind,
    *,
    item_filter: Any | None = None,
) -> PluginComponent | None:
    path = root / resource.value
    if not path.exists() and not path.is_symlink():
        return None
    try:
        resolved = path.resolve(strict=True)
        resolved.relative_to(root)
        if not resolved.is_dir():
            raise ValueError("not a directory")
    except (OSError, ValueError) as exc:
        return PluginComponent(
            kind=kind,
            status=PluginComponentStatus.INVALID,
            diagnostics=(
                PluginDiagnostic(
                    code="claude_plugin.invalid_fixed_component",
                    severity=PluginDiagnosticSeverity.ERROR,
                    message=f"Invalid Claude plugin {resource.value} component: {exc}",
                    component=kind,
                    resource=resource.value,
                ),
            ),
        )
    count = (
        item_filter(path, root)
        if item_filter is not None
        else _skill_count(path, root)
    )
    return PluginComponent(
        kind=kind,
        status=PluginComponentStatus.READY,
        resource=resource,
        item_count=count,
    )


def _hooks_component(
    root: Path, manifest: dict[str, Any]
) -> PluginComponent | None:
    declared = manifest.get("hooks")
    if declared is not None:
        if isinstance(declared, dict):
            count, diagnostic = _validate_hooks_object(declared, "plugin.json hooks")
            if diagnostic is not None:
                return PluginComponent(
                    kind=PluginComponentKind.HOOKS,
                    status=PluginComponentStatus.INVALID,
                    diagnostics=(diagnostic,),
                )
            return PluginComponent(
                kind=PluginComponentKind.HOOKS,
                status=PluginComponentStatus.READY,
                item_count=count,
            )
        paths, diagnostic = _declared_paths(root, "hooks", declared)
        if diagnostic is not None:
            return PluginComponent(
                kind=PluginComponentKind.HOOKS,
                status=PluginComponentStatus.INVALID,
                diagnostics=(diagnostic,),
            )
    else:
        default_path = root / DEFAULT_HOOKS_RESOURCE.value
        if not default_path.exists() and not default_path.is_symlink():
            return None
        paths = [(default_path, DEFAULT_HOOKS_RESOURCE.value)]
    return _hooks_file_component(root, paths)  # type: ignore[arg-type]


def _hooks_file_component(
    root: Path,
    paths: tuple[tuple[Path, str], ...],
) -> PluginComponent:
    total = 0
    resources: list[str] = []
    diagnostics: list[PluginDiagnostic] = []
    for path, resource in paths:
        try:
            resolved = path.resolve(strict=True)
            resolved.relative_to(root)
            if not resolved.is_file():
                raise ValueError("not a regular file")
            if resolved.stat().st_size > MAX_COMPONENT_FILE_BYTES:
                raise ValueError(f"exceeds {MAX_COMPONENT_FILE_BYTES} bytes")
            raw = json.loads(
                resolved.read_text(encoding="utf-8"),
                object_pairs_hook=_unique_object,
            )
            count, diagnostic = _validate_hooks_object_raw(raw, resource)
        except (OSError, ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            diagnostics.append(
                PluginDiagnostic(
                    code="claude_plugin.invalid_hooks_component",
                    severity=PluginDiagnosticSeverity.ERROR,
                    message=f"Invalid Claude plugin hooks component: {exc}",
                    component=PluginComponentKind.HOOKS,
                    resource=resource,
                )
            )
            continue
        if diagnostic is not None:
            diagnostics.append(diagnostic)
            continue
        total += count
        resources.append(resource)
    if diagnostics:
        return PluginComponent(
            kind=PluginComponentKind.HOOKS,
            status=PluginComponentStatus.INVALID,
            resource=(PluginResourceReference(resources[0]) if resources else None),
            diagnostics=tuple(diagnostics),
        )
    return PluginComponent(
        kind=PluginComponentKind.HOOKS,
        status=PluginComponentStatus.READY,
        resource=PluginResourceReference(resources[0]),
        item_count=min(total, MAX_COMPONENT_ITEMS),
    )


def _mcp_component(
    root: Path, manifest: dict[str, Any]
) -> PluginComponent | None:
    from core.plugins.claude_mcp import load_claude_plugin_mcp

    declared = manifest.get("mcpServers")
    if declared is None:
        if not (root / DEFAULT_MCP_RESOURCE.value).exists() and not (
            root / DEFAULT_MCP_RESOURCE.value
        ).is_symlink():
            return None
        parsed = load_claude_plugin_mcp(root)
        resource = DEFAULT_MCP_RESOURCE
    else:
        parsed = load_claude_plugin_mcp(root)
        resource = parsed.resource or DEFAULT_MCP_RESOURCE
    return PluginComponent(
        kind=PluginComponentKind.MCP,
        status=(
            PluginComponentStatus.INVALID
            if parsed.fatal
            else PluginComponentStatus.READY
        ),
        resource=resource,
        item_count=(len(parsed.servers) if not parsed.fatal else None),
        revision=parsed.revision,
        diagnostics=parsed.diagnostics,
    )


def _declared_paths(
    root: Path,
    field: str,
    declared: Any,
) -> (
    tuple[list[tuple[Path, str]], None]
    | tuple[None, PluginDiagnostic]
):
    if isinstance(declared, str):
        values = [declared]
    elif isinstance(declared, list) and all(
        isinstance(item, str) for item in declared
    ):
        values = declared
    else:
        return None, PluginDiagnostic(
            code="claude_plugin.invalid_component_path",
            severity=PluginDiagnosticSeverity.ERROR,
            message=f"Claude plugin manifest {field} must be a string or string array",
            component=_kind_for_field(field),
            resource=CLAUDE_MANIFEST_RESOURCE.value,
        )
    paths: list[tuple[Path, str]] = []
    for value in values:
        try:
            resource = _contained_resource(root, value)
        except ValueError as exc:
            return None, PluginDiagnostic(
                code="claude_plugin.invalid_component_path",
                severity=PluginDiagnosticSeverity.ERROR,
                message=f"Invalid Claude plugin {field} path: {exc}",
                component=_kind_for_field(field),
                resource=CLAUDE_MANIFEST_RESOURCE.value,
            )
        paths.append((root / resource, resource))
    return paths, None


def _safe_default(
    root: Path, default: PluginResourceReference
) -> (
    tuple[list[tuple[Path, str]], None]
    | None
):
    path = root / default.value
    if not path.exists() and not path.is_symlink():
        return None
    return [(path, default.value)], None


def _contained_resource(root: Path, value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("path must be a non-empty string")
    cleaned = value.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    parts = [part for part in cleaned.split("/") if part]
    if not parts or any(_UNSAFE_PATH_PART.match(part) for part in parts):
        raise ValueError("path must be relative to the plugin root")
    candidate = root.joinpath(*parts)
    try:
        candidate.resolve(strict=False).relative_to(root.resolve(strict=True))
    except (OSError, ValueError) as exc:
        raise ValueError("path escapes the plugin root") from exc
    return "/".join(parts)


def _count_markdown(path: Path, root: Path) -> int:
    try:
        resolved = path.resolve(strict=True)
        resolved.relative_to(root)
    except (OSError, ValueError) as exc:
        raise ValueError(str(exc)) from exc
    if resolved.is_file():
        if resolved.suffix.lower() != ".md":
            raise ValueError("component file must be Markdown")
        return 1
    if not resolved.is_dir():
        raise ValueError("component path must be a directory or Markdown file")
    count = 0
    for child in resolved.rglob("*.md"):
        try:
            child.resolve(strict=True).relative_to(root)
        except (OSError, ValueError):
            continue
        count += 1
        if count >= MAX_COMPONENT_ITEMS:
            break
    return count


def _skill_count(path: Path, root: Path) -> int:
    count = 0
    try:
        children = sorted(path.iterdir(), key=lambda item: item.name.casefold())
    except OSError:
        return 0
    for child in children:
        try:
            if not child.is_dir():
                continue
            skill = (child / "SKILL.md").resolve(strict=True)
            skill.relative_to(root)
            if skill.is_file():
                count += 1
        except (OSError, ValueError):
            continue
    return count


def _validate_hooks_object(
    value: dict[str, Any], label: str
) -> tuple[int, PluginDiagnostic | None]:
    for key, item in value.items():
        if not isinstance(key, str) or not key:
            return 0, _hooks_diagnostic(f"{label} keys must be non-empty strings")
        events = item.get("hooks") if isinstance(item, dict) and "hooks" in item else item
        if not isinstance(events, list):
            return 0, _hooks_diagnostic(
                f"{label}.{key} must be an array of hook entries"
            )
        for entry in events:
            if not isinstance(entry, dict) or not isinstance(
                entry.get("hooks"), list
            ):
                return 0, _hooks_diagnostic(
                    f"{label}.{key} entries must contain a hooks array"
                )
    return len(value), None


def _validate_hooks_object_raw(
    raw: Any, resource: str
) -> tuple[int, PluginDiagnostic | None]:
    if not isinstance(raw, dict):
        return 0, _hooks_diagnostic(
            f"Claude plugin {resource} must contain a JSON object"
        )
    events = raw.get("hooks", raw)
    if not isinstance(events, dict):
        return 0, _hooks_diagnostic(
            f"Claude plugin {resource}.hooks must contain a JSON object"
        )
    return _validate_hooks_object(events, f"{resource}.hooks")


def _hooks_diagnostic(message: str) -> PluginDiagnostic:
    return PluginDiagnostic(
        code="claude_plugin.invalid_hooks_component",
        severity=PluginDiagnosticSeverity.ERROR,
        message=message,
        component=PluginComponentKind.HOOKS,
    )


def _kind_for_field(field: str) -> PluginComponentKind:
    return (
        PluginComponentKind.COMMANDS
        if field == "commands"
        else PluginComponentKind.AGENTS
        if field == "agents"
        else PluginComponentKind.HOOKS
    )


def _required_string(raw: dict[str, Any], key: str) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not value:
        raise PluginValidationError(
            f"Claude plugin {key} must be a non-empty string"
        )
    return value


def _optional_string(raw: dict[str, Any], key: str) -> str | None:
    if key not in raw:
        return None
    value = raw[key]
    if not isinstance(value, str):
        raise PluginValidationError(f"Claude plugin {key} must be a string")
    return value


def _author_name(raw: dict[str, Any]) -> str | None:
    if "author" not in raw:
        return None
    author = raw["author"]
    if isinstance(author, str):
        return author
    if not isinstance(author, dict):
        raise PluginValidationError(
            "Claude plugin author must be a string or object"
        )
    name = author.get("name")
    if name is not None and not isinstance(name, str):
        raise PluginValidationError("Claude plugin author name must be a string")
    return name


def _keywords(raw: dict[str, Any]) -> tuple[str, ...]:
    if "keywords" not in raw:
        return ()
    value = raw["keywords"]
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise PluginValidationError("Claude plugin keywords must be a string array")
    return tuple(value)


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise PluginValidationError(f"Duplicate key in plugin manifest: {key}")
        value[key] = item
    return value


__all__ = [
    "CLAUDE_MANIFEST_RESOURCE",
    "CLAUDE_PLUGIN_SCHEMA",
    "DEFAULT_AGENTS_RESOURCE",
    "DEFAULT_COMMANDS_RESOURCE",
    "DEFAULT_HOOKS_RESOURCE",
    "DEFAULT_MCP_RESOURCE",
    "DEFAULT_SKILLS_RESOURCE",
    "ClaudePluginAdapter",
    "read_claude_manifest",
]
