#!/usr/bin/env python3
"""Static import-boundary checks for the documented architecture layers.

The rules mirror docs/P1_APP_SERVER_ARCHITECTURE.md and
docs/P2_AGENT_EXECUTION_ARCHITECTURE.md:

* app_server validates RPC and invokes core.application; it never imports cli.
* app_server owns no SQL details (sqlite3 imports are rejected).
* core.domain depends only on the domain layer and the config/contract helpers.
* core.persistence never imports application, agent runtime, provider, or UI code.
* core and app_server never import cli or app_server in the wrong direction.
* AgentRunner is constructed only through core.agent_runtime.runner_factory.

Run from the repository root. Exits non-zero when a violation is found.
"""

from __future__ import annotations

import ast
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

PACKAGES = ("core", "deepcode_security", "app_server", "cli")
RUNNER_CONSTRUCTION_SCAN = ("core", "app_server", "cli", "workflows")
RUNNER_CONSTRUCTION_ALLOWED = frozenset(
    {
        "core/agent_runtime/runner.py",
        "core/agent_runtime/runner_factory.py",
    }
)


@dataclass(frozen=True)
class Rule:
    source_prefix: str
    forbidden: tuple[str, ...]
    reason: str
    exempt: tuple[str, ...] = ()


RULES: tuple[Rule, ...] = (
    Rule(
        "core",
        ("app_server", "cli"),
        "core must stay frontend-neutral",
    ),
    Rule(
        "deepcode_security",
        ("app_server", "cli"),
        "security modules must stay frontend-neutral",
    ),
    Rule(
        "app_server",
        ("cli",),
        "app_server must not depend on the CLI package",
        exempt=("app_server/__main__.py",),
    ),
    Rule(
        "core.domain",
        (
            "core.agent_runtime",
            "core.application",
            "core.events",
            "core.harness",
            "core.loop",
            "core.mcp",
            "core.mcp_servers",
            "core.persistence",
            "core.plugins",
            "core.providers",
            "core.sessions",
            "core.skills",
            "core.schedule",
            "core.team",
        ),
        "domain must not import runtime, application, UI, provider, or capability implementations",
    ),
    Rule(
        "core.persistence",
        (
            "core.agent_runtime",
            "core.application",
            "core.events",
            "core.harness",
            "core.providers",
            "core.sessions",
        ),
        "persistence is the lower data layer",
    ),
    Rule(
        "core.sessions",
        (
            "core.application",
            "core.events",
            "core.harness",
            "core.providers",
            "core.persistence",
        ),
        "sessions owns canonical JSONL storage and must not depend on application or persistence",
    ),
    Rule(
        "core.providers",
        ("core.harness", "core.application", "core.agent_runtime"),
        "provider clients are lower than harness/application/runtime",
    ),
)

SQLITE_FORBIDDEN_PREFIXES = ("app_server",)
SQLITE_EXEMPT = ("app_server/__main__.py", "app_server/runtime_probe.py")


def _module_name(path: Path) -> str:
    rel = path.relative_to(ROOT).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _imports(path: Path) -> set[str]:
    tree = ast.parse(
        path.read_text(encoding="utf-8", errors="ignore"), filename=str(path)
    )
    found: set[str] = set()
    module = _module_name(path)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = module.split(".")
                if path.name != "__init__.py":
                    base = base[:-1]
                keep = len(base) - node.level + 1
                if keep <= 0:
                    parts = []
                else:
                    parts = base[:keep]
                if node.module:
                    parts = [*parts, *node.module.split(".")]
                found.add(".".join(parts))
            elif node.module:
                found.add(node.module)
    return found


def _matches(module: str, prefix: str) -> bool:
    return module == prefix or module.startswith(prefix + ".")


def _source_files(packages: tuple[str, ...] = PACKAGES) -> list[Path]:
    files: list[Path] = []
    for package in packages:
        root = ROOT / package
        if not root.exists():
            continue
        for path in root.rglob("*.py"):
            if "__pycache__" in path.parts:
                continue
            files.append(path)
    return sorted(files)


def find_violations() -> list[str]:
    violations: list[str] = []
    for path in _source_files():
        rel = path.relative_to(ROOT).as_posix()
        module = _module_name(path)
        imports = _imports(path)
        for rule in RULES:
            if not _matches(module, rule.source_prefix):
                continue
            if rel in rule.exempt:
                continue
            for imported in sorted(imports):
                for forbidden in rule.forbidden:
                    if _matches(imported, forbidden):
                        violations.append(f"{rel}: imports {imported} ({rule.reason})")
        if (
            any(rel.startswith(prefix + "/") for prefix in SQLITE_FORBIDDEN_PREFIXES)
            and rel not in SQLITE_EXEMPT
        ):
            for imported in sorted(imports):
                if imported == "sqlite3":
                    violations.append(
                        f"{rel}: imports sqlite3 (app_server must not issue SQL directly)"
                    )

    for path in _source_files(("core",)):
        rel = path.relative_to(ROOT).as_posix()
        source = path.read_text(encoding="utf-8", errors="ignore")
        if "Compatibility shim; implementation lives in" in source[:300]:
            continue
        tree = ast.parse(source, filename=str(path))
        for node in tree.body:
            modules: list[str] = []
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                modules = [node.module]
            for module in modules:
                if _matches(module, "deepcode_security"):
                    violations.append(
                        f"{rel}: top-level import of {module} (core must load the security package lazily or not at all)"
                    )

    for path in _source_files(RUNNER_CONSTRUCTION_SCAN):
        rel = path.relative_to(ROOT).as_posix()
        if rel in RUNNER_CONSTRUCTION_ALLOWED:
            continue
        tree = ast.parse(
            path.read_text(encoding="utf-8", errors="ignore"), filename=str(path)
        )
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = (
                func.id
                if isinstance(func, ast.Name)
                else func.attr
                if isinstance(func, ast.Attribute)
                else ""
            )
            if name == "AgentRunner":
                violations.append(
                    f"{rel}: constructs AgentRunner directly (use core.agent_runtime.runner_factory)"
                )
    return violations


def main() -> int:
    violations = find_violations()
    if violations:
        print(f"[X] {len(violations)} import-boundary violation(s):")
        for violation in violations:
            print(f"  - {violation}")
        return 1
    print("[OK] import boundaries clean")
    return 0


if __name__ == "__main__":
    sys.exit(main())
