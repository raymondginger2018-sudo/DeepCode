"""Idle-compaction settings, state machine and decision controller.

Calibrated against Claude Code 2.1.353 (see
``tools/claude_2353_analysis/CALIBRATED_REPORT_2_1_353.md`` §1.2 / §2.4):

* switches: ``autoCompactEnabled``, ``idleCompaction``,
  ``precomputeCompactionEnabled``, plus ``CLAUDE_CODE_IDLE_COMPACT_MIN_TOKENS``
  as the floor below which idle compaction never runs.
* idle threshold default **75 minutes** (code-confirmed), max 5000, fallback
  200 when the configured value is unusable.
* token threshold default 100,000 (``CLAUDE_CODE_IDLE_TOKEN_THRESHOLD``).
* ``idleCompaction=false`` also suppresses the cache-expiry automatic summary
  swap — the two paths were independently gated before 2.1.349 (#108089).
* state fields: ``precompute_source_key``, ``precomputed_at_uuid``,
  ``precomputed_failure_cause``, ``messages_since_precompute``,
  ``precompute_rehydrated``, ``installed_on_cache_expiry``,
  ``load_saved_summary``, ``skip_due_compaction``, ``breaker_skipped``,
  ``failure_breaker_open``.
* four user-facing reasons: idle early compaction, cache-expiry swap, away
  summary, resume summary.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

ENV_IDLE_COMPACT_MIN_TOKENS = "CLAUDE_CODE_IDLE_COMPACT_MIN_TOKENS"
ENV_IDLE_THRESHOLD_MINUTES = "CLAUDE_CODE_IDLE_THRESHOLD_MINUTES"
ENV_IDLE_TOKEN_THRESHOLD = "CLAUDE_CODE_IDLE_TOKEN_THRESHOLD"

DEFAULT_IDLE_MINUTES = 75
MAX_IDLE_MINUTES = 5000
FALLBACK_IDLE_MINUTES = 200
DEFAULT_IDLE_TOKEN_THRESHOLD = 100_000
#: The binary left this default unresolved; 20,000 keeps a short idle turn
#: from buying a summarization call while still allowing smaller sessions.
DEFAULT_IDLE_COMPACT_MIN_TOKENS = 20_000
DEFAULT_PROMPT_CACHE_TTL_SECONDS = 3600
DEFAULT_FAILURE_BREAKER_THRESHOLD = 3

REASON_IDLE = "Compacted while idle, before the prompt cache expired"
REASON_CACHE_EXPIRY = "Compacted because the prompt cache expired, using a summary written earlier"
REASON_AWAY_SUMMARY = "Compacted using a summary written while you were away"
REASON_RESUME_SUMMARY = "Resumed from a summary to save usage"

ACTION_NONE = "none"
ACTION_SWAP_CACHED_SUMMARY = "swap_cached_summary"
ACTION_COMPACT_IDLE = "compact_idle"

USER_FACING_REASONS = (
    REASON_IDLE,
    REASON_CACHE_EXPIRY,
    REASON_AWAY_SUMMARY,
    REASON_RESUME_SUMMARY,
)


def _truthy(value: Any, default: bool = True) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if not text:
        return default
    if text in {"0", "false", "off", "no"}:
        return False
    if text in {"1", "true", "on", "yes"}:
        return True
    return default


def _int_or_none(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float) and raw.is_integer():
        return int(raw)
    if isinstance(raw, str) and raw.strip().lstrip("+-").isdigit():
        return int(raw.strip())
    return None


def resolve_idle_minutes(raw: Any = None, *, env: Mapping[str, str] | None = None) -> int:
    """Resolve the idle threshold: default 75, max 5000, fallback 200."""
    candidate: Any = raw
    if env is not None and env.get(ENV_IDLE_THRESHOLD_MINUTES) not in (None, ""):
        candidate = env[ENV_IDLE_THRESHOLD_MINUTES]
    if candidate is None or (isinstance(candidate, str) and not candidate.strip()):
        return DEFAULT_IDLE_MINUTES
    value = _int_or_none(candidate)
    if value is None or value <= 0:
        return FALLBACK_IDLE_MINUTES
    return min(value, MAX_IDLE_MINUTES)


def resolve_token_threshold(raw: Any = None, *, env: Mapping[str, str] | None = None) -> int:
    candidate: Any = raw
    if env is not None and env.get(ENV_IDLE_TOKEN_THRESHOLD) not in (None, ""):
        candidate = env[ENV_IDLE_TOKEN_THRESHOLD]
    value = _int_or_none(candidate)
    if value is None or value < 0:
        return DEFAULT_IDLE_TOKEN_THRESHOLD
    return value


def resolve_min_tokens(raw: Any = None, *, env: Mapping[str, str] | None = None) -> int:
    candidate: Any = raw
    if env is not None and env.get(ENV_IDLE_COMPACT_MIN_TOKENS) not in (None, ""):
        candidate = env[ENV_IDLE_COMPACT_MIN_TOKENS]
    value = _int_or_none(candidate)
    if value is None or value < 0:
        return DEFAULT_IDLE_COMPACT_MIN_TOKENS
    return value


@dataclass(frozen=True)
class IdleCompactionSettings:
    auto_compact_enabled: bool = True
    idle_compaction: bool = True
    precompute_compaction_enabled: bool = True
    idle_minutes: int = DEFAULT_IDLE_MINUTES
    idle_token_threshold: int = DEFAULT_IDLE_TOKEN_THRESHOLD
    min_tokens: int = DEFAULT_IDLE_COMPACT_MIN_TOKENS
    prompt_cache_ttl_seconds: int = DEFAULT_PROMPT_CACHE_TTL_SECONDS
    failure_breaker_threshold: int = DEFAULT_FAILURE_BREAKER_THRESHOLD

    @property
    def idle_seconds(self) -> int:
        return int(self.idle_minutes) * 60

    @classmethod
    def from_sources(
        cls,
        settings: Mapping[str, Any] | None = None,
        env: Mapping[str, str] | None = None,
        *,
        namespace: Any | None = None,
    ) -> "IdleCompactionSettings":
        """Merge a settings mapping (camelCase or snake) and env overrides.

        ``namespace`` may be an object carrying the same fields as attributes
        (e.g. ``AgentDefaults``); explicit ``settings`` keys win over it.
        """

        def pick(*names: str) -> Any:
            for name in names:
                if settings and name in settings:
                    return settings[name]
            if namespace is not None:
                for name in names:
                    if hasattr(namespace, name):
                        return getattr(namespace, name)
            return None

        return cls(
            auto_compact_enabled=_truthy(
                pick("autoCompactEnabled", "auto_compact_enabled"), True
            ),
            idle_compaction=_truthy(pick("idleCompaction", "idle_compaction"), True),
            precompute_compaction_enabled=_truthy(
                pick("precomputeCompactionEnabled", "precompute_compaction_enabled"),
                True,
            ),
            idle_minutes=resolve_idle_minutes(
                pick("idleCompactionMinutes", "idle_compaction_minutes"), env=env
            ),
            idle_token_threshold=resolve_token_threshold(
                pick("idleTokenThreshold", "idle_token_threshold"), env=env
            ),
            min_tokens=resolve_min_tokens(
                pick("idleCompactionMinTokens", "idle_compaction_min_tokens"), env=env
            ),
        )


@dataclass
class IdleCompactionState:
    precompute_source_key: str | None = None
    precomputed_at_uuid: str | None = None
    precomputed_failure_cause: str | None = None
    messages_since_precompute: int = 0
    precompute_rehydrated: bool = False
    installed_on_cache_expiry: bool = False
    load_saved_summary: str | None = None
    skip_due_compaction: bool = False
    breaker_skipped: bool = False
    failure_breaker_open: bool = False
    consecutive_failures: int = 0
    resume_handled: bool = False
    away_handled: bool = False
    last_reason_text: str | None = None

    @property
    def has_precomputed(self) -> bool:
        if self.load_saved_summary:
            return True
        return bool(self.precomputed_at_uuid) and not self.precomputed_failure_cause


@dataclass(frozen=True)
class IdleCompactionDecision:
    action: str
    reason: str | None = None
    reason_text: str | None = None
    precompute_eligible: bool = False
    details: str | None = None

    @property
    def should_compact(self) -> bool:
        return self.action in (ACTION_SWAP_CACHED_SUMMARY, ACTION_COMPACT_IDLE)


class IdleCompactionController:
    """Per-session idle-compaction decision state machine."""

    def __init__(
        self,
        settings: IdleCompactionSettings | None = None,
        *,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self.settings = settings or IdleCompactionSettings.from_sources(env=env)
        self.state = IdleCompactionState()

    # -- precompute lifecycle ------------------------------------------------

    def should_precompute(self, tokens: int, precompute_threshold: int) -> bool:
        settings = self.settings
        if not (
            settings.auto_compact_enabled
            and settings.idle_compaction
            and settings.precompute_compaction_enabled
        ):
            return False
        if self.state.failure_breaker_open:
            self.state.breaker_skipped = True
            return False
        if int(tokens) < max(int(precompute_threshold), settings.min_tokens):
            return False
        return True

    def record_precompute_started(self, source_key: str) -> None:
        self.state.precompute_source_key = source_key

    def record_precompute_success(self, summary_uuid: str, *, summary: str | None = None) -> None:
        state = self.state
        state.precomputed_at_uuid = summary_uuid
        state.precomputed_failure_cause = None
        state.messages_since_precompute = 0
        state.consecutive_failures = 0
        state.failure_breaker_open = False
        state.breaker_skipped = False
        if summary is not None:
            state.load_saved_summary = summary

    def record_precompute_failure(self, cause: str) -> None:
        state = self.state
        state.precomputed_failure_cause = cause
        state.precomputed_at_uuid = None
        state.consecutive_failures += 1
        if state.consecutive_failures >= self.settings.failure_breaker_threshold:
            state.failure_breaker_open = True

    def note_message(self) -> None:
        self.state.messages_since_precompute += 1

    def rehydrate_saved_summary(self, summary: str) -> None:
        state = self.state
        state.load_saved_summary = summary
        state.precompute_rehydrated = True

    def clear_precomputed(self) -> None:
        state = self.state
        state.precomputed_at_uuid = None
        state.load_saved_summary = None
        state.precompute_source_key = None
        state.messages_since_precompute = 0

    def mark_idle_compaction_applied(self, reason_text: str | None = None) -> None:
        self.state.skip_due_compaction = True
        self.state.installed_on_cache_expiry = True
        # A landed compaction consumes any pending away signal for this
        # history; the flag re-arms once the user is active again.
        self.state.away_handled = True
        if reason_text == REASON_RESUME_SUMMARY:
            self.state.resume_handled = True
        self.state.last_reason_text = reason_text
        self.clear_precomputed()

    def consume_skip_due(self) -> bool:
        skipped = self.state.skip_due_compaction
        self.state.skip_due_compaction = False
        return skipped

    # -- decision ------------------------------------------------------------

    def decide(
        self,
        *,
        idle_seconds: float,
        tokens: int,
        has_precomputed_summary: bool | None = None,
        cache_expired: bool | None = None,
        resumed: bool = False,
        away: bool = False,
        precompute_threshold: int | None = None,
    ) -> IdleCompactionDecision:
        settings = self.settings
        state = self.state
        tokens = int(tokens)
        precompute_eligible = False
        if precompute_threshold is not None:
            precompute_eligible = self.should_precompute(tokens, precompute_threshold)
        elif (
            settings.precompute_compaction_enabled
            and settings.idle_compaction
            and settings.auto_compact_enabled
            and not state.failure_breaker_open
        ):
            precompute_eligible = tokens >= max(settings.idle_token_threshold, settings.min_tokens)

        if not settings.auto_compact_enabled or not settings.idle_compaction:
            # 2.1.349 #108089: idleCompaction=false must also suppress the
            # cache-expiry summary swap, not only idle-time compaction.
            return IdleCompactionDecision(
                ACTION_NONE,
                precompute_eligible=False,
                details="idle_compaction_disabled",
            )
        if state.failure_breaker_open:
            state.breaker_skipped = True
            return IdleCompactionDecision(
                ACTION_NONE,
                precompute_eligible=False,
                details="failure_breaker_open",
            )
        if tokens < max(settings.idle_token_threshold, settings.min_tokens):
            return IdleCompactionDecision(
                ACTION_NONE,
                precompute_eligible=precompute_eligible,
                details=f"below_token_threshold:{tokens}",
            )

        expired = (
            bool(cache_expired)
            if cache_expired is not None
            else float(idle_seconds) >= float(settings.prompt_cache_ttl_seconds)
        )
        has_saved = state.has_precomputed if has_precomputed_summary is None else has_precomputed_summary

        if resumed and not state.resume_handled:
            return IdleCompactionDecision(
                ACTION_SWAP_CACHED_SUMMARY if has_saved else ACTION_COMPACT_IDLE,
                reason="resume_summary",
                reason_text=REASON_RESUME_SUMMARY,
                precompute_eligible=precompute_eligible,
            )

        if state.away_handled and float(idle_seconds) < settings.idle_seconds:
            # The user is active again: a later absence may fire once more.
            state.away_handled = False
        if (
            away
            and not state.away_handled
            and float(idle_seconds) >= settings.idle_seconds
        ):
            return IdleCompactionDecision(
                ACTION_SWAP_CACHED_SUMMARY if has_saved else ACTION_COMPACT_IDLE,
                reason="away_summary",
                reason_text=REASON_AWAY_SUMMARY,
                precompute_eligible=precompute_eligible,
            )

        # 2.1.353: once the prompt cache has expired the next request rewrites
        # the whole prompt anyway, so a held summary is swapped in right away
        # — it does not wait for the 75-minute idle threshold.
        if expired and has_saved:
            state.installed_on_cache_expiry = True
            state.last_reason_text = REASON_CACHE_EXPIRY
            return IdleCompactionDecision(
                ACTION_SWAP_CACHED_SUMMARY,
                reason="cache_expiry",
                reason_text=REASON_CACHE_EXPIRY,
                precompute_eligible=precompute_eligible,
            )

        if float(idle_seconds) < settings.idle_seconds:
            return IdleCompactionDecision(
                ACTION_NONE,
                precompute_eligible=precompute_eligible,
                details="not_idle",
            )

        if has_saved:
            reason = "cache_expiry" if expired else "idle_before_cache_expiry"
            text = REASON_CACHE_EXPIRY if expired else REASON_IDLE
            if expired:
                state.installed_on_cache_expiry = True
            state.last_reason_text = text
            return IdleCompactionDecision(
                ACTION_SWAP_CACHED_SUMMARY,
                reason=reason,
                reason_text=text,
                precompute_eligible=precompute_eligible,
            )

        reason = "cache_expiry" if expired else "idle"
        text = REASON_CACHE_EXPIRY if expired else REASON_IDLE
        state.last_reason_text = text
        return IdleCompactionDecision(
            ACTION_COMPACT_IDLE,
            reason=reason,
            reason_text=text,
            precompute_eligible=precompute_eligible,
        )


__all__ = [
    "ACTION_COMPACT_IDLE",
    "ACTION_NONE",
    "ACTION_SWAP_CACHED_SUMMARY",
    "DEFAULT_IDLE_MINUTES",
    "DEFAULT_IDLE_TOKEN_THRESHOLD",
    "ENV_IDLE_COMPACT_MIN_TOKENS",
    "ENV_IDLE_THRESHOLD_MINUTES",
    "ENV_IDLE_TOKEN_THRESHOLD",
    "FALLBACK_IDLE_MINUTES",
    "IdleCompactionController",
    "IdleCompactionDecision",
    "IdleCompactionSettings",
    "IdleCompactionState",
    "MAX_IDLE_MINUTES",
    "REASON_AWAY_SUMMARY",
    "REASON_CACHE_EXPIRY",
    "REASON_IDLE",
    "REASON_RESUME_SUMMARY",
    "USER_FACING_REASONS",
    "resolve_idle_minutes",
    "resolve_min_tokens",
    "resolve_token_threshold",
]
