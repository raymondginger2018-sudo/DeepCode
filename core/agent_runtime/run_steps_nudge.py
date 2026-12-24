# -*- coding: utf-8 -*-
"""Advisory nudges when the model spreads known shell work across bash calls.

``run_steps`` exists so a known sequence of shell commands runs as one tool
call; the system prompt and tool descriptions say so, but models still emit
several ``bash`` calls in one message or walk a sequence one ``bash`` round at
a time. This tracker watches the foreground bash batches in a run and injects
one short reminder after a violation so the next batch can switch to
``run_steps``.

Advisory only: it never blocks or rewrites a call. Background bash calls are
ignored (``run_steps`` has no background mode), non-bash shell tools are left
alone, and the tracker nudges at most a few times per run so an intentional
single-command loop is not spammed.
"""

from __future__ import annotations

from typing import Any, Iterable

DEFAULT_SAME_MESSAGE_BASH = 2
DEFAULT_CONSECUTIVE_BASH_ROUNDS = 3
DEFAULT_MAX_NUDGES = 2

_SHELL_TOOL = "bash"
_FUSED_TOOL = "run_steps"


def _name(call: Any) -> str:
    return str(getattr(call, "name", "") or "").lower()


def _arguments(call: Any) -> dict[str, Any]:
    arguments = getattr(call, "arguments", None)
    return arguments if isinstance(arguments, dict) else {}


def _is_background(call: Any) -> bool:
    return bool(_arguments(call).get("run_in_background"))


class RunStepsNudge:
    """Remind the model to fuse known shell sequences into ``run_steps``."""

    def __init__(
        self,
        same_message_bash: int = DEFAULT_SAME_MESSAGE_BASH,
        consecutive_bash_rounds: int = DEFAULT_CONSECUTIVE_BASH_ROUNDS,
        max_nudges: int = DEFAULT_MAX_NUDGES,
    ) -> None:
        self.same_message_bash = max(2, int(same_message_bash))
        self.consecutive_bash_rounds = max(2, int(consecutive_bash_rounds))
        self.max_nudges = max(0, int(max_nudges))
        self._bash_rounds = 0
        self._nudges = 0

    def observe(self, tool_calls: Iterable[Any]) -> str | None:
        """Observe one executed batch; return a reminder or ``None``."""
        calls = list(tool_calls)
        if any(_name(call) == _FUSED_TOOL for call in calls):
            self._bash_rounds = 0
            return None
        bash_calls = [
            call
            for call in calls
            if _name(call) == _SHELL_TOOL and not _is_background(call)
        ]
        if not bash_calls:
            self._bash_rounds = 0
            return None
        if len(bash_calls) >= self.same_message_bash:
            self._bash_rounds = 0
            return self._nudge(
                f"You sent {len(bash_calls)} bash calls in one message. Shell "
                "commands run sequentially; when you already know the next "
                "commands, send ONE run_steps call (up to 12 steps, stops on "
                "the first error) instead of multiple bash calls, and keep a "
                "single bash call only when its output decides the next command."
            )
        self._bash_rounds += 1
        if self._bash_rounds >= self.consecutive_bash_rounds:
            self._bash_rounds = 0
            return self._nudge(
                f"You have run {self.consecutive_bash_rounds} bash calls in a "
                "row, one per message. If you already know the next few "
                "commands, fuse them into ONE run_steps call (up to 12 steps, "
                "stops on the first error) instead of one bash call per round; "
                "use single bash calls only when each output decides the next "
                "command."
            )
        return None

    def _nudge(self, text: str) -> str | None:
        if self._nudges >= self.max_nudges:
            return None
        self._nudges += 1
        return text
