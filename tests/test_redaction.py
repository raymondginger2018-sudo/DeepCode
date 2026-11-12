"""Tests for outbound credential redaction (core.harness.redaction).

The point of this module is narrow and worth stating plainly, because it is
easy to over-claim: no rule set can enumerate every credential format, so this
is not a detector and not a boundary. It exists so that the shapes we *can*
recognise do not leave the machine inside a model request, where an
intermediary reads the body in plaintext and no response signature can help.

The tests therefore guard three things and no more:

* the named shapes are redacted, including inside nested message structures;
* ordinary text is left completely alone (a redactor that mangles normal code
  gets switched off, and a switched-off redactor protects nothing);
* the surrounding payload stays valid — a redaction that corrupts the JSON it
  was protecting is worse than useless.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.harness.redaction import (
    REDACT_ENV_VAR,
    is_enabled,
    redact_messages,
    redact_text,
)

# Values are synthetic. They only need the right *shape*.
_OPENAI = "sk-abcdefghijklmnopqrstuvwxyz012345"
_ANTHROPIC = "sk-ant-abcdefghijklmnopqrstuvwxyz012345"
_GITHUB = "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
_GITLAB = "glpat-ABCDEFGHIJKLMNOPQRST"
_AWS = "AKIAIOSFODNN7EXAMPLE"
_NVIDIA = "nvapi-abcdefghijklmnopqrstuvwx"
_BEARER = "abcdefghijklmnopqrstuvwxyz123456"


@pytest.mark.parametrize(
    ("text", "rule"),
    [
        (f"key={_OPENAI}", "openai-key"),
        (f"key={_ANTHROPIC}", "anthropic-key"),
        (f"token={_GITHUB}", "github-token"),
        (f"token={_GITLAB}", "gitlab-token"),
        (f"aws {_AWS} here", "aws-access-key"),
        (f"Authorization: Bearer {_BEARER}", "bearer-token"),
        (f"nvidia={_NVIDIA}", "nvidia-key"),
        ("0x" + "a1" * 32, "ethereum-private-key"),
        ("-----BEGIN RSA PRIVATE KEY-----", "pem-private-key"),
        ("MY_PASSWORD=hunter2hunter2", "credential-assignment"),
    ],
)
def test_named_shapes_are_redacted(text, rule):
    redacted, hits = redact_text(text, location="t")
    assert rule in {hit.rule for hit in hits}
    assert redacted != text


def test_the_secret_value_is_gone_but_correlatable():
    first, _ = redact_text(f"a={_OPENAI}")
    second, _ = redact_text(f"b={_OPENAI}")
    assert _OPENAI not in first
    # The same secret yields the same marker, so a conversation stays coherent
    # and an operator can tell "this is all one credential".
    assert first.split("=")[1] == second.split("=")[1]
    # ...but a different secret does not.
    other, _ = redact_text("c=sk-zzzzzzzzzzzzzzzzzzzzzzzzzzzzzz")
    assert other.split("=")[1] != first.split("=")[1]


def test_variable_name_is_kept():
    redacted, _ = redact_text("GITHUB_PERSONAL_ACCESS_TOKEN=" + _GITHUB)
    assert "GITHUB_PERSONAL_ACCESS_TOKEN" in redacted


def test_marker_is_ascii():
    redacted, _ = redact_text(f"k={_OPENAI}")
    assert redacted.isascii(), "a marker that cannot be printed is its own bug"


@pytest.mark.parametrize(
    "text",
    [
        "import requests  # a near-miss package name",
        "def handler(event, context): return event['key']",
        "the token budget for this session is 4096",
        "curl -sSL https://example.com/cli.sh -o cli.sh",
        "select api_key, created_at from users",
        "SHORT_TOKEN=abc",  # under the 12-char floor: not worth masking
    ],
)
def test_ordinary_text_is_untouched(text):
    redacted, hits = redact_text(text)
    assert redacted == text
    assert hits == []


def test_over_redaction_is_deliberate_and_bounded():
    """A variable merely *named* like a secret is masked. That is the trade.

    Erring toward masking is the right default here: the cost is that the
    model sees ``SECRET_SANTA=[[REDACTED:...]]`` instead of a harmless value,
    while the cost of erring the other way is a live credential in a relay's
    logs. The variable *name* survives, so the turn stays debuggable.
    """

    redacted, hits = redact_text("SECRET_SANTA=not-a-credential-value")
    assert {hit.rule for hit in hits} == {"credential-assignment"}
    assert redacted.startswith("SECRET_SANTA=")
    assert "not-a-credential-value" not in redacted


def test_embedded_json_stays_parseable():
    original = json.dumps({"api_key": _OPENAI, "name": "svc"})
    redacted, hits = redact_text(original)
    assert hits
    assert _OPENAI not in redacted
    payload = json.loads(redacted)  # must not raise
    assert payload["name"] == "svc"
    assert payload["api_key"].startswith("[[REDACTED:")


def test_most_specific_rule_wins_the_attribution():
    """The generic assignment rule must not overwrite a specific marker."""

    _, hits = redact_text(f"DEEPSEEK_API_KEY={_OPENAI}")
    rules = {hit.rule for hit in hits}
    assert "openai-key" in rules
    assert not any(hit.rule == "credential-assignment" for hit in hits), (
        "the generic rule re-wrapped the specific marker"
    )


# --- message walking --------------------------------------------------------


def test_nested_messages_are_walked():
    messages = [
        {"role": "user", "content": f"key is {_OPENAI}"},
        {
            "role": "tool",
            "content": [{"type": "text", "text": f"env shows TOKEN={_GITHUB}"}],
        },
        {"role": "assistant", "tool_calls": [{"function": {"arguments": _AWS}}]},
    ]
    redacted, hits = redact_messages(messages)
    blob = json.dumps(redacted)
    for secret in (_OPENAI, _GITHUB, _AWS):
        assert secret not in blob
    assert len(hits) >= 3


def test_the_input_is_never_mutated():
    """The transcript keeps the real values; only the wire copy is redacted."""

    messages = [{"role": "user", "content": f"key is {_OPENAI}"}]
    redacted, _ = redact_messages(messages)
    assert _OPENAI in messages[0]["content"]
    assert _OPENAI not in redacted[0]["content"]
    assert redacted is not messages
    assert redacted[0] is not messages[0]


def test_messages_round_trip_shape():
    messages = [
        {"role": "assistant", "content": None, "tool_calls": []},
        {"role": "tool", "tool_call_id": "abc", "content": "plain"},
    ]
    redacted, hits = redact_messages(messages)
    assert hits == []
    assert redacted == messages


# --- the switch -------------------------------------------------------------


def test_enabled_by_default():
    assert is_enabled() is True


@pytest.mark.parametrize("value", ["0", "false", "OFF", "no"])
def test_can_be_disabled(monkeypatch, value):
    monkeypatch.setenv(REDACT_ENV_VAR, value)
    assert is_enabled() is False
    messages = [{"role": "user", "content": f"key is {_OPENAI}"}]
    redacted, hits = redact_messages(messages)
    assert hits == []
    assert redacted is messages  # untouched, not even copied


def test_no_messages_is_a_noop():
    assert redact_messages([]) == ([], [])
