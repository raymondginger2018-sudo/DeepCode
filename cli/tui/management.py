"""Session management commands for the classic TUI.

``/memory``, ``/hooks``, ``/tasks``, ``/plugin`` and ``/usage`` — the same
surfaces the TUI exposes as panels. The classic TUI runs in two modes: against
the shared service (``runtime_mode == "service"``, the default) where every
read/write is an RPC, and in-process compatibility mode where the kernel
objects are local. Each command branches once on that and shares the
formatting.
"""

from __future__ import annotations

import asyncio
from typing import Any

from core.application.errors import ApplicationError


def _service_rpc(app) -> Any | None:
    """The blocking RPC client when the TUI is service-backed, else None."""
    client = app.thread_client
    if getattr(client, "runtime_mode", "") == "service":
        return getattr(client, "rpc", None)
    return None


def _local_application(app) -> Any | None:
    return getattr(app.thread_client, "application", None)


def _thread_id(app) -> str:
    return str(app.thread_client.session_id)


def _project_id(app) -> str | None:
    return getattr(getattr(app.thread_client, "project", None), "id", None)


async def _service_call(app, method: str, params: dict[str, Any]) -> dict[str, Any]:
    rpc = _service_rpc(app)
    if rpc is None:  # pragma: no cover - guarded by every caller
        raise ApplicationError(f"{method} needs the shared service")
    return await asyncio.to_thread(rpc.call, method, params)


# -- /memory -----------------------------------------------------------------


async def _memory_listing(app) -> str:
    rpc = _service_rpc(app)
    if rpc is not None:
        listing = await _service_call(app, "memory/list", {"threadId": _thread_id(app)})
        index = str(listing.get("index") or "")
        root = str(listing.get("path") or "")
        files = [
            str(item.get("name") or "")
            for item in listing.get("files") or []
            if isinstance(item, dict)
        ]
    else:
        from core.harness.memory import memory_dir, memory_index

        directory = memory_dir(app.workspace)
        root = str(directory)
        index = memory_index(app.workspace)
        files = sorted(path.name for path in directory.glob("*.md")) if directory.is_dir() else []
    lines = ["", f"memory · {root}"]
    if index.strip():
        lines.extend(index.strip().splitlines())
    if files:
        lines.append("")
        lines.append("topics: " + ", ".join(files))
    lines.append("")
    lines.append("usage: /memory read <name> | /memory add <note>")
    return "\n".join(lines)


async def _memory_read(app, name: str) -> str:
    rpc = _service_rpc(app)
    if rpc is not None:
        result = await _service_call(
            app, "memory/read", {"threadId": _thread_id(app), "name": name}
        )
    else:
        from core.harness.memory import fetch_memory_topic

        result = fetch_memory_topic(app.workspace, name)
        result = {
            "status": result.status,
            "text": result.text,
            "reason": getattr(result, "reason", ""),
        }
    status = str(result.get("status") or "")
    if status == "ok":
        return str(result.get("text") or "")
    reason = str(result.get("reason") or status or "unknown error")
    return f"cannot read memory topic {name!r}: {reason}"


async def append_memory(app, note: str) -> str:
    """Append one bullet to MEMORY.md for the ``/memory add`` command."""
    text = f"- {note}\n"
    rpc = _service_rpc(app)
    if rpc is not None:
        result = await _service_call(
            app,
            "memory/write",
            {
                "threadId": _thread_id(app),
                "name": "MEMORY.md",
                "text": text,
                "append": True,
            },
        )
        name = str(result.get("name") or "MEMORY.md")
        return f"memory saved to {name}: {note}"
    from core.harness.memory import resolve_topic_path

    path = resolve_topic_path(app.workspace, "MEMORY.md")
    if path is None:
        return "memory index path was refused"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        previous = path.read_text(encoding="utf-8") if path.is_file() else ""
        lead = "" if not previous or previous.endswith("\n") else "\n"
        with path.open("a", encoding="utf-8") as stream:
            stream.write(f"{lead}{text}")
    except OSError as exc:
        return f"memory write failed: {exc}"
    return f"memory saved to {path}: {note}"


async def memory_command(app, args: str) -> str | None:
    wanted = args.strip()
    verb, _, target = wanted.partition(" ")
    verb = verb.casefold()
    if not wanted or verb in {"list", "index"}:
        return await _memory_listing(app)
    if verb == "read":
        if not target.strip():
            return "usage: /memory read <name>"
        return await _memory_read(app, target.strip())
    if verb == "add":
        if not target.strip():
            return "usage: /memory add <note>"
        return await append_memory(app, target.strip())
    return "usage: /memory [list | read <name> | add <note>]"


# -- /hooks ------------------------------------------------------------------


async def _hooks_inventory(app) -> dict[str, Any]:
    rpc = _service_rpc(app)
    if rpc is not None:
        return await _service_call(app, "hooks/list", {"threadId": _thread_id(app)})
    from core.application.views import hook_discovery_view

    application = _local_application(app)
    if application is None:
        raise ApplicationError("hooks need the shared service")
    return hook_discovery_view(application.extensions.hooks(_project_id(app)))


def _hooks_report(inventory: dict[str, Any]) -> str:
    hooks = [hook for hook in inventory.get("hooks") or [] if isinstance(hook, dict)]
    lines = [""]
    if hooks:
        for hook in hooks:
            event = str(hook.get("eventName") or "?")
            source = str(hook.get("source") or "")
            group = hook.get("groupIndex")
            matcher = str(hook.get("matcher") or "")
            command = str(hook.get("command") or "")
            detail = f" grp {group}" if isinstance(group, int) else ""
            suffix = f" [{matcher}]" if matcher else ""
            lines.append(f"  {event:<20} {source:<8}{detail}{suffix}  {command}")
    else:
        lines.append("  no hooks configured")
    warnings = [str(item) for item in inventory.get("warnings") or []]
    if warnings:
        lines.append("")
        lines.extend(f"  warning: {warning}" for warning in warnings[:5])
    if inventory.get("truncated"):
        lines.append("  (hook list truncated)")
    project = inventory.get("projectHooks") or {}
    status = str(project.get("status") or "none")
    lines.append("")
    if status == "unapproved":
        lines.append("project hooks: unapproved — run /hooks approve to enable them")
    else:
        lines.append(f"project hooks: {status}")
    return "\n".join(lines)


def _parse_hook_flags(tokens: list[str]) -> tuple[dict[str, str], list[str]]:
    """Split ``--flag value`` pairs from positional tokens."""
    flags: dict[str, str] = {}
    positional: list[str] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token.startswith("--") and index + 1 < len(tokens):
            flags[token[2:].casefold()] = tokens[index + 1]
            index += 2
            continue
        positional.append(token)
        index += 1
    return flags, positional


async def _hooks_add(app, tokens: list[str]) -> str:
    flags, positional = _parse_hook_flags(tokens)
    if len(positional) < 2:
        return "usage: /hooks add <event> <command...> [--matcher <m>] [--scope user|project] [--timeout <s>]"
    event, command = positional[0], " ".join(positional[1:])
    scope = flags.get("scope", "user")
    handler: dict[str, Any] = {"type": "command", "command": command}
    timeout = flags.get("timeout")
    if timeout:
        try:
            handler["timeout"] = int(timeout)
        except ValueError:
            return f"invalid --timeout {timeout!r}: expected a positive integer"
    rpc = _service_rpc(app)
    try:
        if rpc is not None:
            inventory = await _service_call(
                app,
                "hooks/upsert",
                {
                    "threadId": _thread_id(app),
                    "scope": scope,
                    "event": event,
                    "matcher": flags.get("matcher") or None,
                    "handler": handler,
                },
            )
        else:
            from core.application.views import hook_discovery_view

            application = _local_application(app)
            inventory = hook_discovery_view(
                application.extensions.upsert_hook(
                    _project_id(app),
                    event=event,
                    matcher=flags.get("matcher"),
                    handler=handler,
                    scope=scope,
                )
            )
    except (ApplicationError, OSError, ValueError) as exc:
        return f"hook add failed: {exc}"
    return f"added {event} hook ({scope} scope)\n{_hooks_report(inventory)}"


async def _hooks_remove(app, tokens: list[str]) -> str:
    flags, positional = _parse_hook_flags(tokens)
    if len(positional) < 2:
        return "usage: /hooks remove <event> <index> [--scope user|project]"
    event = positional[0]
    try:
        index = int(positional[1])
    except ValueError:
        return f"invalid hook index {positional[1]!r}: expected an integer"
    scope = flags.get("scope", "user")
    rpc = _service_rpc(app)
    try:
        if rpc is not None:
            inventory = await _service_call(
                app,
                "hooks/remove",
                {
                    "threadId": _thread_id(app),
                    "scope": scope,
                    "event": event,
                    "index": index,
                },
            )
        else:
            from core.application.views import hook_discovery_view

            application = _local_application(app)
            inventory = hook_discovery_view(
                application.extensions.remove_hook(
                    _project_id(app), event=event, index=index, scope=scope
                )
            )
    except (ApplicationError, OSError, ValueError) as exc:
        return f"hook remove failed: {exc}"
    return f"removed {event} hook group {index} ({scope} scope)\n{_hooks_report(inventory)}"


async def hooks_command(app, args: str) -> str | None:
    tokens = args.split()
    verb = tokens[0].casefold() if tokens else "list"
    if verb == "list":
        return _hooks_report(await _hooks_inventory(app))
    if verb == "approve":
        inventory = await _hooks_inventory(app)
        project = inventory.get("projectHooks") or {}
        if str(project.get("status")) != "unapproved":
            return f"project hooks: {project.get('status') or 'none'} (nothing to approve)"
        digest = str(project.get("digest") or "")
        rpc = _service_rpc(app)
        try:
            if rpc is not None:
                inventory = await _service_call(
                    app,
                    "hooks/approve",
                    {"threadId": _thread_id(app), "digest": digest},
                )
            else:
                from core.application.views import hook_discovery_view

                application = _local_application(app)
                inventory = hook_discovery_view(
                    application.extensions.approve_hooks(_project_id(app), digest)
                )
        except (ApplicationError, OSError, ValueError) as exc:
            return f"hook approve failed: {exc}"
        return f"project hooks approved\n{_hooks_report(inventory)}"
    if verb == "add":
        return await _hooks_add(app, tokens[1:])
    if verb == "remove":
        return await _hooks_remove(app, tokens[1:])
    return (
        "usage: /hooks [list | approve | add <event> <command...> "
        "[--matcher <m>] [--scope user|project] [--timeout <s>] | "
        "remove <event> <index> [--scope user|project]]"
    )


# -- /tasks ------------------------------------------------------------------


async def _task_lines(app) -> list[str]:
    rpc = _service_rpc(app)
    if rpc is not None:
        try:
            data = await _service_call(app, "tasks/list", {"threadId": _thread_id(app)})
        except ApplicationError as exc:
            return [f"  task board unavailable: {exc}"]
        tasks = [task for task in data.get("tasks") or [] if isinstance(task, dict)]
        rows = [
            (
                str(task.get("id") or ""),
                str(task.get("status") or ""),
                str(task.get("subject") or ""),
                str(task.get("active_form") or ""),
            )
            for task in tasks
        ]
    else:
        from core.harness.tasks import TaskStore

        rows = [
            (task.id, task.status, task.subject, task.active_form)
            for task in TaskStore(app.workspace).list_nowait()
        ]
    lines = ["task board"]
    if not rows:
        lines.append("  (empty)")
        return lines
    for task_id, status, subject, active in rows:
        extra = f" · {active}" if status == "in_progress" and active else ""
        lines.append(f"  {task_id:<4} {status:<11} {subject}{extra}")
    return lines


async def background_shell_rows(
    app,
) -> list[tuple[str, str, bool, str, int | None]]:
    """(id, status text, running, command, exit code) for this Session."""
    rpc = _service_rpc(app)
    if rpc is not None:
        data = await _service_call(
            app, "process/background-list", {"threadId": _thread_id(app)}
        )
        return [
            (
                str(shell.get("id") or ""),
                str(shell.get("status") or ""),
                bool(shell.get("running")),
                str(shell.get("command") or ""),
                shell.get("exitCode")
                if isinstance(shell.get("exitCode"), int)
                else None,
            )
            for shell in data.get("shells") or []
            if isinstance(shell, dict)
        ]
    from core.harness.tools.background import get_background_shells

    return [
        (shell.id, shell.status(), bool(shell.running), shell.command, shell.exit_code)
        for shell in get_background_shells(app.workspace).list()
    ]


async def _shell_lines(app) -> list[str]:
    try:
        rows = await background_shell_rows(app)
    except ApplicationError as exc:
        return [f"  background shells unavailable: {exc}"]
    lines = ["background shells"]
    if not rows:
        lines.append("  (none)")
        return lines
    for shell_id, status, _running, command, _exit_code in rows:
        lines.append(f"  {shell_id:<4} {status:<22} {command}")
    return lines


async def tasks_command(app, args: str) -> str | None:
    lines = [""]
    lines.extend(await _task_lines(app))
    lines.append("")
    lines.extend(await _shell_lines(app))
    lines.append("")
    return "\n".join(lines)


# -- /plugin -----------------------------------------------------------------


def _plugin_usage() -> str:
    return (
        "usage: /plugin [list | install <name>[@<marketplace>] | enable <name> | "
        "disable <name> | remove <name> | marketplace add|remove|list [source]]"
    )


async def _marketplace_listing(app) -> str:
    rpc = _service_rpc(app)
    try:
        if rpc is not None:
            data = await _service_call(app, "plugins/marketplaces", {})
            marketplaces = [
                item for item in data.get("marketplaces") or [] if isinstance(item, dict)
            ]
            rows = [
                (str(item.get("name") or ""), str(item.get("path") or ""))
                for item in marketplaces
            ]
        else:
            application = _local_application(app)
            marketplaces = application.plugins.marketplaces().marketplaces
            rows = [(item.name, getattr(item, "path", "")) for item in marketplaces]
    except (ApplicationError, OSError, ValueError) as exc:
        return f"marketplace listing failed: {exc}"
    lines = ["", "plugin marketplaces"]
    if not rows:
        lines.append("  (none) — add one with /plugin marketplace add <source>")
    else:
        lines.extend(f"  {name:<24} {path}" for name, path in rows)
    lines.append("")
    return "\n".join(lines)


async def plugin_command(app, args: str) -> str | None:
    tokens = args.split()
    verb = tokens[0].casefold() if tokens else "list"
    rpc = _service_rpc(app)
    try:
        if verb in {"", "list"}:
            return app.list_plugins()
        if verb == "install":
            if len(tokens) < 2:
                return _plugin_usage()
            target = tokens[1]
            package, _, marketplace = target.partition("@")
            if rpc is not None:
                await _service_call(
                    app,
                    "plugins/install",
                    {"plugin": package, "marketplace": marketplace or None},
                )
            else:
                application = _local_application(app)
                application.plugins.install(package, marketplace=marketplace or None)
            return f"installed Plugin {target}"
        if verb in {"enable", "disable"}:
            if len(tokens) < 2:
                return _plugin_usage()
            enabled = verb == "enable"
            if rpc is not None:
                await _service_call(
                    app, "plugins/set-enabled", {"pluginId": tokens[1], "enabled": enabled}
                )
            else:
                _local_application(app).plugins.set_enabled(tokens[1], enabled=enabled)
            return f"{'enabled' if enabled else 'disabled'} Plugin {tokens[1]}"
        if verb == "remove":
            if len(tokens) < 2:
                return _plugin_usage()
            if rpc is not None:
                await _service_call(app, "plugins/remove", {"pluginId": tokens[1]})
            else:
                _local_application(app).plugins.remove(tokens[1])
            return f"removed Plugin {tokens[1]}"
        if verb == "marketplace":
            sub = tokens[1].casefold() if len(tokens) > 1 else "list"
            if sub == "list":
                return await _marketplace_listing(app)
            if sub in {"add", "remove"}:
                if len(tokens) < 3:
                    return "usage: /plugin marketplace add|remove <source>"
                method = (
                    "plugins/marketplace/add" if sub == "add" else "plugins/marketplace/remove"
                )
                key = "source" if sub == "add" else "marketplace"
                if rpc is not None:
                    await _service_call(app, method, {key: tokens[2]})
                elif sub == "add":
                    _local_application(app).plugins.add_marketplace(tokens[2])
                else:
                    _local_application(app).plugins.remove_marketplace(tokens[2])
                return f"marketplace {sub} {tokens[2]}"
            return _plugin_usage()
    except (ApplicationError, OSError, ValueError) as exc:
        return f"plugin command failed: {exc}"
    return _plugin_usage()


# -- /usage ------------------------------------------------------------------


async def usage_command(app, args: str) -> str | None:
    renderer = app.renderer
    usage: dict[str, int] = getattr(renderer, "session_usage", {}) or {}

    def pick(*keys: str) -> int:
        for key in keys:
            value = usage.get(key)
            if isinstance(value, int) and value:
                return value
        return 0

    requests = int(getattr(renderer, "session_requests", 0) or 0)
    lines = [
        f"requests     {requests}",
        f"input        {pick('prompt_tokens', 'input_tokens'):,}",
        f"output       {pick('completion_tokens', 'output_tokens'):,}",
        f"cache read   {pick('cache_read_input_tokens', 'cached_tokens', 'prompt_cache_hit_tokens'):,}",
        f"context      {app._context_usage_label()}",
    ]
    if requests == 0:
        lines.append("(no provider calls yet in this console)")
    return "\n".join(lines)


# -- /login and /logout ------------------------------------------------------


def _llm(app):
    return getattr(app.thread_client, "llm", None)


async def _provider_connections(app) -> list[dict[str, Any]]:
    llm = _llm(app)
    if llm is None:
        raise ApplicationError("provider login needs an LLM connection")
    inventory = await asyncio.to_thread(llm.list_connections)
    return [
        item for item in inventory.get("connections") or [] if isinstance(item, dict)
    ]


def _start_login_poller(app) -> None:
    """Report the outcome of a started OAuth flow without blocking the REPL."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:  # no loop (tests driving handlers directly)
        return
    existing = getattr(app, "_login_task", None)
    if existing is not None and not existing.done():
        return

    async def poll() -> None:
        llm = _llm(app)
        while True:
            flow = getattr(app, "_login_flow", None)
            if flow is None or llm is None:
                return
            try:
                state = await asyncio.to_thread(llm.login_poll, flow["flowId"])
            except (ApplicationError, OSError, RuntimeError, ValueError) as exc:
                app._login_flow = None
                app._print_status(f"Provider login poll failed: {exc}")
                return
            status = str(state.get("status") or "")
            flow["status"] = status
            if status in {"authenticated", "cancelled", "expired", "failed"}:
                app._login_flow = None
                if status == "authenticated":
                    account = str(state.get("accountId") or "").strip()
                    suffix = f" as {account}" if account else ""
                    app._print_status(f"Signed in to {flow['label']}{suffix}.")
                elif status == "failed":
                    error = str(state.get("error") or "unknown error")
                    app._print_status(f"Provider login failed: {error}")
                else:
                    app._print_status(f"Provider login {status}.")
                return
            await asyncio.sleep(2.0)

    app._login_task = loop.create_task(poll())


async def login_command(app, args: str) -> str | None:
    llm = _llm(app)
    if llm is None:
        return "provider login needs an LLM connection"
    words = args.split()
    action = words[0].casefold() if words else ""
    if action == "status":
        flow = getattr(app, "_login_flow", None)
        if flow is None:
            return "no provider login in progress"
        return f"provider login {flow['status']} ({flow['label']})"
    if action == "cancel":
        flow = getattr(app, "_login_flow", None)
        if flow is None:
            return "no provider login in progress"
        try:
            await asyncio.to_thread(llm.login_cancel, flow["flowId"])
        except (ApplicationError, OSError, ValueError) as exc:
            return f"login cancel failed: {exc}"
        app._login_flow = None
        return f"cancelled provider login for {flow['label']}"
    try:
        connections = await _provider_connections(app)
    except (ApplicationError, OSError, ValueError) as exc:
        return f"cannot list connections: {exc}"
    oauth = [item for item in connections if str(item.get("auth")) == "oauth"]
    if not oauth:
        return "no OAuth provider connection configured — add an OpenRouter login connection first"
    target = None
    wanted = args.strip()
    if wanted:
        target = next((item for item in oauth if item.get("id") == wanted), None)
        if target is None:
            names = ", ".join(str(item.get("id")) for item in oauth)
            return f"unknown OAuth connection {wanted!r}; try one of: {names}"
    else:
        enabled = [item for item in oauth if item.get("enabled")]
        target = next(
            (item for item in enabled if not item.get("accountId")),
            enabled[0] if enabled else oauth[0],
        )
    if not target.get("enabled"):
        return f"connection {target.get('id')} is disabled; enable it before signing in"
    if getattr(app, "_login_flow", None) is not None:
        return "a provider login is already pending — /login cancel first"
    try:
        flow = await asyncio.to_thread(
            lambda: llm.login_start(str(target.get("id")), open_browser=True)
        )
    except (ApplicationError, OSError, ValueError) as exc:
        return f"login failed: {exc}"
    label = str(target.get("label") or target.get("id"))
    app._login_flow = {
        "flowId": str(flow.get("flowId") or ""),
        "connectionId": str(target.get("id")),
        "label": label,
        "status": str(flow.get("status") or "pending"),
    }
    _start_login_poller(app)
    url = str(flow.get("authorizationUrl") or "")
    if url:
        return (
            f"sign in to {label}: {url}\n"
            "finish in the browser; this console reports when it completes "
            "(/login status, /login cancel)"
        )
    return f"provider login for {label} is starting… (/login status, /login cancel)"


async def logout_command(app, args: str) -> str | None:
    llm = _llm(app)
    if llm is None:
        return "provider logout needs an LLM connection"
    try:
        connections = await _provider_connections(app)
    except (ApplicationError, OSError, ValueError) as exc:
        return f"cannot list connections: {exc}"
    oauth = [item for item in connections if str(item.get("auth")) == "oauth"]
    wanted = args.strip()
    if wanted:
        target = next((item for item in oauth if item.get("id") == wanted), None)
        if target is None:
            return f"unknown OAuth connection {wanted!r}"
    else:
        target = next((item for item in oauth if item.get("accountId")), None)
        if target is None:
            target = next(
                (item for item in oauth if item.get("enabled")), None
            )
    if target is None:
        return "no signed-in OAuth connection to log out of"
    label = str(target.get("label") or target.get("id"))
    try:
        result = await asyncio.to_thread(llm.logout, str(target.get("id")))
    except (ApplicationError, OSError, ValueError) as exc:
        return f"logout failed: {exc}"
    if not result.get("disconnected"):
        return f"{label} was not disconnected"
    message = f"signed out of {label}."
    if result.get("remoteRevoked"):
        message += " The remote session was revoked too."
    manage_url = str(result.get("manageUrl") or "")
    if manage_url:
        message += f" Manage: {manage_url}"
    return message


__all__ = [
    "append_memory",
    "background_shell_rows",
    "hooks_command",
    "login_command",
    "logout_command",
    "memory_command",
    "plugin_command",
    "tasks_command",
    "usage_command",
]
