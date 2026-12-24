"""Manage local Plugin registrations consumed by every DeepCode surface."""

from __future__ import annotations

import argparse
import json
import sys

from core.application.errors import ApplicationError
from core.application.plugin_service import PluginDiscovery, PluginInfo, PluginService
from core.plugins.host import LocalPluginHost
from core.skills.host import SkillWorkspaceRegistry


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="deepcode plugin",
        description=(
            "Register local Plugins whose Skills join the shared Skill runtime."
        ),
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list", help="List registered Plugins and validation errors.")
    add = commands.add_parser("add", help="Register a local Plugin directory.")
    add.add_argument("path")
    for action in ("enable", "disable"):
        command = commands.add_parser(action, help=f"{action.title()} a Plugin.")
        command.add_argument("plugin_id")
    remove = commands.add_parser(
        "remove",
        help="Unregister a Plugin without deleting its source directory.",
    )
    remove.add_argument("plugin_id")
    remove.add_argument("--yes", action="store_true", help="Skip confirmation.")
    marketplace = commands.add_parser(
        "marketplace",
        help="Manage Claude Code plugin marketplaces.",
    )
    market_commands = marketplace.add_subparsers(
        dest="marketplace_command",
        required=True,
    )
    market_commands.add_parser("list", help="List registered marketplaces.")
    add_market = market_commands.add_parser(
        "add",
        help="Register a marketplace directory or git repository.",
    )
    add_market.add_argument("source")
    remove_market = market_commands.add_parser(
        "remove",
        help="Unregister a marketplace (installed Plugins keep their registration).",
    )
    remove_market.add_argument("selector")
    install = market_commands.add_parser(
        "install",
        help="Install one marketplace Plugin entry (name or name@marketplace).",
    )
    install.add_argument("plugin")
    install.add_argument("--marketplace", default=None)
    lock = commands.add_parser(
        "lock",
        help="Write or verify the Plugin lockfile (version + manifest pins).",
    )
    lock.add_argument(
        "--check",
        action="store_true",
        help="Verify without writing; exit 1 when a pin drifted or is missing.",
    )
    return parser


def run(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    skill_hosts = SkillWorkspaceRegistry()
    host = LocalPluginHost(skill_hosts, monitor=False)
    service = PluginService(host)
    try:
        if args.command == "list":
            return _print_discovery(service.list(), as_json=args.json)
        if args.command == "add":
            return _print_discovery(service.add(args.path), as_json=args.json)
        if args.command in {"enable", "disable"}:
            return _print_discovery(
                service.set_enabled(
                    args.plugin_id,
                    enabled=args.command == "enable",
                ),
                as_json=args.json,
            )
        if args.command == "marketplace":
            return _run_marketplace(service, args)
        if args.command == "lock":
            report = (
                service.lock_status() if args.check else service.write_lock()
            )
            return _print_lock(report, as_json=args.json, check=args.check)
        if args.command == "remove":
            current = next(
                (
                    plugin
                    for plugin in service.list().plugins
                    if plugin.id == args.plugin_id or plugin.name == args.plugin_id
                ),
                None,
            )
            if current is None:
                raise ValueError(f"Plugin is not registered: {args.plugin_id}")
            if not args.yes:
                if not sys.stdin.isatty():
                    raise ValueError(
                        "remove requires --yes when stdin is not interactive"
                    )
                answer = input(
                    f"Unregister Plugin {current.name!r}? Source files stay in place. [y/N] "
                )
                if answer.strip().lower() not in {"y", "yes"}:
                    print("cancelled")
                    return 1
            removed = service.remove(current.id)
            if args.json:
                print(
                    json.dumps(
                        {"removed": True, "plugin": _plugin_view(removed)},
                        ensure_ascii=False,
                    )
                )
            else:
                print(f"unregistered {removed.name} ({removed.id}); source files kept")
            return 0
    except (ApplicationError, OSError, ValueError) as exc:
        if args.json:
            print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 2
    finally:
        service.close()
        skill_hosts.close()
    return 2


def _run_marketplace(service: PluginService, args) -> int:
    action = args.marketplace_command
    if action == "list":
        return _print_marketplaces(service.marketplaces(), as_json=args.json)
    if action == "add":
        return _print_marketplaces(
            service.add_marketplace(args.source),
            as_json=args.json,
        )
    if action == "remove":
        return _print_marketplaces(
            service.remove_marketplace(args.selector),
            as_json=args.json,
        )
    if action == "install":
        return _print_discovery(
            service.install(args.plugin, args.marketplace),
            as_json=args.json,
        )
    return 2


def _print_marketplaces(discovery, *, as_json: bool) -> int:
    if as_json:
        print(
            json.dumps(
                {
                    "marketplaces": [
                        _marketplace_view(item) for item in discovery.marketplaces
                    ]
                },
                ensure_ascii=False,
            )
        )
        return 0
    if not discovery.marketplaces:
        print("No marketplaces registered.")
        return 0
    print(f"{'NAME':<24} {'PLUGINS':<8} {'OWNER':<16} PATH")
    for item in discovery.marketplaces:
        print(
            f"{item.name[:24]:<24} {len(item.plugins):<8} "
            f"{(item.owner or '-'):<16} {item.path}"
        )
        if item.error:
            print(f"  error: {item.error}")
        for diagnostic in item.diagnostics:
            print(f"  {diagnostic}")
    return 0


def _marketplace_view(item) -> dict:
    return {
        "name": item.name,
        "path": item.path,
        "owner": item.owner,
        "error": item.error,
        "diagnostics": list(item.diagnostics),
        "plugins": [
            {
                "name": plugin.name,
                "description": plugin.description,
                "version": plugin.version,
                "source": plugin.source,
                "path": plugin.path,
                "error": plugin.error,
            }
            for plugin in item.plugins
        ],
    }


def _print_lock(report, *, as_json: bool, check: bool) -> int:
    if as_json:
        print(
            json.dumps(
                {
                    "path": report.path,
                    "inSync": report.in_sync,
                    "locked": len(report.entries),
                    "missing": list(report.missing),
                    "untracked": list(report.untracked),
                    "drift": [
                        {
                            "installationId": item.installation_id,
                            "name": item.name,
                            "fields": list(item.fields),
                        }
                        for item in report.drift
                    ],
                },
                ensure_ascii=False,
            )
        )
        return 0 if report.in_sync or not check else 1
    if not check:
        print(f"Wrote Plugin lockfile with {len(report.entries)} plugins: {report.path}")
        return 0
    if report.in_sync:
        print(f"Plugin lockfile is in sync ({len(report.entries)} plugins): {report.path}")
        return 0
    for name in report.untracked:
        print(f"untracked: {name} is registered but not pinned")
    for name in report.missing:
        print(f"missing: {name} is pinned but no longer registered")
    for item in report.drift:
        print(f"drift: {item.name} changed ({', '.join(item.fields)})")
    print(f"Plugin lockfile is out of date: {report.path}")
    return 1


def _print_discovery(discovery: PluginDiscovery, *, as_json: bool) -> int:
    if as_json:
        print(
            json.dumps(
                {
                    "revision": discovery.revision,
                    "plugins": [_plugin_view(plugin) for plugin in discovery.plugins],
                    "diagnostics": [
                        _diagnostic_view(item) for item in discovery.diagnostics
                    ],
                },
                ensure_ascii=False,
            )
        )
        return 0
    for diagnostic in discovery.diagnostics:
        print(
            f"{diagnostic.severity}: {diagnostic.message}",
            file=sys.stderr,
        )
    if not discovery.plugins:
        print("No Plugins registered.")
        return 0
    print(f"{'STATUS':<10} {'VERSION':<14} {'NAME':<28} PATH")
    for plugin in discovery.plugins:
        print(
            f"{plugin.status:<10} {(plugin.version or '-'):<14} "
            f"{plugin.name[:28]:<28} {plugin.path}"
        )
        if plugin.error:
            print(f"  error: {plugin.error}")
    return 0


def _plugin_view(plugin: PluginInfo) -> dict:
    return {
        "id": plugin.id,
        "name": plugin.name,
        "version": plugin.version,
        "description": plugin.description,
        "status": plugin.status,
        "enabled": plugin.enabled,
        "source": plugin.source,
        "path": plugin.path,
        "schema": plugin.schema,
        "manifestPath": plugin.manifest_path,
        "manifestRevision": plugin.manifest_revision,
        "components": [
            {
                "kind": component.kind,
                "status": component.status,
                "resource": component.resource,
                "itemCount": component.item_count,
                "diagnostics": [
                    _diagnostic_view(item) for item in component.diagnostics
                ],
            }
            for component in plugin.components
        ],
        "diagnostics": [_diagnostic_view(item) for item in plugin.diagnostics],
        "error": plugin.error,
    }


def _diagnostic_view(diagnostic) -> dict:
    return {
        "code": diagnostic.code,
        "severity": diagnostic.severity,
        "message": diagnostic.message,
        "component": diagnostic.component,
        "resource": diagnostic.resource,
    }


if __name__ == "__main__":
    raise SystemExit(run())
