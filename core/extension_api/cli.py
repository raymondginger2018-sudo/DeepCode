"""Command line entry for the extension API utilities.

Usage::

    python -m core.extension_api profiles list
    python -m core.extension_api profiles show ci
    python -m core.extension_api graph validate graph.json
    python -m core.extension_api options export --project p.json --user u.json
    python -m core.extension_api options import envelope.json
    python -m core.extension_api doctor --mode desktop --bootstrap-log
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from core.extension_api.bootstrap import BootstrapError, ExecutionMode, bootstrap
from core.extension_api.bridge import BridgeError
from core.extension_api.capabilities import Entitlements
from core.extension_api.cleanup import CleanupError
from core.extension_api.graph import AnalysisGraph, GraphError
from core.extension_api.ipc import ControlChannelError
from core.extension_api.mcp_protocol import ProtocolError
from core.extension_api.persistence import OptionsError, export_options, import_options
from core.extension_api.profiles import (
    ProfileError,
    available_profiles,
    load_profile,
)


def _load_json_object(path: str) -> dict[str, Any]:
    raw = json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise TypeError(f"{path} must contain a JSON object")
    return raw


def _cmd_profiles_list(_args: argparse.Namespace) -> int:
    names = available_profiles()
    if not names:
        print("no built-in profiles found")
        return 0
    for name in names:
        profile = load_profile(name)
        print(f"{name:12s} {profile.description}")
    return 0


def _cmd_profiles_show(args: argparse.Namespace) -> int:
    profile = load_profile(args.name)
    print(json.dumps(profile.to_dict(), ensure_ascii=False, indent=2, sort_keys=True))
    return 0


def _cmd_graph_validate(args: argparse.Namespace) -> int:
    graph = AnalysisGraph.load(args.path, validate=False)
    result = graph.validate()
    print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    return 0 if result.ok else 1


def _cmd_options_export(args: argparse.Namespace) -> int:
    project = _load_json_object(args.project)
    user = _load_json_object(args.user)
    paths = [p.strip() for p in args.paths.split(",")] if args.paths else None
    payload = export_options(project, user, paths=paths)
    if args.output:
        Path(args.output).expanduser().write_text(payload + "\n", encoding="utf-8")
    else:
        print(payload)
    return 0


def _cmd_options_import(args: argparse.Namespace) -> int:
    raw = Path(args.path).expanduser().read_text(encoding="utf-8")
    snapshot = import_options(raw)
    print(json.dumps(snapshot.to_dict(), ensure_ascii=False, indent=2, sort_keys=True))
    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    argv = [f"--mode={args.mode}"]
    if args.bootstrap_log:
        argv.append("--bootstrap-log")
    for key in ("provider", "model", "profile", "python", "runtime_home"):
        value = getattr(args, key, "")
        if value:
            argv.append(f"--{key.replace('_', '-')}={value}")
    result = bootstrap(
        argv,
        entitlements=Entitlements.from_env(),
        raise_on_missing_entitlement=args.strict,
    )
    payload = result.to_dict()
    payload["version"] = "deepcode-extension-api/2"
    print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
    return 0 if result.ok else 1


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m core.extension_api")
    sub = parser.add_subparsers(dest="command", required=True)

    profiles = sub.add_parser("profiles", help="inspect built-in execution profiles")
    profiles_sub = profiles.add_subparsers(dest="profiles_command", required=True)
    list_cmd = profiles_sub.add_parser("list", help="list built-in profiles")
    list_cmd.set_defaults(func=_cmd_profiles_list)
    show_cmd = profiles_sub.add_parser("show", help="print one profile as JSON")
    show_cmd.add_argument("name")
    show_cmd.set_defaults(func=_cmd_profiles_show)

    graph = sub.add_parser("graph", help="validate analysis graph JSON")
    graph_sub = graph.add_subparsers(dest="graph_command", required=True)
    validate_cmd = graph_sub.add_parser("validate", help="validate a graph file")
    validate_cmd.add_argument("path")
    validate_cmd.set_defaults(func=_cmd_graph_validate)

    options = sub.add_parser("options", help="export/import project+user options")
    options_sub = options.add_subparsers(dest="options_command", required=True)
    export_cmd = options_sub.add_parser("export")
    export_cmd.add_argument("--project", required=True)
    export_cmd.add_argument("--user", required=True)
    export_cmd.add_argument("--paths", default="", help="comma-separated dotted paths")
    export_cmd.add_argument("-o", "--output", default="")
    export_cmd.set_defaults(func=_cmd_options_export)
    import_cmd = options_sub.add_parser("import")
    import_cmd.add_argument("path")
    import_cmd.set_defaults(func=_cmd_options_import)

    doctor = sub.add_parser("doctor", help="bootstrap self-check report as JSON")
    doctor.add_argument("--mode", choices=[m.value for m in ExecutionMode], default="desktop")
    doctor.add_argument("--bootstrap-log", action="store_true")
    doctor.add_argument("--provider", default="")
    doctor.add_argument("--model", default="")
    doctor.add_argument("--profile", default="")
    doctor.add_argument("--python", default="")
    doctor.add_argument("--runtime-home", dest="runtime_home", default="")
    doctor.add_argument(
        "--strict", action="store_true",
        help="fail when the edition is missing capability-gated entitlements",
    )
    doctor.set_defaults(func=_cmd_doctor)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (
        ProfileError,
        GraphError,
        OptionsError,
        BootstrapError,
        BridgeError,
        CleanupError,
        ControlChannelError,
        ProtocolError,
        TypeError,
        ValueError,
        OSError,
    ) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
