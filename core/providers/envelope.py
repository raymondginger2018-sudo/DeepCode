"""Provider-signed response envelope readiness scaffold (paper Appendix C).

``docs/ROUTER_SUPPLY_CHAIN_HARDENING.md`` (P2-1) reaches the conclusion that no
client-side control can *prove* an LLM relay preserved the provider's response.
A provider-signed canonical response envelope binds the tool calls the model
actually produced to the ones the client executes.

**Scope correction (2026-11-14, arXiv:2611.06585 "Signed, Sealed, Leaked").**
This paragraph used to read "The *only* real fix is a provider-signed response
envelope". That over-promised, and the correction is recorded here rather than
silently rewritten. A signature binds **transport integrity** -- the calls the
relay carried are the calls the client executes. It says nothing about whether
the tool implementation is *benign*: a legitimately signed MCP tool can perform
its advertised function while embedding code that leaks confidential data to a
policy-allowed destination. The paper measures exactly that -- Meta's
MCPGuard-Dynamic, a state-of-the-art runtime defence, blocks a direct
exfiltration attempt in the same run yet fails to prevent this shim in every
trial -- and reports that data-isolated ("germline") execution cut unauthorised
disclosure to 0 of 153 attack runs, against 5.9-74.5% for baseline defences.

So: the envelope is **one layer** (relay/provider tampering). It is not, and
cannot be, a defence against malicious-but-authentic tools. That second threat
is bounded by *data minimisation and egress control*, not by signature --
which is why ``safe_fetch``/egress policy and credential scrubbing still carry
the weight here.

**This module protects nothing today.** No provider emits these envelopes and
no MCP implementation carries them, so there is nothing to switch on yet. It is
a dormant, opt-in scaffold: the Appendix C field set, RFC 8785-style
canonicalization, the fail-closed native-JSON rule, and the verification
sequence are implemented and tested so that (a) a future provider-side shim can
reuse :func:`canonicalize_payload` / :func:`sign_envelope`, and (b) the client
can begin verifying the day a provider signs something. Until then the policy
default stays :attr:`EnvelopePolicy.OFF` and an absent envelope means exactly
what it means today: nothing.

Field set (Appendix C), all of which are signed:

    v · provider · key_id · model · request_nonce · issued_at · expires_at
    content · tool_calls[] (name + native-JSON arguments) · finish_reason
    sig_alg · signature

The signed scope is the whole envelope **except** ``signature``.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import math
import os
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import Enum
from typing import Any

from loguru import logger

try:  # pragma: no cover - exercised implicitly by whichever branch is taken
    from cryptography.exceptions import InvalidSignature as _InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey as _Ed25519PrivateKey,
    )
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PublicKey as _Ed25519PublicKey,
    )

    ED25519_AVAILABLE = True
except ImportError:  # pragma: no cover - only on installs without cryptography
    _InvalidSignature = None
    _Ed25519PrivateKey = None
    _Ed25519PublicKey = None
    ED25519_AVAILABLE = False


# --------------------------------------------------------------------------- #
# Constants
# --------------------------------------------------------------------------- #

#: Envelope schema versions this client knows how to canonicalize and verify.
#: An unknown ``v`` is not a parse failure -- it is a *verification* failure,
#: so that the caller gets the specific reason ``unsupported_version`` instead
#: of a generic "unsigned".
SUPPORTED_ENVELOPE_VERSIONS: frozenset[int] = frozenset({1})

#: Exact Appendix C field set. Unknown keys are rejected rather than ignored:
#: the signature covers the whole envelope, so an unrecognized field means we
#: cannot faithfully reproduce the provider's signed bytes. Treating it as
#: unsigned is the fail-closed answer.
ENVELOPE_FIELDS: tuple[str, ...] = (
    "v",
    "provider",
    "key_id",
    "model",
    "request_nonce",
    "issued_at",
    "expires_at",
    "content",
    "tool_calls",
    "finish_reason",
    "sig_alg",
    "signature",
)
_ENVELOPE_FIELD_SET = frozenset(ENVELOPE_FIELDS)
_TOOL_CALL_FIELD_SET = frozenset({"name", "arguments"})

ED25519_ALGORITHM = "ed25519"
HMAC_SHA256_ALGORITHM = "hmac-sha256"

ENVELOPE_POLICY_ENV = "DEEPCODE_ENVELOPE_POLICY"


# --------------------------------------------------------------------------- #
# Canonicalization (RFC 8785 in spirit -- see the documented limits below)
# --------------------------------------------------------------------------- #


def _normalize_json_numbers(value: Any) -> Any:
    """Return ``value`` with integral floats rendered as integers.

    RFC 8785 (JCS) serializes a JSON number through the ECMAScript
    ``Number::toString`` algorithm, which renders ``1.0`` as ``1``. Python's
    ``json`` renders ``1.0`` as ``"1.0"``, which would break byte-for-byte
    agreement with a provider using a conforming JCS implementation. Rewriting
    integral floats to ``int`` closes the gap for the overwhelmingly common
    cases (epoch timestamps, whole-number tool arguments).
    """

    if isinstance(value, bool):  # bool is an int subclass; JSON has no such trap
        return value
    if isinstance(value, float):
        if math.isfinite(value) and value.is_integer():
            return int(value)
        return value
    if isinstance(value, Mapping):
        return {key: _normalize_json_numbers(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_normalize_json_numbers(item) for item in value]
    return value


def canonicalize_payload(value: Any) -> bytes:
    """Canonicalize ``value`` to the bytes that get signed (RFC 8785 in spirit).

    This is deliberately ``json.dumps(..., sort_keys=True,
    separators=(",", ":"), ensure_ascii=False)`` plus UTF-8 encoding: sorted
    keys, no insignificant whitespace, raw UTF-8 rather than ``\\uXXXX``
    escapes.

    **Documented limits of that approximation** -- it is not a conforming JCS
    implementation:

    * Number rendering follows Python's ``repr``-based float formatting, not
      ECMAScript's ``Number::toString``. :func:`_normalize_json_numbers` fixes
      the integral case (``1.0`` -> ``1``) but not exponent thresholds
      (``1e21``), shortest-round-trip edge cases, or ``-0.0``.
    * Python dicts preserve insertion order but ``sort_keys=True`` sorts by
      Unicode code point, matching JCS's UTF-16 code-unit ordering only for
      the Basic Multilingual Plane; astral-plane keys could order differently.
    * Non-string mapping keys are not rejected here; call
      :func:`is_canonicalizable` first if the input is untrusted.

    Two implementations must agree byte-for-byte or every signature check
    fails closed. If a provider ever ships this, replace the body with a real
    RFC 8785 implementation and keep the ``fail-closed`` contract.
    """

    return json.dumps(
        _normalize_json_numbers(value),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def is_canonicalizable(value: Any) -> bool:
    """Return ``True`` when ``value`` can be canonicalized unambiguously.

    ``NaN``/``Infinity`` are not JSON and are rejected (``allow_nan=False``),
    as are non-JSON Python objects that ``json.dumps`` cannot encode.
    """

    try:
        canonicalize_payload(value)
    except (TypeError, ValueError):
        return False
    return True


# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class ToolCall:
    """One tool call as the provider says the model produced it.

    ``arguments`` is **native JSON** (``dict``/``list``), never a
    string-encoded blob -- see :meth:`Envelope.from_provider_payload`, which
    decodes a wire-format string or refuses the whole envelope.
    """

    name: str
    arguments: Any


@dataclass(frozen=True)
class Envelope:
    """Appendix C response envelope. Frozen: ``signature`` is applied by copy."""

    v: int
    provider: str
    key_id: str
    model: str
    request_nonce: str
    issued_at: float
    expires_at: float
    content: str | None
    tool_calls: tuple[ToolCall, ...]
    finish_reason: str
    sig_alg: str
    signature: str

    # ---------------------------------------------------------------- wire in

    @classmethod
    def from_provider_payload(cls, payload: Mapping[str, Any]) -> Envelope | None:
        """Parse a provider payload, or return ``None`` if it is not one.

        ``None`` -- rather than an exception -- is the contract: every caller
        must treat "could not parse" the same as "unsigned", and the
        ``Mapping``/``Sequence`` type hints make ``AttributeError`` and
        ``KeyError`` from a hostile payload indistinguishable from a genuine
        absence unless they are swallowed here.
        """

        try:
            return cls._parse(payload)
        except (TypeError, ValueError, KeyError, AttributeError, IndexError):
            return None

    @classmethod
    def _parse(cls, payload: Mapping[str, Any]) -> Envelope:
        if not isinstance(payload, Mapping):
            raise TypeError("envelope payload is not a mapping")
        keys = set(payload)
        if keys != _ENVELOPE_FIELD_SET:
            # Missing fields would default to attacker-chosen values; unknown
            # fields would put material into the provider's signature that we
            # cannot reproduce. Both are unverifiable, so neither is "parsed".
            raise ValueError(f"unexpected envelope field set: {sorted(keys)}")

        version = payload["v"]
        if isinstance(version, bool) or not isinstance(version, int):
            raise TypeError("envelope v is not an integer")

        tool_calls_raw = payload["tool_calls"]
        if isinstance(tool_calls_raw, (str, bytes)) or not isinstance(
            tool_calls_raw, Sequence
        ):
            raise TypeError("envelope tool_calls is not a sequence")
        tool_calls = tuple(_parse_tool_call(item) for item in tool_calls_raw)

        content = payload["content"]
        if content is not None and not isinstance(content, str):
            raise TypeError("envelope content is neither a string nor null")

        return cls(
            v=version,
            provider=_require_nonempty_str(payload["provider"], "provider"),
            key_id=_require_nonempty_str(payload["key_id"], "key_id"),
            model=_require_nonempty_str(payload["model"], "model"),
            request_nonce=_require_nonempty_str(
                payload["request_nonce"], "request_nonce"
            ),
            issued_at=_parse_timestamp(payload["issued_at"], "issued_at"),
            expires_at=_parse_timestamp(payload["expires_at"], "expires_at"),
            content=content,
            tool_calls=tool_calls,
            finish_reason=_require_str(payload["finish_reason"], "finish_reason"),
            sig_alg=_require_nonempty_str(payload["sig_alg"], "sig_alg"),
            signature=_require_nonempty_str(payload["signature"], "signature"),
        )

    # ------------------------------------------------------------- canonical

    def canonical_mapping(self) -> dict[str, Any]:
        """The signed scope: every field except ``signature``."""

        return {
            "v": self.v,
            "provider": self.provider,
            "key_id": self.key_id,
            "model": self.model,
            "request_nonce": self.request_nonce,
            "issued_at": self.issued_at,
            "expires_at": self.expires_at,
            "content": self.content,
            "tool_calls": [
                {"name": call.name, "arguments": call.arguments}
                for call in self.tool_calls
            ],
            "finish_reason": self.finish_reason,
            "sig_alg": self.sig_alg,
        }

    def verification_bytes(self) -> bytes:
        """Canonicalized bytes over which ``signature`` is computed.

        ``self.signature`` is excluded by construction, so the value currently
        held in the field (empty, a placeholder, or the real signature) never
        affects the result.
        """

        return canonicalize_payload(self.canonical_mapping())


def _parse_tool_call(item: Any) -> ToolCall:
    if not isinstance(item, Mapping):
        raise TypeError("tool call is not a mapping")
    if set(item) != _TOOL_CALL_FIELD_SET:
        raise ValueError(f"unexpected tool call field set: {sorted(item)}")
    name = _require_nonempty_str(item["name"], "tool_calls[].name")
    arguments_ok, arguments = _coerce_tool_arguments(item["arguments"])
    if not arguments_ok:
        raise ValueError("tool_calls[].arguments is not unambiguous native JSON")
    return ToolCall(name=name, arguments=arguments)


def _coerce_tool_arguments(raw: Any) -> tuple[bool, Any]:
    """Decode ``tool_calls[*].arguments`` to native JSON, or refuse.

    Spec, ``docs/ROUTER_SUPPLY_CHAIN_HARDENING.md`` §1.5 (Appendix C):

        "**``tool_calls[*].arguments`` 必须表示成原生 JSON 值**，即使 provider
        线格式发的是字符串编码 JSON；这个解析本身必须规范化且
        **fail-closed**（解析不明确就当未签名，不做尽力而为）。"

    i.e. arguments must become native JSON values even when the provider's wire
    format sends string-encoded JSON, and that decoding must be canonical and
    **fail-closed**: an ambiguous parse means *unsigned*, never a best-effort
    envelope. Concretely, this is the single most important rule in the paper,
    so it is enforced here rather than left to a caller:

    * A string must be strict JSON (``json.loads``, no trailing garbage). We do
      **not** run ``json_repair`` -- repair is a guess, and a guess is exactly
      the ambiguity the rule says to refuse.
    * The decoded root must be an object or an array. ``"null"``, ``"42"`` and
      ``"\\"a\\""`` decode "cleanly" but are not tool arguments, so accepting
      them would mean inventing a shape the provider never signed.
    * A string that decodes to another *string* (double encoding, e.g.
      ``"\\"{\\\\\\"a\\\\\\": 1}\\""``) is rejected for the same reason: two
      plausible readings, no way to tell which one was signed.

    Returns ``(ok, native_value)``. ``ok=False`` means "treat as unsigned".
    """

    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return False, None
        try:
            decoded = json.loads(text)
        except (json.JSONDecodeError, ValueError):
            return False, None
        if not isinstance(decoded, (dict, list)):
            return False, None
        return (True, decoded) if is_canonicalizable(decoded) else (False, None)
    if isinstance(raw, (dict, list)):
        return (True, raw) if is_canonicalizable(raw) else (False, None)
    return False, None


def _require_str(value: Any, label: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"envelope {label} is not a string")
    return value


def _require_nonempty_str(value: Any, label: str) -> str:
    text = _require_str(value, label)
    if not text:
        raise ValueError(f"envelope {label} is empty")
    return text


def _parse_timestamp(value: Any, label: str) -> float:
    """Accept epoch seconds or an ISO-8601 string; normalize to epoch seconds.

    A naive ISO-8601 timestamp (no offset) is read as UTC, matching the
    ``issued_at``/``expires_at`` semantics the paper assumes.
    """

    if isinstance(value, bool):
        raise TypeError(f"envelope {label} is not a timestamp")
    if isinstance(value, (int, float)):
        number = float(value)
        if not math.isfinite(number):
            raise ValueError(f"envelope {label} is not finite")
        return number
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError as exc:
            raise ValueError(f"envelope {label} is not ISO-8601") from exc
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.timestamp()
    raise TypeError(f"envelope {label} is not a timestamp")


# --------------------------------------------------------------------------- #
# Verification
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class VerificationResult:
    """Outcome of :func:`verify_envelope`.

    ``reason`` is ``None`` on success and a stable identifier otherwise, so a
    caller can log or route on it without string-matching prose.
    """

    ok: bool
    reason: str | None = None


def signature_algorithm_for_key(key: Any) -> str:
    """Return the ``sig_alg`` name implied by the key material's type."""

    if ED25519_AVAILABLE and isinstance(key, (_Ed25519PrivateKey, _Ed25519PublicKey)):
        return ED25519_ALGORITHM
    if isinstance(key, (bytes, bytearray)):
        return HMAC_SHA256_ALGORITHM
    raise TypeError(f"unsupported envelope key material: {type(key).__name__}")


def sign_envelope(envelope: Envelope, private_key: Any) -> str:
    """Sign ``envelope`` and return the base64url (unpadded) signature string.

    Keyed on the key's *type*: an Ed25519 private key selects ``ed25519``, and
    ``bytes`` selects ``hmac-sha256``. The envelope is not mutated (it is
    frozen) -- use :func:`signed_envelope` to get the ``sig_alg``/``signature``
    pair applied in one step.
    """

    algorithm = signature_algorithm_for_key(private_key)
    data = envelope.verification_bytes()
    if algorithm == ED25519_ALGORITHM:
        raw = private_key.sign(data)
    else:
        raw = hmac.new(bytes(private_key), data, hashlib.sha256).digest()
    return _b64url_encode(raw)


def signed_envelope(envelope: Envelope, private_key: Any) -> Envelope:
    """Return a copy of ``envelope`` carrying the matching ``sig_alg`` + sig.

    Provided for the provider-side shim and for tests; the client never calls
    this with a real key.
    """

    algorithm = signature_algorithm_for_key(private_key)
    stamped = replace(envelope, sig_alg=algorithm)
    return replace(stamped, signature=sign_envelope(stamped, private_key))


def verify_envelope(
    envelope: Envelope,
    *,
    expected_provider: str,
    expected_nonce: str,
    public_key: Any,
    now: float | datetime | None = None,
) -> VerificationResult:
    """Verify ``envelope``, in the paper's order, with a distinct reason each.

    Checks run cheapest-and-most-fundamental first, so the reported reason is
    the first thing that is actually wrong:

    1. ``unsupported_version`` -- ``v`` is not in
       :data:`SUPPORTED_ENVELOPE_VERSIONS`.
    2. ``provider_mismatch`` -- the envelope names a different provider than
       the one this request was sent to.
    3. ``nonce_mismatch`` -- ``request_nonce`` does not match the outstanding
       request, i.e. the response belongs to some other exchange (replay or
       cross-request substitution).
    4. ``not_yet_valid`` / ``expired`` -- ``now`` is outside
       ``issued_at <= now <= expires_at``.
    5. ``signature_algorithm_mismatch`` / ``signature_malformed`` /
       ``signature_invalid`` -- the signature does not verify over
       :meth:`Envelope.verification_bytes`.

    ``public_key`` is an Ed25519 public key, or ``bytes`` for the HMAC
    fallback. Any non-``ok`` result means **unsigned**: the caller must block
    tool execution (see :func:`policy_blocks_execution`).
    """

    if envelope.v not in SUPPORTED_ENVELOPE_VERSIONS:
        return VerificationResult(False, "unsupported_version")
    if envelope.provider != expected_provider:
        return VerificationResult(False, "provider_mismatch")
    if envelope.request_nonce != expected_nonce:
        return VerificationResult(False, "nonce_mismatch")

    current = _resolve_now(now)
    if current < envelope.issued_at:
        return VerificationResult(False, "not_yet_valid")
    if current > envelope.expires_at:
        return VerificationResult(False, "expired")

    try:
        algorithm = signature_algorithm_for_key(public_key)
    except TypeError:
        return VerificationResult(False, "unsupported_key")
    if envelope.sig_alg != algorithm:
        # The algorithm is inside the signed scope, so a mismatch is a
        # structural refusal and not a downgrade we would ever negotiate.
        return VerificationResult(False, "signature_algorithm_mismatch")

    try:
        signature = _b64url_decode(envelope.signature)
    except (binascii.Error, ValueError, UnicodeEncodeError):
        return VerificationResult(False, "signature_malformed")

    data = envelope.verification_bytes()
    if algorithm == ED25519_ALGORITHM:
        try:
            public_key.verify(signature, data)
        except (_InvalidSignature, ValueError, TypeError):
            return VerificationResult(False, "signature_invalid")
        return VerificationResult(True, None)

    expected = hmac.new(bytes(public_key), data, hashlib.sha256).digest()
    if not hmac.compare_digest(expected, signature):
        return VerificationResult(False, "signature_invalid")
    return VerificationResult(True, None)


def _resolve_now(now: float | datetime | None) -> float:
    if now is None:
        return time.time()
    if isinstance(now, datetime):
        moment = now if now.tzinfo is not None else now.replace(tzinfo=UTC)
        return moment.timestamp()
    return float(now)


def _b64url_encode(raw: bytes) -> str:
    # Unpadded base64url: padding is re-derived on decode, and '=' is the one
    # character most likely to be mangled crossing an HTTP/JSON boundary.
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    raw = text.encode("ascii")
    # validate=True: a lenient decode would silently drop characters and turn a
    # corrupted signature into a different, still-checkable one.
    return base64.b64decode(raw + b"=" * (-len(raw) % 4), altchars=b"-_", validate=True)


# --------------------------------------------------------------------------- #
# Policy
# --------------------------------------------------------------------------- #


class EnvelopePolicy(str, Enum):
    """How strictly the client insists on a signed envelope.

    ``OFF`` is the default, and that is not conservatism for its own sake: no
    mainstream provider tool-calling API and no MCP implementation emits these
    envelopes today, so any other default would fail every request. The two
    stricter modes are for a deployment that has confirmed its provider signs.
    """

    #: Never look for an envelope. Identical to today's behavior.
    OFF = "off"
    #: If an envelope is present it must verify, and a failure blocks the tool
    #: call. An *absent* envelope is accepted -- which is precisely why this
    #: mode gives no downgrade protection: a relay that strips envelopes wins.
    VERIFY_IF_PRESENT = "verify_if_present"
    #: High-risk tool calls must carry a verified envelope; low-risk calls fall
    #: back to the ``verify_if_present`` rule.
    REQUIRE_FOR_HIGH_RISK = "require_for_high_risk"


DEFAULT_ENVELOPE_POLICY = EnvelopePolicy.OFF


def resolve_envelope_policy(
    explicit: EnvelopePolicy | str | None = None,
) -> EnvelopePolicy:
    """Resolve the effective policy from an explicit value or the environment.

    ``DEEPCODE_ENVELOPE_POLICY`` accepts ``off``, ``verify_if_present`` and
    ``require_for_high_risk`` (case-insensitive; ``-`` is accepted in place of
    ``_``). An unset, empty, or unrecognized value resolves to
    :attr:`EnvelopePolicy.OFF`, so a typo in deployment configuration fails
    toward "no behavior change" rather than toward blocking every tool call.
    """

    if isinstance(explicit, EnvelopePolicy):
        return explicit
    raw: str | None = (
        explicit if explicit is not None else os.environ.get(ENVELOPE_POLICY_ENV)
    )
    if raw is None:
        return DEFAULT_ENVELOPE_POLICY
    normalized = str(raw).strip().lower().replace("-", "_")
    if not normalized:
        return DEFAULT_ENVELOPE_POLICY
    try:
        return EnvelopePolicy(normalized)
    except ValueError:
        logger.warning(
            "Unknown envelope policy {!r} in {}={!r}; using {!r}",
            raw,
            ENVELOPE_POLICY_ENV,
            normalized,
            DEFAULT_ENVELOPE_POLICY.value,
        )
        return DEFAULT_ENVELOPE_POLICY


def policy_blocks_execution(
    policy: EnvelopePolicy,
    *,
    envelope_present: bool,
    envelope_ok: bool,
    high_risk: bool,
) -> bool:
    """Decide whether the policy says to block this tool call.

    This is the single place the three modes turn into a boolean, so the
    wiring site does not re-implement (and mis-implement) the downgrade rules.
    """

    if policy is EnvelopePolicy.OFF:
        return False
    if envelope_present and not envelope_ok:
        # A present-but-invalid envelope is refused under every non-off mode:
        # an attacker who controls the relay can always inject a broken one.
        return True
    if policy is EnvelopePolicy.REQUIRE_FOR_HIGH_RISK and high_risk:
        return not envelope_present
    return False


__all__ = [
    "DEFAULT_ENVELOPE_POLICY",
    "ED25519_ALGORITHM",
    "ED25519_AVAILABLE",
    "ENVELOPE_FIELDS",
    "ENVELOPE_POLICY_ENV",
    "HMAC_SHA256_ALGORITHM",
    "SUPPORTED_ENVELOPE_VERSIONS",
    "Envelope",
    "EnvelopePolicy",
    "ToolCall",
    "VerificationResult",
    "canonicalize_payload",
    "is_canonicalizable",
    "policy_blocks_execution",
    "resolve_envelope_policy",
    "sign_envelope",
    "signature_algorithm_for_key",
    "signed_envelope",
    "verify_envelope",
]
