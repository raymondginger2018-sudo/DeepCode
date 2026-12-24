"""DeepCode interactive TUI — free-form multi-turn coding conversations.

The Claude Code / Codex CLI analogue: launch straight into a conversation
(no menus), type tasks in natural language, watch the agent stream text and
tool progress live, steer with slash commands. Every pixel comes from the
SQ/EQ event stream — this layer never touches the kernel (§3 event-sourcing
first).

    python -m cli.tui                       # converse in the current dir
    python -m cli.tui -w ./proj -m gpt-5.4  # explicit workspace/model
    python -m cli.tui --resume <id>         # pick up a stored session

Composition (one concern per module, no god objects):
``app`` REPL/state · ``renderer`` events→terminal · ``commands`` slash
registry · ``input`` prompt/completion/piped-stdin · ``session_bridge``
persistence/resume · ``theme`` visual vocabulary.
"""

from __future__ import annotations

from .app_common import (
    _BACKGROUND_POLL_SECONDS,
    _QUEUE_PROBE_SECONDS,
    _TERMINAL_TURN_STATUSES,
    logger,
)

import argparse
import asyncio
import concurrent.futures
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from rich.cells import cell_len
from rich.console import Console
from rich.markup import escape
from cli.config_errors import format_config_error
from cli.execution_options import (
    add_access_preset_argument,
    add_additional_directory_argument,
    add_reasoning_effort_argument,
    add_workspace_trust_argument,
    parse_access_preset,
)
from cli.project_trust import (
    open_workspace_project,
    require_project_trusted,
    set_project_trusted,
)
from cli.thread_client import ThreadClient
from cli.tui import approval_view, commands, custom_commands, management, mcp_view, theme
from cli.tui.goal_controller import TuiGoalController
from cli.tui.input import InputInterrupted, InputReader, expand_file_refs
from cli.tui.renderer import EventRenderer
from cli.tui.session_bridge import SessionBridge
from cli.tui.text import compact_count, effort_label, fit_head
from core.application.errors import ApplicationError
from core.config import ConfigError
from core.domain.approval import ApprovalStatus
from core.domain.event import DomainEvent
from core.domain.execution_security import ExecutionAccessPreset
from core.domain.message_provenance import GoalPrompt, goal_prompt
from core.domain.project import Project, TrustState
from core.file_lock import FileLease
from core.providers.catalog import context_window_for
from core.providers.reasoning import normalize_reasoning_effort
from core.sessions.transcript import is_compaction_checkpoint, is_context_note


class TuiAppOps:
    async def _probe_mcp_server(self, name: str) -> str:
        """One live connection test, in lessweb's reconnect sense."""
        result = await asyncio.to_thread(
            self.thread_client.mcp.probe,
            name,
            project_id=self.thread_client.project.id,
        )
        if result.ok:
            return (
                f"{name}: connected — {result.tool_count} tools, "
                f"{result.resource_count} resources, {result.prompt_count} prompts"
            )
        return f"{name}: {result.error or 'connection failed'}"


    async def show_mcp_status(self) -> str | None:
        """Interactive ``/mcp``: the status list over a fresh inventory.

        ``mcp/list`` is a service round trip, so it runs off the loop; the
        view itself is the same inline prompt_toolkit application the model
        picker uses (the prompt has already returned by the time a slash
        command runs). ``t`` in the view probes a server and reloads the
        inventory, so the row shows the real connection result.
        """
        try:
            rows = await self._mcp_rows()
        except (ApplicationError, OSError, ValueError) as exc:
            return f"MCP error: {exc}"
        await mcp_view.McpStatusView(
            rows,
            tester=self._probe_mcp_server,
            reloader=self._mcp_rows,
        ).run()
        return None


    async def manage_mcp(self, args: str) -> str | None:
        action, _, target = args.strip().partition(" ")
        action = action.casefold()
        target = target.strip()
        project_id = self.thread_client.project.id
        usage = (
            "usage: /mcp [presets | add <preset> | "
            "add <name> <command> [args...] | add-http <name> <url> [--oauth] | "
            "test <name> | login <name> | logout <name> | cancel <name> | "
            "enable <name> | disable <name> | remove <name>] [--user]"
        )
        if not action or action == "list":
            if self.reader.interactive:
                return await self.show_mcp_status()
            return self.list_mcp_servers()
        if action == "help":
            return usage
        try:
            if action == "presets":
                presets = self.thread_client.mcp.list_presets(project_id)
                lines = ["", "Bundled MCP presets (add with /mcp add <id>):"]
                for preset in presets.presets:
                    status = "configured" if preset.configured else "available"
                    missing = (
                        f" · missing {', '.join(preset.missing_environment)}"
                        if preset.missing_environment
                        else ""
                    )
                    lines.append(
                        f"  {status:<10} {preset.category:<13} {preset.id}{missing}"
                    )
                return "\n".join(lines)
            if not target:
                return usage
            if action in {"add", "add-http"}:
                scope = "user" if "--user" in target.split() else "project"
                tokens = [token for token in target.split() if token != "--user"]
                if action == "add" and len(tokens) == 1:
                    await asyncio.to_thread(
                        self.thread_client.mcp.add_preset,
                        tokens[0],
                        project_id=project_id,
                    )
                    return (
                        f"added MCP preset {tokens[0]} in disabled state; "
                        f"run /mcp test {tokens[0]}, then /mcp enable {tokens[0]}"
                    )
                if action == "add":
                    if len(tokens) < 2:
                        return "usage: /mcp add <name> <command> [args...] [--user]"
                    name, command, arguments = tokens[0], tokens[1], tokens[2:]
                    patch = {
                        "type": "stdio",
                        "command": command,
                        "args": arguments,
                        "enabled": False,
                    }
                else:
                    oauth = "--oauth" in tokens
                    tokens = [token for token in tokens if token != "--oauth"]
                    if len(tokens) < 2:
                        return "usage: /mcp add-http <name> <url> [--oauth] [--user]"
                    name, url = tokens[0], tokens[1]
                    patch = {
                        "type": "streamableHttp",
                        "url": url,
                        "enabled": False,
                    }
                    if oauth:
                        patch["auth"] = "oauth"
                await asyncio.to_thread(
                    self.thread_client.mcp.upsert,
                    name=name,
                    patch=patch,
                    scope=scope,
                    project_id=project_id,
                )
                note = (
                    f"run /mcp login {name} first; then "
                    if patch.get("auth") == "oauth"
                    else ""
                )
                return (
                    f"added MCP server {name} ({scope} scope, disabled); "
                    f"{note}/mcp test {name}, then /mcp enable {name}"
                )
            if action == "test":
                result = await asyncio.to_thread(
                    self.thread_client.mcp.probe,
                    target,
                    project_id=project_id,
                )
                if not result.ok:
                    return f"MCP test failed for {target}: {result.error}"
                return (
                    f"MCP test passed for {target}: {result.tool_count} tools, "
                    f"{result.resource_count} resources, {result.prompt_count} prompts"
                )
            if action == "login":
                flow = await asyncio.to_thread(
                    self.thread_client.mcp.oauth_start,
                    target,
                    project_id=project_id,
                    open_browser=True,
                )
                if flow.status == "failed":
                    return f"MCP authorization failed: {flow.error}"
                suffix = (
                    f"\nIf the browser did not open: {flow.authorization_url}"
                    if flow.authorization_url
                    else ""
                )
                return f"Browser authorization started for {target}.{suffix}"
            if action == "logout":
                removed = await asyncio.to_thread(
                    self.thread_client.mcp.oauth_logout,
                    target,
                    project_id=project_id,
                )
                return (
                    f"removed OAuth credentials for {target}"
                    if removed
                    else f"no OAuth credentials were stored for {target}"
                )
            if action == "cancel":
                await asyncio.to_thread(
                    self.thread_client.mcp.oauth_cancel,
                    target,
                    project_id=project_id,
                )
                return f"cancelled OAuth authorization for {target}"
            if action in {"enable", "disable", "remove"}:
                if action != "remove":
                    enabled = action == "enable"
                    await asyncio.to_thread(
                        self.thread_client.mcp.set_enabled,
                        target,
                        enabled=enabled,
                        project_id=project_id,
                    )
                    return f"{'enabled' if enabled else 'disabled'} MCP server {target}"
                inventory = self.thread_client.mcp.list(project_id)
                matches = [
                    server
                    for server in inventory.servers
                    if server.id == target or server.name == target
                ]
                if len(matches) != 1:
                    return f"unknown or ambiguous MCP server: {target}"
                server = matches[0]
                if server.source == "plugin":
                    return "Plugin MCP servers are managed through /plugins"
                scope = "project" if server.source == "project" else "user"
                await asyncio.to_thread(
                    self.thread_client.mcp.remove,
                    name=server.name,
                    scope=scope,
                    project_id=project_id,
                )
                return f"removed MCP server {server.name}"
            return usage
        except (ApplicationError, OSError, ValueError) as exc:
            return f"MCP error: {exc}"


    async def run_goal_command(self, args: str) -> str:
        result = await self.goal_controller.execute(args)
        if result.refresh_session:
            await self._reload_current_session()
        return result.message


    async def _reload_current_session(self) -> None:
        await asyncio.to_thread(self.thread_client.refresh_thread)
        self._sync_thread_state()


    async def refresh_execution_state(self) -> str | None:
        """Re-read this Session's model and access before showing them.

        A change to this Session made elsewhere arrives as a thread event,
        but a changed default (Settings, or the config file) emits nothing,
        so a Session that follows the defaults kept showing the old model
        and access. Returns a message when the service could not be read.
        """
        try:
            await self._reload_current_session()
        except (RuntimeError, OSError, ValueError) as exc:  # ApplicationError included
            return f"Could not read the current settings: {_error_text(exc)}"
        return None


    async def reconnect_service(self) -> str:
        if self.thread_client.runtime_mode != "service":
            return "This connection does not support reconnection."
        try:
            await self.thread_client.reconnect()
            return "Reconnected to the shared service."
        except (RuntimeError, OSError) as exc:
            return f"Reconnect failed: {exc}"


    def request_exit(self) -> None:
        self._exit_requested = True


    async def run_turn(self, text: str) -> None:
        self.thread_client.set_event_loop(asyncio.get_running_loop())
        self.send_turn(text)
        await self.thread_client.wait_until_idle()


    def send_turn(self, text: str) -> str:
        """Deliver one user message; the returned status is what the REPL
        shows. The normal case — the turn started — says nothing: the turn's
        own output follows immediately, so an ack line is pure noise. Only
        the surprising outcomes (queued behind a running turn, steered into
        one) deserve a line, and they name the situation, not a turn id."""
        try:
            delivery = self.thread_client.send(
                text,
                skill_ids=tuple(self.selected_skill_ids),
            )
        except ApplicationError as exc:
            # The cross-process run lease refusing, most commonly: another
            # process is executing a turn on this Session right now. A
            # sentence, not a traceback; the message is kept and nothing is
            # consumed, so the user can simply try again in a moment.
            self._last_send_delivered = False
            return exc.user_message
        self._last_send_delivered = True
        if delivery.kind in {"started", "queued"}:
            self._bell_armed = True
        if delivery.kind == "started":
            self.selected_skill_ids.clear()
            return ""
        if delivery.kind == "queued":
            self.selected_skill_ids.clear()
            return "Queued — runs after the active Turn."
        suffix = (
            " Selected next-Turn Skills remain selected."
            if self.selected_skill_ids
            else ""
        )
        return f"Steered the active Turn.{suffix}"


    def queue_turn(self, text: str) -> str:
        # Read busyness BEFORE enqueueing: an idle Session starts the
        # queued Turn immediately, and claiming it will "run after the
        # active turn" would be a lie.
        busy = self.thread_client.has_active_turn()
        self.thread_client.queue(
            text,
            skill_ids=tuple(self.selected_skill_ids),
        )
        self.selected_skill_ids.clear()
        self._bell_armed = True
        return (
            "Queued — runs after the active Turn." if busy else "Queued — starting now."
        )


    def stop_turn(self) -> str:
        try:
            result = self.thread_client.interrupt()
        except (RuntimeError, OSError) as exc:  # ApplicationError included
            return f"Could not stop the Turn: {_error_text(exc)}"
        return self._settle_interrupt(result)


    async def stop_turn_async(self) -> str:
        """Interrupt without blocking rendering while the service waits."""

        if self.thread_client.runtime_mode != "service":
            return self.stop_turn()
        try:
            result = await asyncio.to_thread(self.thread_client.interrupt)
        except (RuntimeError, OSError) as exc:  # ApplicationError included
            return f"Could not stop the Turn: {_error_text(exc)}"
        return self._settle_interrupt(result)


    def _settle_interrupt(self, result) -> str:
        if result is None:
            self.renderer.settle_turn()
            return "no active Turn"
        accepted, turn = result
        # A cancelled Turn reaches its terminal state in the durable record
        # without emitting a terminal event, so the renderer would keep
        # reporting a turn that is already over. This call is the only place
        # that learns the truth.
        if turn.status.is_terminal:
            self.renderer.settle_turn()
        return "Interrupted the Turn." if accepted else "The Turn had already stopped."


    def _respond_to_pending_approval(self, text: str) -> str | None:
        decision = _APPROVAL_ANSWERS.get(text.strip().casefold())
        if decision is None:
            return self._hold_for_pending_approval(text)
        approval = self.thread_client.pending_approval()
        if approval is None:
            if self._prompted_approval_ids:
                # The prompt this reply was meant for is gone (answered in
                # another client, or timed out). Sending "y" to the model as
                # a message would be wrong, so say what happened instead.
                self._prompted_approval_ids.clear()
                return (
                    "No approval is waiting any more; it was answered elsewhere "
                    "or timed out."
                )
            return None
        self._answered_approval_ids.add(approval.id)
        self._prompted_approval_ids.discard(approval.id)
        try:
            resolved = self.thread_client.respond_to_approval(approval.id, decision)
        except ApplicationError as exc:
            return f"Could not answer the approval: {exc.user_message}"
        shown = self._shown_approvals.pop(approval.id, None) or {
            "request": getattr(approval, "request", {})
        }
        self.renderer.approval_resolved(approval.id)
        return approval_view.outcome_text(resolved.status.value, shown)


    def _hold_for_pending_approval(self, text: str) -> str | None:
        """Keep a message typed while an approval waits out of the Turn.

        Sent, it would reach the model as a steer while the Turn cannot read
        it, and the approval would still be waiting. It goes back in the
        prompt instead, to send once the approval is answered.
        """
        if not self._prompted_approval_ids:
            return None
        if self.thread_client.pending_approval() is None:
            # The approval was settled without an event reaching here.
            self._prompted_approval_ids.clear()
            self._shown_approvals.clear()
            return None
        self.reader.keep_draft(text)
        return (
            "Answer the approval first (y, a or n). "
            "Your message was not sent; it is back in the prompt."
        )


    def _on_approval_resolved(self, approval) -> None:
        if not isinstance(approval, dict) or not isinstance(approval.get("id"), str):
            return
        approval_id = approval["id"]
        self.renderer.approval_resolved(approval_id)
        self._shown_approvals.pop(approval_id, None)
        if approval_id in self._answered_approval_ids:
            self._answered_approval_ids.discard(approval_id)
            return
        if approval_id not in self._prompted_approval_ids:
            return
        self._prompted_approval_ids.discard(approval_id)
        status = str(approval.get("status") or "resolved").replace("_", " ")
        self.console.print(
            f"[{theme.META_STYLE}]Approval {escape(status)} elsewhere.[/]",
            soft_wrap=True,
            highlight=False,
        )


    def _print_status(self, status: str) -> None:
        # escape(): statuses carry user data (paths, titles) that must never be
        # parsed as rich markup. soft_wrap: long paths must not hard-wrap.
        self.console.print(
            f"[{theme.META_STYLE}]{escape(status)}[/]",
            soft_wrap=True,
            highlight=False,
        )


    def _on_domain_event(self, event: DomainEvent) -> None:
        if self.thread_client.runtime_mode == "service" and event.type.startswith(
            "thread."
        ):
            thread = event.payload.get("thread")
            if (
                isinstance(thread, dict)
                and thread.get("id") == self.thread_client.session_id
            ):
                self._external_refresh_dirty = True
                if (
                    self._external_refresh_task is None
                    or self._external_refresh_task.done()
                ):

                    async def refresh():
                        try:
                            while self._external_refresh_dirty:
                                self._external_refresh_dirty = False
                                await self._reload_current_session()
                        except (ApplicationError, OSError, ValueError) as exc:
                            self.console.print(
                                f"Service state refresh failed: {escape(str(exc))}"
                            )

                    self._external_refresh_task = asyncio.create_task(refresh())
        if event.turn_id is not None and event.thread_id == getattr(
            self.thread_client, "session_id", None
        ):
            self._on_turn_event(event)
        if event.type == "approval.resolved":
            self._on_approval_resolved(event.payload.get("approval"))
            return
        if event.type != "approval.requested":
            return
        approval = event.payload.get("approval")
        if not isinstance(approval, dict):
            return
        approval_id = approval.get("id")
        if approval_id in self._shown_approvals:
            return  # shown on joining the Turn, then replayed
        if isinstance(approval_id, str):
            self._prompted_approval_ids.add(approval_id)
            self._shown_approvals[approval_id] = approval
            self.renderer.approval_requested(
                approval_id, approval_view.answer_hint(approval)
            )
        self.console.print(
            approval_view.approval_card(
                approval,
                workspace=self.workspace,
                verbose=self.renderer.transcript_mode.value == "verbose",
            ),
            highlight=False,
        )


    def _on_turn_event(self, event: DomainEvent) -> None:
        """Tell the status line which of this Session's Turns wait or run."""
        turn = event.payload.get("turn")
        status = turn.get("status") if isinstance(turn, dict) else None
        if status is None:
            return
        if status == "queued":
            if event.type in {"turn.started", "turn.queued"}:
                self.renderer.turn_queued(event.turn_id)
                self._explain_queue()
        elif status in {"running", "waiting_approval"}:
            if event.turn_id is not None:
                starts = getattr(self, "_turn_started", None)
                if starts is None:
                    starts = self._turn_started = {}
                starts.setdefault(event.turn_id, time.monotonic())
            self.renderer.turn_running(event.turn_id)
        else:
            self.renderer.turn_finished(event.turn_id)
            self._explain_queue()
            starts = getattr(self, "_turn_started", None) or {}
            started = starts.pop(event.turn_id, None)
            if (
                status in _TERMINAL_TURN_STATUSES
                and getattr(self, "_bell_armed", False)
                and not self.renderer.has_queued
                and not self.renderer.is_working()
            ):
                self._bell_armed = False
                self._ring_completion(started, status=status)


    def _explain_queue(self) -> None:
        """Find out what a queued Turn waits for, while it waits."""
        if self.thread_client.runtime_mode != "service":
            return
        task = getattr(self, "_queue_probe_task", None)
        if task is not None and not task.done():
            return

        async def probe() -> None:
            while self.renderer.has_queued:
                if self.renderer.waiting_in_queue:
                    try:
                        reason = await asyncio.to_thread(self._queue_reason)
                    except Exception:  # noqa: BLE001 - the reason is a courtesy
                        reason = None
                    self.renderer.set_queue_reason(reason)
                await asyncio.sleep(_QUEUE_PROBE_SECONDS)

        try:
            self._queue_probe_task = asyncio.get_running_loop().create_task(probe())
        except RuntimeError:  # no running loop (tests driving the app directly)
            self._queue_probe_task = None


    def _ring_completion(
        self,
        started: float | None,
        *,
        status: str = "completed",
        body: str | None = None,
        title: str = "DEEPCODE",
    ) -> None:
        """BEL plus the optional ``notify`` hook, the same signal the TUI uses."""
        if not self.reader.interactive:
            return
        try:
            sys.stdout.write("\a")
            sys.stdout.flush()
        except (OSError, ValueError):
            pass
        context = {
            "DURATION": str(
                int(max(0.0, time.monotonic() - started)) if started else 0
            ),
            "STATUS": status,
            "SESSION_ID": str(getattr(self.thread_client, "session_id", "")),
            "TITLE": title,
        }
        if body:
            context["BODY"] = body
        self._launch_notify(context)


    def _notify_setting(self) -> str:
        """``notify`` command: env NOTIFY, then trusted project, then user.

        The project settings file can name a shell command, so it is only
        honoured after the workspace is trusted. The cache key includes the
        effective trust state and each candidate file's mtime/size, so editing
        settings invalidates it without keeping a stale command around.
        """
        env_value = os.environ.get("NOTIFY", "").strip()
        trusted = bool(
            getattr(getattr(self, "thread_client", None), "project_trusted", False)
        )
        project = Path(self.workspace) / ".deepcode" / "settings.json"
        user = Path.home() / ".deepcode" / "settings.json"
        candidates = ((project, True), (user, False))
        file_states = []
        for path, _is_project in candidates:
            try:
                stat = path.stat()
            except OSError:
                file_states.append((str(path), None, None))
            else:
                file_states.append((str(path), stat.st_mtime_ns, stat.st_size))
        cache_key = (env_value, trusted, tuple(file_states))
        cached = getattr(self, "_notify_cache", None)
        cached_key = getattr(self, "_notify_cache_key", None)
        if cached is not None and (
            cached_key == cache_key or not hasattr(self, "_notify_cache_key")
        ):
            return cached
        value = env_value
        if not value:
            for path, is_project in candidates:
                if is_project and not trusted:
                    continue
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                candidate = data.get("notify") if isinstance(data, dict) else None
                if isinstance(candidate, str) and candidate.strip():
                    value = candidate.strip()
                    break
        self._notify_cache = value
        self._notify_cache_key = cache_key
        return value


    def _launch_notify(self, context: dict[str, str]) -> None:
        script = self._notify_setting()
        if not script:
            return
        env = dict(os.environ)
        for key in ("DURATION", "STATUS", "FAIL_REASON", "BODY", "TITLE", "SESSION_ID"):
            env.pop(key, None)
        env.update(context)
        options: dict[str, object] = {
            "shell": True,
            "cwd": self.workspace,
            "env": env,
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        if os.name == "nt":
            # A detached hook must never flash a console window.
            options["creationflags"] = subprocess.CREATE_NO_WINDOW
        else:
            options["start_new_session"] = True
        try:
            subprocess.Popen(script, **options)
        except (OSError, ValueError):
            pass


    def _start_background_poll(self) -> None:
        if getattr(self, "_background_poll_task", None) is not None:
            return

        async def poll() -> None:
            while True:
                try:
                    await self._poll_background_shells()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - the watcher must not die
                    logger.debug("background shell poll failed: %s", exc)
                await asyncio.sleep(_BACKGROUND_POLL_SECONDS)

        self._background_poll_task = asyncio.create_task(poll())


    async def _poll_background_shells(self) -> None:
        """Announce a running → exited edge for shells that outlived a Turn."""
        rows = await management.background_shell_rows(self)
        seen = getattr(self, "_shell_running", None)
        if seen is None:
            seen = self._shell_running = {}
        for shell_id, _status, running, command, exit_code in rows:
            was = seen.get(shell_id)
            seen[shell_id] = running
            if was is not True or running:
                continue
            self._ring_completion(
                None,
                status="completed" if exit_code == 0 else "failed",
                body=f"Background shell finished: {command}",
                title="DEEPCODE background shell",
            )


    def _queue_reason(self) -> str | None:
        """What holds this Session's queued Turn, from the service's state.

        A Turn runs once it holds three things: its Session, the Project's
        workspace (shared by the Project's Sessions, unless one works in its
        own worktree) and one of the service's execution slots.
        """
        client = self.thread_client
        if client.turns.executing_for_thread(client.session_id) is not None:
            return "waiting for the current Turn in this Session to finish"
        if not getattr(client.thread, "worktree_path", None):
            threads = client.rpc.call(
                "thread/list", {"projectId": client.project.id, "limit": 100}
            )["threads"]
            for thread in threads:
                if (
                    thread.get("id") != client.session_id
                    and not thread.get("worktreePath")
                    and thread.get("status") in {"running", "waiting"}
                    and client.turns.executing_for_thread(thread["id"]) is not None
                ):
                    return "waiting for another Session in this workspace to finish"
        from app_server.service_client import ServiceClient

        # The service's own status (not a Session RPC) counts running Turns.
        running = (
            ServiceClient(client.rpc.files).call("status", timeout=2).get("activeTurns")
        )
        if running:
            return f"waiting for a free slot ({running} running)"
        return None


    def _banner(self) -> None:
        """Borderless startup banner (the dsh rule: no box, one leading
        space per line, brand first, everything else recessed).

        The brand is the product logo drawn as a terminal mark — the thick
        bracket whose open side dissolves into circuit traces. Rows print
        independently, so nothing here can misalign into a broken frame;
        a terminal too narrow for the art falls back to the one-line
        wordmark, which is the same brand at a smaller size.
        """
        workspace = str(self.workspace)
        home = str(Path.home())
        if workspace.startswith(home):
            workspace = "~" + workspace[len(home) :]
        self.console.print()
        if self.console.width >= theme.BRAND_ART_WIDTH:
            for row in theme.brand_art_markup():
                self.console.print(f" {row}", highlight=False)
            self.console.print(
                f" {theme.wordmark_markup()} "
                f"[{theme.META_STYLE}]· {theme.BRAND_TAGLINE}[/]",
                highlight=False,
            )
        else:
            self.console.print(f" {theme.brand_markup()}")
        model = self.model
        if self._uses_builtin_default_model():
            model += " (built-in default; no model configured)"
        self.console.print(
            f" [{theme.META_STYLE}]{escape(model)} · {escape(workspace)}[/]",
            soft_wrap=True,
            highlight=False,
        )
        self.console.print(
            f" [{theme.META_STYLE}]Session {escape(self.bridge.session_id)} · "
            f"runtime {self.thread_client.runtime_mode} · "
            f"access {escape(self.thread_client.access_summary())} · "
            f"effort {escape(effort_label(self.requested_reasoning_effort))}[/]",
            soft_wrap=True,
            highlight=False,
        )
        self.console.print(
            f" [{theme.META_STYLE}]/help for commands · {theme.INTERRUPT_HINT}[/]",
            highlight=False,
        )
        self.console.print()


    def _uses_builtin_default_model(self) -> bool:
        """Whether nothing chose the model: DeepCode fell back to its own."""
        try:
            from core.config import AgentDefaults, load_config_for_workspace

            config = load_config_for_workspace(self.workspace)
        except Exception:  # noqa: BLE001 - a banner note must never block startup
            return False
        builtin = AgentDefaults.model_fields["model"].default
        phase = config.agents.implementation
        return (
            self.model == builtin
            and "model" not in config.agents.defaults.model_fields_set
            and not (phase is not None and phase.model)
        )


    def _setup_problem(self) -> list[str]:
        """What keeps the first message from working, and the fix, if anything.

        A missing key used to surface only as the first Turn's failure. The
        connection the Session will use is checked at startup instead.
        """
        try:
            connection_id = self.thread_client.execution_profile.connection_id
            views = self.connection_views()
        except Exception:  # noqa: BLE001 - a startup check must not block the TUI
            return []
        view = next((v for v in views if v.get("id") == connection_id), None)
        if view is None or (view.get("enabled", True) and view.get("configured")):
            return []
        name = str(view.get("label") or connection_id)
        if not view.get("enabled", True):
            lines = [
                f"The {name} connection is turned off, so messages will fail.",
                f"Turn it on:  deepcode provider set {connection_id} --enabled",
            ]
        elif view.get("auth") == "oauth":
            lines = [
                f"{name} is not signed in, so messages will fail.",
                f"Sign in:  deepcode provider login {connection_id}",
            ]
        elif view.get("credentialSource") not in {None, "missing"}:
            # The credential is there; the endpoint is what is missing.
            lines = [
                f"{name} has no API address, so messages will fail.",
                f"Set it:  deepcode provider set {connection_id} --api-base <url>",
            ]
        else:
            lines = [
                f"{name} has no API key, so messages will fail.",
                f"Add one (it asks for the key and does not show it):  "
                f"deepcode provider set {connection_id} --api-key",
            ]
            env = view.get("apiKeyEnv")
            if env:
                lines.append(f"or set {env} before starting DeepCode.")
        # Connections that are set up. A built-in local one (Ollama, vLLM)
        # needs no key but may not be running, so it counts once configured.
        ready = [
            str(v.get("id"))
            for v in views
            if v.get("enabled")
            and v.get("configured")
            and v.get("id") != connection_id
            and (v.get("explicit") or v.get("credentialSource") != "not_required")
        ]
        if ready:
            lines.append(
                f"Or switch to a ready connection with /model ({', '.join(ready)})."
            )
        if self._uses_builtin_default_model():
            lines.append(
                f"{self.model} is DeepCode's built-in default: no model is configured "
                "yet (deepcode init creates a config file)."
            )
        return lines


    def _print_setup_problem(self) -> None:
        lines = self._setup_problem()
        if not lines:
            return
        self.console.print(
            f"[bold {theme.WARNING}]! {escape(lines[0])}[/]",
            soft_wrap=True,
            highlight=False,
        )
        for line in lines[1:]:
            self.console.print(f"  {escape(line)}", soft_wrap=True, highlight=False)
        self.console.print()


    def _print_exit_note(self) -> None:
        """Say what happens to a Turn that is still running on exit.

        The service owns the Turn, so it keeps running after the TUI is
        gone; leaving without saying so read as if the work stopped.
        """
        if self.thread_client.runtime_mode != "service":
            return
        try:
            active = self.thread_client.has_active_turn()
            waiting = active and self.thread_client.pending_approval() is not None
        except Exception:  # noqa: BLE001 - leaving must not fail on a status read
            return
        if not active:
            return
        state = "is waiting for an approval" if waiting else "keeps running"
        self.console.print(
            f"[{theme.WARNING}]The current task {state} in the background service.[/]",
            highlight=False,
        )
        self.console.print(
            f"[{theme.META_STYLE}]Reattach:  deepcode --resume "
            f"{escape(self.thread_client.session_id)}[/]",
            soft_wrap=True,
            highlight=False,
        )


    async def _run_line(self, text: str) -> None:
        """Run one line as a task that Ctrl-C cancels without ending the TUI.

        At the prompt, Ctrl-C is a key binding; while a command runs it is a
        SIGINT, which asyncio's runner turns into KeyboardInterrupt for the
        whole program. Route it to the running line instead.
        """

        task = asyncio.create_task(self._handle_line(text))
        restore = self._route_sigint_to(task)
        try:
            await task
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if not task.cancelled() or (current is not None and current.cancelling()):
                raise
            self._print_status(
                "Stopped. Work the service already accepted may still finish."
            )
        finally:
            restore()


    def _route_sigint_to(self, task: asyncio.Task) -> Callable[[], None]:
        if not self.reader.interactive:
            return lambda: None
        loop = asyncio.get_running_loop()
        previous = signal.getsignal(signal.SIGINT)
        try:
            loop.add_signal_handler(signal.SIGINT, task.cancel)
        except (NotImplementedError, RuntimeError, ValueError):
            # Windows event loops have no signal handlers; keep the default.
            return lambda: None

        def restore() -> None:
            try:
                loop.remove_signal_handler(signal.SIGINT)
            except (NotImplementedError, RuntimeError, ValueError):
                pass
            if previous is not None:
                try:
                    signal.signal(signal.SIGINT, previous)
                except (TypeError, ValueError):
                    pass

        return restore


    async def _handle_line(self, text: str) -> None:
        # A leading "#" is ordinary prompt text (issue titles, headings); it is
        # deliberately not an implicit MEMORY.md write. Use /memory add <note>.
        if text.startswith("/"):
            name = text[1:].split(None, 1)[0] if text[1:].strip() else ""
            expanded = None
            if name.lower() not in commands.REGISTRY:
                expanded = custom_commands.expand_command(
                    text,
                    self.workspace,
                    trusted=bool(getattr(self.thread_client, "project_trusted", False)),
                )
            if expanded is None:
                status = await commands.dispatch(self, text)
                if status:
                    self._print_status(status)
                return
            # A custom command is a prompt template: send the expanded body.
            text = expanded
        approval_status = self._respond_to_pending_approval(text)
        if approval_status is not None:
            self._print_status(approval_status)
            return
        expanded = expand_file_refs(text, self.workspace)
        if self.thread_client.runtime_mode == "service":
            # Admission is a few service round trips that can queue behind
            # the database while another Turn streams; off the loop, typing
            # and the status line keep moving meanwhile.
            status = await asyncio.to_thread(self.send_turn, expanded)
        else:
            status = self.send_turn(expanded)
        if status:
            self._print_status(status)
        if not self.reader.interactive and self._last_send_delivered:
            # "Idle" is a property of the shared Thread, which another
            # process's turn keeps busy. A refused submission started
            # nothing here, so there is nothing of ours to wait for —
            # waiting would make a piped run stand guard over the
            # other process's work.
            await self.thread_client.wait_until_idle()


    async def repl(self) -> int:
        loop = asyncio.get_running_loop()
        self.thread_client.set_event_loop(loop)
        await self.thread_client.start_domain_events(self._on_domain_event)
        self._start_background_poll()
        if self.reader.interactive:
            self._banner()
            self._print_setup_problem()
        try:
            self.render_resume_tail()
            while not self._exit_requested:
                try:
                    line = await self.reader.read()
                except InputInterrupted:
                    self._print_status(await self.stop_turn_async())
                    continue
                if line is None:
                    break
                text = line.strip()
                if not text:
                    continue
                try:
                    await self._run_line(text)
                except InputInterrupted:
                    # Esc/Ctrl-C at a nested prompt (e.g. a confirmation)
                    # cancels that command, never the session.
                    self._print_status("Cancelled.")
                except (RuntimeError, OSError) as exc:  # ApplicationError included
                    # A service that is down, draining or that refuses one
                    # request must cost this line, not the whole session.
                    if not isinstance(exc, ApplicationError):
                        logger.exception("TUI request failed")
                    self._print_status(f"Request failed: {_error_text(exc)}")
            if self.reader.interactive:
                self._print_exit_note()
                self.console.print(f"[{theme.META_STYLE}]bye[/]")
            return 0
        finally:
            if getattr(self, "_queue_probe_task", None) is not None:
                self._queue_probe_task.cancel()
            if self._external_refresh_task is not None:
                self._external_refresh_task.cancel()
                await asyncio.gather(
                    self._external_refresh_task, return_exceptions=True
                )
            login_task = getattr(self, "_login_task", None)
            if login_task is not None:
                login_task.cancel()
                await asyncio.gather(login_task, return_exceptions=True)
            poll_task = getattr(self, "_background_poll_task", None)
            if poll_task is not None:
                poll_task.cancel()
                await asyncio.gather(poll_task, return_exceptions=True)
            self.goal_controller.close()
            await self.thread_client.close()
            if self._session_activity is not None:
                self._session_activity.close()
                self._session_activity = None
                self._leased_session_id = None


_APPROVAL_ANSWERS = {
    "y": ApprovalStatus.APPROVED_ONCE,
    "yes": ApprovalStatus.APPROVED_ONCE,
    "a": ApprovalStatus.APPROVED_SESSION,
    "always": ApprovalStatus.APPROVED_SESSION,
    "n": ApprovalStatus.DENIED,
    "no": ApprovalStatus.DENIED,
}


def _error_text(exc: BaseException) -> str:
    if isinstance(exc, ApplicationError):
        return exc.user_message
    return str(exc) or type(exc).__name__
