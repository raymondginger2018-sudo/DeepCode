"""Auto-compaction window resolver, calibrated against Claude Code 2.1.353.

Static RE notes live in ``tools/claude_2353_analysis/CALIBRATED_REPORT_2_1_353.md``.
The behaviours mirrored here:

* Two validation tracks. A *user* configured window (settings / subagent
  frontmatter) is an integer ``>= 100_000`` (matching the setting's help
  text); a *model policy* window uses the internal ``(200_000, 1_000_000]``
  check (RE func#8190). ``"auto"`` defers to the next source, finally the
  model default.
* Model default (live ``claude.exe 2.1.353 -p /context``, isolated config):
  tuned Anthropic 1M models (claude-sonnet-5-5 / haiku-5-5) compact at
  400_000 (the named 2.1.349 "400K auto-compact window"); every other model
  uses its own context window (deepseek-flash -> 1M, claude-sonnet-4-5 /
  opus-4-6 -> 200K, unknown -> 1M).
* Source-specific clamping (live 2.1.353): the env var accepts ``k``/``m``
  shorthand and clamps any positive value into ``[100_000, model_window]``;
  non-positive or unparsable values are ignored with a warning. The
  ``--autocompact`` CLI flag accepts ``auto`` or ``>= 100k`` (bare ``200``
  means 200k) and clamps at the model window. Settings / subagent values keep
  the strict ``[100_000, 1_000_000]`` validation track.
* ``effective = window - min(maxOutputTokens, 20_000)``
* ``threshold = effective - summary_buffer`` (13_000 in 2.1.177)
* optional PCT override ``min(floor(window * pct/100), threshold)``
* ``precompute_threshold = min(floor(effective * 0.8), threshold)``
* ``warn = threshold - 20_000``, ``block = hard_limit - 3_000``
* window raise: when the post-compaction baseline exceeds half the trigger,
  step the window up (e.g. 200K -> 400K) and report ``from -> to``.
* thrash stop: 3 refills within 3 turns marks ``autocompact_thrashing``.
* A provider switch / re-login must not reset an explicitly configured
  window back to the 1M model default (changelog 2.1.349 ``/login`` bug);
  a server-managed window applies hot and survives a cold start without a
  cached value (changelog 2.1.352).
"""

from __future__ import annotations

import re
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Mapping

ENV_AUTO_COMPACT_WINDOW = "CLAUDE_CODE_AUTO_COMPACT_WINDOW"

#: User-facing setting track (settings / env / subagent frontmatter).
MIN_CONFIGURED_WINDOW = 100_000
MAX_CONFIGURED_WINDOW = 1_000_000
#: Internal model-policy track (RE func#8190: integer in (200000, 1000000]).
POLICY_MIN_WINDOW = 200_000
POLICY_DEFAULT_WINDOW_1M = 400_000

MAX_OUTPUT_RESERVE = 20_000
SUMMARY_BUFFER_TOKENS = 13_000
PRECOMPUTE_FRACTION = 0.2
WARN_MARGIN = 20_000
BLOCK_MARGIN = 3_000

WINDOW_RUNGS = (200_000, 400_000, 1_000_000)
THRASH_REFILL_LIMIT = 3
THRASH_TURN_WINDOW = 3
THRASH_CODE = "autocompact_thrashing"
PREFIX_OVERFLOW_CODE = "autocompact_prefix_overflow"

STATE_OK = "ok"
STATE_WARN = "warn"
STATE_COMPACT = "compact"
STATE_BLOCKED = "blocked"

SOURCE_CLI = "cli"
SOURCE_ENV = "env"
SOURCE_SUBAGENT = "subagent"
SOURCE_SETTINGS = "settings"
SOURCE_SERVER = "server"
SOURCE_MODEL = "model"

KIND_COMPACTION_WINDOW = "compaction_window"
KIND_HARD_LIMIT = "hard_limit"
KIND_AUTO = "auto"


@dataclass(frozen=True)
class ParsedWindow:
    """Outcome of parsing one configured window value."""

    value: int | None
    valid: bool
    raw: Any = None
    error: str | None = None
    is_auto: bool = False


_TOKEN_AMOUNT_RE = re.compile(r"^([0-9]+(?:\.[0-9]+)?)\s*([km]?)$", re.IGNORECASE)


def _parse_token_amount(raw: Any, *, bare_shorthand: bool = False) -> int | None:
    """Parse a token count.

    Accepts ints, integral floats, and strings with an optional ``k``/``m``
    suffix (``"500k"``, ``"1.5m"``). With ``bare_shorthand=True`` a bare
    number below 1000 is read as thousands, matching Claude Code's
    ``--autocompact 200`` (= 200k) shorthand.
    """
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float):
        return int(raw) if raw.is_integer() else None
    if not isinstance(raw, str):
        return None
    match = _TOKEN_AMOUNT_RE.fullmatch(raw.strip())
    if match is None:
        return None
    amount = float(match.group(1))
    suffix = match.group(2).lower()
    multiplier = 1_000.0 if suffix == "k" else 1_000_000.0 if suffix == "m" else 1.0
    if bare_shorthand and suffix == "" and amount < 1000:
        multiplier = 1_000.0
    tokens = amount * multiplier
    if not tokens.is_integer():
        return None
    return int(tokens)


def parse_autocompact_cli_value(value: Any) -> str | int:
    """Validate a ``--autocompact`` CLI value like Claude Code 2.1.353.

    ``"auto"`` is passed through; otherwise the size must be at least 100k
    (``200`` shorthand = 200k, ``500k`` / ``1.5m`` suffixes accepted). Values
    above the model window are clamped later by the resolver. Raises
    ``ValueError`` with Claude Code's wording for invalid input.
    """
    if value is None:
        return "auto"
    if isinstance(value, str) and value.strip().lower() == "auto":
        return "auto"
    tokens = _parse_token_amount(value, bare_shorthand=True)
    if tokens is None or tokens < MIN_CONFIGURED_WINDOW:
        raise ValueError(
            f"invalid auto-compact window {value!r}: it must be 'auto', or at "
            "least 100k (e.g. 500k, 200000, or 200 as shorthand)"
        )
    return tokens


def parse_configured_window(
    raw: Any,
    *,
    minimum: int = MIN_CONFIGURED_WINDOW,
    maximum: int = MAX_CONFIGURED_WINDOW,
) -> ParsedWindow:
    """Parse a user-track window value (``"auto"`` or a token count in range).

    Token shorthand (``200`` = 200k, ``500k``, ``1.5m``) is accepted; the
    result still has to fall inside ``[minimum, maximum]``.
    """
    if raw is None:
        return ParsedWindow(None, True, raw, None, is_auto=True)
    if isinstance(raw, str) and raw.strip().lower() == "auto":
        return ParsedWindow(None, True, raw, None, is_auto=True)
    if isinstance(raw, str) and not raw.strip():
        return ParsedWindow(None, True, raw, None, is_auto=True)
    value = _parse_token_amount(raw, bare_shorthand=True)
    if value is None or value <= 0:
        return ParsedWindow(
            None, False, raw, f"auto-compact window must be an integer or \"auto\": {raw!r}"
        )
    if value < minimum:
        return ParsedWindow(
            None,
            False,
            raw,
            f"auto-compact window {value} is below the minimum {minimum}",
        )
    if value > maximum:
        return ParsedWindow(
            None,
            False,
            raw,
            f"auto-compact window {value} exceeds the hard limit {maximum}",
        )
    return ParsedWindow(value, True, raw, None)


def validate_model_policy_window(value: Any) -> bool:
    """Internal model-policy check: integer in ``(200_000, 1_000_000]``."""
    if isinstance(value, bool) or not isinstance(value, int):
        return False
    return POLICY_MIN_WINDOW < value <= MAX_CONFIGURED_WINDOW


@dataclass(frozen=True)
class AutoCompactWindow:
    """Resolved window plus the derived trigger thresholds."""

    window: int
    effective_window: int
    threshold: int
    precompute_threshold: int
    warn_threshold: int
    block_threshold: int
    hard_limit: int
    configured: bool
    source: str
    kind: str
    max_output_tokens: int = 0
    summary_buffer: int = SUMMARY_BUFFER_TOKENS
    pct_override: float | None = None
    warnings: tuple[str, ...] = ()

    def state_for(self, tokens: int) -> str:
        if tokens >= self.block_threshold:
            return STATE_BLOCKED
        if tokens >= self.threshold:
            return STATE_COMPACT
        if tokens >= self.warn_threshold:
            return STATE_WARN
        return STATE_OK


def _build_window(
    window: int,
    *,
    configured: bool,
    source: str,
    kind: str,
    max_output_tokens: int,
    summary_buffer: int,
    pct_override: float | None,
    hard_limit: int | None = None,
    warnings: list[str] | None = None,
) -> AutoCompactWindow:
    reserve = min(max(int(max_output_tokens or 0), 0), MAX_OUTPUT_RESERVE)
    effective = max(1, window - reserve)
    threshold = max(1, effective - max(int(summary_buffer), 0))
    if pct_override is not None and 0 < float(pct_override) <= 100:
        threshold = max(1, min(int(window * float(pct_override) / 100.0), threshold))
    precompute = max(1, min(int(effective * (1.0 - PRECOMPUTE_FRACTION)), threshold))
    warn = max(0, threshold - WARN_MARGIN)
    hard = int(hard_limit) if hard_limit else window
    block = max(threshold, hard - BLOCK_MARGIN)
    return AutoCompactWindow(
        window=window,
        effective_window=effective,
        threshold=threshold,
        precompute_threshold=precompute,
        warn_threshold=warn,
        block_threshold=block,
        hard_limit=hard,
        configured=configured,
        source=source,
        kind=kind,
        max_output_tokens=reserve,
        summary_buffer=int(summary_buffer),
        pct_override=pct_override,
        warnings=tuple(warnings or ()),
    )


#: Models Claude Code 2.1.353 tunes to the named "400K auto-compact window"
#: even though their context window is 1M (changelog 2.1.349; observed live
#: via `-p /context` with `--model claude-sonnet-5-5`).
_TUNED_400K_MODEL_RE = re.compile(
    r"(?:sonnet|haiku)[-_. ]?5[-_. ]?5(?![0-9])", re.IGNORECASE
)


def tuned_policy_window(model_id: str | None) -> int | None:
    """Return the tuned policy window for a model id, or None when untuned."""
    if not model_id:
        return None
    text = str(model_id).strip().lower().replace("[1m]", "").replace("_", "-")
    if _TUNED_400K_MODEL_RE.search(text):
        return POLICY_DEFAULT_WINDOW_1M
    return None


def model_default_window(
    model_window_tokens: int, model_id: str | None = None
) -> int:
    """Default compaction window for a model.

    Live Claude Code 2.1.353 uses the 400K tuned policy only for specific
    Anthropic 1M models (Sonnet 5.5 / Haiku 5.5); every other model — including
    third-party 1M models such as deepseek-flash and unrecognised model ids —
    compacts at its own context window (deepseek-flash -> 1M, 200K models ->
    200K).
    """
    model_window = int(model_window_tokens or 0)
    if model_window <= 0:
        raise ValueError("model_window_tokens must be positive")
    tuned = tuned_policy_window(model_id)
    if tuned is not None and tuned <= model_window:
        return tuned
    return model_window


def resolve_auto_compact_window(
    model_window_tokens: int,
    *,
    configured: Any = None,
    subagent_window: Any = None,
    env: Mapping[str, str] | None = None,
    max_output_tokens: int = 4096,
    summary_buffer: int = SUMMARY_BUFFER_TOKENS,
    pct_override: float | None = None,
    model_id: str | None = None,
    server_window: Any = None,
    cli_window: Any = None,
    warnings: list[str] | None = None,
) -> AutoCompactWindow:
    """Resolve the active auto-compaction window.

    Priority: CLI ``--autocompact`` -> env ``CLAUDE_CODE_AUTO_COMPACT_WINDOW``
    -> subagent frontmatter ``autoCompactWindow`` -> settings
    ``autoCompactWindow`` -> server-managed -> model default. ``"auto"`` (or an
    invalid value, recorded in ``warnings``) defers to the next source.

    Source semantics mirror live Claude Code 2.1.353: CLI and env clamp
    positive values into ``[100_000, model_window]`` (env also accepts
    ``k``/``m`` shorthand and ignores non-positive input); settings/subagent/
    server keep the strict ``[100_000, 1_000_000]`` validation track.
    """
    model_window = int(model_window_tokens or 0)
    if model_window <= 0:
        raise ValueError("model_window_tokens must be positive")
    warn_list = list(warnings or [])
    sources: list[tuple[str, Any]] = []
    if cli_window is not None:
        sources.append((SOURCE_CLI, cli_window))
    if env is not None:
        env_raw = env.get(ENV_AUTO_COMPACT_WINDOW)
        if env_raw is not None and str(env_raw).strip() != "":
            sources.append((SOURCE_ENV, env_raw))
    if subagent_window is not None:
        sources.append((SOURCE_SUBAGENT, subagent_window))
    if configured is not None:
        sources.append((SOURCE_SETTINGS, configured))
    if server_window is not None:
        sources.append((SOURCE_SERVER, server_window))

    def _clamped_window(raw: Any, *, source: str) -> int | None:
        tokens = _parse_token_amount(raw, bare_shorthand=True)
        if tokens is None or tokens <= 0:
            return None
        low = MIN_CONFIGURED_WINDOW
        high = max(low, min(model_window, MAX_CONFIGURED_WINDOW))
        if tokens < low:
            warn_list.append(
                f"{source}: auto-compact window {raw!r} below {low}; clamped to {low}"
            )
        elif tokens > high:
            warn_list.append(
                f"{source}: auto-compact window {raw!r} above {high}; clamped to {high}"
            )
        return max(low, min(tokens, high))

    for source, raw in sources:
        if isinstance(raw, str) and raw.strip().lower() == "auto":
            continue  # "auto" defers to the next source, then the model default
        if source == SOURCE_CLI or source == SOURCE_ENV:
            if source == SOURCE_ENV:
                tokens = _parse_token_amount(raw, bare_shorthand=False)
                if tokens is None or tokens <= 0:
                    warn_list.append(
                        f"{source}: auto-compact window {raw!r} is unusable; ignored"
                    )
                    continue
                value = _clamped_window(tokens, source=source)
            else:
                value = _clamped_window(raw, source=source)
            if value is None:
                warn_list.append(
                    f"{source}: auto-compact window {raw!r} is unusable; ignored"
                )
                continue
            return _build_window(
                int(value),
                configured=True,
                source=source,
                kind=KIND_COMPACTION_WINDOW,
                max_output_tokens=max_output_tokens,
                summary_buffer=summary_buffer,
                pct_override=pct_override,
                hard_limit=model_window,
                warnings=warn_list,
            )
        parsed = parse_configured_window(raw)
        if parsed.is_auto:
            continue
        if not parsed.valid or parsed.value is None:
            warn_list.append(f"{source}: {parsed.error}")
            continue
        return _build_window(
            min(parsed.value, model_window) if model_window else parsed.value,
            configured=True,
            source=source,
            kind=KIND_COMPACTION_WINDOW,
            max_output_tokens=max_output_tokens,
            summary_buffer=summary_buffer,
            pct_override=pct_override,
            hard_limit=model_window,
            warnings=warn_list,
        )

    default_window = model_default_window(model_window, model_id=model_id)
    if default_window < POLICY_MIN_WINDOW:
        warn_list.append(
            f"model window {model_window} is below the policy floor "
            f"{POLICY_MIN_WINDOW}; using it as-is"
        )
    return _build_window(
        default_window,
        configured=False,
        source=SOURCE_MODEL,
        kind=KIND_COMPACTION_WINDOW,
        max_output_tokens=max_output_tokens,
        summary_buffer=summary_buffer,
        pct_override=pct_override,
        hard_limit=model_window,
        warnings=warn_list,
    )


@dataclass(frozen=True)
class WindowRaise:
    """Window step-up after compaction when the baseline is still near half."""

    from_window: int
    to_window: int


@dataclass
class AutoCompactState:
    """Per-session state: last token reading, window raise, refill thrash."""

    trigger_scale: int
    turn_index: int = 0
    last_tokens: int = 0
    last_state: str = STATE_OK
    thrash_stopped: bool = False
    thrash_reason: str | None = None
    prefix_overflow: bool = False
    refill_turns: deque[int] = field(default_factory=deque)
    raised_from: int | None = None
    raised_to: int | None = None

    def begin_turn(self) -> int:
        self.turn_index += 1
        return self.turn_index

    def observe_tokens(self, tokens: int) -> str:
        self.last_tokens = int(tokens)
        return self.thrash_reason or STATE_OK

    def note_threshold_state(self, tokens: int, window: AutoCompactWindow) -> str:
        self.last_tokens = int(tokens)
        self.last_state = window.state_for(int(tokens))
        if self.last_state in (STATE_OK, STATE_WARN):
            self.prefix_overflow = False
        return self.last_state

    def should_raise_window(self, tokens_after: int, window: AutoCompactWindow) -> bool:
        return int(tokens_after) > window.threshold // 2

    def next_window(
        self,
        window: AutoCompactWindow,
        *,
        model_window_tokens: int | None = None,
        max_allowed_window: int = MAX_CONFIGURED_WINDOW,
        model_id: str | None = None,
    ) -> int | None:
        """Next rung above ``window.window`` within the model's limit."""
        ceiling = max_allowed_window
        if model_window_tokens is not None:
            ceiling = min(ceiling, int(model_window_tokens))
        for rung in WINDOW_RUNGS:
            if rung > window.window and rung <= ceiling:
                return rung
        if window.window < ceiling and window.window != model_default_window(
            ceiling, model_id=model_id
        ):
            return ceiling
        return None

    def note_refill(self, tokens_after: int) -> bool:
        """Record a post-compaction refill; True when thrash stop trips."""
        self.refill_turns.append(self.turn_index)
        floor = self.turn_index - (THRASH_TURN_WINDOW - 1)
        while self.refill_turns and self.refill_turns[0] < floor:
            self.refill_turns.popleft()
        if len(self.refill_turns) >= THRASH_REFILL_LIMIT:
            self.thrash_stopped = True
            self.thrash_reason = THRASH_CODE
            return True
        return False

    def note_prefix_overflow(self, tokens_after: int, window: AutoCompactWindow) -> bool:
        """True when the post-compaction baseline is still at/over threshold."""
        if int(tokens_after) >= window.threshold:
            self.prefix_overflow = True
            return True
        return False

    def should_auto_compact(self, tokens: int, window: AutoCompactWindow) -> bool:
        if self.thrash_stopped or self.prefix_overflow:
            return False
        return int(tokens) >= window.threshold

    def reset_thrash(self) -> None:
        self.refill_turns.clear()
        self.thrash_stopped = False
        self.thrash_reason = None


class AutoCompactWindowManager:
    """Owns the active window across provider switches, logins and hot updates."""

    def __init__(
        self,
        model_window_tokens: int,
        *,
        configured: Any = None,
        env: Mapping[str, str] | None = None,
        max_output_tokens: int = 4096,
        summary_buffer: int = SUMMARY_BUFFER_TOKENS,
        pct_override: float | None = None,
        model_id: str | None = None,
    ) -> None:
        self.model_window_tokens = int(model_window_tokens)
        self.configured = configured
        self.env = dict(env) if env is not None else None
        self.max_output_tokens = max_output_tokens
        self.summary_buffer = summary_buffer
        self.pct_override = pct_override
        self.model_id = model_id
        self.server_window: Any = None
        self._active: AutoCompactWindow | None = None

    @property
    def active(self) -> AutoCompactWindow | None:
        return self._active

    def resolve(
        self,
        *,
        provider: str | None = None,
        model: str | None = None,
        server_window: Any = None,
        use_server_value: bool = False,
    ) -> AutoCompactWindow:
        """Resolve and cache the active window.

        ``provider`` / ``model`` are accepted for call-site symmetry but never
        change a configured window: the ``/login`` reset bug came from
        re-deriving the window from auth state.
        """
        if server_window is not None:
            self.server_window = server_window
        # Hot update: remember the last server-managed value even when the
        # caller does not pass it again; cold start has None and falls through.
        resolved = resolve_auto_compact_window(
            self.model_window_tokens,
            configured=self.configured,
            env=self.env,
            max_output_tokens=self.max_output_tokens,
            summary_buffer=self.summary_buffer,
            pct_override=self.pct_override,
            model_id=model or self.model_id,
            server_window=self.server_window,
        )
        self._active = resolved
        return resolved

    def on_provider_switch(
        self, provider: str, *, model: str | None = None
    ) -> AutoCompactWindow:
        previous = self._active
        resolved = self.resolve(provider=provider, model=model)
        if previous is not None and previous.configured and not resolved.configured:
            # Never downgrade an explicitly configured window to the model
            # default because of an auth/provider event.
            self._active = previous
            return previous
        return resolved

    def on_login(self, *, provider: str | None = None) -> AutoCompactWindow:
        return self.on_provider_switch(provider or "", model=None)

    def apply_server_window(self, raw: Any) -> AutoCompactWindow:
        """Apply a server-managed ``autoCompactWindow`` change hot."""
        return self.resolve(server_window=raw)

    def clear_server_window(self) -> AutoCompactWindow:
        self.server_window = None
        return self.resolve(use_server_value=True)

    def reset(self) -> None:
        self._active = None
        self.server_window = None


def resize_auto_compact_window(
    window: AutoCompactWindow,
    new_window: int,
) -> AutoCompactWindow:
    """Rebuild thresholds for a raised window, keeping the base parameters."""
    target = int(new_window)
    if target <= 0:
        raise ValueError("new_window must be positive")
    return _build_window(
        target,
        configured=True,
        source=window.source,
        kind=KIND_COMPACTION_WINDOW,
        max_output_tokens=window.max_output_tokens,
        summary_buffer=window.summary_buffer,
        pct_override=window.pct_override,
        hard_limit=max(window.hard_limit, target),
        warnings=list(window.warnings),
    )


def maybe_raise_window(
    state: AutoCompactState,
    window: AutoCompactWindow,
    tokens_after: int,
    *,
    previous_window: AutoCompactWindow | None = None,
    model_window_tokens: int | None = None,
    raise_fn: Any | None = None,
    model_id: str | None = None,
) -> WindowRaise | None:
    """Step the window up when post-compaction baseline > half the trigger.

    ``raise_fn(window) -> AutoCompactWindow`` lets a caller rebuild thresholds
    for the new window; without it the raise is only reported.
    """
    if not state.should_raise_window(tokens_after, window):
        return None
    next_tokens = state.next_window(
        window, model_window_tokens=model_window_tokens, model_id=model_id
    )
    if next_tokens is None or next_tokens <= window.window:
        return None
    state.raised_from = window.window
    state.raised_to = next_tokens
    if raise_fn is not None:
        new_window = raise_fn(window, next_tokens)
        if new_window is not None:
            state.trigger_scale = new_window.threshold
    return WindowRaise(from_window=window.window, to_window=next_tokens)


__all__ = [
    "AutoCompactState",
    "AutoCompactWindow",
    "AutoCompactWindowManager",
    "ENV_AUTO_COMPACT_WINDOW",
    "MAX_CONFIGURED_WINDOW",
    "MIN_CONFIGURED_WINDOW",
    "ParsedWindow",
    "POLICY_DEFAULT_WINDOW_1M",
    "PREFIX_OVERFLOW_CODE",
    "POLICY_MIN_WINDOW",
    "SOURCE_CLI",
    "STATE_BLOCKED",
    "STATE_COMPACT",
    "STATE_OK",
    "STATE_WARN",
    "THRASH_CODE",
    "THRASH_REFILL_LIMIT",
    "THRASH_TURN_WINDOW",
    "WindowRaise",
    "maybe_raise_window",
    "model_default_window",
    "parse_autocompact_cli_value",
    "parse_configured_window",
    "resolve_auto_compact_window",
    "resize_auto_compact_window",
    "tuned_policy_window",
    "validate_model_policy_window",
]
