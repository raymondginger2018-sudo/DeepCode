"""Tests for out-of-context observation packs (SoL-Pi ObservationPack port)."""

from __future__ import annotations

import hashlib

import pytest

from core.agent_runtime.observation_pack import (
    LifetimeValueGate,
    ObservationPackCorrupt,
    ObservationPackError,
    ObservationPackStore,
    SupersessionTracker,
    apply_selective_masking,
    is_valid_handle,
)

_LONG = "line {}\n".format  # helper below builds deterministic bodies


def _body(lines: int, *, width: int = 40) -> str:
    return "\n".join(f"line {i:04d} " + "x" * width for i in range(lines))


@pytest.fixture
def gate() -> LifetimeValueGate:
    # Small thresholds keep the tests readable; the defaults are exercised
    # separately in test_default_gate_thresholds_are_sane.
    return LifetimeValueGate(min_chars=50, force_chars=200, repeat_threshold=2)


@pytest.fixture
def store(tmp_path, gate: LifetimeValueGate) -> ObservationPackStore:
    return ObservationPackStore(tmp_path / "packs", gate=gate)


# --------------------------------------------------------------------------
# Lifetime-value gate
# --------------------------------------------------------------------------


def test_gate_keeps_tiny_payloads_inline():
    """A pointer costs more than the text it would replace."""
    decision = LifetimeValueGate(min_chars=100).decide("x" * 60)
    assert not decision.should_pack
    assert "pointer would cost more" in decision.reasons[0]


def test_gate_packs_oversized_payloads_on_first_sight():
    decision = LifetimeValueGate(min_chars=100, force_chars=500).decide("x" * 900)
    assert decision.should_pack
    assert "too large to hold in context" in decision.reasons[0]


def test_gate_keeps_mid_size_first_sight_inline():
    """The whole point: no demonstrated reuse, no pointer."""
    decision = LifetimeValueGate(
        min_chars=100, force_chars=5000, repeat_threshold=2
    ).decide("x" * 300, seen_count=1)
    assert not decision.should_pack
    assert "no demonstrated reuse" in decision.reasons[0]


def test_gate_packs_mid_size_recurring_payload():
    """Recurrence is the non-oracle evidence of lifetime value."""
    decision = LifetimeValueGate(
        min_chars=100, force_chars=5000, repeat_threshold=2
    ).decide("x" * 300, seen_count=2)
    assert decision.should_pack
    assert "lifetime value" in decision.reasons[0]


def test_gate_rejects_inverted_thresholds():
    with pytest.raises(ObservationPackError, match="force_chars must be >= min_chars"):
        LifetimeValueGate(min_chars=500, force_chars=100)


def test_gate_rejects_zero_repeat_threshold():
    with pytest.raises(ObservationPackError, match="repeat_threshold must be >= 1"):
        LifetimeValueGate(repeat_threshold=0)


def test_default_gate_thresholds_are_sane():
    default = LifetimeValueGate()
    assert default.min_chars < default.force_chars
    # A payload just under force_chars and seen once stays inline.
    assert not default.decide("x" * (default.force_chars - 1)).should_pack


# --------------------------------------------------------------------------
# Handle validation (a handle is model-supplied data, not a path)
# --------------------------------------------------------------------------


def test_valid_handle_shape():
    assert is_valid_handle("obs://" + "a" * 64)
    assert not is_valid_handle("obs://" + "a" * 63)
    assert not is_valid_handle("obs://" + "A" * 64)  # uppercase is not our digest
    assert not is_valid_handle("obs://")
    assert not is_valid_handle(None)
    assert not is_valid_handle(1234)


def test_store_rejects_traversal_shaped_handle(store: ObservationPackStore):
    with pytest.raises(ObservationPackError, match="invalid observation handle"):
        store.load("obs://../../../../etc/passwd")
    with pytest.raises(ObservationPackError, match="invalid observation handle"):
        store.load("/etc/passwd")


def test_store_reports_unknown_handle(store: ObservationPackStore):
    with pytest.raises(ObservationPackError, match="not found"):
        store.load("obs://" + "b" * 64)


# --------------------------------------------------------------------------
# Packing
# --------------------------------------------------------------------------


def test_pack_declines_small_payload(store: ObservationPackStore):
    assert store.pack("too small") is None


def test_pack_returns_pointer_and_archives_exact_bytes(store: ObservationPackStore):
    payload = _body(60)  # 60 lines, over force_chars
    packed = store.pack(payload, source="bash")
    assert packed is not None
    assert is_valid_handle(packed.handle)
    assert packed.chars == len(payload)
    assert packed.lines == 60
    assert packed.source == "bash"
    # The archived bytes are exactly the original: no newline translation.
    assert store.load(packed.handle) == payload
    assert store.verify(packed.handle)


def test_identical_payloads_share_one_handle(store: ObservationPackStore):
    payload = _body(60)
    first = store.pack(payload)
    second = store.pack(payload)
    assert first is not None and second is not None
    assert first.handle == second.handle
    # Same object on disk, but the second sighting is recorded.
    assert second.seen_count == 2
    assert len(list(store.objects_dir.iterdir())) == 1


def test_recurring_mid_size_payload_packs_only_on_second_sighting(
    store: ObservationPackStore,
):
    # 152 chars: above min_chars (50), below force_chars (200).
    payload = _body(3)
    assert 50 <= len(payload) < 200
    assert store.pack(payload) is None  # first sight → inline
    packed = store.pack(payload)  # second sight → recurrence justifies it
    assert packed is not None
    assert packed.seen_count == 2


def test_force_packs_below_the_gate(store: ObservationPackStore):
    payload = "tiny but forced"
    packed = store.pack(payload, force=True)
    assert packed is not None
    assert store.load(packed.handle) == payload


def test_pack_declines_empty_and_non_string(store: ObservationPackStore):
    assert store.pack("") is None
    assert store.pack(None) is None  # type: ignore[arg-type]


def test_pack_returns_none_when_store_is_unwritable(tmp_path):
    """Fail closed: the caller keeps the text, so declining beats raising."""
    blocker = tmp_path / "packs"
    blocker.write_text("i am a file, not a directory", encoding="utf-8")
    store = ObservationPackStore(
        blocker, gate=LifetimeValueGate(min_chars=1, force_chars=2)
    )
    assert store.pack("x" * 500) is None


def test_seen_count_is_content_specific(store: ObservationPackStore):
    store.pack(_body(60))
    assert store.seen_count(_body(60)) == 1
    assert store.seen_count(_body(61)) == 0


def test_packed_sightings_survive_a_reopen_but_declined_ones_do_not(
    tmp_path, gate: LifetimeValueGate
):
    """Pins the documented durability split between packed and declined payloads."""
    root = tmp_path / "packs"
    first = ObservationPackStore(root, gate=gate)
    packed = _body(60)
    assert first.pack(packed) is not None
    assert ObservationPackStore(root, gate=gate).seen_count(packed) == 1

    declined = _body(3)
    assert first.pack(declined) is None
    assert ObservationPackStore(root, gate=gate).seen_count(declined) == 0


# --------------------------------------------------------------------------
# Exact recall — the property the module exists to provide
# --------------------------------------------------------------------------


def test_page_concatenation_reproduces_the_payload_exactly(store: ObservationPackStore):
    payload = _body(37)
    packed = store.pack(payload)
    assert packed is not None
    pages = [
        store.read_page(packed.handle, page=n, page_size=10).text
        for n in range(1, store.read_page(packed.handle, 1, 10).page_count + 1)
    ]
    assert "\n".join(pages) == payload


def test_page_concatenation_exact_with_trailing_newline(store: ObservationPackStore):
    payload = _body(25) + "\n"
    packed = store.pack(payload)
    assert packed is not None
    page = store.read_page(packed.handle, page=1, page_size=1000)
    assert page.text == payload


def test_page_geometry_is_reported_accurately(store: ObservationPackStore):
    payload = _body(25)
    packed = store.pack(payload)
    assert packed is not None
    first = store.read_page(packed.handle, 1, 10)
    assert (first.page, first.page_count, first.total_lines) == (1, 3, 25)
    assert (first.first_line, first.last_line) == (1, 10)
    assert first.has_more
    third = store.read_page(packed.handle, 3, 10)
    assert (third.first_line, third.last_line) == (21, 25)
    assert not third.has_more


def test_last_page_is_partial_not_padded(store: ObservationPackStore):
    payload = _body(23)
    packed = store.pack(payload)
    assert packed is not None
    last = store.read_page(packed.handle, 3, 10)
    assert last.last_line == 23
    assert len(last.text.split("\n")) == 3


def test_read_page_rejects_out_of_range(store: ObservationPackStore):
    packed = store.pack(_body(20))
    assert packed is not None
    with pytest.raises(ObservationPackError, match="out of range"):
        store.read_page(packed.handle, 99, 10)
    with pytest.raises(ObservationPackError, match="page must be >= 1"):
        store.read_page(packed.handle, 0, 10)
    with pytest.raises(ObservationPackError, match="page_size must be >= 1"):
        store.read_page(packed.handle, 1, 0)


def test_read_lines_returns_exact_range(store: ObservationPackStore):
    payload = _body(30)
    packed = store.pack(payload)
    assert packed is not None
    page = store.read_lines(packed.handle, 5, 7)
    assert page.text == "\n".join(payload.split("\n")[4:7])
    assert (page.first_line, page.last_line) == (5, 7)


def test_read_lines_clamps_past_the_end_and_rejects_bad_ranges(
    store: ObservationPackStore,
):
    packed = store.pack(_body(10))
    assert packed is not None
    assert store.read_lines(packed.handle, 9, 999).last_line == 10
    with pytest.raises(ObservationPackError, match="invalid line range"):
        store.read_lines(packed.handle, 5, 2)
    with pytest.raises(ObservationPackError, match="past the end"):
        store.read_lines(packed.handle, 50, 60)


def test_line_count_matches_content(store: ObservationPackStore):
    packed = store.pack(_body(12))
    assert packed is not None
    assert store.line_count(packed.handle) == 12


# --------------------------------------------------------------------------
# Integrity — a corrupt pack must fail loudly
# --------------------------------------------------------------------------


def test_corrupted_object_is_detected_on_read(store: ObservationPackStore):
    packed = store.pack(_body(30))
    assert packed is not None
    (store.objects_dir / f"{packed.digest}.txt").write_text(
        "tampered", encoding="utf-8"
    )
    with pytest.raises(ObservationPackCorrupt, match="is corrupt"):
        store.load(packed.handle)
    assert store.verify(packed.handle) is False
    assert store.has(packed.digest) is True  # present but not valid


def test_has_rejects_non_digest_arguments(store: ObservationPackStore):
    assert store.has("nope") is False
    assert store.has("A" * 64) is False


# --------------------------------------------------------------------------
# Pointer rendering
# --------------------------------------------------------------------------


def test_pointer_states_the_recall_protocol(store: ObservationPackStore):
    packed = store.pack(_body(60))
    assert packed is not None
    text = packed.pointer_text
    assert packed.handle in text
    assert 'obs_recall(handle="' in text
    assert "chars=" in text and "lines=60" in text


def test_pointer_preview_is_bounded(store: ObservationPackStore):
    packed = store.pack(_body(60))
    assert packed is not None
    assert len(packed.pointer_text) < 2000
    assert "more line(s)" in packed.pointer_text


def test_pointer_omits_more_marker_for_empty_head(tmp_path):
    store = ObservationPackStore(
        tmp_path / "p",
        gate=LifetimeValueGate(min_chars=1, force_chars=2, preview_lines=0),
    )
    packed = store.pack("x" * 100)
    assert packed is not None
    assert "recall:" in packed.pointer_text
    assert "more line(s)" not in packed.pointer_text


# --------------------------------------------------------------------------
# Selective masking / supersession
# --------------------------------------------------------------------------


def test_supersession_tracker_records_the_new_owner():
    tracker = SupersessionTracker()
    assert tracker.observe("file:app.py", "a" * 64) == ()
    assert tracker.observe("file:app.py", "b" * 64) == ("a" * 64,)
    assert tracker.superseded_by("a" * 64) == "b" * 64
    assert tracker.key_of("a" * 64) == "file:app.py"
    assert tracker.superseded_digests() == frozenset({"a" * 64})


def test_supersession_ignores_empty_key_and_same_digest():
    tracker = SupersessionTracker()
    assert tracker.observe("", "a" * 64) == ()
    assert tracker.observe("k", "a" * 64) == ()
    assert tracker.observe("k", "a" * 64) == ()
    assert tracker.superseded_digests() == frozenset()


def _tool_message(content: str) -> dict:
    return {"role": "tool", "tool_call_id": "c1", "name": "bash", "content": content}


def test_masking_replaces_superseded_observation_with_pointer(
    store: ObservationPackStore,
):
    old = _body(60)
    new = _body(60).replace("line 0001", "line 0001-CHANGED")
    store.pack(old)
    tracker = SupersessionTracker()
    tracker.observe(
        "file:app.py", __import__("hashlib").sha256(old.encode()).hexdigest()
    )
    tracker.observe(
        "file:app.py", __import__("hashlib").sha256(new.encode()).hexdigest()
    )

    messages = [_tool_message(old), _tool_message(new)]
    result = apply_selective_masking(messages, store=store, tracker=tracker)
    assert result.masked_count == 1
    assert result.replaced_chars > 0
    assert "observation pack" in result.messages[0]["content"]
    assert result.messages[1]["content"] == new  # the operative truth is untouched


def test_masking_is_exactly_reversible(store: ObservationPackStore):
    """Masking must never lose evidence: the pointer restores the original."""
    old = _body(60)
    new = _body(60) + "appended"
    store.pack(old)
    tracker = SupersessionTracker()
    tracker.observe("k", hashlib.sha256(old.encode()).hexdigest())
    tracker.observe("k", hashlib.sha256(new.encode()).hexdigest())

    result = apply_selective_masking([_tool_message(old)], store=store, tracker=tracker)
    handle = "obs://" + hashlib.sha256(old.encode()).hexdigest()
    assert handle in result.messages[0]["content"]
    assert store.load(handle) == old  # byte-exact recovery


def test_masking_skips_when_pack_is_missing(store: ObservationPackStore):
    """Fail closed: content we cannot restore is left exactly as it was."""
    old = _body(60)
    tracker = SupersessionTracker()
    tracker.observe("k", hashlib.sha256(old.encode()).hexdigest())
    tracker.observe("k", "f" * 64)
    result = apply_selective_masking([_tool_message(old)], store=store, tracker=tracker)
    assert result.masked_count == 0
    assert result.messages[0]["content"] == old
    assert not result.changed


def test_masking_skips_when_pointer_would_not_shrink(store: ObservationPackStore):
    payload = _body(60)
    store.pack(payload)
    tracker = SupersessionTracker()
    tracker.observe("k", hashlib.sha256(payload.encode()).hexdigest())
    tracker.observe("k", "f" * 64)
    messages = [_tool_message(payload), {"role": "user", "content": payload}]
    result = apply_selective_masking(messages, store=store, tracker=tracker)
    assert result.masked_count == 1
    # Non-tool roles are never touched, even with identical content.
    assert result.messages[1]["content"] == payload


def test_masking_noop_without_supersessions(store: ObservationPackStore):
    payload = _body(60)
    store.pack(payload)
    result = apply_selective_masking(
        [_tool_message(payload)], store=store, tracker=SupersessionTracker()
    )
    assert result.masked_count == 0
    assert result.messages[0]["content"] == payload


def test_masking_ignores_malformed_messages(store: ObservationPackStore):
    old = _body(60)
    store.pack(old)
    tracker = SupersessionTracker()
    tracker.observe("k", hashlib.sha256(old.encode()).hexdigest())
    tracker.observe("k", "f" * 64)
    messages = [
        {"role": "tool", "content": None},
        {"role": "tool", "content": 42},
        {"role": "tool"},
        {"role": "assistant", "content": old},
    ]
    result = apply_selective_masking(messages, store=store, tracker=tracker)
    assert result.masked_count == 0
