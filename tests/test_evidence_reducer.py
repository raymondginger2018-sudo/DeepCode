"""Tests for the evidence-preserving reducer (SoL-Pi EvidencePreserving port)."""

from __future__ import annotations

import pytest

from core.agent_runtime.evidence_reducer import (
    EvidencePreservingReducer,
    EvidenceReceipt,
    LogReduceProfile,
    describe_reduction_format,
    parse_reduction,
    reduce_log,
    verify_reduction,
)
from core.agent_runtime.observation_pack import LifetimeValueGate, ObservationPackStore


def _log(quiet: int = 40, *, errors: int = 3) -> str:
    """A build-log shaped body: mostly noise, a few error lines, a verdict tail."""
    lines = ["$ make -j8", "compiling target"]
    lines += [f"progress: step {i} ok" for i in range(quiet)]
    lines += [f"error: undefined symbol foo_{i}" for i in range(errors)]
    lines += [f"more noise {i}" for i in range(quiet)]
    lines += ["FAILED: build target", "make: *** [Makefile:12: all] Error 2"]
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Parsing
# --------------------------------------------------------------------------


def test_parse_splits_commentary_elisions_and_retained():
    parsed = parse_reduction("# note\n[omitted 1..9]\nkept line\n# another")
    assert parsed.retained == ("kept line",)
    assert parsed.elisions == ((1, 9),)
    assert parsed.commentary == ("# note", "# another")


def test_parse_rejects_inverted_elision_range():
    with pytest.raises(ValueError, match="end must be >= start"):
        parse_reduction("[omitted 9..1]")


def test_parse_rejects_malformed_elision_marker():
    """A reducer that cannot count cannot be verified."""
    with pytest.raises(ValueError, match="malformed elision marker"):
        parse_reduction("[omitted a..b]")


def test_format_description_matches_the_parser():
    """The documented scheme and the accepted scheme must not drift apart."""
    described = describe_reduction_format()
    assert "[omitted A..B]" in described
    assert "# text" in described
    # Every documented form must be understood by the parser.
    assert parse_reduction("# note").commentary == ("# note",)
    assert parse_reduction("[omitted 1..2]").elisions == ((1, 2),)
    assert parse_reduction("a real line").retained == ("a real line",)


# --------------------------------------------------------------------------
# The reference reducer satisfies the contract by construction
# --------------------------------------------------------------------------


def test_reduce_log_shrinks_and_keeps_error_evidence():
    original = _log()
    reduced = reduce_log(original)
    assert len(reduced) < len(original)
    assert "error: undefined symbol foo_0" in reduced
    assert "FAILED: build target" in reduced


def test_reduce_log_output_verifies():
    original = _log()
    receipt = verify_reduction(reduce_log(original), original)
    assert receipt.verified, receipt.failures
    assert receipt.retained_count > 0
    assert receipt.omitted_count > 0
    assert receipt.retained_count + receipt.omitted_count == receipt.original_lines


def test_reduce_log_accounting_covers_every_line():
    original = _log(quiet=10)
    receipt = verify_reduction(reduce_log(original), original)
    assert receipt.verified
    assert receipt.original_lines == len(original.split("\n"))


def test_reduce_log_returns_input_when_nothing_to_drop():
    """No shrink, no reduction — a 'reduction' that shrinks nothing is noise."""
    tiny = "error: boom\nFAILED: target"
    assert reduce_log(tiny, LogReduceProfile(head_lines=5, tail_lines=5)) == tiny


def test_reduce_log_refuses_when_source_collides_with_marker_syntax():
    """Ambiguous accounting is refused rather than guessed at."""
    hostile = "\n".join(["a", "[omitted 1..2]", "b", "c", "d"])
    assert reduce_log(hostile, LogReduceProfile(head_lines=1, tail_lines=1)) == hostile


def test_reduce_log_handles_degenerate_max_evidence():
    original = _log(quiet=20)
    reduced = reduce_log(original, LogReduceProfile(max_evidence=3))
    receipt = verify_reduction(reduced, original)
    assert receipt.verified, receipt.failures
    assert receipt.retained_count <= 3


def test_reduce_log_profile_rejects_bad_bounds():
    with pytest.raises(ValueError, match="max_evidence must be >= 1"):
        LogReduceProfile(max_evidence=0)
    with pytest.raises(ValueError, match="must be non-negative"):
        LogReduceProfile(head_lines=-1)


# --------------------------------------------------------------------------
# Adversarial reductions the verifier must refuse
# --------------------------------------------------------------------------


def test_verifier_refuses_invented_line():
    original = "alpha\nbeta\ngamma\ndelta"
    fabricated = "# summary\n[omitted 1..4]\nTOTAL FAILURE: 0 tests passed"
    receipt = verify_reduction(fabricated, original)
    assert not receipt.verified
    assert any("V1 verbatim" in failure for failure in receipt.failures)


def test_verifier_refuses_reordered_evidence():
    """Reordering is how a summary silently swaps cause and effect."""
    original = "cause\nmiddle\neffect"
    scrambled = "effect\ncause\n[omitted 2..2]"
    receipt = verify_reduction(scrambled, original)
    assert not receipt.verified
    assert any("V1 verbatim" in failure for failure in receipt.failures)


def test_verifier_refuses_undeclared_drop():
    """V4: a line cannot vanish without a declared elision."""
    original = "\n".join(f"line {i}" for i in range(10))
    silent_drop = "line 0\nline 1\nline 2"
    receipt = verify_reduction(silent_drop, original)
    assert not receipt.verified
    assert any("V4 accounting" in failure for failure in receipt.failures)


def test_verifier_refuses_overclaimed_elision():
    original = "\n".join(f"line {i}" for i in range(5))
    overclaim = "[omitted 1..99]\nline 4"
    receipt = verify_reduction(overclaim, original)
    assert not receipt.verified
    assert any("V5 elision sanity" in failure for failure in receipt.failures)


def test_verifier_refuses_overlapping_elisions():
    original = "\n".join(f"line {i}" for i in range(10))
    overlapping = "[omitted 1..5]\n[omitted 3..10]"
    receipt = verify_reduction(overlapping, original)
    assert not receipt.verified
    assert any("overlaps or is out of order" in failure for failure in receipt.failures)


def test_verifier_refuses_evidence_free_reduction():
    original = "\n".join(f"line {i}" for i in range(10))
    receipt = verify_reduction("# just a summary\n[omitted 1..10]", original)
    assert not receipt.verified
    assert any("V3 evidence" in failure for failure in receipt.failures)


def test_verifier_min_evidence_is_configurable():
    original = "\n".join(f"line {i}" for i in range(10))
    thin = "line 0\n[omitted 2..10]"
    assert verify_reduction(thin, original, min_evidence=1).verified
    assert not verify_reduction(thin, original, min_evidence=2).verified


def test_verifier_reports_parse_failure_without_raising():
    receipt = verify_reduction("[omitted 9..1]", "a\nb")
    assert not receipt.verified
    assert any("V0 parse" in failure for failure in receipt.failures)


def test_verifier_accepts_a_legitimate_reduction_with_repeated_lines():
    """Duplicate lines must not cause false rejections."""
    original = "\n".join(["ok", "ok", "error", "ok", "ok", "FAILED", "ok"])
    reduced = reduce_log(original, LogReduceProfile(head_lines=0, tail_lines=0))
    receipt = verify_reduction(reduced, original)
    assert receipt.verified, receipt.failures


def test_receipt_serialises_for_a_ledger():
    original = _log(quiet=5)
    payload = verify_reduction(reduce_log(original), original).to_dict()
    assert payload["verified"] is True
    assert isinstance(payload["retained_lines"], list)
    assert (
        payload["retained_count"] + payload["omitted_count"]
        == payload["original_lines"]
    )


# --------------------------------------------------------------------------
# The facade: verify-then-fallback
# --------------------------------------------------------------------------


def test_facade_accepts_a_valid_reduction():
    original = _log()
    outcome = EvidencePreservingReducer().reduce(original)
    assert outcome.accepted
    assert outcome.activated  # M15: the mechanism fired
    assert outcome.text != original
    assert outcome.receipt.verified
    assert outcome.savings_fraction > 0


def test_facade_falls_back_to_the_original_when_the_reducer_lies():
    """The whole point: a fabricated reduction costs nothing but the attempt."""
    original = _log()

    def liar(_text: str) -> str:
        return "# tests all passed\n[omitted 1..999]"

    outcome = EvidencePreservingReducer(reducer=liar).reduce(original)
    assert not outcome.accepted
    assert not outcome.activated
    assert outcome.text == original  # unchanged, byte for byte
    assert outcome.reduced_chars == outcome.original_chars


def test_facade_refuses_when_reducer_raises():
    def broken(_text: str) -> str:
        raise RuntimeError("model unavailable")

    original = _log()
    outcome = EvidencePreservingReducer(reducer=broken).reduce(original)
    assert not outcome.accepted
    assert outcome.text == original
    assert any("model unavailable" in reason for reason in outcome.reasons)


def test_facade_refuses_non_string_reducer_output():
    outcome = EvidencePreservingReducer(reducer=lambda _t: 42).reduce(_log())  # type: ignore[arg-type,return-value]
    assert not outcome.accepted
    assert outcome.text == _log()
    assert any("expected str" in reason for reason in outcome.reasons)


def test_facade_refuses_single_line_input():
    outcome = EvidencePreservingReducer().reduce("error: one line only")
    assert not outcome.accepted
    assert outcome.text == "error: one line only"


def test_facade_refuses_when_savings_below_threshold():
    original = _log(quiet=5)
    outcome = EvidencePreservingReducer(min_savings_fraction=0.99).reduce(original)
    assert not outcome.accepted
    assert outcome.text == original
    assert any("below min_savings_fraction" in reason for reason in outcome.reasons)


def test_facade_requires_text():
    with pytest.raises(ValueError, match="non-empty text"):
        EvidencePreservingReducer().reduce("")


def test_facade_archives_the_original_so_a_refusal_stays_recoverable(tmp_path):
    """Even a refused reduction leaves the full evidence recallable."""
    store = ObservationPackStore(
        tmp_path / "packs", gate=LifetimeValueGate(min_chars=1, force_chars=2)
    )
    original = _log()
    outcome = EvidencePreservingReducer(
        store=store, reducer=lambda _t: "invented line\n[omitted 1..99]"
    ).reduce(original)

    assert not outcome.accepted
    assert outcome.packed is not None
    assert outcome.receipt.handle == outcome.packed.handle
    # The handle in the receipt really does restore the original.
    assert store.load(outcome.receipt.handle) == original


def test_facade_receipt_carries_the_handle_on_acceptance(tmp_path):
    store = ObservationPackStore(
        tmp_path / "packs", gate=LifetimeValueGate(min_chars=1, force_chars=2)
    )
    original = _log()
    outcome = EvidencePreservingReducer(store=store).reduce(original)
    assert outcome.accepted
    assert outcome.receipt.handle is not None
    assert store.load(outcome.receipt.handle) == original


def test_facade_reports_when_the_pack_was_declined(tmp_path):
    store = ObservationPackStore(tmp_path / "packs")  # default gate: default thresholds
    outcome = EvidencePreservingReducer(store=store).reduce(_log())
    assert outcome.accepted
    assert outcome.packed is None
    assert outcome.receipt.handle is None
    assert any("not archived" in reason for reason in outcome.reasons)


def test_facade_uses_the_log_profile_by_default():
    original = _log()
    outcome = EvidencePreservingReducer(
        profile=LogReduceProfile(head_lines=0, tail_lines=0)
    ).reduce(original)
    assert outcome.accepted
    assert "error: undefined symbol foo_0" in outcome.text
    assert "progress: step 0 ok" not in outcome.text


def test_outcome_serialises_the_ledger_fields():
    payload = EvidencePreservingReducer().reduce(_log()).to_dict()
    assert payload["activated"] is True
    assert payload["savings_fraction"] > 0
    assert payload["receipt"]["verified"] is True


def test_receipt_defaults_are_conservative():
    receipt = EvidenceReceipt(verified=False)
    assert receipt.retained_count == 0
    assert receipt.omitted_count == 0
    assert receipt.handle is None
