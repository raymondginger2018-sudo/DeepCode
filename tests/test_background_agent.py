"""Unit tests for the issue → draft PR background-agent glue."""

from __future__ import annotations

import json
import subprocess

import pytest

from cli import background_agent as agent


def make_issue(**overrides) -> agent.Issue:
    values = {
        "number": 42,
        "title": "Fix the flaky retry test",
        "body": "The retry test fails on Windows.",
        "url": "https://example.test/issues/42",
        "labels": ("ready-for-agent", "bug"),
    }
    values.update(overrides)
    return agent.Issue(**values)


def test_issue_from_payload_accepts_dict_and_string_labels():
    issue = agent.issue_from_payload(
        {
            "number": 7,
            "title": "T",
            "body": "B",
            "url": "U",
            "labels": [{"name": "ready-for-agent"}, "bug"],
        }
    )
    assert issue.number == 7
    assert issue.labels == ("ready-for-agent", "bug")


def test_eligibility_requires_the_ready_label():
    assert agent.is_eligible(make_issue())
    assert not agent.is_eligible(make_issue(labels=("bug",)))


def test_slugify_falls_back_for_non_ascii_titles():
    assert agent.slugify("Fix: retry policy!!!") == "fix-retry-policy"
    assert agent.slugify("修复 重试") == "issue"


def test_branch_name_is_stable_and_collision_safe():
    issue = make_issue()
    first = agent.branch_name(issue)
    assert first == "agent/issue-42-fix-the-flaky-retry-test"
    assert agent.branch_name(issue, [first]) == first + "-2"


def test_build_prompt_includes_issue_and_bounds_the_body():
    prompt = agent.build_prompt(make_issue(body="x" * 30_000))
    assert "Issue #42" in prompt
    assert "Fix the flaky retry test" in prompt
    assert "[issue body truncated]" in prompt
    assert "Nobody will answer questions" in prompt
    assert len(prompt) < agent.MAX_PROMPT_CHARS + 1_500


def test_usage_tokens_adds_prompt_and_completion_only():
    usage = {
        "prompt_tokens": 100,
        "completion_tokens": 25,
        "cached_tokens": 80,
        "latency_s": 3,
    }
    assert agent.usage_tokens(usage) == 125
    assert agent.over_budget(usage, 100)
    assert not agent.over_budget(usage, 0)


def _stream(*events: dict) -> str:
    return "\n".join(json.dumps(event) for event in events)


def test_parse_exec_log_reads_completed_turn():
    log = _stream(
        {"type": "turn.started"},
        {
            "type": "turn.completed",
            "finalText": "Done.",
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        },
    )
    outcome = agent.parse_exec_log(log, 0)
    assert outcome.completed
    assert outcome.final_text == "Done."
    assert agent.usage_tokens(outcome.usage) == 15


def test_parse_exec_log_reads_failed_turn():
    log = _stream(
        {
            "type": "turn.failed",
            "error": {"message": "model unreachable"},
        }
    )
    outcome = agent.parse_exec_log(log, 1)
    assert not outcome.completed
    assert outcome.status == "failed"
    assert outcome.error == "model unreachable"


def test_active_run_count_excludes_the_current_run():
    runs = [
        {"databaseId": 1, "status": "in_progress"},
        {"databaseId": 2, "status": "in_progress"},
        {"databaseId": 3, "status": "completed"},
    ]
    assert agent.active_run_count(runs, "1") == 1
    assert agent.active_run_count(runs, "") == 2


def test_pr_body_links_issue_and_reports_usage():
    outcome = agent.TurnOutcome(
        exit_code=0,
        status="completed",
        final_text="Changed the retry loop.",
        usage={"prompt_tokens": 10, "completion_tokens": 5},
    )
    body = agent.pr_body(make_issue(), outcome, "agent/issue-42-x")
    assert "Closes #42" in body
    assert "Changed the retry loop." in body
    assert "15 tokens" in body
    assert "agent/issue-42-x" in body


def test_turn_command_uses_shared_service_with_bypass_and_caps():
    command = agent.turn_command(
        "prompt",
        workspace="C:/work",
        model="deepseek-flash",
        connection=None,
        max_iterations=12,
    )
    joined = " ".join(command)
    assert "shared_service=False" not in command[2]
    assert "--permission-mode bypass" in joined
    assert "--max-iterations 12" in joined
    assert "--max-iterations 12" in joined
    assert "--model deepseek-flash" in joined
    assert command[-1] == "prompt"


def test_run_turn_reports_timeout(monkeypatch):
    def runner(command, **kwargs):
        raise subprocess.TimeoutExpired(command, timeout=5)

    outcome = agent.run_turn(
        "prompt",
        workspace="C:/work",
        model=None,
        connection=None,
        max_iterations=3,
        timeout_s=5,
        runner=runner,
    )
    assert outcome.timed_out
    assert outcome.status == "timeout"
    assert not outcome.completed


def test_main_dry_run_reads_issue_json(tmp_path, capsys):
    payload = {
        "number": 42,
        "title": "Fix the flaky retry test",
        "body": "Body",
        "url": "https://example.test/issues/42",
        "labels": [{"name": "ready-for-agent"}],
    }
    path = tmp_path / "issue.json"
    path.write_text(json.dumps(payload), encoding="utf-8")

    code = agent.main(
        [
            "--issue-json", str(path),
            "--workspace", str(tmp_path),
            "--dry-run",
        ]
    )

    assert code == agent.EXIT_OK
    output = capsys.readouterr().out
    assert "Issue #42" in output
    assert "branch=agent/issue-42-fix-the-flaky-retry-test" in output


def test_main_refuses_an_unlabeled_issue(tmp_path, capsys):
    payload = {
        "number": 42,
        "title": "T",
        "body": "B",
        "url": "U",
        "labels": [{"name": "bug"}],
    }
    path = tmp_path / "issue.json"
    path.write_text(json.dumps(payload), encoding="utf-8")

    code = agent.main(
        [
            "--issue-json", str(path),
            "--workspace", str(tmp_path),
            "--dry-run",
        ]
    )

    assert code == agent.EXIT_INELIGIBLE
    assert "not labeled" in capsys.readouterr().err


def test_github_fetch_issue_uses_gh_json():
    calls: list[list[str]] = []

    class Result:
        returncode = 0
        stdout = json.dumps(
            {
                "number": 9,
                "title": "T",
                "body": "B",
                "url": "U",
                "labels": [{"name": "ready-for-agent"}],
            }
        )
        stderr = ""

    def runner(command, **kwargs):
        calls.append(command)
        return Result()

    issue = agent.GitHub("owner/repo", runner=runner).fetch_issue(9)
    assert issue.number == 9
    assert calls[0][:4] == ["gh", "issue", "view", "9"]
    assert "--repo" in calls[0]


@pytest.mark.parametrize("limit", [0, -1])
def test_budget_of_zero_or_negative_is_disabled(limit):
    assert not agent.over_budget({"prompt_tokens": 10**9}, limit)
