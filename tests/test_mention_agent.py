"""Unit tests for the @deepcode mention glue."""

from __future__ import annotations

import json

import pytest

from cli import background_agent as bg
from cli import mention_agent as agent


def make_event(
    *,
    body: str = "@deepcode please take a look",
    association: str = "MEMBER",
    is_pr: bool = True,
    action: str = "created",
    user_type: str = "User",
) -> dict:
    issue = {
        "number": 7,
        "title": "Retry loop",
        "body": "The retry loop spins.",
        "html_url": "https://example.test/7",
        "labels": [{"name": "bug"}],
    }
    if is_pr:
        issue["pull_request"] = {"html_url": "https://example.test/pull/7"}
    return {
        "action": action,
        "issue": issue,
        "comment": {
            "body": body,
            "author_association": association,
            "user": {"login": "ray", "type": user_type},
        },
    }


def parse(**overrides) -> agent.Mention:
    return agent.mention_from_event(make_event(**overrides), repo="o/r")


def test_mentions_are_case_insensitive():
    assert agent.mentions_deepcode("@DeepCode hello")
    assert agent.mentions_deepcode("hey @deepcode, look")
    assert not agent.mentions_deepcode("email me at foo@deepcode.example")


def test_pr_mentions_default_to_review_and_issues_to_ask():
    assert parse(is_pr=True).mode == "review"
    assert parse(is_pr=False).mode == "ask"


def test_explicit_directive_selects_the_mode_and_is_removed():
    mention = parse(body="@deepcode implement add a retry cap")
    assert mention.mode == "implement"
    assert mention.instruction == "add a retry cap"
    assert parse(body="@deepcode review: check the lock").mode == "review"


@pytest.mark.parametrize(
    "overrides",
    [
        {"body": "no mention here"},
        {"association": "CONTRIBUTOR"},
        {"user_type": "Bot"},
        {"action": "edited"},
    ],
)
def test_ineligible_events_are_ignored(overrides):
    with pytest.raises(agent.MentionIgnored):
        parse(**overrides)


def test_review_prompt_contains_the_diff_and_truncates():
    mention = parse()
    pr = agent.PullRequest(
        title="Retry loop",
        body="Body",
        url="https://example.test/pull/7",
        base="main",
        head="fix-retry",
        is_fork=False,
        files=("core/retry.py",),
        diff="x" * (agent.MAX_DIFF_CHARS + 10),
    )
    prompt = agent.build_review_prompt(mention, pr)
    assert "core/retry.py" in prompt
    assert "diff truncated" in prompt
    assert "read-only review" in prompt


def test_read_only_command_uses_the_access_preset():
    command = bg.turn_command(
        "prompt",
        workspace="C:/work",
        model=None,
        connection=None,
        max_iterations=3,
        permission_mode=None,
        access="read-only",
    )
    joined = " ".join(command)
    assert "--access read-only" in joined
    assert "--permission-mode" not in joined


def test_run_turn_forwards_the_access_preset():
    calls: list[list[str]] = []

    class Result:
        returncode = 0
        stdout = json.dumps(
            {
                "type": "turn.completed",
                "finalText": "Looks good.",
                "usage": {"prompt_tokens": 4, "completion_tokens": 2},
            }
        )
        stderr = ""

    def runner(command, **kwargs):
        calls.append(command)
        return Result()

    outcome = bg.run_turn(
        "prompt",
        workspace="C:/work",
        model=None,
        connection=None,
        max_iterations=3,
        timeout_s=5,
        permission_mode=None,
        access="read-only",
        runner=runner,
    )
    assert outcome.completed
    assert "--access" in calls[0]
    assert calls[0][calls[0].index("--access") + 1] == "read-only"


def test_issue_payload_embeds_the_comment_instruction():
    mention = parse(
        body="@deepcode implement add a retry cap",
        is_pr=False,
    )
    payload = agent.issue_payload(mention)
    assert "# Comment instruction" in payload["body"]
    assert "add a retry cap" in payload["body"]
    assert payload["labels"] == [{"name": "bug"}]


def test_result_comment_reports_mode_and_tokens():
    mention = parse()
    outcome = bg.TurnOutcome(
        exit_code=0,
        status="completed",
        final_text="One issue: the lock is never released.",
        usage={"prompt_tokens": 10, "completion_tokens": 5},
    )
    body = agent.result_comment(mention, outcome)
    assert "reviewed this pull request" in body
    assert "One issue" in body
    assert "15" in body
    assert "`review`" in body


def test_main_ignores_untrusted_comments(tmp_path, capsys):
    path = tmp_path / "event.json"
    path.write_text(
        json.dumps(make_event(association="CONTRIBUTOR")), encoding="utf-8"
    )
    code = agent.main(
        [
            "--event", str(path),
            "--repo", "o/r",
            "--workspace", str(tmp_path),
            "--dry-run",
        ]
    )
    assert code == agent.EXIT_IGNORED
    assert "only OWNER, MEMBER, or COLLABORATOR" in capsys.readouterr().err


def test_main_dry_run_downgrades_issue_review_to_ask(tmp_path, capsys):
    path = tmp_path / "event.json"
    path.write_text(
        json.dumps(make_event(body="@deepcode review this", is_pr=False)),
        encoding="utf-8",
    )
    code = agent.main(
        [
            "--event", str(path),
            "--repo", "o/r",
            "--workspace", str(tmp_path),
            "--dry-run",
        ]
    )
    assert code == agent.EXIT_OK
    output = capsys.readouterr().out
    assert "mode=ask" in output
