"""Tests for the local frustration signal (core.harness.frustration).

Two properties matter more than the classifier's accuracy:

* it is **off** unless deliberately switched on, because it reads the user's
  own words;
* when it is on, what it writes contains **no message text**. The project's
  privacy contract excludes prompts and conversation content from diagnostics,
  and a feature that quietly violated that while claiming to be introspection
  would be the worst kind of regression.

The classification tests are therefore the smaller half of this file.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.harness.frustration import (
    ENABLE_ENV_VAR,
    FrustrationSignal,
    RepeatedPromptTracker,
    classify,
    is_enabled,
    record,
)


@pytest.fixture(autouse=True)
def _tracking_off_by_default(monkeypatch):
    monkeypatch.delenv(ENABLE_ENV_VAR, raising=False)


@pytest.mark.parametrize(
    ("text", "category"),
    [
        ("wtf is this", "profanity"),
        ("that's not what I asked", "rejection"),
        ("you ignored my last message", "rejection"),
        ("still failing after three tries", "rejection"),
        ("又错了", "cn-frustration"),
        ("还是不行", "cn-frustration"),
        ("不是我要的", "cn-frustration"),
        ("just fix it", "imperative-yell"),
    ],
)
def test_friction_is_classified(text, category):
    signal = classify(text)
    assert signal is not None and signal.category == category


@pytest.mark.parametrize(
    "text",
    [
        "please refactor this module into smaller functions",
        "add a test for the empty-input case",
        "",
        "   ",
        "the token budget is 4096",
        "这段代码写得不错，继续",
    ],
)
def test_ordinary_requests_are_not_classified(text):
    assert classify(text) is None


# --- repetition -------------------------------------------------------------


def test_repeated_prompt_counts_up():
    tracker = RepeatedPromptTracker()
    prompt = "please add a regression test for the parser"
    assert tracker.observe(prompt) == 1
    assert tracker.observe(prompt) == 2
    assert tracker.observe(prompt) == 3


def test_a_different_prompt_resets_the_streak():
    tracker = RepeatedPromptTracker()
    tracker.observe("please add a regression test for the parser")
    tracker.observe("please add a regression test for the parser")
    assert tracker.observe("now also handle the empty case") == 1


def test_short_prompts_are_ignored():
    tracker = RepeatedPromptTracker()
    assert tracker.observe("ok") == 0
    assert tracker.observe("ok") == 0


def test_tracker_retains_no_text():
    tracker = RepeatedPromptTracker()
    tracker.observe("a secret-looking sentence that must not be kept verbatim")
    state = vars(tracker)
    assert not any(
        isinstance(value, str) and "secret-looking" in value for value in state.values()
    )
    assert not any(
        isinstance(value, set) and any("secret" in item for item in value)
        for value in state.values()
    )


# --- the privacy contract ---------------------------------------------------


def test_disabled_by_default(monkeypatch):
    assert is_enabled() is False
    assert record(FrustrationSignal("profanity"), path="ignored.jsonl") is False


def test_record_writes_only_counts_and_category(monkeypatch, tmp_path):
    monkeypatch.setenv(ENABLE_ENV_VAR, "1")
    log = tmp_path / "frustration.jsonl"
    angry = "wtf, you ignored my last message about the parser"
    signal = classify(angry)
    assert signal is not None, "the fixture must actually be a frustration signal"
    assert record(signal, session_id="s-1", path=log)

    raw = log.read_text(encoding="utf-8")
    for fragment in ("wtf", "ignored", "parser", "message"):
        assert fragment not in raw, "the log must not carry the user's words"

    entry = json.loads(raw.strip())
    assert entry == {
        "ts": entry["ts"],
        "category": "profanity",
        "repeats": 1,
        "session_id": "s-1",
    }


def test_record_appends(monkeypatch, tmp_path):
    monkeypatch.setenv(ENABLE_ENV_VAR, "1")
    log = tmp_path / "frustration.jsonl"
    record(FrustrationSignal("profanity"), path=log)
    record(FrustrationSignal("rejection"), path=log)
    lines = log.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 2
    assert [json.loads(line)["category"] for line in lines] == [
        "profanity",
        "rejection",
    ]


def test_record_creates_the_parent_directory(monkeypatch, tmp_path):
    monkeypatch.setenv(ENABLE_ENV_VAR, "1")
    log = tmp_path / "nested" / "deeper" / "frustration.jsonl"
    assert record(FrustrationSignal("profanity"), path=log)
    assert log.is_file()


def test_record_survives_an_unwritable_path(monkeypatch, tmp_path):
    """Telemetry must never break a turn."""

    monkeypatch.setenv(ENABLE_ENV_VAR, "1")
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    assert record(FrustrationSignal("profanity"), path=blocker / "x.jsonl") is False
