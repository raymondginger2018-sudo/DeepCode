"""Pinned completion evidence: a digest a later session can replay.

Truss (``finiteloop/truss``) publishes a proof as a build artifact beside the
source and lets a consumer *pin* it instead of re-proving from scratch. The
part worth taking here is narrower and does not need a proof language:

* a completion claim is reduced to a **machine-checkable subject** — the
  objective, each requirement's finding, and each check's command and exit
  code — and hashed;
* the hash is recorded in an append-only ledger (the pin);
* a later reader replays it against the workspace: the same subject must
  still hash the same, and the recorded checks must still pass.

The prose a reviewer wrote (``summary``, ``evidence``, ``justification``) is
deliberately **not** part of the subject. It can carry secrets, it is not
machine-checkable, and hashing it would make an identical judgment look
different after every rewrite. Only claims and outcomes are pinned.

What this buys: a Goal's history can no longer only say "reviewed at 12:04";
it can say "reviewed, and this is the digest that was true then — replay it and
see whether the workspace still supports it".

What it does **not** buy: authentication. A pin is a local record, not a
signature, and a command in a pin is data read from a file. ``replay_checks``
therefore refuses to run anything that is not in the caller's locally approved
check list, and callers must not execute a pin from a store they do not trust.

Statuses, fail-closed:

========= ==========================================================
supported the subject digests match and every replayed check passed
drifted   the subject changed since the pin was written
stale     a check that passed now fails
unknown   no pin, an unsupported pin version, or the replay could not
          run (no runner, unapproved command, runner error)
========= ==========================================================
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

__all__ = [
    "PIN_VERSION",
    "STATUS_DRIFTED",
    "STATUS_STALE",
    "STATUS_SUPPORTED",
    "STATUS_UNKNOWN",
    "CheckOutcome",
    "EvidencePin",
    "EvidencePinError",
    "EvidenceSubject",
    "PinLedger",
    "ReplayResult",
    "default_pin_path",
    "pin_completion",
    "replay",
    "replay_checks",
    "replay_subject",
]

PIN_VERSION = "deepcode-evidence-pin/v1"

STATUS_SUPPORTED = "supported"
STATUS_DRIFTED = "drifted"
STATUS_STALE = "stale"
STATUS_UNKNOWN = "unknown"


def default_pin_path() -> Path:
    """Where the runtime keeps pins when the user has not picked a path.

    ``$DEEPCODE_HOME`` mirrors :func:`core.config.deepcode_home`; the string is
    repeated here instead of importing ``core.config``, which imports the MCP
    tool layer and would make this stdlib-only module part of that cycle.
    """
    env = os.environ.get("DEEPCODE_HOME")
    home = Path(env).expanduser() if env else Path.home() / ".deepcode"
    return home / "goals" / "evidence_pins.jsonl"


class EvidencePinError(ValueError):
    """A pin record is malformed or cannot be replayed as written."""


@dataclass(frozen=True, slots=True)
class EvidenceSubject:
    """The machine-checkable part of a completion claim.

    ``requirements`` holds ``(requirement, finding)`` pairs; ``checks`` holds
    ``(command, exit_code)`` pairs. Both are normalized before hashing, so the
    order a caller happens to build them in cannot change the digest.
    """

    objective: str
    requirements: tuple[tuple[str, str], ...] = ()
    checks: tuple[tuple[tuple[str, ...], int | None], ...] = ()

    def __post_init__(self) -> None:
        if not self.objective.strip():
            raise EvidencePinError("a pin subject needs a non-empty objective")

    def normalized(self) -> dict[str, Any]:
        return {
            "objective": self.objective.strip(),
            "requirements": sorted(
                ([str(name), str(finding)] for name, finding in self.requirements),
                key=lambda pair: (pair[0], pair[1]),
            ),
            "checks": sorted(
                [
                    [[str(part) for part in command], exit_code]
                    for command, exit_code in self.checks
                ],
                key=lambda pair: (pair[0], -1 if pair[1] is None else pair[1]),
            ),
        }

    def digest(self) -> str:
        payload = json.dumps(
            self.normalized(),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class EvidencePin:
    """One recorded claim. Immutable, and small enough to keep forever."""

    goal_id: str
    subject_digest: str
    confirmed: bool
    created_at: str
    version: str = PIN_VERSION
    stage: str = ""
    # Which Session holds the Goal and its reviews, so a later reader can
    # rebuild the subject without guessing. Empty on pins written by callers
    # that do not have a Session (a replay then says ``unknown``).
    thread_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "goalId": self.goal_id,
            "subjectDigest": self.subject_digest,
            "confirmed": self.confirmed,
            "stage": self.stage,
            "threadId": self.thread_id,
            "createdAt": self.created_at,
        }

    @classmethod
    def from_dict(cls, payload: Any) -> EvidencePin:
        if not isinstance(payload, dict):
            raise EvidencePinError("a pin record must be a JSON object")
        version = payload.get("version")
        if version != PIN_VERSION:
            raise EvidencePinError(
                f"unsupported pin version {version!r}; this reader understands "
                f"{PIN_VERSION}"
            )
        goal_id = payload.get("goalId")
        digest = payload.get("subjectDigest")
        confirmed = payload.get("confirmed")
        created = payload.get("createdAt")
        if not isinstance(goal_id, str) or not goal_id.strip():
            raise EvidencePinError("a pin record needs a non-empty goalId")
        if not isinstance(digest, str) or len(digest) != 64:
            raise EvidencePinError("a pin record needs a 64-character subjectDigest")
        if not isinstance(confirmed, bool):
            raise EvidencePinError("a pin record needs a boolean confirmed")
        if not isinstance(created, str) or not created.strip():
            raise EvidencePinError("a pin record needs a createdAt")
        stage = payload.get("stage")
        thread_id = payload.get("threadId")
        return cls(
            goal_id=goal_id,
            subject_digest=digest,
            confirmed=confirmed,
            created_at=created,
            version=version,
            stage=str(stage) if isinstance(stage, str) else "",
            thread_id=str(thread_id) if isinstance(thread_id, str) else "",
        )


def pin_completion(
    *,
    goal_id: str,
    subject: EvidenceSubject,
    confirmed: bool,
    stage: str = "",
    thread_id: str = "",
    now: datetime | None = None,
) -> EvidencePin:
    """Reduce a completion judgment to a pin. Pure; writes nothing."""
    if not goal_id.strip():
        raise EvidencePinError("a pin needs a non-empty goal id")
    moment = now or datetime.now(UTC)
    return EvidencePin(
        goal_id=goal_id,
        subject_digest=subject.digest(),
        confirmed=confirmed,
        created_at=moment.isoformat().replace("+00:00", "Z"),
        stage=stage,
        thread_id=thread_id,
    )


@dataclass(frozen=True, slots=True)
class CheckOutcome:
    """How one replayed check ended. ``exit_code`` is None when it never ran."""

    exit_code: int | None
    problem: str = ""


CheckRunner = Callable[[tuple[str, ...]], CheckOutcome]


@dataclass(frozen=True, slots=True)
class ReplayResult:
    status: str
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.status == STATUS_SUPPORTED


def _unsupported_version(pin: EvidencePin) -> ReplayResult | None:
    if pin.version != PIN_VERSION:
        return ReplayResult(
            STATUS_UNKNOWN,
            f"pin version {pin.version!r} is not replayable by this reader",
        )
    return None


def replay_subject(pin: EvidencePin, subject: EvidenceSubject) -> ReplayResult:
    """Recompute the digest from the subject as it is now. Never runs anything."""
    wrong = _unsupported_version(pin)
    if wrong is not None:
        return wrong
    current = subject.digest()
    if current != pin.subject_digest:
        return ReplayResult(
            STATUS_DRIFTED,
            "the completion subject changed since the pin was written",
        )
    return ReplayResult(STATUS_SUPPORTED, "the completion subject matches the pin")


def replay_checks(
    pin: EvidencePin,
    subject: EvidenceSubject,
    *,
    approved: Sequence[tuple[str, ...]],
    runner: CheckRunner,
) -> ReplayResult:
    """Re-run the pinned checks that the caller has approved for this workspace.

    A command that is not in ``approved`` is **not executed**: the pin is data
    from a file, so running it blindly would make every ledger an execution
    vector. Anything unapproved, unfinished or raising leaves the pin
    ``unknown`` rather than pretending it passed.

    The subject is re-hashed first, so the check list cannot be swapped for a
    different one without the pin already reading ``drifted``.
    """
    subject_result = replay_subject(pin, subject)
    if not subject_result.ok:
        return subject_result
    allowed = {tuple(str(part) for part in command) for command in approved}
    if not subject.checks:
        return ReplayResult(STATUS_UNKNOWN, "the pin records no checks to replay")
    for command, recorded in subject.checks:
        if command not in allowed:
            return ReplayResult(
                STATUS_UNKNOWN,
                "a pinned check is not in the locally approved check list",
            )
        try:
            outcome = runner(command)
        except Exception as exc:  # noqa: BLE001 - a replay must report, not crash
            return ReplayResult(
                STATUS_UNKNOWN,
                f"a pinned check could not be replayed: {type(exc).__name__}: {exc}",
            )
        if outcome.exit_code is None:
            return ReplayResult(
                STATUS_UNKNOWN,
                outcome.problem or "a pinned check did not finish",
            )
        if outcome.exit_code != recorded:
            return ReplayResult(
                STATUS_STALE,
                f"a check recorded exit {recorded!r} now exits {outcome.exit_code!r}",
            )
    return ReplayResult(STATUS_SUPPORTED, "every pinned check still passes")


def replay(
    pin: EvidencePin,
    subject: EvidenceSubject,
    *,
    approved: Sequence[tuple[str, ...]] = (),
    runner: CheckRunner | None = None,
) -> ReplayResult:
    """Replay a pin fully: the subject digest, then the recorded checks."""
    subject_result = replay_subject(pin, subject)
    if not subject_result.ok:
        return subject_result
    if not subject.checks:
        return ReplayResult(
            STATUS_SUPPORTED,
            "the completion subject matches; the pin records no checks",
        )
    if runner is None:
        return ReplayResult(
            STATUS_UNKNOWN,
            "the pin records checks but no check runner was supplied",
        )
    return replay_checks(pin, subject, approved=approved, runner=runner)


class PinLedger:
    """Append-only JSONL ledger of pins.

    Same write discipline as the other harness ledgers (``O_APPEND`` + fsync so
    concurrent writers cannot interleave a partial line). Reading is strict by
    default: a ledger that cannot be replayed is not evidence, so a malformed
    line raises instead of being skipped. ``strict=False`` keeps the readable
    prefix for a diagnostic caller, and :meth:`quarantine` names the bad lines.
    """

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = Path(path)

    def append(self, pin: EvidencePin) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(pin.to_dict(), ensure_ascii=False, sort_keys=True) + "\n"
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            os.write(fd, line.encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)

    def read_all(self, *, strict: bool = True) -> list[EvidencePin]:
        if not self.path.exists():
            return []
        pins: list[EvidencePin] = []
        with self.path.open("r", encoding="utf-8") as handle:
            for lineno, raw in enumerate(handle, start=1):
                text = raw.strip()
                if not text:
                    continue
                try:
                    pins.append(EvidencePin.from_dict(json.loads(text)))
                except (json.JSONDecodeError, EvidencePinError) as exc:
                    if strict:
                        raise EvidencePinError(
                            f"{self.path}:{lineno}: unusable pin ({exc})"
                        ) from exc
                    continue
        return pins

    def quarantine(self) -> list[tuple[int, str]]:
        bad: list[tuple[int, str]] = []
        if not self.path.exists():
            return bad
        with self.path.open("r", encoding="utf-8") as handle:
            for lineno, raw in enumerate(handle, start=1):
                text = raw.strip()
                if not text:
                    continue
                try:
                    EvidencePin.from_dict(json.loads(text))
                except (json.JSONDecodeError, EvidencePinError):
                    bad.append((lineno, text))
        return bad

    def latest_for(self, goal_id: str) -> EvidencePin | None:
        """The most recently appended pin for one Goal, or None."""
        found: EvidencePin | None = None
        for pin in self.read_all(strict=False):
            if pin.goal_id == goal_id:
                found = pin
        return found
