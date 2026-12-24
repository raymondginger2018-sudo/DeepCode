"""Run/campaign budget controller with stall detection and one grace turn.

Mirrors CodeMender's budget behaviour and Mantis's runaway-loop guards:

* a run-level ceiling (wall clock, tokens, steps, LLM calls) accumulates across
  candidates; a campaign-level guard (visits per node) stops a loop even when
  the operator disabled the run ceiling with 0;
* spend is *reserved* before work starts and settled afterwards, so parallel
  workers cannot jointly overshoot;
* when the budget is reached a single **grace turn** is allowed so the model
  can save what it already has (a partial verdict, a patch, a checkpoint)
  before the run stops;
* **stall detection**: N consecutive steps without progress stops the loop
  without waiting for the wall clock.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

# ---------------------------------------------------------------------------
# CodeMender runtime cutoff / hint texts (ported verbatim where the wording is
# user-visible: prompts/polling.turnBudgetCutoffMessage, budgetCutoffMessage,
# execution-stalled, missing-toolchain, EXECUTION HINT).
# ---------------------------------------------------------------------------

SLEEP_POLL_PATTERN = re.compile(
    r"^\s*(?:sleep\s+\d|while\s+.*sleep|timeout\s+\d+\s+sleep)"
)

# Exact CodeMender literal for reference / documentation. The runner injects
# the localized variant from ``execution_hint_sleep_poll`` because DEEPCODE's
# shell tool is ``bash`` with a ``timeout`` argument, not ``run_command`` with
# ``timeout_seconds``.
EXECUTION_HINT_SLEEP_POLL = (
    "[EXECUTION HINT: You have run 3 consecutive sleep/poll commands waiting "
    "for a background process. Pass timeout_seconds (up to 300s) to "
    "run_command instead of repeated sleep polling loops; if the process is "
    "hung or failing to start, inspect the error, kill the background "
    "process, and move on or call finish.]"
)

SLEEP_POLL_HINT_TEMPLATE = (
    "[EXECUTION HINT: You have run {count} consecutive sleep/poll commands "
    "waiting for a background process. Pass {timeout_param} (up to 300s) to "
    "{shell_tool} instead of repeated sleep polling loops; if the process is "
    "hung or failing to start, inspect the error, kill the background "
    "process, and move on or call finish.]"
)

AUDIT_TURN_BUDGET_TEMPLATE = (
    "Turn budget (%d/%d tool turns) reached for this single-file audit. Do "
    "not call any more search or read tools; immediately call report_finding "
    "only for confirmed vulnerabilities in the target file (do NOT report "
    "unverified flows where an external helper or config value was not "
    "inspected) and then call finish."
)

VERIFY_TURN_BUDGET_TEMPLATE = (
    "Turn budget (%d/%d tool turns) reached for this verification session. "
    "Do not call any more client tools; immediately call report_finding if "
    "you have verified the vulnerability and then call finish."
)

STALL_CUTOFF_TEMPLATE = "Execution stalled without progress after %d tool steps. %s"
MISSING_TOOLCHAIN_TEMPLATE = (
    "Execution stopped after %d tool steps: required toolchain %s is not "
    "installed in $PATH. Do NOT search the filesystem for missing binaries. %s"
)
BUDGET_EXCEEDED_TEMPLATE = "Execution budget reached (%s) after %d tool steps (%s)"
EXECUTION_STOPPED_TEMPLATE = "Execution stopped: %s limit reached (%s)."
ENVIRONMENT_RUNTIMES_TEMPLATE = (
    "Environment runtimes on $PATH: available=[%s], missing=[%s] (do NOT "
    "search the filesystem with find/whereis/which for missing runtimes)."
)


def _with_detail(base: str, detail: str) -> str:
    detail = str(detail or "").strip()
    return base if not detail else f"{base} {detail}"


def audit_turn_budget_message(used: int, limit: int) -> str:
    return AUDIT_TURN_BUDGET_TEMPLATE % (int(used), int(limit))


def verify_turn_budget_message(used: int, limit: int) -> str:
    return VERIFY_TURN_BUDGET_TEMPLATE % (int(used), int(limit))


def stall_cutoff_message(steps: int, detail: str = "") -> str:
    base = (STALL_CUTOFF_TEMPLATE % (int(steps), "")).rstrip()
    return _with_detail(base, detail)


def missing_toolchain_message(steps: int, toolchain: str, detail: str = "") -> str:
    base = MISSING_TOOLCHAIN_TEMPLATE % (int(steps), str(toolchain), "")
    return _with_detail(base.rstrip(), detail)


def budget_exceeded_message(reason: str, steps: int, detail: str = "") -> str:
    return BUDGET_EXCEEDED_TEMPLATE % (str(reason), int(steps), str(detail or ""))


def execution_stopped_message(limit_name: str, detail: str = "") -> str:
    return EXECUTION_STOPPED_TEMPLATE % (str(limit_name), str(detail or ""))


def environment_runtimes_message(available: Any, missing: Any) -> str:
    return ENVIRONMENT_RUNTIMES_TEMPLATE % (
        ",".join(str(item) for item in available),
        ",".join(str(item) for item in missing),
    )


def is_sleep_poll_command(command: str) -> bool:
    """Whether a shell command is a sleep/poll loop (CodeMender's regex)."""

    return bool(SLEEP_POLL_PATTERN.match(str(command or "")))


def execution_hint_sleep_poll(
    count: int = 3, *, shell_tool: str = "bash", timeout_param: str = "timeout"
) -> str:
    return SLEEP_POLL_HINT_TEMPLATE.format(
        count=int(count), shell_tool=shell_tool, timeout_param=timeout_param
    )


class SleepPollNudge:
    """Inject one EXECUTION HINT after 3 consecutive sleep/poll bash calls."""

    SHELL_TOOL_NAMES = frozenset({"bash", "shell", "run_command"})
    RESET_TOOL_NAMES = frozenset({"run_steps", "finish", "report_finding"})

    def __init__(self, threshold: int = 3, max_nudges: int = 2) -> None:
        self.threshold = max(1, int(threshold))
        self.max_nudges = max(0, int(max_nudges))
        self._streak = 0
        self._nudges = 0

    def observe(self, tool_calls: Any) -> str | None:
        """Observe one executed batch; return a hint or ``None``."""
        fired: str | None = None
        for call in tool_calls or ():
            name = str(getattr(call, "name", "") or "").lower()
            if name in self.RESET_TOOL_NAMES:
                self._streak = 0
                continue
            if name not in self.SHELL_TOOL_NAMES:
                continue
            arguments = getattr(call, "arguments", None)
            arguments = arguments if isinstance(arguments, dict) else {}
            command = arguments.get("command") or arguments.get("cmd") or ""
            if not is_sleep_poll_command(str(command)):
                self._streak = 0
                continue
            self._streak += 1
            if self._streak >= self.threshold:
                self._streak = 0
                if self._nudges < self.max_nudges:
                    self._nudges += 1
                    fired = execution_hint_sleep_poll(self.threshold)
        return fired


# Error signatures for a missing binary on PATH across common shells.  The
# ``command not found: <name>`` form must be tried before ``<name>: command
# not found``: the latter would otherwise capture the shell name (``bash``)
# from ``bash: command not found: cargo``.
_MISSING_TOOLCHAIN_PATTERNS = (
    re.compile(r"(?:bash|dash|sh|zsh):\s+command not found:\s+([A-Za-z0-9_][A-Za-z0-9_.+-]*)"),
    re.compile(
        r"(?:^|[\s:;])([A-Za-z0-9_][A-Za-z0-9_.+-]*):\s+command not found\b"
    ),
    re.compile(
        r"(?:^|\n)\s*(?:/bin/)?(?:sh|bash|dash|zsh):\s*(?:\d+:\s*)?"
        r"([A-Za-z0-9_][A-Za-z0-9_.+-]*):\s+not found\b"
    ),
    re.compile(r"'([^'\r\n]+)' is not recognized as an internal or external command"),
    re.compile(
        r"The term '([^'\r\n]+)' is not recognized as the name of a cmdlet"
    ),
)


_CLAUSE_SPLIT_RE = re.compile(r"(?:&&|;|\n|\()")
_OPTIONAL_CLAUSE_GUARD_RE = re.compile(
    r"\|\|\s*(?:true|:|echo\b|printf\b|exit\s+0)\b"
)
_VERSION_PROBE_FLAGS = frozenset(
    {"-v", "-V", "--version", "-version", "version", "--help", "-h", "help"}
)
_EXISTENCE_PROBE_COMMANDS = ("command -v", "which", "where", "type", "hash")


def _clause_is_optional(clause: str, binary: str) -> bool:
    """Whether one shell clause may legitimately reference a missing binary.

    Two shapes are optional: a guarded fallback (``|| true`` / ``|| :`` /
    ``|| echo …`` / ``|| exit 0``) and an existence probe — ``command -v mvn``
    / ``which mvn`` / ``where mvn`` or a bare version/help check like
    ``mvn -v`` / ``gradle --version``. A command that actually uses the tool
    (``cargo build``, ``mvn package``) is not optional.
    """
    if _OPTIONAL_CLAUSE_GUARD_RE.search(clause):
        return True
    stripped = clause.strip().strip(")").strip()
    for prefix in _EXISTENCE_PROBE_COMMANDS:
        if stripped.startswith(prefix + " "):
            rest = stripped[len(prefix) + 1 :].strip()
            first = rest.split()[0] if rest.split() else ""
            first = first.strip("'\"`").rstrip(";")
            return first == binary
    word = re.compile(
        rf"(?<![A-Za-z0-9_.+-]){re.escape(binary)}(?![A-Za-z0-9_.+-])"
    )
    if not word.search(stripped):
        return False
    # Version/help probe: every invocation of the binary is followed directly
    # by a probe flag (``mvn -v 2>&1 | head -1``).
    invocations = list(word.finditer(stripped))
    for match in invocations:
        tail = stripped[match.end() :].lstrip()
        flag = tail.split()[0] if tail.split() else ""
        flag = flag.strip(";|&)").strip()
        if flag not in _VERSION_PROBE_FLAGS:
            return False
    return True


def is_optional_toolchain_reference(command: str, binary: str) -> bool:
    """Whether every mention of ``binary`` in ``command`` is a probe/guarded.

    Used to keep a compatible-looking ``command not found`` from ending a run
    when the model merely checked whether a build tool exists (for example
    ``(mvn -v 2>&1 | head -1 || true)``) or treated it as optional.
    """
    command_text = str(command or "")
    binary_name = str(binary or "").strip()
    if not command_text or not binary_name:
        return False
    word = re.compile(
        rf"(?<![A-Za-z0-9_.+-]){re.escape(binary_name)}(?![A-Za-z0-9_.+-])"
    )
    clauses = [
        clause
        for clause in _CLAUSE_SPLIT_RE.split(command_text)
        if word.search(clause)
    ]
    if not clauses:
        return False
    return all(_clause_is_optional(clause, binary_name) for clause in clauses)


def detect_missing_toolchain(
    output: str,
    *,
    command: str | None = None,
    exit_code: int | None = None,
) -> str | None:
    """Return the missing binary name from a shell error, or ``None``.

    Recognizes POSIX ``foo: command not found`` / ``sh: 1: foo: not found``,
    zsh ``command not found: foo``, cmd.exe's ``is not recognized``, and
    PowerShell's ``The term '...' is not recognized``.

    A text match alone is not enough to end a run. When ``command`` is
    supplied and every use of the binary in it is an existence probe or a
    guarded optional call (``mvn -v || true``, ``which mvn``), this returns
    ``None``. When ``exit_code`` is supplied and is 0, the shell command as a
    whole succeeded, so the missing binary was optional and this also returns
    ``None``. Without either argument (plain-text callers/tests) the historic
    text-only behavior is kept.
    """

    text = str(output or "")
    if not text:
        return None
    for pattern in _MISSING_TOOLCHAIN_PATTERNS:
        match = pattern.search(text)
        if match:
            binary = match.group(1).strip()
            if command and is_optional_toolchain_reference(command, binary):
                return None
            if exit_code == 0:
                return None
            return binary
    return None


def detect_missing_toolchain_in_steps(step_results: Any) -> str | None:
    """Check per-step shell outcomes from a fused tool (``run_steps``).

    Each step carries its own ``command``, ``output`` and ``exit_code``. The
    single-result detector cannot tell a guarded probe from a required command
    when the outer tool only sees a concatenated report and no top-level
    command/exit code (``(deepcode --version || true)`` exits 0 and must not
    stop the run). Returns the first genuinely missing binary, or ``None``.
    """

    if not isinstance(step_results, (list, tuple)):
        return None
    for step in step_results:
        if not isinstance(step, dict) or step.get("skipped"):
            continue
        command = step.get("command")
        output = step.get("output")
        exit_code = step.get("exit_code")
        if isinstance(exit_code, bool) or not isinstance(exit_code, int):
            exit_code = None
        binary = detect_missing_toolchain(
            str(output or ""),
            command=command if isinstance(command, str) and command else None,
            exit_code=exit_code,
        )
        if binary is not None:
            return binary
    return None


@dataclass
class BudgetLimits:
    max_wall_seconds: float = 12 * 3600
    max_tokens: int = 10_000_000
    max_steps: int = 500
    max_llm_calls: int = 2000
    max_node_visits: int = 50

    def disabled(self, name: str) -> bool:
        return int(getattr(self, name, 0) or 0) <= 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_wall_seconds": self.max_wall_seconds,
            "max_tokens": self.max_tokens,
            "max_steps": self.max_steps,
            "max_llm_calls": self.max_llm_calls,
            "max_node_visits": self.max_node_visits,
        }


@dataclass
class BudgetState:
    elapsed_s: float = 0.0
    tokens: int = 0
    steps: int = 0
    llm_calls: int = 0
    reserved_tokens: int = 0
    reserved_steps: int = 0
    grace_used: bool = False
    node_visits: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "elapsed_s": self.elapsed_s,
            "tokens": self.tokens,
            "steps": self.steps,
            "llm_calls": self.llm_calls,
            "reserved_tokens": self.reserved_tokens,
            "reserved_steps": self.reserved_steps,
            "grace_used": self.grace_used,
            "node_visits": dict(self.node_visits),
        }


class BudgetController:
    """Tracks spend against :class:`BudgetLimits`."""

    def __init__(self, limits: BudgetLimits | None = None, state: BudgetState | None = None) -> None:
        self.limits = limits or BudgetLimits()
        self.state = state or BudgetState()

    # -- spend ------------------------------------------------------------

    def reserve(self, *, tokens: int = 0, steps: int = 1) -> bool:
        """Reserve before work; returns False when the ceiling would be crossed."""

        if self.would_exceed(tokens=tokens, steps=steps):
            return False
        self.state.reserved_tokens += int(tokens)
        self.state.reserved_steps += int(steps)
        return True

    def settle(
        self,
        *,
        tokens: int = 0,
        steps: int = 0,
        seconds: float = 0.0,
        llm_calls: int = 0,
        reserved_tokens: int = 0,
        reserved_steps: int = 0,
    ) -> None:
        """Record actual spend and release the reservation."""

        self.state.reserved_tokens = max(0, self.state.reserved_tokens - reserved_tokens)
        self.state.reserved_steps = max(0, self.state.reserved_steps - reserved_steps)
        self.state.tokens += int(tokens)
        self.state.steps += int(steps)
        self.state.elapsed_s += float(seconds)
        self.state.llm_calls += int(llm_calls)

    def visit(self, node: str) -> bool:
        """Count a node visit; False when the campaign guard is hit."""

        count = self.state.node_visits.get(node, 0) + 1
        self.state.node_visits[node] = count
        limit = self.limits.max_node_visits
        return limit <= 0 or count <= limit

    # -- ceilings ---------------------------------------------------------

    def would_exceed(self, *, tokens: int = 0, steps: int = 0) -> bool:
        limits = self.limits
        if (
            not limits.disabled("max_tokens")
            and self.state.tokens + self.state.reserved_tokens + tokens > limits.max_tokens
        ):
            return True
        return bool(
            not limits.disabled("max_steps")
            and self.state.steps + self.state.reserved_steps + steps > limits.max_steps
        )

    def exceeded_reason(self) -> str:
        limits = self.limits
        if not limits.disabled("max_wall_seconds") and self.state.elapsed_s >= limits.max_wall_seconds:
            return "wall_clock"
        if not limits.disabled("max_tokens") and self.state.tokens >= limits.max_tokens:
            return "tokens"
        if not limits.disabled("max_steps") and self.state.steps >= limits.max_steps:
            return "steps"
        if not limits.disabled("max_llm_calls") and self.state.llm_calls >= limits.max_llm_calls:
            return "llm_calls"
        return ""

    def exceeded(self) -> bool:
        return bool(self.exceeded_reason())

    def remaining(self) -> dict[str, Any]:
        limits = self.limits
        return {
            "seconds": max(0.0, limits.max_wall_seconds - self.state.elapsed_s)
            if not limits.disabled("max_wall_seconds")
            else None,
            "tokens": max(0, limits.max_tokens - self.state.tokens - self.state.reserved_tokens)
            if not limits.disabled("max_tokens")
            else None,
            "steps": max(0, limits.max_steps - self.state.steps - self.state.reserved_steps)
            if not limits.disabled("max_steps")
            else None,
        }

    def grace_turn(self) -> bool:
        """Allow exactly one final turn after the budget is reached.

        Use it to save partial results. A second call returns False.
        """

        if self.exceeded() and not self.state.grace_used:
            self.state.grace_used = True
            return True
        return False

    def summary(self) -> dict[str, Any]:
        return {
            "limits": self.limits.to_dict(),
            "state": self.state.to_dict(),
            "exceeded": self.exceeded(),
            "exceeded_reason": self.exceeded_reason(),
            "remaining": self.remaining(),
        }

    def cutoff_message(self, *, detail: str = "") -> str:
        """CodeMender-style budget cutoff text for the model."""

        return budget_exceeded_message(
            self.exceeded_reason() or "budget", self.state.steps, detail
        )

    def stopped_message(self, *, detail: str = "") -> str:
        """CodeMender ``Execution stopped: <limit> limit reached`` text."""

        return execution_stopped_message(self.exceeded_reason() or "budget", detail)


class StallDetector:
    """Stop a loop that makes no progress for ``threshold`` steps."""

    def __init__(self, threshold: int = 8) -> None:
        self.threshold = max(1, int(threshold))
        self.no_progress = 0
        self.total = 0
        self.last_progress_step: int | None = None

    def record(self, *, progress: bool) -> bool:
        """Record one step; returns True when the loop has stalled."""

        self.total += 1
        if progress:
            self.no_progress = 0
            self.last_progress_step = self.total
        else:
            self.no_progress += 1
        return self.stalled()

    def stalled(self) -> bool:
        return self.no_progress >= self.threshold

    def reset(self) -> None:
        self.no_progress = 0

    def cutoff_message(self, *, detail: str = "") -> str:
        """CodeMender-style stall cutoff text for the model."""

        return stall_cutoff_message(self.total, detail)


__all__ = [
    "AUDIT_TURN_BUDGET_TEMPLATE",
    "BUDGET_EXCEEDED_TEMPLATE",
    "ENVIRONMENT_RUNTIMES_TEMPLATE",
    "EXECUTION_HINT_SLEEP_POLL",
    "EXECUTION_STOPPED_TEMPLATE",
    "MISSING_TOOLCHAIN_TEMPLATE",
    "SLEEP_POLL_PATTERN",
    "STALL_CUTOFF_TEMPLATE",
    "VERIFY_TURN_BUDGET_TEMPLATE",
    "BudgetController",
    "BudgetLimits",
    "BudgetState",
    "SleepPollNudge",
    "StallDetector",
    "audit_turn_budget_message",
    "budget_exceeded_message",
    "detect_missing_toolchain",
    "detect_missing_toolchain_in_steps",
    "environment_runtimes_message",
    "execution_hint_sleep_poll",
    "execution_stopped_message",
    "is_optional_toolchain_reference",
    "is_sleep_poll_command",
    "missing_toolchain_message",
    "stall_cutoff_message",
    "verify_turn_budget_message",
]
