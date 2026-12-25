"""Turn one labeled GitHub issue into a reviewable draft PR.

This is the thin glue described in ``docs/BACKGROUND_AGENTS.md``. The
execution plane already exists (``cli/exec_cli.py`` headless Turns); this
module owns the missing trigger and delivery edges:

* fetch the issue and require the ``ready-for-agent`` label;
* build a bounded, unattended prompt from the issue;
* run one standalone Turn with a wall-clock timeout and sampling cap;
* enforce a token budget and a concurrent-run cap;
* branch, commit, push, open a draft PR, and comment back on the issue.

It never runs implicitly. GitHub Actions invokes it only when the
``BACKGROUND_AGENT_ENABLED`` repository variable is ``true``.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from core.agent_runtime.processes import hidden_console_kwargs

READY_LABEL = "ready-for-agent"
BRANCH_PREFIX = "agent/issue"
MAX_PROMPT_CHARS = 20_000
MAX_SUMMARY_CHARS = 8_000
MAX_COMMENT_CHARS = 60_000
DEFAULT_MAX_ITERATIONS = 60
DEFAULT_TURN_TIMEOUT_S = 40 * 60
DEFAULT_MAX_CONCURRENT = 2

EXIT_OK = 0
EXIT_INELIGIBLE = 2
EXIT_GUARD = 3
EXIT_RUN_FAILED = 4
EXIT_DELIVERY_FAILED = 5
EXIT_DIRTY = 6

_ASCII_SLUG = re.compile(r"[^a-z0-9]+")


class DeliveryError(RuntimeError):
    """A ``gh`` or ``git`` command needed for delivery failed."""


@dataclass(frozen=True, slots=True)
class Issue:
    number: int
    title: str
    body: str
    url: str
    labels: tuple[str, ...]

    @property
    def label_names(self) -> set[str]:
        return {label.strip().lower() for label in self.labels}


@dataclass(frozen=True, slots=True)
class TurnOutcome:
    """What one standalone Turn produced, parsed from the v2 event stream."""

    exit_code: int
    status: str = "no_result"
    final_text: str = ""
    usage: dict[str, int] | None = None
    error: str = ""
    stderr_tail: str = ""
    timed_out: bool = False

    @property
    def completed(self) -> bool:
        return not self.timed_out and self.exit_code == 0 and self.status == "completed"


def issue_from_payload(payload: dict[str, Any]) -> Issue:
    labels: list[str] = []
    for item in payload.get("labels") or []:
        if isinstance(item, dict):
            name = str(item.get("name") or "").strip()
        else:
            name = str(item).strip()
        if name:
            labels.append(name)
    return Issue(
        number=int(payload["number"]),
        title=str(payload.get("title") or "").strip(),
        body=str(payload.get("body") or ""),
        url=str(payload.get("url") or ""),
        labels=tuple(labels),
    )


def is_eligible(issue: Issue, label: str = READY_LABEL) -> bool:
    """Only fully specified, triaged issues may start an unattended run."""
    return label.strip().lower() in issue.label_names


def slugify(text: str, limit: int = 40) -> str:
    slug = _ASCII_SLUG.sub("-", text.lower()).strip("-")
    if len(slug) > limit:
        slug = slug[:limit].rstrip("-")
    return slug or "issue"


def branch_name(issue: Issue, existing: tuple[str, ...] | list[str] = ()) -> str:
    base = f"{BRANCH_PREFIX}-{issue.number}-{slugify(issue.title)}"
    if base not in existing:
        return base
    suffix = 2
    while f"{base}-{suffix}" in existing:
        suffix += 1
    return f"{base}-{suffix}"


def _bounded_body(body: str) -> str:
    text = body.strip() or "(issue body is empty)"
    if len(text) > MAX_PROMPT_CHARS:
        text = text[:MAX_PROMPT_CHARS] + "\n\n[issue body truncated]"
    return text


def build_prompt(issue: Issue) -> str:
    """A self-contained brief: the agent gets no follow-up questions."""
    return (
        "You are DeepCode running as an unattended background agent.\n"
        "Nobody will answer questions during this run.\n\n"
        f"Issue #{issue.number}: {issue.title}\n"
        f"URL: {issue.url}\n\n"
        "# Issue\n"
        f"{_bounded_body(issue.body)}\n\n"
        "# Working agreement\n"
        "- Work only on this issue; do not refactor unrelated code.\n"
        "- Read AGENTS.md/CLAUDE.md and follow the repository conventions.\n"
        "- Implement the change and add or update tests.\n"
        "- Run the relevant tests and capture the exact commands and results.\n"
        "- Do not create branches, commit, push, or open pull requests; the\n"
        "  harness does that after you finish.\n"
        "- If the issue is underspecified or unsafe, make no changes and say\n"
        "  exactly what is missing.\n"
        "- Finish with a concise summary: what changed, why, and the\n"
        "  verification evidence.\n"
    )


def usage_tokens(usage: dict[str, int] | None) -> int:
    if not usage:
        return 0
    return max(0, int(usage.get("prompt_tokens", 0))) + max(
        0, int(usage.get("completion_tokens", 0))
    )


def over_budget(usage: dict[str, int] | None, limit: int) -> bool:
    return limit > 0 and usage_tokens(usage) > limit


def parse_exec_log(text: str, exit_code: int) -> TurnOutcome:
    """Read the v2 NDJSON stream into the last terminal Turn outcome."""
    status = "no_result"
    final_text = ""
    usage: dict[str, int] | None = None
    error = ""
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        kind = event.get("type")
        if kind == "turn.completed":
            status = "completed"
            final_text = str(event.get("finalText") or "")
            usage = _int_usage(event.get("usage"))
        elif kind == "turn.failed":
            status = "failed"
            detail = event.get("error") or {}
            error = str(detail.get("message") or "turn failed")
            usage = _int_usage(event.get("usage")) or usage
        elif kind == "turn.cancelled":
            status = "cancelled"
    return TurnOutcome(
        exit_code=exit_code,
        status=status,
        final_text=final_text,
        usage=usage,
        error=error,
    )


def _int_usage(value: Any) -> dict[str, int] | None:
    if not isinstance(value, dict):
        return None
    parsed: dict[str, int] = {}
    for key, raw in value.items():
        try:
            parsed[str(key)] = int(raw)
        except (TypeError, ValueError):
            continue
    return parsed


def active_run_count(runs: list[dict[str, Any]], current_id: str) -> int:
    """Count in-progress runs of this workflow other than the current one."""
    count = 0
    for run in runs:
        if str(run.get("databaseId", "")) == str(current_id):
            continue
        if str(run.get("status", "in_progress")) == "in_progress":
            count += 1
    return count


def pr_title(issue: Issue) -> str:
    title = issue.title.strip() or f"issue #{issue.number}"
    return f"agent: {title}"


def pr_body(issue: Issue, outcome: TurnOutcome, branch: str) -> str:
    summary = outcome.final_text.strip() or "(no final summary was produced)"
    if len(summary) > MAX_SUMMARY_CHARS:
        summary = summary[:MAX_SUMMARY_CHARS] + "\n\n[summary truncated]"
    used = usage_tokens(outcome.usage)
    return (
        f"Closes #{issue.number}\n\n"
        "## Summary\n\n"
        f"{summary}\n\n"
        "## Verification\n\n"
        "- Headless DeepCode turn completed.\n"
        f"- Model usage: {used:,} tokens "
        "(prompt + completion, as reported by the provider).\n"
        f"- Branch: `{branch}`\n\n"
        "> Generated by the DeepCode background agent from "
        f"`{READY_LABEL}`. Review, run the full suite, and squash-merge "
        "when ready.\n"
    )


def comment_body(
    *,
    branch: str,
    pr_url: str = "",
    outcome: TurnOutcome | None = None,
    note: str = "",
) -> str:
    lines = [f"DeepCode background agent finished on branch `{branch}`."]
    if pr_url:
        lines.append(f"Draft PR: {pr_url}")
    if note:
        lines.append("")
        lines.append(note)
    if outcome is not None:
        lines.append("")
        lines.append(
            f"- status: `{outcome.status}` · tokens: {usage_tokens(outcome.usage):,}"
        )
        if outcome.error:
            lines.append(f"- error: {outcome.error[:500]}")
    body = "\n".join(lines)
    return body[:MAX_COMMENT_CHARS]


def run_command(
    command: list[str],
    *,
    cwd: str | Path | None = None,
    input_text: str | None = None,
    timeout: float | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        cwd=str(cwd) if cwd is not None else None,
        input=input_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
        env=env,
        **hidden_console_kwargs(),
    )


class GitHub:
    """The ``gh`` surface used by the glue, with an injectable runner."""

    def __init__(self, repo: str, runner=run_command) -> None:
        self.repo = repo
        self._run = runner

    def fetch_issue(self, number: int) -> Issue:
        result = self._run(
            [
                "gh",
                "issue",
                "view",
                str(number),
                "--repo",
                self.repo,
                "--json",
                "number,title,body,url,labels",
            ]
        )
        if result.returncode != 0:
            raise DeliveryError(f"gh issue view failed: {result.stderr.strip()[:500]}")
        return issue_from_payload(json.loads(result.stdout))

    def comment(self, number: int, body: str) -> None:
        result = self._run(
            [
                "gh",
                "issue",
                "comment",
                str(number),
                "--repo",
                self.repo,
                "--body-file",
                "-",
            ],
            input_text=body,
        )
        if result.returncode != 0:
            raise DeliveryError(
                f"gh issue comment failed: {result.stderr.strip()[:500]}"
            )

    def open_draft_pr(self, *, head: str, base: str, title: str, body: str) -> str:
        result = self._run(
            [
                "gh",
                "pr",
                "create",
                "--repo",
                self.repo,
                "--draft",
                "--head",
                head,
                "--base",
                base,
                "--title",
                title,
                "--body-file",
                "-",
            ],
            input_text=body,
        )
        if result.returncode != 0:
            raise DeliveryError(f"gh pr create failed: {result.stderr.strip()[:500]}")
        url = result.stdout.strip().splitlines()
        return url[-1].strip() if url else ""

    def in_progress_runs(
        self, workflow: str = "background-agent.yml"
    ) -> list[dict[str, Any]]:
        result = self._run(
            [
                "gh",
                "run",
                "list",
                "--repo",
                self.repo,
                "--workflow",
                workflow,
                "--status",
                "in_progress",
                "--limit",
                "20",
                "--json",
                "databaseId,status",
            ]
        )
        if result.returncode != 0:
            return []
        try:
            payload = json.loads(result.stdout)
        except json.JSONDecodeError:
            return []
        return payload if isinstance(payload, list) else []


def default_branch(gh: GitHub) -> str:
    result = gh._run(
        [
            "gh",
            "repo",
            "view",
            gh.repo,
            "--json",
            "defaultBranchRef",
        ]
    )
    if result.returncode == 0:
        try:
            ref = json.loads(result.stdout).get("defaultBranchRef") or {}
            name = str(ref.get("name") or "").strip()
            if name:
                return name
        except json.JSONDecodeError:
            pass
    return "main"


def git(args: list[str], *, cwd: str | Path) -> subprocess.CompletedProcess[str]:
    result = run_command(["git", *args], cwd=cwd)
    if result.returncode != 0:
        raise DeliveryError(
            f"git {' '.join(args)} failed: {result.stderr.strip()[:500]}"
        )
    return result


def working_tree_status(workspace: str | Path) -> str:
    result = run_command(["git", "status", "--porcelain"], cwd=workspace)
    if result.returncode != 0:
        raise DeliveryError(f"git status failed: {result.stderr.strip()[:500]}")
    return result.stdout.strip()


_TURN_RUNNER = (
    "import sys; from cli.exec_cli import main; raise SystemExit(main(sys.argv[1:]))"
)


def turn_command(
    prompt: str,
    *,
    workspace: str,
    model: str | None,
    connection: str | None,
    max_iterations: int,
    permission_mode: str | None = "bypass",
    access: str | None = None,
) -> list[str]:
    command = [
        sys.executable,
        "-c",
        _TURN_RUNNER,
        "--workspace",
        workspace,
        "--trust",
        "--json-events",
        "v2",
        "--max-iterations",
        str(max_iterations),
    ]
    if permission_mode:
        command.extend(["--permission-mode", permission_mode])
    if access:
        command.extend(["--access", access])
    if connection:
        command.extend(["--connection", connection])
    if model:
        command.extend(["--model", model])
    command.append(prompt)
    return command


def run_turn(
    prompt: str,
    *,
    workspace: str,
    model: str | None,
    connection: str | None,
    max_iterations: int,
    timeout_s: int,
    permission_mode: str | None = "bypass",
    access: str | None = None,
    runner=run_command,
) -> TurnOutcome:
    repo_root = str(Path(__file__).resolve().parent.parent)
    env = dict(os.environ)
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = repo_root + (os.pathsep + existing if existing else "")
    command = turn_command(
        prompt,
        workspace=workspace,
        model=model,
        connection=connection,
        max_iterations=max_iterations,
        permission_mode=permission_mode,
        access=access,
    )
    try:
        result = runner(
            command,
            cwd=workspace,
            timeout=timeout_s,
            env=env,
        )
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout or ""
        if isinstance(stdout, bytes):
            stdout = stdout.decode("utf-8", "replace")
        outcome = parse_exec_log(stdout, 124)
        return TurnOutcome(
            exit_code=124,
            status="timeout",
            final_text=outcome.final_text,
            usage=outcome.usage,
            error=f"turn exceeded {timeout_s}s",
            timed_out=True,
        )
    outcome = parse_exec_log(result.stdout or "", result.returncode)
    tail = (result.stderr or "").strip().splitlines()[-20:]
    return TurnOutcome(
        exit_code=outcome.exit_code,
        status=outcome.status,
        final_text=outcome.final_text,
        usage=outcome.usage,
        error=outcome.error,
        stderr_tail="\n".join(tail),
    )


def write_trace(workspace: str, payload: dict[str, Any]) -> Path:
    """Keep a local, uncommitted record of each run under the user profile."""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    issue = payload.get("issue", {}).get("number", "unknown")
    directory = Path.home() / ".deepcode" / "background-agent-runs"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"issue-{issue}-{stamp}.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _add_common_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--issue", type=int, help="GitHub issue number.")
    parser.add_argument(
        "--issue-json",
        metavar="PATH",
        help="Read the issue payload from a JSON file instead of gh.",
    )
    parser.add_argument(
        "--repo",
        default=os.environ.get("GITHUB_REPOSITORY", ""),
        help="owner/name (default: GITHUB_REPOSITORY).",
    )
    parser.add_argument(
        "--workspace",
        default=os.getcwd(),
        help="Repository checkout to work in (default: cwd).",
    )
    parser.add_argument(
        "--base",
        default="",
        help="Target branch (default: repository default branch).",
    )
    parser.add_argument(
        "--model",
        default=os.environ.get("DEEPCODE_BACKGROUND_MODEL", ""),
        help="Model id override.",
    )
    parser.add_argument(
        "--connection",
        default=os.environ.get("DEEPCODE_BACKGROUND_CONNECTION", ""),
        help="Named LLM connection override.",
    )
    parser.add_argument(
        "--max-iterations",
        type=int,
        default=DEFAULT_MAX_ITERATIONS,
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_TURN_TIMEOUT_S,
        help="Wall-clock cap for the Turn, in seconds.",
    )
    parser.add_argument(
        "--token-budget",
        type=int,
        default=int(os.environ.get("BACKGROUND_AGENT_TOKEN_BUDGET", "0")),
        help="Refuse delivery above this many tokens (0 = no cap).",
    )
    parser.add_argument(
        "--max-concurrent",
        type=int,
        default=int(
            os.environ.get("BACKGROUND_AGENT_MAX_CONCURRENT", "0")
            or DEFAULT_MAX_CONCURRENT
        ),
        help="Refuse to start above this many in-progress runs (0 = no cap).",
    )
    parser.add_argument(
        "--label",
        default=READY_LABEL,
        help="Queue label an issue must carry.",
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--no-deliver", action="store_true")
    parser.add_argument(
        "--allow-dirty",
        action="store_true",
        help="Accept a dirty checkout at start (default: refuse).",
    )


def _load_issue(args: argparse.Namespace, gh: GitHub | None) -> Issue:
    if args.issue_json:
        payload = json.loads(Path(args.issue_json).read_text(encoding="utf-8"))
        return issue_from_payload(payload)
    if gh is None or args.issue is None:
        raise DeliveryError("provide --issue or --issue-json")
    return gh.fetch_issue(args.issue)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="deepcode background-agent",
        description="Run one ready-for-agent issue and deliver a draft PR.",
    )
    _add_common_arguments(parser)
    args = parser.parse_args(argv)

    workspace = str(Path(args.workspace).expanduser().resolve())
    gh = GitHub(args.repo) if args.repo else None
    try:
        issue = _load_issue(args, gh)
    except (DeliveryError, OSError, KeyError, ValueError) as exc:
        print(f"background-agent: {exc}", file=sys.stderr)
        return EXIT_DELIVERY_FAILED

    if not is_eligible(issue, args.label):
        print(
            f"background-agent: issue #{issue.number} is not labeled "
            f"{args.label!r}; refusing to start",
            file=sys.stderr,
        )
        return EXIT_INELIGIBLE

    base = args.base or (default_branch(gh) if gh is not None else "main")
    branch = branch_name(issue)

    if args.dry_run:
        print(build_prompt(issue))
        print(f"--- branch={branch} base={base}")
        return EXIT_OK

    if not args.allow_dirty and working_tree_status(workspace):
        print(
            "background-agent: checkout is dirty; refusing to start",
            file=sys.stderr,
        )
        return EXIT_DIRTY

    if (
        gh is not None
        and args.max_concurrent > 0
        and os.environ.get("GITHUB_ACTIONS") == "true"
    ):
        active = active_run_count(
            gh.in_progress_runs(),
            os.environ.get("GITHUB_RUN_ID", ""),
        )
        if active >= args.max_concurrent:
            message = (
                f"skipped: {active} background-agent runs already in "
                f"progress (cap {args.max_concurrent})"
            )
            print(f"background-agent: {message}", file=sys.stderr)
            if not args.no_deliver:
                gh.comment(issue.number, message)
            return EXIT_GUARD

    outcome = run_turn(
        build_prompt(issue),
        workspace=workspace,
        model=args.model or None,
        connection=args.connection or None,
        max_iterations=args.max_iterations,
        timeout_s=args.timeout,
    )
    trace = {
        "issue": {"number": issue.number, "title": issue.title},
        "branch": branch,
        "status": outcome.status,
        "exitCode": outcome.exit_code,
        "usage": outcome.usage,
        "error": outcome.error,
        "stderrTail": outcome.stderr_tail,
        "finalText": outcome.final_text,
        "delivered": False,
    }

    if not outcome.completed:
        reason = outcome.error or outcome.stderr_tail or "turn failed"
        note = f"Run did not complete: {reason[:1000]}"
        print(f"background-agent: {note}", file=sys.stderr)
        if gh is not None and not args.no_deliver:
            try:
                gh.comment(
                    issue.number,
                    comment_body(branch=branch, outcome=outcome, note=note),
                )
            except DeliveryError as exc:
                print(f"background-agent: {exc}", file=sys.stderr)
        trace["comment"] = note
        write_trace(workspace, trace)
        return EXIT_RUN_FAILED

    if over_budget(outcome.usage, args.token_budget):
        note = (
            f"Refused delivery: run used {usage_tokens(outcome.usage):,} "
            f"tokens, above the {args.token_budget:,} budget."
        )
        print(f"background-agent: {note}", file=sys.stderr)
        if gh is not None and not args.no_deliver:
            try:
                gh.comment(
                    issue.number,
                    comment_body(branch=branch, outcome=outcome, note=note),
                )
            except DeliveryError as exc:
                print(f"background-agent: {exc}", file=sys.stderr)
        trace["comment"] = note
        write_trace(workspace, trace)
        return EXIT_GUARD

    if not working_tree_status(workspace):
        note = "Turn completed but produced no file changes."
        print(f"background-agent: {note}", file=sys.stderr)
        if gh is not None and not args.no_deliver:
            gh.comment(
                issue.number,
                comment_body(branch=branch, outcome=outcome, note=note),
            )
        trace["comment"] = note
        write_trace(workspace, trace)
        return EXIT_RUN_FAILED

    if args.no_deliver:
        print(
            f"background-agent: run completed; delivery skipped "
            f"(branch would be {branch})"
        )
        write_trace(workspace, trace)
        return EXIT_OK

    try:
        if gh is None:
            raise DeliveryError("--repo is required for delivery")
        git(["checkout", "-b", branch], cwd=workspace)
        git(["add", "-A"], cwd=workspace)
        git(
            [
                "commit",
                "-m",
                f"agent: resolve #{issue.number} — {issue.title}",
            ],
            cwd=workspace,
        )
        git(["push", "-u", "origin", branch], cwd=workspace)
        pr_url = gh.open_draft_pr(
            head=branch,
            base=base,
            title=pr_title(issue),
            body=pr_body(issue, outcome, branch),
        )
        gh.comment(
            issue.number,
            comment_body(branch=branch, pr_url=pr_url, outcome=outcome),
        )
        trace["delivered"] = True
        trace["prUrl"] = pr_url
        trace_path = write_trace(workspace, trace)
        print(f"background-agent: draft PR {pr_url}")
        print(f"background-agent: trace {trace_path}")
        return EXIT_OK
    except DeliveryError as exc:
        print(f"background-agent: delivery failed: {exc}", file=sys.stderr)
        trace["deliveryError"] = str(exc)
        write_trace(workspace, trace)
        return EXIT_DELIVERY_FAILED


if __name__ == "__main__":
    raise SystemExit(main())
