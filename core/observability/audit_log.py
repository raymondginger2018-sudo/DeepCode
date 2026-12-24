"""JSONL policy-decision audit log (ported from CodeMender's ``AuditLogger``).

Every permission decision — allow, block, or ask — is appended as one JSON
object per line to ``audit.jsonl``.  This is the machine-readable trail that
answers "why was this write blocked at 14:02?" without grepping model output.

Schema (one object per line)::

    {
      "timestamp": "2026-12-19T06:12:00.123456+00:00",   # UTC, RFC3339
      "event": "WRITE SCOPE VIOLATION: ...",            # human-readable line
      "policy_decision": "blocked" | "allowed" | "no_policy",
      "session_id": "...",                              # when known
      ...any extra fields supplied by the caller...
    }

Semantics carried over from CodeMender:

* ``policy_decision`` is one of ``allowed`` / ``blocked`` / ``no_policy``
  (``no_policy`` = the engine had no explicit rule and deferred to the user
  or the mode's default — an "ask").
* Logging is **best-effort**: an open/write failure logs a warning once and
  never breaks the permission decision it was recording.  An audit sink must
  not turn into a denial-of-service.
* ``timestamp`` is UTC in RFC3339 form, matching the observability records.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

__all__ = [
    "POLICY_ALLOWED",
    "POLICY_BLOCKED",
    "POLICY_DECISIONS",
    "POLICY_NO_POLICY",
    "AuditLogger",
    "read_audit_log",
    "utc_now_rfc3339",
]

_log = logging.getLogger(__name__)

POLICY_ALLOWED = "allowed"
POLICY_BLOCKED = "blocked"
POLICY_NO_POLICY = "no_policy"
POLICY_DECISIONS: frozenset[str] = frozenset(
    {POLICY_ALLOWED, POLICY_BLOCKED, POLICY_NO_POLICY}
)


def utc_now_rfc3339() -> str:
    """UTC now as an RFC3339 timestamp (``datetime.isoformat`` with offset)."""

    return datetime.now(UTC).isoformat()


class AuditLogger:
    """Append-only JSONL writer for policy decisions.

    One instance is shared per session; writes are serialised by a lock and
    every record is flushed so a crash cannot lose the last decision.
    """

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        session_id: str | None = None,
        max_field_chars: int = 2000,
    ) -> None:
        self.path = Path(path)
        self.session_id = session_id
        self.max_field_chars = int(max_field_chars)
        self._lock = threading.Lock()
        self._warned = False
        self.last_error: str | None = None

    @classmethod
    def for_session(cls, session_dir: str | os.PathLike[str]) -> AuditLogger:
        """Conventional location: ``<session_dir>/audit.jsonl``."""

        return cls(Path(session_dir) / "audit.jsonl")

    # -- writing --------------------------------------------------------------

    def _truncate(self, value: Any) -> Any:
        if isinstance(value, str) and len(value) > self.max_field_chars:
            return value[: self.max_field_chars] + "…[truncated]"
        if isinstance(value, (int, float, bool)) or value is None:
            return value
        if isinstance(value, (list, tuple)):
            return [self._truncate(item) for item in value][:50]
        text = str(value)
        if len(text) > self.max_field_chars:
            return text[: self.max_field_chars] + "…[truncated]"
        return text

    def log(
        self,
        event: str,
        *,
        policy_decision: str = POLICY_NO_POLICY,
        **fields: Any,
    ) -> dict[str, Any] | None:
        """Append one record; returns it, or ``None`` if the write failed."""

        decision = str(policy_decision or POLICY_NO_POLICY)
        if decision not in POLICY_DECISIONS:
            decision = POLICY_NO_POLICY
        record: dict[str, Any] = {
            "timestamp": utc_now_rfc3339(),
            "event": self._truncate(str(event or "")),
            "policy_decision": decision,
        }
        if self.session_id:
            record["session_id"] = self.session_id
        for key, value in fields.items():
            if key in record:
                continue
            record[key] = self._truncate(value)
        try:
            line = json.dumps(record, ensure_ascii=False, default=str)
        except (TypeError, ValueError) as exc:
            record = {
                "timestamp": record["timestamp"],
                "event": record["event"],
                "policy_decision": decision,
                "serialization_error": str(exc),
            }
            line = json.dumps(record, ensure_ascii=False, default=str)
        with self._lock:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with open(self.path, "a", encoding="utf-8", newline="\n") as handle:
                    handle.write(line + "\n")
                    handle.flush()
                self.last_error = None
                return record
            except OSError as exc:
                # Best-effort: warn once, never propagate into the decision path.
                self.last_error = str(exc)
                if not self._warned:
                    self._warned = True
                    _log.warning(
                        "audit log write failed (%s): %s — further failures silenced",
                        self.path,
                        exc,
                    )
                return None


def read_audit_log(path: str | os.PathLike[str]) -> list[dict[str, Any]]:
    """Read a JSONL audit log, skipping blank or malformed lines."""

    target = Path(path)
    if not target.is_file():
        return []
    records: list[dict[str, Any]] = []
    try:
        with open(target, "r", encoding="utf-8", errors="replace") as handle:
            for raw in handle:
                line = raw.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(item, dict):
                    records.append(item)
    except OSError:
        return records
    return records
