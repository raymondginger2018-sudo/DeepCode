"""Configuration loader for the Feishu approval bridge.

All secrets come from environment variables (or a .env file) so nothing
sensitive is ever committed.  Placeholders of the form ``${ENV_VAR}`` are
resolved from the environment.

Environment variables
---------------------
``FEISHU_APP_ID``            Feishu self-built app ID.
``FEISHU_APP_SECRET``        Feishu self-built app secret.
``FEISHU_OPEN_IDS``          Comma-separated ``open_id`` allowlist (the only
                             users whose card clicks count as a decision).
``FEISHU_APPROVER_TIMEOUT``  Seconds before an unanswered prompt is auto-resolved
                             (default ``600``; ``0`` disables the timeout).
``FEISHU_APPROVER_TIMEOUT_ACTION``
                             What "auto-resolve" means: ``deny`` (fail-closed,
                             the safe default), ``approve_once``, or
                             ``approve_session`` (let the run continue and stop
                             re-asking for the same tool in this session).
``FEISHU_CHAT_IDS``          Optional comma-separated ``chat_id`` targets to
                             push prompt cards to.  Leave empty to DM each
                             allowlisted user instead.
``DEEPCODE_DATABASE``        Optional path to the DeepCode SQLite database; the
                             bridge auto-discovers the app_server from it.
``FEISHU_REMOTE_WORKSPACE``  Optional workspace path for phone-issued tasks
                             (remote control).  Defaults to the bridge's cwd.
``FEISHU_APPROVER_STATE``    Optional path to the session-persistence JSON
                             (``{projectId, threadId}``).  Defaults to
                             ``~/feishu-approver-state.json``.
``FEISHU_PROACTIVE_MODE``    Accept mode for AI-judged proactive paths — the
                             semantic Slow Path gate on free-text prompts
                             (P0-1, borrowed from DeepSeek Super-agent's
                             off/observe/auto): ``off`` (default, gate never
                             runs; behavior identical to pre-gate), ``observe``
                             (gate evaluates and logs would-accept/would-skip
                             but every prompt still starts a turn — shadow
                             mode), ``auto`` (a skip verdict suppresses the
                             turn; log only, no chat reply).
``FEISHU_GATE_MODEL``       Model for the Slow Path gate / watchdog verdicts
                             (default ``deepseek-v4-flash`` — cheap tier).
``FEISHU_PROGRESS_WATCHDOG``  ``1``/``true`` enables the post-turn progress
                             verdict (P1-3, default off): long turns get a
                             lightweight "substantive progress" judgment
                             written to the log. Log-only, never blocks.
``FEISHU_WATCHDOG_MIN_SECONDS``
                             Turn wall-time threshold for a watchdog verdict
                             (default ``120``).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _split_ids(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return ()
    return tuple(
        part.strip() for part in raw.replace("\n", ",").split(",") if part.strip()
    )


def _coerce_timeout(raw: str | None) -> int:
    if raw is None or raw.strip() == "":
        return 600
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(
            f"FEISHU_APPROVER_TIMEOUT must be an integer, got {raw!r}"
        ) from exc
    if value < 0:
        raise ValueError("FEISHU_APPROVER_TIMEOUT must be >= 0")
    return value


# Accepted FEISHU_APPROVER_TIMEOUT_ACTION values -> canonical names.
_TIMEOUT_ACTIONS: dict[str, str] = {
    "deny": "deny",
    "approve_once": "approve_once",
    "approve_session": "approve_session",
}


def _coerce_timeout_action(raw: str | None) -> str:
    if raw is None or raw.strip() == "":
        return "deny"
    value = raw.strip().lower()
    if value not in _TIMEOUT_ACTIONS:
        raise ValueError(
            "FEISHU_APPROVER_TIMEOUT_ACTION must be one of "
            f"{sorted(_TIMEOUT_ACTIONS)}, got {raw!r}"
        )
    return _TIMEOUT_ACTIONS[value]


# Accepted FEISHU_PROACTIVE_MODE values -> canonical names.  ``off`` keeps the
# pre-gate behavior byte-identical; ``observe`` is the Super-agent shadow mode
# (evaluate + would-accept log, zero behavioral effect); ``auto`` lets the
# gate's skip verdict suppress the turn.
_PROACTIVE_MODES: dict[str, str] = {
    "off": "off",
    "observe": "observe",
    "auto": "auto",
}


def _coerce_proactive_mode(raw: str | None) -> str:
    if raw is None or raw.strip() == "":
        return "off"
    value = raw.strip().lower()
    if value not in _PROACTIVE_MODES:
        raise ValueError(
            "FEISHU_PROACTIVE_MODE must be one of "
            f"{sorted(_PROACTIVE_MODES)}, got {raw!r}"
        )
    return _PROACTIVE_MODES[value]


def _coerce_bool(raw: str | None, *, default: bool = False) -> bool:
    if raw is None or raw.strip() == "":
        return default
    value = raw.strip().lower()
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"expected a boolean flag (1/true/yes or 0/false/no), got {raw!r}")


def _coerce_watchdog_seconds(raw: str | None) -> int:
    if raw is None or raw.strip() == "":
        return 120
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(
            f"FEISHU_WATCHDOG_MIN_SECONDS must be an integer, got {raw!r}"
        ) from exc
    if value < 0:
        raise ValueError("FEISHU_WATCHDOG_MIN_SECONDS must be >= 0")
    return value


@dataclass(frozen=True)
class BridgeSettings:
    """Validated configuration for the Feishu approval bridge."""

    app_id: str
    app_secret: str
    open_ids: tuple[str, ...] = field(default_factory=tuple)
    timeout_seconds: int = 600
    timeout_action: str = "deny"
    chat_ids: tuple[str, ...] = field(default_factory=tuple)
    database_path: str | None = None
    remote_workspace: str | None = None
    state_file: str | None = None
    # P0-1: accept mode for the AI-judged Slow Path gate (see _PROACTIVE_MODES).
    proactive_mode: str = "off"
    # Cheap-tier model for the Slow Path gate / progress-watchdog verdicts.
    gate_model: str = "deepseek-v4-flash"
    # P1-3: post-turn "substantive progress" verdict (log-only, default off).
    progress_watchdog: bool = False
    watchdog_min_seconds: int = 120

    def validate(self) -> None:
        """Raise ``ValueError`` when required settings are missing or empty."""
        if not self.app_id:
            raise ValueError("FEISHU_APP_ID is required")
        if not self.app_secret:
            raise ValueError("FEISHU_APP_SECRET is required")
        if not self.open_ids:
            raise ValueError(
                "FEISHU_OPEN_IDS is required (comma-separated open_id allowlist); "
                "without it no card click can produce a decision"
            )
        if self.timeout_action not in _TIMEOUT_ACTIONS.values():
            raise ValueError(
                "FEISHU_APPROVER_TIMEOUT_ACTION must be one of "
                f"{sorted(_TIMEOUT_ACTIONS.values())}, got {self.timeout_action!r}"
            )
        if self.proactive_mode not in _PROACTIVE_MODES.values():
            raise ValueError(
                "FEISHU_PROACTIVE_MODE must be one of "
                f"{sorted(_PROACTIVE_MODES.values())}, got {self.proactive_mode!r}"
            )
        if self.watchdog_min_seconds < 0:
            raise ValueError(
                "FEISHU_WATCHDOG_MIN_SECONDS must be >= 0, "
                f"got {self.watchdog_min_seconds}"
            )


def load_settings(environ: dict[str, str] | None = None) -> BridgeSettings:
    """Build :class:`BridgeSettings` from the environment.

    ``environ`` defaults to ``os.environ``; inject a dict in tests.
    """
    env = os.environ if environ is None else environ
    settings = BridgeSettings(
        app_id=env.get("FEISHU_APP_ID", "").strip(),
        app_secret=env.get("FEISHU_APP_SECRET", "").strip(),
        open_ids=_split_ids(env.get("FEISHU_OPEN_IDS")),
        timeout_seconds=_coerce_timeout(env.get("FEISHU_APPROVER_TIMEOUT")),
        timeout_action=_coerce_timeout_action(
            env.get("FEISHU_APPROVER_TIMEOUT_ACTION")
        ),
        chat_ids=_split_ids(env.get("FEISHU_CHAT_IDS")),
        database_path=env.get("DEEPCODE_DATABASE") or None,
        remote_workspace=env.get("FEISHU_REMOTE_WORKSPACE") or None,
        state_file=env.get("FEISHU_APPROVER_STATE")
        or str(Path.home() / "feishu-approver-state.json"),
        proactive_mode=_coerce_proactive_mode(env.get("FEISHU_PROACTIVE_MODE")),
        gate_model=env.get("FEISHU_GATE_MODEL") or "deepseek-v4-flash",
        progress_watchdog=_coerce_bool(env.get("FEISHU_PROGRESS_WATCHDOG")),
        watchdog_min_seconds=_coerce_watchdog_seconds(
            env.get("FEISHU_WATCHDOG_MIN_SECONDS")
        ),
    )
    settings.validate()
    return settings
