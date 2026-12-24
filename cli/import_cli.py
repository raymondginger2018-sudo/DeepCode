"""Import sessions, memory notes, skills and config reports from another agent."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from core.application.external_agent_import import (
    IMPORT_SOURCES,
    ExternalImportError,
    ImportReport,
    run_import,
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="deepcode import",
        description=(
            "Import sessions, instructions/memory notes and skills from a local "
            "Codex or Claude Code install. Imported text is untrusted reference "
            "material; MCP servers and hooks are reported, never applied."
        ),
    )
    parser.add_argument(
        "--from",
        dest="source",
        required=True,
        choices=list(IMPORT_SOURCES),
        help="External agent to import from.",
    )
    parser.add_argument(
        "--workspace",
        default=".",
        help="Workspace that receives memory notes and skills (default: cwd).",
    )
    parser.add_argument(
        "--source-root",
        default=None,
        help="Override the external agent's home directory.",
    )
    parser.add_argument(
        "--database",
        type=Path,
        default=None,
        help="DeepCode database holding the import ledger.",
    )
    parser.add_argument(
        "--sessions-dir",
        default=None,
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report what would be imported without writing anything.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-import assets already recorded in the ledger.",
    )
    parser.add_argument(
        "--json", action="store_true", help="Emit machine-readable JSON."
    )
    return parser


def _print_report(report: ImportReport) -> None:
    print(f"Import source: {report.source} ({report.source_root})")
    width = max(
        (len(action.status) for action in report.actions), default=8
    )
    for action in report.actions:
        target = f" -> {action.target}" if action.target else ""
        detail = f" ({action.detail})" if action.detail else ""
        print(
            f"  [{action.status:<{width}}] {action.kind:<8} "
            f"{action.source_key}{target}{detail}"
        )
    counts = report.counts()
    print(
        "Counts: "
        + " ".join(f"{name}={value}" for name, value in counts.items())
    )
    if report.dry_run:
        print("Dry run: nothing was written.")


def run(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        report = run_import(
            args.source,
            workspace=args.workspace,
            source_root=args.source_root,
            store_root=args.sessions_dir,
            database_path=args.database,
            dry_run=args.dry_run,
            force=args.force,
        )
    except ExternalImportError as exc:
        if args.json:
            print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report.as_dict(), ensure_ascii=False, indent=2))
    else:
        _print_report(report)
    return 1 if report.counts().get("failed") else 0


if __name__ == "__main__":
    raise SystemExit(run())
