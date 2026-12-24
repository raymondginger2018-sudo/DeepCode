"""The ``/mcp`` status view — an inline list of every server's state.

lessweb answers ``/mcp`` with a navigable status screen; this is the
DeepCode rendition: one row per server (icon, status word, counts, and the
error when there is one), a pager for long inventories, and a facts screen
behind Enter. It never lists tool names: the inventory carries counts only,
and a status screen must not start a server just to look busy.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from urllib.parse import urlsplit

from prompt_toolkit.application import Application
from prompt_toolkit.formatted_text import StyleAndTextTuples
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import HSplit, Layout, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.utils import get_cwidth

from cli.tui import theme
from cli.tui.text import fit_head

_VISIBLE_MIN = 3
_VISIBLE_MAX = 10
_CHROME_ROWS = 6
_LABEL_CELLS = 40
_CONFIG_FAILURES = {"invalid", "blocked", "missing_credentials"}
_CONFIG_LABELS = {
    "invalid": "Invalid",
    "blocked": "Blocked",
    "missing_credentials": "Missing credentials",
}


@dataclass(frozen=True, slots=True)
class McpRow:
    """One server as the status screen shows it."""

    name: str
    status: str  # ready | starting | failed | login | idle | disabled
    detail: str
    error: str | None = None
    hint: str | None = None
    facts: tuple[str, ...] = ()


def _counts(server) -> str:
    """``3 tools, 1 prompt, 1 resource`` — zero categories stay out."""
    parts: list[str] = []
    for count, singular, plural in (
        (getattr(server, "tool_count", 0), "tool", "tools"),
        (getattr(server, "prompt_count", 0), "prompt", "prompts"),
        (getattr(server, "resource_count", 0), "resource", "resources"),
    ):
        if isinstance(count, int) and not isinstance(count, bool) and count > 0:
            parts.append(f"{count} {singular if count == 1 else plural}")
    return ", ".join(parts)


def _with_counts(label: str, server) -> str:
    counts = _counts(server)
    return f"{label} ({counts})" if counts else label


def _command_label(command: str) -> str:
    """The executable's name only — arguments may carry tokens."""
    return command.replace("\\", "/").rsplit("/", 1)[-1]


def _redacted_url(url: str) -> str:
    """Scheme, host, and path — query strings and userinfo may hold secrets."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return "<url>"
    host = parts.hostname or ""
    try:
        if parts.port:
            host = f"{host}:{parts.port}"
    except ValueError:
        return "<url>"
    if not parts.scheme:
        return parts.path or "<url>"
    return f"{parts.scheme}://{host}{parts.path}"


def _facts(server, *, error: str | None) -> tuple[str, ...]:
    lines: list[str] = []
    transport = getattr(server, "transport", "") or "?"
    source = getattr(server, "source", "") or "?"
    lines.append(f"{transport} · {source}")
    command = getattr(server, "command", None)
    if command:
        lines.append(f"command: {_command_label(command)}")
    url = getattr(server, "url", None)
    if url:
        lines.append(f"url: {_redacted_url(url)}")
    counts = _counts(server)
    if counts:
        lines.append(counts)
    plugin_id = getattr(server, "plugin_id", None)
    if plugin_id:
        lines.append(f"plugin: {plugin_id}")
    missing = getattr(server, "missing_env_keys", ()) or ()
    if missing:
        lines.append(f"missing env: {', '.join(missing)}")
    for message in (
        getattr(server, "configuration_message", "") or "",
        getattr(server, "runtime_message", "") or "",
    ):
        message = message.strip()
        if message and message != error:
            lines.append(message)
    return tuple(lines)


def _row(server) -> McpRow:
    """One server's state, with the most actionable problem taking the row."""
    name = getattr(server, "name", None) or getattr(server, "id", None) or "?"
    enabled = getattr(server, "enabled", True)
    config = getattr(server, "configuration_state", "") or ""
    config_message = (getattr(server, "configuration_message", "") or "").strip()
    auth = getattr(server, "auth_state", "") or ""
    runtime = getattr(server, "runtime_state", "") or ""
    runtime_message = (getattr(server, "runtime_message", "") or "").strip()

    if not enabled or config == "disabled":
        error = config_message or None
        return McpRow(
            name=name,
            status="disabled",
            detail="Disabled",
            error=error,
            facts=_facts(server, error=error),
        )
    if config in _CONFIG_FAILURES:
        error = config_message or None
        return McpRow(
            name=name,
            status="failed",
            detail=_CONFIG_LABELS[config],
            error=error,
            facts=_facts(server, error=error),
        )
    if auth == "login_required":
        return McpRow(
            name=name,
            status="login",
            detail="Login required",
            hint=f"run /mcp login {name}",
            facts=_facts(server, error=None),
        )
    if auth == "authorizing":
        return McpRow(
            name=name,
            status="starting",
            detail="Authorizing…",
            facts=_facts(server, error=None),
        )
    if runtime == "connected":
        return McpRow(
            name=name,
            status="ready",
            detail=_with_counts("Ready", server),
            facts=_facts(server, error=None),
        )
    if runtime == "tested":
        # A probe leaves the server tested, not connected: still a success.
        return McpRow(
            name=name,
            status="ready",
            detail=_with_counts("Test passed", server),
            facts=_facts(server, error=None),
        )
    if runtime == "connecting":
        return McpRow(
            name=name,
            status="starting",
            detail="Connecting…",
            facts=_facts(server, error=None),
        )
    if runtime == "failed":
        error = runtime_message or "Connection failed"
        return McpRow(
            name=name,
            status="failed",
            detail="Failed",
            error=error,
            facts=_facts(server, error=error),
        )
    if runtime == "deferred":
        return McpRow(
            name=name,
            status="idle",
            detail="On demand",
            facts=_facts(server, error=None),
        )
    return McpRow(
        name=name,
        status="idle",
        detail="Not connected",
        facts=_facts(server, error=None),
    )


def mcp_rows(inventory) -> list[McpRow]:
    """Map an ``McpInventory`` (or any duck-typed equivalent) to view rows."""
    servers = getattr(inventory, "servers", ()) or ()
    return [_row(server) for server in servers]


class McpStatusView:
    """Inline status screen: list mode and a facts screen behind Enter."""

    def __init__(
        self,
        rows,
        *,
        input=None,
        output=None,
        tester: Callable[[str], Awaitable[str]] | None = None,
        reloader: Callable[[], Awaitable[list[McpRow]]] | None = None,
    ) -> None:
        self._rows = list(rows)
        self._input = input
        self._output = output
        # ``t`` runs a real probe: the tester reports what happened and the
        # reloader re-reads the inventory so the row shows the new state.
        self._tester = tester
        self._reloader = reloader
        self._notice: str | None = None
        self._testing: str | None = None
        self._mode = "list"
        self._selected = 0
        self._window_start = 0

    # -- terminal geometry ----------------------------------------------------

    def _terminal_size(self) -> tuple[int, int]:
        output = self._output
        if output is None:
            try:
                from prompt_toolkit.application.current import get_app_or_none

                app = get_app_or_none()
                output = app.output if app is not None else None
            except (ImportError, RuntimeError, ValueError):
                output = None
        if output is None:
            return 40, 80
        try:
            size = output.get_size()
            return size.rows, size.columns
        except (AttributeError, OSError, RuntimeError, ValueError):
            return 40, 80

    @property
    def _capacity(self) -> int:
        rows, _columns = self._terminal_size()
        return max(_VISIBLE_MIN, min(_VISIBLE_MAX, rows - _CHROME_ROWS))

    @property
    def _columns(self) -> int:
        _rows, columns = self._terminal_size()
        return max(20, columns)

    # -- state ----------------------------------------------------------------

    def _move(self, step: int) -> None:
        if not self._rows:
            return
        self._selected = max(0, min(len(self._rows) - 1, self._selected + step))
        capacity = self._capacity
        if self._selected < self._window_start:
            self._window_start = self._selected
        elif self._selected >= self._window_start + capacity:
            self._window_start = self._selected - capacity + 1

    def _enter(self) -> None:
        """Enter opens facts in list mode and returns to the list in detail."""
        if self._mode == "detail":
            self._mode = "list"
        elif self._rows:
            self._mode = "detail"

    def _back(self) -> bool:
        """Esc: detail -> list (True), list -> close (False)."""
        if self._mode == "detail":
            self._mode = "list"
            return True
        return False

    def _invalidate(self) -> None:
        try:
            from prompt_toolkit.application.current import get_app_or_none

            app = get_app_or_none()
            if app is not None:
                app.invalidate()
        except (ImportError, RuntimeError, ValueError):
            pass

    def _select_by_name(self, name: str) -> None:
        for index, row in enumerate(self._rows):
            if row.name != name:
                continue
            self._selected = index
            capacity = self._capacity
            if index < self._window_start:
                self._window_start = index
            elif index >= self._window_start + capacity:
                self._window_start = index - capacity + 1
            return

    async def _test(self, name: str) -> None:
        """Probe one server (lessweb's reconnect) and show what came back."""
        if self._testing is not None or self._tester is None:
            return
        self._testing = name
        self._notice = f"Testing {name}…"
        self._invalidate()
        try:
            message = await self._tester(name)
        except Exception as exc:  # noqa: BLE001 - the view reports, never dies
            message = f"{name}: test failed — {exc}"
        try:
            if self._reloader is not None:
                self._rows = list(await self._reloader())
                self._select_by_name(name)
        except Exception as exc:  # noqa: BLE001 - keep the rows we have
            message = f"{message} (refresh failed: {exc})"
        self._testing = None
        self._notice = message or f"{name}: test finished"
        self._invalidate()

    # -- rendering ------------------------------------------------------------

    def _header_fragments(self) -> StyleAndTextTuples:
        counts = Counter(row.status for row in self._rows)
        if self._rows:
            summary = [
                f"{counts['ready']} ready",
                f"{counts['starting']} starting",
                f"{counts['failed']} failed",
            ]
            if counts["login"]:
                summary.append(f"{counts['login']} need login")
            if counts["disabled"]:
                summary.append(f"{counts['disabled']} disabled")
            suffix = " · " + ", ".join(summary)
        else:
            suffix = " · 0 servers"
        return [
            (theme.MCP_TITLE_STYLE_PTK, f" {theme.MCP_VIEW_TITLE}"),
            (theme.MCP_DETAIL_STYLE_PTK, suffix),
        ]

    def _list_fragments(self) -> StyleAndTextTuples:
        if not self._rows:
            return [
                ("", "   No MCP servers configured"),
                ("", "\n"),
                (
                    theme.MCP_DETAIL_STYLE_PTK,
                    "   Add servers to your MCP settings, then reopen /mcp.",
                ),
            ]
        capacity = self._capacity
        start = self._window_start
        visible = self._rows[start : start + capacity]
        label_width = min(
            _LABEL_CELLS,
            max((get_cwidth(row.name) for row in visible), default=0),
        )
        fragments: StyleAndTextTuples = []
        for offset, row in enumerate(visible):
            index = start + offset
            cursor = index == self._selected
            if fragments:
                fragments.append(("", "\n"))
            pointer = f" {theme.PICKER_POINTER} " if cursor else "   "
            glyph = theme.MCP_STATUS_GLYPHS.get(row.status, "○")
            name = fit_head(row.name, _LABEL_CELLS)
            pad = " " * max(0, label_width - get_cwidth(name))
            title_style = theme.MCP_TITLE_STYLE_PTK if cursor else ""
            fragments.append((title_style, pointer))
            fragments.append(
                (theme.MCP_STATUS_STYLE_PTK.get(row.status, ""), glyph)
            )
            fragments.append((title_style, f" {name}{pad}  "))
            fragments.append((theme.MCP_DETAIL_STYLE_PTK, row.detail))
            if row.error:
                fragments.append(("", "\n"))
                fragments.append(
                    (
                        theme.MCP_ERROR_STYLE_PTK,
                        f"     {fit_head(row.error, self._columns - 6)}",
                    )
                )
            elif row.hint:
                fragments.append(("", "\n"))
                fragments.append(
                    (theme.MCP_DETAIL_STYLE_PTK, f"     {row.hint}")
                )
        above = start
        below = len(self._rows) - (start + len(visible))
        if above > 0 or below > 0:
            fragments.append(("", f"\n   … {above} above · {below} below"))
        return fragments

    def _detail_fragments(self) -> StyleAndTextTuples:
        row = self._rows[self._selected]
        glyph = theme.MCP_STATUS_GLYPHS.get(row.status, "○")
        fragments: StyleAndTextTuples = [
            (theme.MCP_TITLE_STYLE_PTK, f" {row.name}"),
            (theme.MCP_DETAIL_STYLE_PTK, " — details"),
            ("", "\n"),
            (
                theme.MCP_STATUS_STYLE_PTK.get(row.status, ""),
                f" {glyph} {row.detail}",
            ),
        ]
        for fact in row.facts:
            fragments.append(("", "\n"))
            fragments.append((theme.MCP_DETAIL_STYLE_PTK, f"   {fact}"))
        if row.error:
            fragments.append(("", "\n"))
            fragments.append(
                (
                    theme.MCP_ERROR_STYLE_PTK,
                    f"   {fit_head(row.error, self._columns - 4)}",
                )
            )
        if row.hint:
            fragments.append(("", "\n"))
            fragments.append((theme.MCP_DETAIL_STYLE_PTK, f"   {row.hint}"))
        return fragments

    def _body_fragments(self) -> StyleAndTextTuples:
        if self._mode == "detail" and self._rows:
            return self._detail_fragments()
        return self._list_fragments()

    def _body_height(self) -> int:
        if not self._rows:
            return 2
        if self._mode == "detail":
            row = self._rows[self._selected]
            return 2 + len(row.facts) + bool(row.error) + bool(row.hint)
        visible = min(len(self._rows) - self._window_start, self._capacity)
        extras = sum(
            1
            for row in self._rows[
                self._window_start : self._window_start + visible
            ]
            if row.error or row.hint
        )
        pager = 1 if len(self._rows) > visible else 0
        return visible + extras + pager

    def _hint_fragments(self) -> StyleAndTextTuples:
        if self._mode == "detail":
            hint = " Esc back · Enter back · t test · Ctrl+C close"
        else:
            hint = " ↑/↓ move · Enter details · t test · Esc close"
        notice = self._notice
        if notice:
            budget = max(10, self._columns - len(hint) - 4)
            hint = f"{hint}   {fit_head(notice, budget)}"
        failed = bool(notice) and self._testing is None and any(
            word in notice.casefold() for word in ("failed", "error")
        )
        style = theme.MCP_ERROR_STYLE_PTK if failed else theme.MCP_DETAIL_STYLE_PTK
        return [(style, hint)]

    # -- keys -----------------------------------------------------------------

    def _key_bindings(self) -> KeyBindings:
        bindings = KeyBindings()

        @bindings.add("up")
        def _up(event) -> None:
            if self._mode == "list":
                self._move(-1)

        @bindings.add("down")
        def _down(event) -> None:
            if self._mode == "list":
                self._move(1)

        @bindings.add("pageup")
        def _page_up(event) -> None:
            if self._mode == "list":
                self._move(-self._capacity)

        @bindings.add("pagedown")
        def _page_down(event) -> None:
            if self._mode == "list":
                self._move(self._capacity)

        @bindings.add("home")
        def _home(event) -> None:
            if self._mode == "list" and self._rows:
                self._selected = 0
                self._window_start = 0

        @bindings.add("end")
        def _end(event) -> None:
            if self._mode == "list" and self._rows:
                self._selected = len(self._rows) - 1
                capacity = self._capacity
                self._window_start = max(0, self._selected - capacity + 1)

        @bindings.add("enter")
        def _accept(event) -> None:
            self._enter()

        @bindings.add("t")
        def _test_connection(event) -> None:
            if not self._rows or self._testing is not None:
                return
            row = self._rows[self._selected]
            event.app.create_background_task(self._test(row.name))

        @bindings.add("escape", eager=True)
        def _escape(event) -> None:
            if not self._back():
                event.app.exit()

        @bindings.add("c-c")
        def _abort(event) -> None:
            event.app.exit()

        return bindings

    # -- entry ----------------------------------------------------------------

    async def run(self) -> None:
        layout = Layout(
            HSplit(
                [
                    Window(FormattedTextControl(self._header_fragments), height=1),
                    Window(
                        FormattedTextControl(self._body_fragments),
                        height=self._body_height,
                    ),
                    Window(FormattedTextControl(self._hint_fragments), height=1),
                ]
            )
        )
        application: Application = Application(
            layout=layout,
            key_bindings=self._key_bindings(),
            input=self._input,
            output=self._output,
            full_screen=False,
            erase_when_done=True,
            mouse_support=False,
        )
        await application.run_async()
