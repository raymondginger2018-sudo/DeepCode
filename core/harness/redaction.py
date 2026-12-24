"""Compatibility re-exports for outbound credential redaction."""

from core.redaction import (
    REDACT_ENV_VAR,
    RedactionHit,
    is_enabled,
    redact_messages,
    redact_text,
)

__all__ = [
    "REDACT_ENV_VAR",
    "RedactionHit",
    "is_enabled",
    "redact_messages",
    "redact_text",
]
