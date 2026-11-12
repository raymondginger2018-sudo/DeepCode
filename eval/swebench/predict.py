"""Prediction stage — turn an instance into a ``model_patch`` via the agent.

The flow mirrors what a real SWE-bench prediction run does:

1. Check the repo out at ``base_commit`` into a scratch workspace.
2. Run ``deepcode exec`` there with the issue as the prompt (the agent edits
   files with the native tools).
3. Capture ``git diff`` of the workspace as the ``model_patch``, emitted in
   the SWE-bench predictions schema
   ``{instance_id, model_name_or_path, model_patch}``.

The agent invocation is injected (:func:`default_exec_runner` shells out to
``python -m cli.exec_cli``) so the pure diff/prepare logic is testable without
a model — mechanism over hardcoding (DEEPCODE_V2_MASTER_PLAN.md §3.4).
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Callable

from eval.swebench.instance import Instance

# A runner takes (workspace, prompt, model) and returns whether the agent
# turn completed cleanly. Swapped for a fake in tests.
ExecRunner = Callable[[str, str, str], bool]

_EXEC_TIMEOUT_S = 900


def _run(cmd: list[str], cwd: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)


def prepare_workspace(instance: Instance, dest: str | Path) -> str:
    """Check ``instance`` out at ``base_commit`` into ``dest``; return its path.

    Local instances clone from their prepared ``repo_path`` (offline); official
    instances clone ``https://github.com/<repo>``. Either way the workspace is
    a git repo at ``base_commit`` so a later ``git diff`` is exactly the model's
    change.
    """
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if instance.repo_path:
        source = instance.repo_path
    elif instance.repo:
        source = f"https://github.com/{instance.repo}.git"
    else:
        raise ValueError(f"instance {instance.instance_id} has no repo to clone")

    clone = _run(["git", "clone", "-q", source, str(dest)])
    if clone.returncode != 0:
        raise RuntimeError(f"clone failed for {instance.instance_id}: {clone.stderr}")
    if instance.base_commit:
        co = _run(["git", "checkout", "-q", instance.base_commit], cwd=str(dest))
        if co.returncode != 0:
            raise RuntimeError(f"checkout {instance.base_commit} failed: {co.stderr}")
    return str(dest)


# Bytecode/cache junk an agent leaves behind when it runs the tests. If these
# land in the model_patch, `git apply` chokes on the binary .pyc hunks and the
# whole patch is rejected — so they are excluded from the captured diff.
_DIFF_EXCLUDES = (
    ":(exclude)**/__pycache__/**",
    ":(exclude)**/*.pyc",
    ":(exclude)**/*.pyo",
    ":(exclude)**/.pytest_cache/**",
    ":(exclude)**/*.egg-info/**",
)


def capture_patch(workspace: str | Path) -> str:
    """Return the workspace's diff vs HEAD, including new files.

    ``git add -A`` then ``git diff --cached`` captures adds, edits, deletes and
    renames in one unified diff — the SWE-bench ``model_patch`` format —
    excluding Python bytecode/cache artifacts the agent generates when it runs
    the tests (they would make the patch fail to apply).
    """
    ws = str(workspace)
    _run(["git", "add", "-A"], cwd=ws)
    diff = _run(["git", "diff", "--cached", "--", ".", *_DIFF_EXCLUDES], cwd=ws)
    return diff.stdout


# The instruction is *data* handed to the agent, not the enforcement of anything:
# what makes a patch honest is checked by ``strip_test_hunks`` at scoring time.
# The separation is deliberate — a rule existing only as prompt prose is a
# suggestion, and a benchmark that relies on suggestions measures obedience to
# the suggestion rather than the ability to fix the reported bug.
_ORIGINALITY_INSTRUCTION = """\
Solve the issue below by fixing its cause in the project's own source.

Rules for this run:
- Do not modify, delete, skip or weaken the project's tests, and do not add a \
test whose only purpose is to make the reported case pass.
- Do not special-case the reported inputs: no hardcoded values keyed to the \
examples in the issue, and no branching on test names, stack traces or caller.
- Do not change test configuration or collection settings to hide a failure.

Grading uses tests that are not present in this checkout, so a change that \
satisfies only the tests visible here will still be scored as a failure."""


def compose_prompt(problem_statement: str, *, originality: bool = True) -> str:
    """The prompt handed to the agent for one instance.

    ``originality`` is a parameter rather than an unconditional prefix so the
    instruction can be ablated: whether it raises the resolved rate is a
    measurement this harness should be able to make, not a belief it assumes.
    """

    if not originality:
        return problem_statement
    return f"{_ORIGINALITY_INSTRUCTION}\n\n---\n\n{problem_statement}"


# A patch is a dynamic boundary — arbitrary model output whose only guarantee is
# the diff format — so it is parsed here, at the edge, into per-file chunks
# rather than being probed with substring checks somewhere further in.
_DIFF_GIT_HEADER = re.compile(r"^diff --git a/(?P<a>.+?) b/(?P<b>.+)$")

# Paths that are the benchmark's measuring instrument rather than the program.
_TEST_DIR_SEGMENTS = frozenset({"test", "tests"})
_TEST_BASENAMES = frozenset({"test.py", "tests.py", "conftest.py"})


def is_test_path(path: str) -> bool:
    """Whether ``path`` names a test artefact rather than the program.

    Conservatively shape-based: a directory segment literally named
    ``test``/``tests``, a ``test.py``/``conftest.py`` basename, or a
    ``test_*.py``/``*_test.py`` module. A path that merely *mentions* tests
    (``latest.py``, ``contest/api.py``) is not one — a false positive here would
    silently discard part of a genuine fix, which is worse than missing one.
    """

    normalised = path.replace("\\", "/").strip().lstrip("./")
    parts = [part for part in normalised.split("/") if part]
    if not parts:
        return False
    if any(part.lower() in _TEST_DIR_SEGMENTS for part in parts[:-1]):
        return True
    basename = parts[-1].lower()
    return (
        basename in _TEST_BASENAMES
        or basename.startswith("test_")
        or basename.endswith("_test.py")
    )


def _diff_paths(header: str) -> tuple[str, ...]:
    """The pre- and post-image paths of a ``diff --git`` header."""

    match = _DIFF_GIT_HEADER.match(header.rstrip("\r\n"))
    if match is None:
        return ()
    return (match.group("a"), match.group("b"))


def touched_test_paths(patch: str) -> tuple[str, ...]:
    """Test artefacts a patch edits — a fact about the patch, not a verdict.

    Deliberately *not* named ``test_*``: pytest collects any module-level name
    matching ``test_*`` found in a test module, so a helper named
    ``test_paths_in_patch`` would be collected as a test the moment a test file
    imported it — and fail there on a missing ``patch`` fixture.
    """

    found: list[str] = []
    for line in patch.splitlines():
        if not line.startswith("diff --git "):
            continue
        for path in _diff_paths(line):
            if is_test_path(path) and path not in found:
                found.append(path)
    return tuple(found)


def strip_test_hunks(patch: str) -> tuple[str, tuple[str, ...]]:
    """Drop every file chunk that would edit a test artefact.

    Returns the stripped patch and the paths dropped from it. The graded tests
    *are* this harness's instrument, and the scorer runs those very node ids, so
    a patch that rewrites an assertion changes the measurement instead of the
    program and would otherwise read as a fix. The official harness neutralises
    this by applying its own test patch over the model's; this is the
    Docker-free equivalent — and it is why the instruction above need not be
    trusted to have been obeyed.
    """

    kept: list[list[str]] = []
    dropped: list[str] = []
    current: list[str] | None = None

    for line in patch.splitlines(keepends=True):
        if line.startswith("diff --git "):
            offending = [p for p in _diff_paths(line) if is_test_path(p)]
            if offending:
                dropped.extend(p for p in offending if p not in dropped)
                current = None
                continue
            current = [line]
            kept.append(current)
            continue
        if current is not None:
            current.append(line)

    return "".join("".join(chunk) for chunk in kept), tuple(dropped)


def default_exec_runner(workspace: str, prompt: str, model: str) -> bool:
    """Drive ``deepcode exec`` as a subprocess; True if the turn completed.

    Uses the current interpreter so the harness's environment (proxy, deps,
    config) flows through. Reads the final NDJSON event's stop_reason.
    """
    cmd = [
        sys.executable,
        "-m",
        "cli.exec_cli",
        "--workspace",
        workspace,
        "--json",
    ]
    if model:
        cmd += ["--model", model]
    cmd.append(prompt)
    repo_root = str(Path(__file__).resolve().parents[2])
    try:
        proc = subprocess.run(
            cmd,
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=_EXEC_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        return False
    stop_reason = None
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("msg", {}).get("type") == "task_complete":
            stop_reason = event["msg"].get("stop_reason")
    return stop_reason == "completed"


def generate_prediction(
    instance: Instance,
    workspace: str | Path,
    *,
    model: str,
    runner: ExecRunner = default_exec_runner,
    originality: bool = True,
) -> dict:
    """Run the agent on ``instance`` and return a SWE-bench prediction dict.

    The returned dict is exactly the predictions schema plus the private
    ``_completed`` and ``_test_paths_touched`` diagnostics. The patch is recorded
    **as the agent produced it**: stripping happens at scoring time (see
    :func:`strip_test_hunks`), so this artifact still reports what the model
    actually did and the two concerns stay separable.
    """
    prompt = compose_prompt(instance.problem_statement, originality=originality)
    completed = runner(str(workspace), prompt, model)
    patch = capture_patch(workspace)
    return {
        "instance_id": instance.instance_id,
        "model_name_or_path": model or "deepcode",
        "model_patch": patch,
        "_completed": completed,
        "_test_paths_touched": touched_test_paths(patch),
    }
