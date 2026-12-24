"""Pinned completion evidence: digest stability, drift and safe replay."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from core.agent_runtime.evidence_pin import (
    PIN_VERSION,
    CheckOutcome,
    EvidencePin,
    EvidencePinError,
    EvidenceSubject,
    PinLedger,
    pin_completion,
    replay,
    replay_checks,
    replay_subject,
)
from core.agent_runtime.goal_verifier import GoalVerdict, review_record


def _subject(**overrides):
    base = {
        "objective": "Ship the parser.",
        "requirements": (("handles empty input", "proved"), ("keeps CRLF", "proved")),
        "checks": ((("python", "-m", "pytest", "-q"), 0),),
    }
    base.update(overrides)
    return EvidenceSubject(**base)


def _pin(subject=None, *, goal_id="g1", confirmed=True):
    return pin_completion(
        goal_id=goal_id,
        subject=subject or _subject(),
        confirmed=confirmed,
        now=datetime(2026, 12, 6, tzinfo=UTC),
    )


def _runner(*outcomes):
    calls: list[tuple[str, ...]] = []
    queue = list(outcomes)

    def run(command):
        calls.append(command)
        return queue.pop(0) if queue else CheckOutcome(0)

    return run, calls


# ---- digest stability ------------------------------------------------------


def test_digest_ignores_requirement_and_check_order():
    one = EvidenceSubject(
        objective="P",
        requirements=(("a", "proved"), ("b", "contradicted")),
        checks=((("pytest",), 0), (("ruff",), 0)),
    )
    two = EvidenceSubject(
        objective="P",
        requirements=(("b", "contradicted"), ("a", "proved")),
        checks=((("ruff",), 0), (("pytest",), 0)),
    )
    assert one.digest() == two.digest()


def test_digest_ignores_surrounding_whitespace_on_the_objective():
    assert (
        EvidenceSubject(objective="  P  ").digest()
        == EvidenceSubject(objective="P").digest()
    )


def test_digest_changes_when_a_finding_changes():
    kept = _subject()
    changed = _subject(
        requirements=(("handles empty input", "contradicted"), ("keeps CRLF", "proved"))
    )
    assert kept.digest() != changed.digest()


def test_digest_changes_when_a_check_outcome_changes():
    assert (
        _subject().digest()
        != _subject(checks=((("python", "-m", "pytest", "-q"), 1),)).digest()
    )


def test_a_subject_needs_an_objective():
    with pytest.raises(EvidencePinError, match="objective"):
        EvidenceSubject(objective="   ")


# ---- pin shape -------------------------------------------------------------


def test_pin_is_deterministic_and_carries_no_prose():
    first = _pin()
    second = _pin()
    assert first == second
    payload = first.to_dict()
    assert payload["version"] == PIN_VERSION
    assert payload["subjectDigest"] == _subject().digest()
    assert set(payload) == {
        "version",
        "goalId",
        "subjectDigest",
        "confirmed",
        "stage",
        "threadId",
        "createdAt",
    }
    assert payload["threadId"] == ""


def test_a_pin_can_name_the_session_that_holds_the_reviews():
    pin = pin_completion(
        goal_id="g1",
        subject=_subject(),
        confirmed=True,
        thread_id="thread-abc",
    )
    assert pin.thread_id == "thread-abc"
    # Older pins (written before the field existed) read back as "".
    payload = pin.to_dict()
    payload.pop("threadId")
    assert EvidencePin.from_dict(payload).thread_id == ""


def test_a_rejection_is_pinned_too():
    pin = _pin(confirmed=False)
    assert pin.confirmed is False
    assert replay_subject(pin, _subject()).status == "supported"


def test_from_dict_rejects_a_future_version():
    payload = _pin().to_dict()
    payload["version"] = "deepcode-evidence-pin/v99"
    with pytest.raises(EvidencePinError, match="unsupported pin version"):
        EvidencePin.from_dict(payload)


@pytest.mark.parametrize(
    "field,value",
    [
        ("goalId", ""),
        ("subjectDigest", "short"),
        ("confirmed", "yes"),
        ("createdAt", ""),
    ],
)
def test_from_dict_validates_each_field(field, value):
    payload = _pin().to_dict()
    payload[field] = value
    with pytest.raises(EvidencePinError):
        EvidencePin.from_dict(payload)


def test_replay_refuses_an_unknown_pin_version():
    pin = EvidencePin(
        goal_id="g1",
        subject_digest=_subject().digest(),
        confirmed=True,
        created_at="2026-12-06T00:00:00Z",
        version="deepcode-evidence-pin/v99",
    )
    assert replay_subject(pin, _subject()).status == "unknown"


# ---- replay ----------------------------------------------------------------


def test_unchanged_subject_is_supported():
    result = replay_subject(_pin(), _subject())
    assert result.ok and result.status == "supported"


def test_a_changed_requirement_is_drifted():
    result = replay_subject(
        _pin(),
        _subject(requirements=(("handles empty input", "proved"),)),
    )
    assert result.status == "drifted"
    assert not result.ok


def test_a_passing_check_that_now_fails_is_stale():
    runner, calls = _runner(CheckOutcome(1))
    result = replay_checks(
        _pin(),
        _subject(),
        approved=[("python", "-m", "pytest", "-q")],
        runner=runner,
    )
    assert result.status == "stale"
    assert calls == [("python", "-m", "pytest", "-q")]


def test_all_checks_passing_is_supported():
    runner, calls = _runner(CheckOutcome(0))
    result = replay_checks(
        _pin(), _subject(), approved=[("python", "-m", "pytest", "-q")], runner=runner
    )
    assert result.ok
    assert calls == [("python", "-m", "pytest", "-q")]


def test_an_unapproved_command_is_never_executed():
    runner, calls = _runner(CheckOutcome(0))
    result = replay_checks(_pin(), _subject(), approved=[("ruff",)], runner=runner)
    assert result.status == "unknown"
    assert "approved" in result.detail
    assert calls == []


def test_a_runner_error_is_unknown_not_a_crash():
    def boom(command):
        raise RuntimeError("sandbox is gone")

    result = replay_checks(
        _pin(), _subject(), approved=[("python", "-m", "pytest", "-q")], runner=boom
    )
    assert result.status == "unknown"
    assert "sandbox is gone" in result.detail


def test_an_unfinished_check_is_unknown():
    runner, _ = _runner(CheckOutcome(None, "timed out after 600s"))
    result = replay_checks(
        _pin(), _subject(), approved=[("python", "-m", "pytest", "-q")], runner=runner
    )
    assert result.status == "unknown"
    assert "timed out" in result.detail


def test_combined_replay_without_a_runner_is_unknown():
    assert replay(_pin(), _subject()).status == "unknown"


def test_combined_replay_with_a_runner_checks_both_halves():
    runner, _ = _runner(CheckOutcome(0))
    assert replay(
        _pin(),
        _subject(),
        approved=[("python", "-m", "pytest", "-q")],
        runner=runner,
    ).ok
    drifted = replay(
        _pin(),
        _subject(checks=()),
        approved=[("python", "-m", "pytest", "-q")],
        runner=runner,
    )
    assert drifted.status == "drifted"


def test_a_pin_without_checks_is_supported_by_the_subject_alone():
    subject = _subject(checks=())
    result = replay(_pin(subject), subject)
    assert result.ok and "no checks" in result.detail


# ---- ledger ----------------------------------------------------------------


def test_ledger_round_trips_in_append_order(tmp_path: Path):
    ledger = PinLedger(tmp_path / "pins.jsonl")
    first = _pin(goal_id="g1")
    second = _pin(goal_id="g2")
    ledger.append(first)
    ledger.append(second)
    assert ledger.read_all() == [first, second]
    assert ledger.latest_for("g2") == second
    assert ledger.latest_for("missing") is None


def test_ledger_strict_read_names_the_bad_line(tmp_path: Path):
    path = tmp_path / "pins.jsonl"
    ledger = PinLedger(path)
    ledger.append(_pin())
    with path.open("a", encoding="utf-8") as handle:
        handle.write("not json\n")
    with pytest.raises(EvidencePinError, match=":2:"):
        ledger.read_all()
    assert len(ledger.read_all(strict=False)) == 1
    assert ledger.quarantine() == [(2, "not json")]


def test_ledger_stores_only_the_pin_fields(tmp_path: Path):
    ledger = PinLedger(tmp_path / "pins.jsonl")
    ledger.append(_pin())
    text = (tmp_path / "pins.jsonl").read_text(encoding="utf-8")
    record = json.loads(text)
    assert "summary" not in record and "evidence" not in record
    assert record["subjectDigest"] == _subject().digest()


# ---- adaptation from the existing review record ---------------------------


def _verdict_record() -> dict:
    verdict = GoalVerdict(
        confirmed=True,
        justification="An independent review passed the claim.",
        stage="reviewer",
        summary="Everything is in place.",
        requirements=(),
    )
    return review_record(goal_id="g1", turn_id="t1", result="passed", verdict=verdict)


def test_a_review_record_can_be_reduced_to_a_subject():
    """The pin is built from the same fields the review record already keeps."""
    record = _verdict_record()
    subject = EvidenceSubject(
        objective="Ship the parser.",
        requirements=tuple(
            (entry["requirement"], entry["finding"]) for entry in record["requirements"]
        ),
        checks=tuple(
            (tuple(entry["command"]), entry["exitCode"]) for entry in record["checks"]
        ),
    )
    pin = pin_completion(goal_id=record["goalId"], subject=subject, confirmed=True)
    assert pin.goal_id == "g1"
    assert replay_subject(pin, subject).ok
