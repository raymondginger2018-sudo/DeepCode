"""One command that answers "what is actually running right now?".

DEEPCODE's security posture is spread across independent inputs: the
``.deepcode/settings.json`` permission mode, the ``.claude/settings.json``
mode DEEPCODE adopts, the ``DEEPCODE_PERMISSION_MODE`` environment override,
the product access preset, the sandbox backend, and the response-side anomaly
screen. Reading any one of them is enough to be wrong — most notably on
Windows, where the Job Object backend isolates the process tree but does not
fence filesystem writes.

``deepcode doctor`` resolves all of them into one report. It is read-only: it
never prints or copies credentials, never starts or stops the service, and
never writes settings.
"""

from __future__ import annotations

try:
    from .doctor_cli_common import (
        build_report,
    )
except ImportError:
    from doctor_cli import (
        build_report,
    )

import argparse
import ast
import json
import os
import platform
import re
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from app_server.service_state import ServiceFiles
from core.domain.execution_security import (
    ExecutionAccessPreset,
    ExecutionSecurityProfile,
    normalize_permission_rules,
)
from core.harness.policy import (
    describe_security_posture,
    resolve_execution_security_profile,
)
from core.harness.sandbox import (
    STRICT_WRITE_FENCE_ENV,
    describe_backend,
    sandbox_backend,
    strict_write_fence_enabled,
)
from core.harness.sandbox_user import (
    sandbox_user_diagnostics,
    sandbox_user_status,
)
from core.harness.toolcall_anomaly import (
    DISABLE_ENV,
    _disabled_value,
    resolve_threshold,
)
from core.persistence.database import default_database_path
from core.version import __version__


def _print_report(report: dict[str, Any]) -> None:
    runtime = report["runtime"]
    configuration = report["configuration"]
    database = report["database"]
    service = report["service"]
    security = report["security"]

    def row(label: str, value: str) -> str:
        return f"  {label:<18}{value}"

    lines = [
        "",
        f"DeepCode doctor — {runtime['deepcode_version']}",
        f"  {'workspace':<14}{runtime['workspace']}",
        f"  {'runtime':<14}Python {runtime['python']} · {runtime['platform']}",
        "",
        "Configuration",
        row(
            "status",
            "ok" if configuration["ok"] else f"ERROR: {configuration['error']}",
        ),
    ]
    if configuration.get("home"):
        lines.append(row("home", configuration["home"]))
        lines.append(row("project", configuration["project"]))
    audit = configuration.get("audit") or {}
    for issue in audit.get("issues") or []:
        lines.append(
            row(
                str(issue.get("severity") or "info"),
                f"{issue.get('code')}: {issue.get('message')}",
            )
        )

    mcp = report["mcp"]
    lines += ["", "MCP servers"]
    if not mcp["available"]:
        lines.append(row("status", mcp.get("error", "unavailable")))
    else:
        lines.append(
            row(
                "status",
                f"{mcp['configured']} configured · {mcp['running']} with live processes",
            )
        )
        if mcp["running"] and mcp.get("note"):
            lines.append(row("note", mcp["note"]))
        for server in mcp["servers"]:
            if not server["processes"]:
                continue
            detail = " · ".join(
                f"pid {entry['pid']} (parent {entry['ppid']}"
                + ("" if entry["parent_alive"] else ", dead")
                + ")"
                for entry in server["processes"]
            )
            lines.append(row(server["name"], detail))

    approvals = report["approvals"]
    lines += [
        "",
        f"Approvals (last {approvals['window_days']} days)",
    ]
    if not approvals["available"]:
        lines.append(row("status", "no event log yet"))
    else:
        lines.append(row("total", f"{approvals['total']} requested"))
        if approvals["statuses"]:
            lines.append(
                row(
                    "outcomes",
                    " · ".join(
                        f"{name} {count}"
                        for name, count in sorted(
                            approvals["statuses"].items(), key=lambda pair: -pair[1]
                        )
                    ),
                )
            )
        if approvals["categories"]:
            lines.append(
                row(
                    "categories",
                    " · ".join(
                        f"{name} {count}"
                        for name, count in sorted(
                            approvals["categories"].items(), key=lambda pair: -pair[1]
                        )
                    ),
                )
            )
        if approvals["reasons"]:
            lines.append(
                row(
                    "top reasons",
                    " · ".join(
                        f"{name} ({count})"
                        for name, count in sorted(
                            approvals["reasons"].items(), key=lambda pair: -pair[1]
                        )[:3]
                    ),
                )
            )
        for entry in approvals["recent"][:3]:
            lines.append(
                row(
                    "recent",
                    f"{entry['at'][:19]} · {entry['tool']} · {entry['category']} · "
                    f"{entry['status']} · {entry['reason']}",
                )
            )

    sessions = report["sessions"]
    lines += ["", f"Sessions (last {sessions['window_days']} days)"]
    if not sessions["available"]:
        lines.append(row("status", "no session projection yet"))
    else:
        size = sessions.get("size_bytes")
        lines.append(
            row(
                "scale",
                f"{sessions['threads']} threads · {sessions['turns']} turns · "
                f"{sessions['events']:,} events"
                + (f" · {size / (1024 * 1024):.1f} MB" if size else ""),
            )
        )
        for entry in sessions["top"]:
            model = f" · {entry['model']}" if entry.get("model") else ""
            lines.append(
                row(
                    "top context",
                    f"{entry['thread']} {entry['prompt_tokens']:,} input "
                    f"({entry['cached_tokens']:,} cached) · "
                    f"{entry['responses']} responses · "
                    f"{entry['turns']} turns{model} · {entry['latest_at'][:16]}",
                )
            )

    lines += [
        "",
        "Database",
        row(
            "status",
            "ok" if database["ok"] else f"ERROR: {database.get('error', 'quick_check failed')}",
        ),
        row("path", database["path"]),
    ]
    if database.get("size_bytes") is not None:
        lines.append(row("size", f"{database['size_bytes'] / (1024 * 1024):.1f} MB"))
        lines.append(row("quick_check", str(database.get("quick_check"))))
    lines.append(row("workspace trust", database.get("workspace_trust", "unknown")))

    lines += ["", "Service"]
    record = service["record"]
    if record is None:
        lines.append(row("status", "no discovery record (not started on this database)"))
    else:
        lines.append(
            row(
                "status",
                ("running" if service["running"] else "stopped (stale record)")
                + f" · pid {record['pid']} · {record['url']}",
            )
        )
        lines.append(row("health", f"live={service['live']} · ready={service['ready']}"))
        lines.append(row("log", service["log"]))

    lines += ["", "Security"]
    if security.get("ok"):
        lines.append(
            row(
                "mode",
                f"{security['permission_mode']} "
                f"(source: {security['permission_mode_source']})",
            )
        )
        lines.append(row("access preset", str(security["access_preset"])))
        lines.append(row("command sandbox", "on" if security["command_sandbox"] else "off"))
        lines.append(
            row(
                "sandbox backend",
                f"{security['sandbox_backend']} — {security['sandbox_backend_description']}",
            )
        )
        lines.append(
            row(
                "filesystem fence",
                "YES" if security["filesystem_fence"] else "NO (writes are not confined)",
            )
        )
        lines.append(
            row(
                "strict fence",
                (
                    "on"
                    if security["strict_write_fence"]
                    else f"off (set {security['strict_write_fence_env']}=strict to opt in)"
                ),
            )
        )
        rules = security["permission_rules"]
        lines.append(
            row(
                "permission rules",
                f"{rules['total']} total · {rules['allow']} allow · "
                f"{rules['ask']} ask · {rules['deny']} deny",
            )
        )
        lines.append(
            row(
                "sensitive paths",
                "guard on" if security["sensitive_path_guard"] else "guard off (full access)",
            )
        )
        sandbox_user = security.get("sandbox_user") or {}
        if sandbox_user.get("state_present") or sandbox_user.get("backend_requested"):
            detail = "ready" if sandbox_user.get("ready") else "NOT ready"
            lines.append(
                row(
                    "sandbox user",
                    f"{sandbox_user.get('username')} · {detail} · "
                    f"account {'present' if sandbox_user.get('account_exists') else 'absent'} · "
                    f"credential {'present' if sandbox_user.get('credential_present') else 'absent'}",
                )
            )
            diag = sandbox_user.get("diagnostics") or {}
            if diag:
                checks = diag.get("checks") or {}
                issues = diag.get("issues") or []
                lines.append(
                    row(
                        "sandbox fence",
                        f"network={sandbox_user.get('network_mode')} · "
                        f"firewall={'present' if checks.get('firewall_rule_present') else 'absent'} · "
                        f"protected paths={len(sandbox_user.get('protected_paths') or [])} · "
                        + ("ok" if diag.get("ok") else f"{len(issues)} issue(s)"),
                    )
                )
                job = sandbox_user.get("job_limits") or {}
                if job:
                    lines.append(
                        row(
                            "sandbox limits",
                            f"processes {job.get('processes', 0) or 'unlimited'} · "
                            f"memory {job.get('memory_mb', 0) or 'unlimited'} MB · "
                            f"cpu {job.get('cpu_seconds', 0) or 'unlimited'} s",
                        )
                    )
        screen = security["anomaly_screen"]
        lines.append(
            row(
                "anomaly screen",
                (
                    f"DISABLED ({screen['env']}={screen['value']})"
                    if screen["disabled"]
                    else f"enabled (threshold {screen['threshold']})"
                ),
            )
        )
        lines.append(row("unattended", "yes — nobody is asked" if security["unattended"] else "no"))
        posture = service["running_posture"]
        if posture:
            lines.append(
                row(
                    "last session",
                    f"mode={posture.get('permission_mode')} "
                    f"backend={posture.get('sandbox_backend')} "
                    f"fence={posture.get('filesystem_fence')}",
                )
            )
    else:
        lines.append(row("status", f"ERROR: {security['error']}"))

    health = report.get("health") or {}
    guardrail = report.get("guardrail") or {}
    llm_docs = report.get("llm_docs") or {}
    module_specs = report.get("module_specs") or {}
    layers = ", ".join(
        f"{layer.get('name')}:{'ok' if layer.get('ok') else 'FAIL'}"
        for layer in health.get("layers") or []
    )
    lines += [
        "",
        "Health & guardrails",
        row("health", f"ok={health.get('ok')} exit={health.get('exit_code')} {layers}".rstrip()),
        row(
            "guardrail",
            f"verdict={guardrail.get('verdict')} counts={guardrail.get('counts')}",
        ),
        row(
            "llm-docs",
            f"ok={llm_docs.get('ok')} exists={llm_docs.get('exists')} "
            f"missing={len(llm_docs.get('missing') or [])}",
        ),
        row(
            "modules",
            f"ok={module_specs.get('ok')} count={module_specs.get('count')}",
        ),
    ]
    extensions = report.get("extension_api") or {}
    active_profile = (extensions.get("active_profile") or {}).get("name") or "(none)"
    lines += [
        "",
        "Extension API",
        row(
            "platform",
            f"ok={extensions.get('ok')} edition={extensions.get('edition')} "
            f"profile={active_profile} "
            f"profiles={','.join(extensions.get('profiles') or [])}",
        ),
        row(
            "modules",
            f"registered={len((extensions.get('modules') or {}).get('registered') or [])} "
            f"loaded={len((extensions.get('modules') or {}).get('loaded') or [])}",
        ),
        row(
            "bridge",
            f"namespaces={len(((extensions.get('bridge') or {}).get('namespaces') or []))} "
            f"calls={(((extensions.get('bridge') or {}).get('audit') or {}).get('calls') or 0)}",
        ),
        row(
            "state",
            f"persistence_exists={(extensions.get('persistence') or {}).get('exists')} "
            f"spans={(extensions.get('tracer') or {}).get('spans')} "
            f"funnel_decisions={(extensions.get('error_funnel') or {}).get('decisions')}",
        ),
        row(
            "handoff",
            f"targets={','.join((extensions.get('handoff') or {}).get('targets') or [])} "
            f"history={(extensions.get('handoff') or {}).get('history')}",
        ),
    ]
    bundle = report.get("support_bundle")
    if bundle:
        lines.append(row("support-bundle", str(bundle.get("path"))))

    for warning in report["warnings"]:
        lines += ["", f"WARNING: {warning}"]
    for error in report["errors"]:
        lines += ["", f"ERROR: {error}"]
    lines.append("")
    print("\n".join(lines))


def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="deepcode doctor",
        description=(
            "Report configuration, MCP processes, approvals, session growth, "
            "service and security posture."
        ),
    )
    parser.add_argument(
        "-C",
        "--workspace",
        default=os.getcwd(),
        help="workspace to report on (default: the current directory)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="emit the same report as machine-readable JSON",
    )
    parser.add_argument(
        "--write-bundle",
        default="",
        metavar="PATH",
        help="also write a redacted support bundle (tar.gz) to PATH",
    )
    args = parser.parse_args(argv)

    report = build_report(args.workspace)
    if args.write_bundle:
        try:
            from core.support_bundle import write_bundle

            written = write_bundle(args.write_bundle, workspace=args.workspace)
            report["support_bundle"] = {
                "ok": True,
                "path": str(written),
                "bytes": written.stat().st_size if written.exists() else 0,
            }
        except Exception as exc:  # noqa: BLE001 - report, don't crash doctor
            report["support_bundle"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        _print_report(report)
    return 0 if report["ok"] else 1
