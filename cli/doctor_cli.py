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

# Mirrors ``tui/packages/core/src/settings.ts``: the persisted
# default mode is resolved before any Claude-adopted session mode, and a
# project file that contains a ``permissions`` object owns the value even when
# it omits ``defaultMode`` (normalisation then yields ``allowAll``).
_DEFAULT_MODES = ("allowAll", "askAll", "acceptEdits", "plan")
_KERNEL_MODES = ("default", "plan", "accept_edits", "auto", "full_auto", "bypass")
_DEFAULT_MODE_TO_KERNEL = {
    "askAll": "default",
    "acceptEdits": "accept_edits",
    "plan": "plan",
}
_CLAUDE_MODE_TO_KERNEL = {
    "default": "default",
    "acceptEdits": "accept_edits",
    "plan": "plan",
}


def _read_json_object(path: Path) -> dict[str, Any] | None:
    """Read one settings file; absent/unreadable/non-object files are ``None``."""

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _deepcode_default_mode(
    workspace: str, *, trusted: bool = True
) -> tuple[str | None, str]:
    """The TUI-level ``permissions.defaultMode`` and which file supplied it.

    Project settings are only honoured for trusted workspaces, matching the
    trust gate used for Claude settings; an untrusted checkout cannot choose
    its own session permission mode. User settings remain available.
    """

    candidates = []
    if trusted:
        candidates.append(
            (Path(workspace) / ".deepcode" / "settings.json", "project")
        )
    candidates.append((Path.home() / ".deepcode" / "settings.json", "user"))
    for path, label in candidates:
        data = _read_json_object(path)
        if data is None:
            continue
        permissions = data.get("permissions")
        if not isinstance(permissions, dict):
            continue
        raw = permissions.get("defaultMode")
        # An unreadable value is normalised to allowAll, exactly as the client
        # does, rather than silently falling through to a lower layer.
        mode = raw if raw in _DEFAULT_MODES else "allowAll"
        return mode, f"{label}.permissions.defaultMode"
    return None, "built_in"


def _claude_session_mode(workspace: str, *, trusted: bool) -> tuple[str | None, str | None]:
    """Claude Code's ``permissions.defaultMode``, in the client's precedence.

    Claude's project files may only influence trust-gated surfaces; an
    untrusted checkout cannot grant itself a session mode.
    """

    if not trusted:
        return None, None
    candidates = (
        (Path(workspace) / ".claude" / "settings.local.json", "project_local"),
        (Path(workspace) / ".claude" / "settings.json", "project"),
        (Path.home() / ".claude" / "settings.json", "user"),
    )
    for path, label in candidates:
        data = _read_json_object(path)
        if data is None:
            continue
        permissions = data.get("permissions")
        if not isinstance(permissions, dict):
            continue
        raw = permissions.get("defaultMode")
        mode = _CLAUDE_MODE_TO_KERNEL.get(raw) if isinstance(raw, str) else None
        if mode is not None:
            return mode, f"{label}[.claude].permissions.defaultMode"
    return None, None


def resolve_default_mode(workspace: str, *, trusted: bool) -> tuple[str, str]:
    """Resolve the mode the client will request for a fresh turn.

    Returns ``(kernel_mode, source)``. The environment override wins, matching
    the kernel's documented precedence; otherwise a persisted mode takes
    effect, falling back to Claude's adopted mode for ``allowAll``.
    """

    raw_env = os.environ.get("DEEPCODE_PERMISSION_MODE", "").strip().lower()
    if raw_env:
        if raw_env in _KERNEL_MODES:
            return raw_env, "environment"
        return "default", "environment (unrecognized, kernel falls back to default)"

    default_mode, default_source = _deepcode_default_mode(
        workspace, trusted=trusted
    )
    claude_mode, claude_source = _claude_session_mode(workspace, trusted=trusted)

    if default_mode in _DEFAULT_MODE_TO_KERNEL:
        return _DEFAULT_MODE_TO_KERNEL[default_mode], default_source
    if default_mode == "allowAll":
        if claude_mode is not None and claude_source is not None:
            return claude_mode, claude_source
        return "full_auto", default_source
    # No settings file at all: the client's built-in is allow-all.
    if claude_mode is not None and claude_source is not None:
        return claude_mode, claude_source
    return "full_auto", "built_in (allow all)"


def _count_rules(profile: ExecutionSecurityProfile) -> dict[str, int]:
    counts = {"total": len(profile.permission_rules), "allow": 0, "ask": 0, "deny": 0}
    for rule in profile.permission_rules:
        action = rule.action.value
        if action in counts:
            counts[action] += 1
    return counts


def _anomaly_screen() -> dict[str, Any]:
    disabled = _disabled_value()
    return {
        "disabled": disabled is not None,
        "value": disabled,
        "env": DISABLE_ENV,
        "threshold": resolve_threshold(),
    }


def _database_section(database: Path, workspace: str) -> dict[str, Any]:
    section: dict[str, Any] = {
        "ok": True,
        "path": str(database),
        "exists": database.exists(),
        "size_bytes": None,
        "quick_check": None,
        "workspace_trust": "unknown",
    }
    if not database.exists():
        section["ok"] = False
        section["error"] = "database does not exist yet (the service creates it on first start)"
        return section
    try:
        section["size_bytes"] = database.stat().st_size
        connection = sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True)
        try:
            row = connection.execute("PRAGMA quick_check").fetchone()
            section["quick_check"] = str(row[0]) if row else "unknown"
            canonical = os.path.normcase(str(Path(workspace).resolve()))
            found = None
            for stored, trust in connection.execute(
                "SELECT canonical_path, trust_state FROM projects"
            ):
                if os.path.normcase(str(stored)) == canonical:
                    found = str(trust)
                    break
            if found is not None:
                section["workspace_trust"] = found
        finally:
            connection.close()
    except (OSError, sqlite3.Error) as exc:
        section["ok"] = False
        section["error"] = f"{type(exc).__name__}: {exc}"
        return section
    if section["quick_check"] != "ok":
        section["ok"] = False
    return section


def _http_status(url: str) -> int | str:
    try:
        import httpx
    except ImportError:  # pragma: no cover - httpx ships with the app server
        return "unavailable"
    try:
        with httpx.Client(trust_env=False, timeout=2.0) as client:
            return client.get(url).status_code
    except Exception as exc:  # noqa: BLE001 - a probe failure is data, not a crash
        return f"{type(exc).__name__}: {exc}"


def _last_log_posture(log_path: Path) -> dict[str, Any] | None:
    """The most recent ``security posture:`` line the service wrote, if any."""

    try:
        with log_path.open("rb") as stream:
            stream.seek(0, os.SEEK_END)
            size = stream.tell()
            stream.seek(max(0, size - 262_144))
            tail = stream.read().decode("utf-8", errors="replace")
    except OSError:
        return None
    marker = "security posture: "
    index = tail.rfind(marker)
    if index < 0:
        return None
    start = tail.find("{", index + len(marker))
    if start < 0:
        return None
    # The log line is followed by later lines; cut the mapping at its matching
    # brace instead of handing the whole tail to ``literal_eval``.
    depth = 0
    in_string: str | None = None
    escaped = False
    for position in range(start, len(tail)):
        char = tail[position]
        if in_string is not None:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == in_string:
                in_string = None
            continue
        if char in "'\"":
            in_string = char
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                try:
                    value = ast.literal_eval(tail[start:position + 1])
                except (ValueError, SyntaxError):
                    return None
                return value if isinstance(value, dict) else None
    return None


def _service_section(database: Path) -> dict[str, Any]:
    files = ServiceFiles(database)
    section: dict[str, Any] = {
        "ok": True,
        "log": str(files.log),
        "record": None,
        "running": False,
        "live": None,
        "ready": None,
        "running_posture": None,
    }
    if not files.record.exists():
        return section
    try:
        pair = files.read()
    except (OSError, TypeError, ValueError) as exc:
        section["ok"] = False
        section["error"] = f"service discovery record is unreadable: {exc}"
        return section
    if pair is None:
        return section
    record, _token = pair  # the token is never printed
    section["record"] = {
        "pid": record.pid,
        "port": record.port,
        "version": record.version,
        "url": record.url,
    }
    section["running"] = files.running()
    section["live"] = _http_status(f"{record.url}/health/live")
    section["ready"] = _http_status(f"{record.url}/health/ready")
    section["running_posture"] = _last_log_posture(files.log)
    return section


_GENERIC_COMMANDS = frozenset(
    {
        "python",
        "python3",
        "pythonw",
        "node",
        "cmd",
        "powershell",
        "pwsh",
        "npx",
        "uv",
        "uvx",
    }
)


def _normalize_path_token(text: str) -> str:
    return os.path.normcase(text.replace("/", "\\")).strip('"').strip("'")


def _server_tokens(definition: Any) -> set[str]:
    """Distinctive strings that identify a stdio server in a process cmdline.

    Interpreters are deliberately excluded (``python`` matches everything);
    a script path or a wrapper name is what makes a match trustworthy.
    """

    tokens: set[str] = set()
    command = getattr(definition, "command", None) or ""
    stem = Path(command).stem.lower()
    if stem and stem not in _GENERIC_COMMANDS and len(stem) >= 4:
        tokens.add(stem)
    for arg in getattr(definition, "args", ()) or ():
        if not isinstance(arg, str) or not arg.strip():
            continue
        if arg.startswith("-"):
            # Short flags are generic; a long one is usually distinctive.
            if len(arg) >= 6:
                tokens.add(arg.lower())
        elif "/" in arg or "\\" in arg or arg.endswith((".py", ".js", ".mjs")):
            tokens.add(_normalize_path_token(arg))
        elif len(arg) >= 6:
            tokens.add(arg.lower())
    return tokens


def match_mcp_processes(
    servers: dict[str, Any], processes: list[dict[str, Any]]
) -> dict[str, list[dict[str, Any]]]:
    """Map each configured server to the processes that look like it."""

    known_pids = {process["pid"] for process in processes}
    matches: dict[str, list[dict[str, Any]]] = {name: [] for name in servers}
    for process in processes:
        cmdline = process.get("cmdline") or ()
        joined = _normalize_path_token(" ".join(cmdline))
        if not joined:
            continue
        for name, definition in servers.items():
            if getattr(definition, "type", "stdio") != "stdio":
                continue
            if getattr(definition, "enabled", True) is False:
                continue
            tokens = _server_tokens(definition)
            if any(token in joined for token in tokens):
                ppid = process.get("ppid") or 0
                matches[name].append(
                    {
                        "pid": process["pid"],
                        "ppid": ppid,
                        "parent_alive": ppid in known_pids,
                    }
                )
    return matches


def _mcp_section(config: Any | None) -> dict[str, Any]:
    section: dict[str, Any] = {
        "ok": True,
        "available": config is not None,
        "configured": 0,
        "running": 0,
        "servers": [],
        "warnings": [],
        "note": (
            "processes are matched by command line; a process may belong to "
            "another host (DSH/CLI) mounting the same script"
        ),
    }
    if config is None:
        return section
    servers = config.agent_mcp_servers
    section["configured"] = len(servers)
    if not servers:
        return section
    try:
        import psutil
    except ImportError:
        section["available"] = False
        section["error"] = "psutil is not installed; process inspection is unavailable"
        return section

    processes: list[dict[str, Any]] = []
    try:
        for process in psutil.process_iter(["pid", "ppid", "name", "cmdline"]):
            info = process.info
            processes.append(
                {
                    "pid": info.get("pid"),
                    "ppid": info.get("ppid") or 0,
                    "name": info.get("name") or "",
                    "cmdline": info.get("cmdline") or (),
                }
            )
    except Exception as exc:  # noqa: BLE001 - process enumeration is best-effort
        section["available"] = False
        section["error"] = f"{type(exc).__name__}: {exc}"
        return section

    matches = match_mcp_processes(servers, processes)
    running = 0
    for name in servers:
        entries = matches.get(name) or []
        if entries:
            running += 1
        section["servers"].append(
            {
                "name": name,
                "transport": getattr(servers[name], "type", "stdio"),
                "enabled": getattr(servers[name], "enabled", True),
                "processes": entries,
            }
        )
        by_parent: dict[int, int] = {}
        for entry in entries:
            by_parent[entry["ppid"]] = by_parent.get(entry["ppid"], 0) + 1
            if not entry["parent_alive"] and entry["ppid"] != 0:
                section["warnings"].append(
                    f"MCP server '{name}' has a process (pid {entry['pid']}) whose "
                    f"parent (pid {entry['ppid']}) is gone; it is an orphan."
                )
        for ppid, count in by_parent.items():
            if count > 1:
                section["warnings"].append(
                    f"MCP server '{name}' has {count} processes under the same "
                    f"parent (pid {ppid}); the host may have spawned it twice."
                )
    section["running"] = running
    return section


def _health_section(workspace: str) -> dict[str, Any]:
    """Layered health (core.harness.health_layers): credentials → config → workspace."""
    from core.harness.health_layers import run_health

    try:
        return run_health(workspace).to_dict()
    except Exception as exc:  # noqa: BLE001 - doctor must never crash on a probe
        return {"ok": False, "exit_code": -1, "error": f"{type(exc).__name__}: {exc}", "layers": []}


def _guardrail_section(
    approvals_section: dict[str, Any], security_section: dict[str, Any]
) -> dict[str, Any]:
    """Unified observe-only guardrail summary (core.harness.guardrail_summary).

    The anomaly-screen prompts recorded in the approvals history are fed in as
    precomputed flagged tool calls; nothing here blocks or changes behaviour.
    """
    from core.harness.guardrail_summary import build_summary

    calls: list[dict[str, Any]] = []
    flagged_reasons = approvals_section.get("reasons") or {}
    tools_by_reason: dict[str, list[str]] = {}
    for entry in approvals_section.get("recent") or []:
        tools_by_reason.setdefault(str(entry.get("reason") or ""), []).append(
            str(entry.get("tool") or "unknown")
        )
    for reason, count in sorted(flagged_reasons.items()):
        if not str(reason).startswith("flagged by the tool-call anomaly screen"):
            continue
        names = tools_by_reason.get(reason) or ["unknown"]
        for index in range(min(int(count), 50)):
            calls.append(
                {
                    "name": names[index % len(names)],
                    "flagged": True,
                    "score": 0.0,
                    "reasons": [reason],
                }
            )
    try:
        summary = build_summary(tool_calls=calls)
        return summary.to_dict()
    except Exception as exc:  # noqa: BLE001
        return {"verdict": "review", "error": f"{type(exc).__name__}: {exc}"}


def _llm_docs_section(workspace: str) -> dict[str, Any]:
    """``.llm-docs/README.md`` navigation-doc status (core.llm_docs.check_llm_docs)."""
    from core.llm_docs import check_llm_docs

    try:
        result = check_llm_docs(workspace)
        result["missing"] = list(result.get("missing") or [])[:20]
        return result
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "exists": False, "missing": [], "error": f"{type(exc).__name__}: {exc}"}


def _module_specs_section() -> dict[str, Any]:
    """Builtin composable module specs and their pipeline validation."""
    from core.module_specs import builtin_specs, validate_pipeline

    try:
        specs = builtin_specs()
        errors = validate_pipeline(specs)
        return {
            "ok": not errors,
            "count": len(specs),
            "names": [spec.name for spec in specs],
            "errors": errors,
        }
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "count": 0, "names": [], "errors": [f"{type(exc).__name__}: {exc}"]}


def _safe_reason(raw: Any) -> str:
    """A short, argument-free label for an approval reason.

    Approval payloads carry the raw tool arguments (which may hold tokens or
    env values). Only the leading clause of the human reason is kept; it is
    generated by the guards, not copied from the command line.
    """

    if not isinstance(raw, str) or not raw.strip():
        return "unspecified"
    head = re.split(r"[:;\n]|\. ", raw, maxsplit=1)[0].strip()
    head = re.sub(r"\s+", " ", head)
    return head if len(head) <= 80 else head[:79] + "…"


def _approvals_section(database: Path, *, days: int = 7) -> dict[str, Any]:
    section: dict[str, Any] = {
        "ok": True,
        "available": False,
        "window_days": days,
        "total": 0,
        "statuses": {},
        "categories": {},
        "tools": {},
        "reasons": {},
        "recent": [],
    }
    if not database.exists():
        return section
    cutoff = f"{datetime.now(timezone.utc) - timedelta(days=days):%Y-%m-%dT%H:%M:%S}"
    try:
        connection = sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True)
        try:
            rows = connection.execute(
                "SELECT payload_json FROM event_log "
                "WHERE type IN ('approval.requested', 'approval.resolved') "
                "AND timestamp >= ? ORDER BY timestamp DESC LIMIT 500",
                (cutoff,),
            ).fetchall()
        except sqlite3.OperationalError:
            return section  # no event log on this database yet
        finally:
            connection.close()
    except sqlite3.Error as exc:
        section["ok"] = False
        section["error"] = f"{type(exc).__name__}: {exc}"
        return section

    section["available"] = True
    requested: dict[str, dict[str, Any]] = {}
    resolved: dict[str, str] = {}
    for (payload,) in rows:
        try:
            approval = json.loads(payload)["approval"]
        except (ValueError, KeyError, TypeError):
            continue
        approval_id = approval.get("id")
        if not isinstance(approval_id, str):
            continue
        status = approval.get("status")
        if status and status != "pending":
            resolved[approval_id] = str(status)
        if approval_id not in requested:
            requested[approval_id] = approval

    for approval_id, approval in requested.items():
        status = resolved.get(approval_id, "pending")
        category = str(approval.get("category") or "unknown")
        request = approval.get("request") if isinstance(approval.get("request"), dict) else {}
        tool = str(request.get("toolName") or "unknown")
        reason = _safe_reason(request.get("reason"))
        section["total"] += 1
        for key, bucket in (
            ("statuses", status),
            ("categories", category),
            ("tools", tool),
            ("reasons", reason),
        ):
            counter = section[key]
            counter[bucket] = counter.get(bucket, 0) + 1
        if len(section["recent"]) < 5:
            section["recent"].append(
                {
                    "at": str(approval.get("requestedAt") or ""),
                    "thread": str(approval.get("threadId") or "")[:8],
                    "tool": tool,
                    "category": category,
                    "status": status,
                    "reason": reason,
                }
            )
    return section


#: Advisory threshold for the latest request's input tokens. The point is not
#: to guess a model's window (they differ) but to make an active session's
#: context visible before it has to compact mid-task.
_HIGH_CONTEXT_TOKENS = 300_000


def _sessions_section(database: Path, *, days: int = 7) -> dict[str, Any]:
    """Recent session growth — threads, turns, events, latest context.

    Deliberately reports identities and sizes only: titles and prompts are the
    user's content and have no place in a posture report. ``turn.usage.recorded``
    carries the provider's own token counts, which is the one number that tells
    a long session apart from a merely old one.
    """

    section: dict[str, Any] = {
        "ok": True,
        "available": False,
        "window_days": days,
        "threads": 0,
        "turns": 0,
        "events": 0,
        "size_bytes": None,
        "top": [],
        "warnings": [],
    }
    if not database.exists():
        return section

    cutoff = f"{datetime.now(timezone.utc) - timedelta(days=days):%Y-%m-%dT%H:%M:%S}"
    try:
        connection = sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True)
        try:
            try:
                section["threads"] = connection.execute(
                    "SELECT count(*) FROM threads"
                ).fetchone()[0]
                section["turns"] = connection.execute(
                    "SELECT count(*) FROM turns"
                ).fetchone()[0]
                section["events"] = connection.execute(
                    "SELECT count(*) FROM event_log"
                ).fetchone()[0]
            except sqlite3.OperationalError:
                return section  # a database without the projection yet

            rows = connection.execute(
                "SELECT thread_id, timestamp, payload_json FROM event_log "
                "WHERE type = 'turn.usage.recorded' AND timestamp >= ? "
                "ORDER BY timestamp DESC LIMIT 5000",
                (cutoff,),
            ).fetchall()

            # Rows are newest-first, so the first one seen per thread is the
            # latest request — the context the next turn would resend.
            by_thread: dict[str, dict[str, Any]] = {}
            for thread_id, timestamp, payload in rows:
                entry = by_thread.get(thread_id)
                if entry is None:
                    usage: dict[str, Any] = {}
                    try:
                        parsed = json.loads(payload)
                        if isinstance(parsed.get("usage"), dict):
                            usage = parsed["usage"]
                    except (ValueError, TypeError, AttributeError):
                        pass
                    entry = by_thread[thread_id] = {
                        "thread_id": thread_id,
                        "thread": str(thread_id)[:8],
                        "latest_at": str(timestamp or ""),
                        "prompt_tokens": int(usage.get("prompt_tokens") or 0),
                        "cached_tokens": int(usage.get("cached_tokens") or 0),
                        "responses": 0,
                        "model": None,
                        "turns": 0,
                        "events": 0,
                    }
                entry["responses"] += 1

            top = sorted(
                by_thread.values(), key=lambda item: -item["prompt_tokens"]
            )[:5]
            for entry in top:
                meta = connection.execute(
                    "SELECT model, "
                    "(SELECT count(*) FROM turns WHERE thread_id = threads.id), "
                    "(SELECT count(*) FROM event_log WHERE thread_id = threads.id) "
                    "FROM threads WHERE id = ?",
                    (entry.pop("thread_id"),),
                ).fetchone()
                if meta is not None:
                    entry["model"] = meta[0]
                    entry["turns"] = meta[1]
                    entry["events"] = meta[2]
            section["top"] = top
            try:
                section["size_bytes"] = database.stat().st_size
            except OSError:
                pass
            section["available"] = True
        finally:
            connection.close()
    except sqlite3.Error as exc:
        section["ok"] = False
        section["error"] = f"{type(exc).__name__}: {exc}"
        return section

    heavy = [
        entry
        for entry in section["top"]
        if entry["prompt_tokens"] >= _HIGH_CONTEXT_TOKENS
    ]
    if heavy:
        largest = max(heavy, key=lambda entry: entry["prompt_tokens"])
        noun = "session" if len(heavy) == 1 else "sessions"
        section["warnings"].append(
            f"{len(heavy)} {noun} in the last {days} days last sent at least "
            f"{_HIGH_CONTEXT_TOKENS:,} input tokens (largest "
            f"{largest['prompt_tokens']:,} on {largest['thread']}); every turn "
            "re-sends that context, so compact or start a new session to bound "
            "token cost."
        )
    return section


def _extension_api_section(workspace: str) -> dict[str, Any]:
    """Extension API platform status (shared with ``python -m core.extension_api doctor``)."""
    try:
        from core.config import load_config_for_workspace
        from core.extension_api.runtime_bridge import extension_doctor_report

        config = None
        try:
            config = load_config_for_workspace(workspace)
        except Exception:  # noqa: BLE001 - configuration section reports this
            config = None
        return extension_doctor_report(mode="desktop", config=config)
    except Exception as exc:  # noqa: BLE001 - doctor must never crash on a probe
        return {
            "ok": False,
            "errors": [f"extension_api: {type(exc).__name__}: {exc}"],
        }


def _configuration_section(workspace: str) -> tuple[dict[str, Any], Any | None]:
    section: dict[str, Any] = {"ok": True, "error": None, "mcp_servers": None}
    config = None
    try:
        from core.config import home_config_path, load_config_for_workspace, project_config_path
        from core.config_registry import audit_config

        config = load_config_for_workspace(workspace)
        section["home"] = str(home_config_path())
        section["project"] = str(project_config_path(workspace))
        section["profile"] = getattr(config, "profile", None)
        section["mcp_servers"] = len(config.agent_mcp_servers)
        audit = audit_config(workspace)
        section["audit"] = audit
    except Exception as exc:  # noqa: BLE001 - the point is to report, not raise
        section["ok"] = False
        section["error"] = f"{type(exc).__name__}: {exc}"
    return section, config


def _security_section(
    config: Any | None,
    workspace: str,
    *,
    trusted: bool,
) -> dict[str, Any]:
    mode, mode_source = resolve_default_mode(workspace, trusted=trusted)
    backend = sandbox_backend()

    try:
        preset_value = getattr(config.security, "access_preset", None) if config else None
        if preset_value is not None:
            # A product preset is atomic and wins over the legacy per-turn
            # mode for new sessions; report its real enforcement facts.
            profile = ExecutionSecurityProfile.for_preset(
                ExecutionAccessPreset(preset_value),
                permission_rules=normalize_permission_rules(
                    getattr(config.security, "permissions", None)
                ),
            )
        else:
            profile = resolve_execution_security_profile(
                getattr(config, "security", None), mode_override=mode
            )
    except (ValueError, TypeError, AttributeError) as exc:
        return {
            "ok": False,
            "error": f"could not resolve the security profile: {type(exc).__name__}: {exc}",
            "permission_mode": mode,
            "permission_mode_source": mode_source,
            "sandbox_backend": backend,
        }

    posture = describe_security_posture(profile, sandbox_backend=backend)
    sandbox_user = sandbox_user_status()
    sandbox_user["diagnostics"] = (
        sandbox_user_diagnostics() if sandbox_user.get("state_present") else None
    )
    posture.update(
        {
            "ok": True,
            "permission_mode_source": mode_source,
            "turn_permission_mode": mode,
            "configured_access_preset": preset_value,
            "sandbox_backend_description": describe_backend(backend),
            "permission_rules": _count_rules(profile),
            "sensitive_path_guard": preset_value != "full_access",
            "strict_write_fence": strict_write_fence_enabled(),
            "strict_write_fence_env": STRICT_WRITE_FENCE_ENV,
            "anomaly_screen": _anomaly_screen(),
            # Read-only view of the opt-in Windows write-fence backend. No
            # credential material is included; see sandbox_user_status().
            "sandbox_user": sandbox_user,
        }
    )
    return posture


def build_report(workspace: str) -> dict[str, Any]:
    workspace = str(Path(workspace).expanduser().resolve())
    database = default_database_path()

    database_section = _database_section(database, workspace)
    trusted = database_section["workspace_trust"] == "trusted"

    configuration_section, config = _configuration_section(workspace)
    security_section = _security_section(config, workspace, trusted=trusted)
    service_section = _service_section(database)
    mcp_section = _mcp_section(config)
    approvals_section = _approvals_section(database)
    sessions_section = _sessions_section(database)
    extension_section = _extension_api_section(workspace)

    warnings: list[str] = list(mcp_section["warnings"])
    warnings.extend(sessions_section["warnings"])
    for issue in (configuration_section.get("audit") or {}).get("issues") or []:
        if issue.get("severity") in {"warning", "error"}:
            warnings.append(f"config[{issue.get('code')}]: {issue.get('message')}")
    errors: list[str] = []
    if not configuration_section["ok"]:
        errors.append(f"configuration: {configuration_section['error']}")
    if not database_section["ok"]:
        errors.append(f"database: {database_section.get('error', 'quick_check failed')}")
    if not service_section["ok"]:
        errors.append(f"service: {service_section.get('error', 'unreadable record')}")
    if not security_section["ok"]:
        errors.append(f"security: {security_section['error']}")
    if not mcp_section["ok"]:
        errors.append(f"mcp: {mcp_section.get('error', 'process inspection failed')}")
    if not approvals_section["ok"]:
        errors.append(f"approvals: {approvals_section.get('error', 'unreadable event log')}")
    if not sessions_section["ok"]:
        errors.append(f"sessions: {sessions_section.get('error', 'unreadable event log')}")
    if not extension_section.get("ok"):
        for issue in extension_section.get("errors") or ["extension API check failed"]:
            errors.append(f"extension-api: {issue}")

    if security_section.get("command_sandbox") and not security_section.get(
        "filesystem_fence"
    ):
        warnings.append(
            "the command sandbox cannot fence filesystem writes on this backend "
            f"({security_section.get('sandbox_backend')}): a shell command can modify "
            "files outside the workspace. Set "
            f"{STRICT_WRITE_FENCE_ENV}=strict to require approval for shell commands, "
            "or set up the Windows sandbox-user backend "
            "(`deepcode sandbox-user setup`, run elevated)."
        )
    sandbox_user = security_section.get("sandbox_user") or {}
    if sandbox_user.get("backend_requested") and not sandbox_user.get("ready"):
        warnings.append(
            "DEEPCODE_SANDBOX_BACKEND requests the sandbox-user backend, but its "
            "setup is incomplete or failed its smoke test "
            f"(account exists: {sandbox_user.get('account_exists')}, "
            f"credential present: {sandbox_user.get('credential_present')}); "
            "the sandbox degraded to none. Run `deepcode sandbox-user status` "
            "and re-run `deepcode sandbox-user setup` from an elevated terminal."
        )
    diagnostics = sandbox_user.get("diagnostics") or {}
    for issue in diagnostics.get("issues") or []:
        warnings.append(f"sandbox-user diagnostics: {issue}")
    anomaly = security_section.get("anomaly_screen") or {}
    if approvals_section.get("available") and not anomaly.get("disabled"):
        flagged = sum(
            count
            for reason, count in approvals_section["reasons"].items()
            if reason.startswith("flagged by the tool-call anomaly screen")
        )
        if flagged:
            warnings.append(
                f"the tool-call anomaly screen is enabled in this shell and "
                f"accounted for {flagged} of {approvals_section['total']} approvals "
                f"in the last {approvals_section['window_days']} days; if those "
                f"prompts are unwanted, set {DISABLE_ENV}=0 for the environment "
                "that launches the client."
            )
    if service_section["record"] is not None and not service_section["running"]:
        warnings.append(
            "a service discovery record exists but its lifetime lease is not held: "
            "the service is stopped (the record is stale)."
        )
    if service_section["running"] and service_section["ready"] not in (200, None):
        warnings.append(
            f"the service is running but /health/ready returned {service_section['ready']!r}."
        )
    if security_section.get("turn_permission_mode") != security_section.get(
        "permission_mode"
    ):
        warnings.append(
            "the per-turn mode requested by the client "
            f"({security_section.get('turn_permission_mode')}) differs from the profile "
            f"in force ({security_section.get('permission_mode')}); a session's access "
            "preset wins over the default mode."
        )
    running_posture = service_section.get("running_posture") or {}
    running_mode = running_posture.get("permission_mode")
    if (
        running_mode
        and security_section.get("permission_mode")
        and running_mode != security_section["permission_mode"]
    ):
        warnings.append(
            f"the service's last recorded session used permission mode "
            f"{running_mode!r}, while the configuration now resolves to "
            f"{security_section['permission_mode']!r}; start a new session for "
            "the change to take effect."
        )

    return {
        "ok": not errors,
        "runtime": {
            "python": platform.python_version(),
            "platform": platform.platform(),
            "deepcode_version": __version__,
            "workspace": workspace,
        },
        "configuration": configuration_section,
        "database": database_section,
        "service": service_section,
        "security": security_section,
        "mcp": mcp_section,
        "approvals": approvals_section,
        "sessions": sessions_section,
        "extension_api": extension_section,
        "health": _health_section(workspace),
        "guardrail": _guardrail_section(approvals_section, security_section),
        "llm_docs": _llm_docs_section(workspace),
        "module_specs": _module_specs_section(),
        "support_bundle": None,
        "warnings": warnings,
        "errors": errors,
    }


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


__all__ = ["build_report", "resolve_default_mode", "run"]


if __name__ == "__main__":
    raise SystemExit(run())
