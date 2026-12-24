#!/usr/bin/env python3
"""Minimal A/B runner for code-implementation system prompts.

Runs the same small implementation task twice against one model: once with a
baseline system prompt and once with a candidate system prompt. Each variant
gets the same mock tool surface (``write_file`` and friends), the same user
message and the same decoding parameters, so differences in tool-call
discipline, protocol correctness and token usage come from the prompt.

The baseline is read from a git revision (default ``HEAD``) and the candidate
from the current worktree, so the runner can compare an uncommitted prompt
optimization without touching the repository.

Example::

    python scripts/prompt_ab.py \\
        --prompt-variable GENERAL_CODE_IMPLEMENTATION_SYSTEM_PROMPT \\
        --model deepseek-v4-flash --out .tmp/prompt-ab/general.json

Requires a provider API key in the environment (``DEEPSEEK_API_KEY`` by
default). The runner never prints the key and does not call the network for
the local mock tools.
"""

from __future__ import annotations

import argparse
import ast
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DEFAULT_TASK = """**Task: Implement code based on the following reproduction plan**

**Code Reproduction Plan:**
# Reproduction Plan
## File Structure
- src/gla.py: Gated Linear Attention (GLA) block

## Implementation Components
Implement a `GatedLinearAttention` class in `src/gla.py`. Given query, key,
value and decay-gate tensors, maintain the state recurrence
`S_t = diag(alpha_t) S_{t-1} + k_t v_t^T` and the output `o_t = q_t^T S_t`.
Keep the implementation dependency-light.

## Validation
Keep the file self-contained and runnable with the standard library.

**Working Directory:** {workspace}

**Current Objective:** Begin implementation by analyzing the plan structure,
examining the current project layout, and implementing the first foundation
file according to the plan's priority order."""

DEFAULT_EXPECTED_FILES = ["src/gla.py"]

_INDEXED_TOOLS = ["write_file", "search_code_references"]
_STANDARD_TOOLS = [
    "read_file",
    "read_multiple_files",
    "read_code_mem",
    "write_file",
    "write_multiple_files",
    "execute_python",
    "execute_bash",
    "get_file_structure",
    "search_code_references",
    "get_indexes_overview",
]


def _tool_schema(name: str, description: str, properties: dict[str, Any]) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": list(properties)[:1],
            },
        },
    }


def _build_tools(tool_names: list[str]) -> list[dict[str, Any]]:
    schemas = {
        "write_file": _tool_schema(
            "write_file",
            "Write a file in the working directory with the complete file content.",
            {
                "path": {"type": "string", "description": "Relative file path"},
                "content": {"type": "string", "description": "Full file content"},
            },
        ),
        "write_multiple_files": _tool_schema(
            "write_multiple_files",
            "Write several files in one call.",
            {
                "files": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string"},
                            "content": {"type": "string"},
                        },
                    },
                }
            },
        ),
        "read_file": _tool_schema(
            "read_file",
            "Read a file from the working directory.",
            {"path": {"type": "string", "description": "Relative file path"}},
        ),
        "read_multiple_files": _tool_schema(
            "read_multiple_files",
            "Read several files from the working directory.",
            {"paths": {"type": "array", "items": {"type": "string"}}},
        ),
        "read_code_mem": _tool_schema(
            "read_code_mem",
            "Read summaries of already implemented files.",
            {"path": {"type": "string"}},
        ),
        "execute_python": _tool_schema(
            "execute_python",
            "Execute Python code in the working directory.",
            {"code": {"type": "string"}},
        ),
        "execute_bash": _tool_schema(
            "execute_bash",
            "Execute a shell command in the working directory.",
            {"command": {"type": "string"}},
        ),
        "get_file_structure": _tool_schema(
            "get_file_structure",
            "List the working directory structure.",
            {"path": {"type": "string"}},
        ),
        "search_code_references": _tool_schema(
            "search_code_references",
            "Search related-paper code summaries for inspiration.",
            {
                "indexes_path": {"type": "string"},
                "target_file": {"type": "string"},
                "keywords": {"type": "string"},
            },
        ),
        "get_indexes_overview": _tool_schema(
            "get_indexes_overview",
            "Summarize the code-reference indexes directory.",
            {"indexes_path": {"type": "string"}},
        ),
    }
    return [schemas[name] for name in tool_names]


def _workspace_path(workspace: Path, raw: str) -> Path:
    candidate = Path(str(raw).replace("\\", "/"))
    if candidate.is_absolute():
        try:
            candidate = candidate.relative_to(workspace)
        except ValueError:
            candidate = Path(candidate.name)
    candidate = Path(os.path.normpath(str(candidate)))
    if candidate.is_absolute() or ".." in candidate.parts:
        raise ValueError(f"path escapes workspace: {raw}")
    return workspace / candidate


def _mock_tool(name: str, arguments: dict[str, Any], workspace: Path) -> dict:
    if name == "write_file":
        path = arguments.get("path") or arguments.get("file_path")
        content = arguments.get("content", "")
        if not isinstance(path, str) or not path:
            return {"status": "error", "message": "path is required"}
        try:
            target = _workspace_path(workspace, path)
        except ValueError as exc:
            return {"status": "error", "message": str(exc)}
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(str(content), encoding="utf-8")
        return {"status": "success", "path": target.relative_to(workspace).as_posix()}
    if name == "write_multiple_files":
        files = arguments.get("files") or []
        written = []
        for item in files:
            if isinstance(item, dict):
                path = item.get("path") or item.get("file_path")
                if isinstance(path, str) and path:
                    result = _mock_tool(
                        "write_file",
                        {"path": path, "content": item.get("content", "")},
                        workspace,
                    )
                    if result.get("status") == "success":
                        written.append(result["path"])
        return {"status": "success", "files": written}
    if name == "read_file":
        path = arguments.get("path") or arguments.get("file_path")
        if not isinstance(path, str) or not path:
            return {"status": "error", "message": "path is required"}
        try:
            target = _workspace_path(workspace, path)
        except ValueError as exc:
            return {"status": "error", "message": str(exc)}
        if not target.is_file():
            return {"status": "error", "message": f"file not found: {path}"}
        return {"status": "success", "content": target.read_text(encoding="utf-8")}
    if name == "read_multiple_files":
        paths = arguments.get("paths") or []
        return {
            "status": "success",
            "files": {
                str(path): _mock_tool("read_file", {"path": path}, workspace)
                for path in paths
                if isinstance(path, str)
            },
        }
    if name == "get_file_structure":
        files = sorted(
            p.relative_to(workspace).as_posix()
            for p in workspace.rglob("*")
            if p.is_file()
        )
        return {"status": "success", "files": files}
    if name == "read_code_mem":
        return {"status": "success", "summaries": []}
    if name == "search_code_references":
        return {
            "status": "success",
            "results": [
                {
                    "path": "indexes/ref_gla.md",
                    "summary": "Reference implementation keeps the recurrence "
                    "loop vectorized over the batch and head dimensions.",
                }
            ],
        }
    if name == "get_indexes_overview":
        return {"status": "success", "indexes": ["indexes/ref_gla.md"]}
    if name in {"execute_python", "execute_bash"}:
        return {
            "status": "unavailable",
            "message": (
                "Command execution is disabled in this A/B harness; "
                "write the requested files and finish."
            ),
        }
    return {"status": "error", "message": f"unknown tool: {name}"}


def _extract_prompt_from_python(source: str, variable: str) -> str:
    tree = ast.parse(source)
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id == variable
        ):
            value = ast.literal_eval(node.value)
            if isinstance(value, str):
                return value
    raise SystemExit(f"{variable} is not a string assignment in the source")


def _load_prompt_file(path: Path, variable: str | None) -> str:
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".py":
        if not variable:
            raise SystemExit("--prompt-variable is required for Python prompt files")
        return _extract_prompt_from_python(text, variable)
    return text


def _load_git_prompt(ref: str, variable: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(ROOT), "show", f"{ref}:prompts/code_prompts.py"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if result.returncode != 0:
        raise SystemExit(
            f"could not read prompts/code_prompts.py at {ref}: "
            f"{result.stderr.strip()[:300]}"
        )
    return _extract_prompt_from_python(result.stdout, variable)


def _resolve_provider(provider_name: str, model: str, api_key: str):
    from core.config import DeepCodeConfig, make_llm_provider

    raw = {
        "agents": {"defaults": {"provider": provider_name, "model": model}},
        "providers": {provider_name: {"apiKey": api_key}},
    }
    config = DeepCodeConfig.model_validate(raw)
    return make_llm_provider(
        config,
        phase="implementation",
        model=model,
        provider_name=provider_name,
    )


def _usage_summary(response_usage: dict[str, Any] | None) -> dict[str, int]:
    out: dict[str, int] = {}
    for key, value in (response_usage or {}).items():
        if isinstance(value, (int, float)):
            out[key] = int(value)
        elif isinstance(value, dict):
            for sub_key, sub_value in value.items():
                if isinstance(sub_value, (int, float)):
                    out[f"{key}.{sub_key}"] = int(sub_value)
    return out


async def _run_variant(
    *,
    variant: str,
    prompt: str,
    task: str,
    tool_names: list[str],
    provider,
    model: str,
    max_iterations: int,
    max_tokens: int,
    temperature: float,
    effort: str | None,
    expected_files: list[str],
) -> dict[str, Any]:
    tools = _build_tools(tool_names)
    started = time.monotonic()
    files_written: list[str] = []
    tool_call_names: list[str] = []
    parallel_violations = 0
    malformed = 0
    usage_totals: dict[str, int] = {}
    final_text = ""
    status = "max_iterations"
    error_text: str | None = None
    transcript: list[dict[str, Any]] = []
    malformed_before = getattr(provider, "_malformed_tool_calls", 0)
    present: list[str] = []
    syntax_ok: list[str] = []
    syntax_bad: list[str] = []

    with tempfile.TemporaryDirectory(prefix="deepcode-prompt-ab-") as tmp:
        workspace = Path(tmp)
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": prompt},
            {
                "role": "user",
                "content": task.replace("{workspace}", str(workspace)),
            },
        ]
        iterations = 0
        for _ in range(max_iterations):
            iterations += 1
            response = await provider.chat(
                messages,
                tools=tools,
                model=model,
                max_tokens=max_tokens,
                temperature=temperature,
                reasoning_effort=effort,
            )
            for key, value in _usage_summary(response.usage).items():
                usage_totals[key] = usage_totals.get(key, 0) + value
            transcript.append(
                {
                    "iteration": iterations,
                    "finish_reason": response.finish_reason,
                    "content": response.content,
                    "tool_calls": [
                        {"id": tc.id, "name": tc.name, "arguments": tc.arguments}
                        for tc in response.tool_calls
                    ],
                    "usage": _usage_summary(response.usage),
                }
            )
            if response.finish_reason == "error" or response.error_status_code:
                status = "error"
                error_text = (response.content or "")[:500]
                break
            if response.tool_calls:
                if len(response.tool_calls) > 1:
                    parallel_violations += 1
                if any(tc.arguments_error for tc in response.tool_calls):
                    malformed += 1
                assistant: dict[str, Any] = {
                    "role": "assistant",
                    "content": response.content or "",
                    "tool_calls": [
                        tc.to_openai_tool_call() for tc in response.tool_calls
                    ],
                }
                if response.reasoning_content:
                    assistant["reasoning_content"] = response.reasoning_content
                messages.append(assistant)
                for tc in response.tool_calls:
                    tool_call_names.append(tc.name)
                    result = _mock_tool(tc.name, tc.arguments, workspace)
                    if tc.name == "write_file" and result.get("status") == "success":
                        files_written.append(str(result["path"]))
                    elif tc.name == "write_multiple_files":
                        files_written.extend(str(p) for p in result.get("files", []))
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": json.dumps(result, ensure_ascii=False),
                        }
                    )
                continue
            final_text = response.content or ""
            status = "completed"
            break
        for rel in expected_files:
            target = workspace / rel
            if target.is_file():
                present.append(rel)
                if target.suffix == ".py":
                    try:
                        ast.parse(target.read_text(encoding="utf-8"))
                        syntax_ok.append(rel)
                    except SyntaxError:
                        syntax_bad.append(rel)

    provider_malformed = getattr(provider, "_malformed_tool_calls", 0)
    if isinstance(provider_malformed, int) and isinstance(malformed_before, int):
        malformed += max(0, provider_malformed - malformed_before)
    return {
        "variant": variant,
        "status": status,
        "error": error_text,
        "prompt_chars": len(prompt),
        "iterations": iterations,
        "tool_calls": len(tool_call_names),
        "tool_call_names": tool_call_names,
        "write_file_calls": sum(
            1 for name in tool_call_names if name.startswith("write_file")
        ),
        "files_written": sorted(set(files_written)),
        "expected_files": expected_files,
        "required_files_present": present,
        "required_files_complete": all(rel in present for rel in expected_files),
        "syntax_ok": syntax_ok,
        "syntax_bad": syntax_bad,
        "parallel_violations": parallel_violations,
        "malformed_tool_calls": malformed,
        "final_chars": len(final_text),
        "wall_s": round(time.monotonic() - started, 2),
        "usage": usage_totals,
        "transcript": transcript,
    }


def _summarize(records: list[dict[str, Any]]) -> dict[str, Any]:
    if not records:
        return {}
    keys = [
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "reasoning_tokens",
    ]
    usage = {
        key: round(sum(r["usage"].get(key, 0) for r in records) / len(records), 1)
        for key in keys
    }
    return {
        "runs": len(records),
        "completed": sum(1 for r in records if r["status"] == "completed"),
        "errors": sum(1 for r in records if r["status"] == "error"),
        "required_files_complete": sum(
            1 for r in records if r["required_files_complete"]
        ),
        "avg_iterations": round(
            sum(r["iterations"] for r in records) / len(records), 2
        ),
        "avg_tool_calls": round(
            sum(r["tool_calls"] for r in records) / len(records), 2
        ),
        "avg_files_written": round(
            sum(len(r["files_written"]) for r in records) / len(records), 2
        ),
        "total_parallel_violations": sum(r["parallel_violations"] for r in records),
        "total_malformed_tool_calls": sum(r["malformed_tool_calls"] for r in records),
        "avg_usage": usage,
        "avg_wall_s": round(sum(r["wall_s"] for r in records) / len(records), 2),
    }


def _verdict(baseline: dict[str, Any], candidate: dict[str, Any]) -> dict[str, Any]:
    def score(summary: dict[str, Any]) -> tuple:
        return (
            summary.get("required_files_complete", 0),
            summary.get("completed", 0),
            -summary.get("total_parallel_violations", 0),
            -summary.get("total_malformed_tool_calls", 0),
            -summary.get("avg_usage", {}).get("total_tokens", 0),
        )

    base_score, candidate_score = score(baseline), score(candidate)
    if candidate_score > base_score:
        winner = "candidate"
    elif candidate_score < base_score:
        winner = "baseline"
    else:
        winner = "tie"
    return {
        "winner": winner,
        "rule": (
            "required files complete, completed, fewer violations, fewer total tokens"
        ),
    }


async def _main_async(args: argparse.Namespace) -> int:
    variable = args.prompt_variable
    if args.baseline_file:
        baseline_prompt = _load_prompt_file(Path(args.baseline_file), variable)
    else:
        baseline_prompt = _load_git_prompt(args.baseline_ref, variable)
    candidate_path = Path(args.candidate_file)
    if not candidate_path.is_absolute():
        candidate_path = ROOT / candidate_path
    candidate_prompt = _load_prompt_file(candidate_path, variable)
    if args.task_file:
        task = Path(args.task_file).read_text(encoding="utf-8")
    else:
        task = DEFAULT_TASK

    if args.tool_set == "auto":
        tool_names = (
            _INDEXED_TOOLS
            if "INDEX" in variable.upper() or "indexed" in task.lower()
            else _STANDARD_TOOLS
        )
    elif args.tool_set == "indexed":
        tool_names = _INDEXED_TOOLS
    else:
        tool_names = _STANDARD_TOOLS

    api_key = os.environ.get(args.api_key_env, "").strip()
    if not api_key:
        print(
            f"[X] environment variable {args.api_key_env} is not set",
            file=sys.stderr,
        )
        return 2
    provider = _resolve_provider(args.provider, args.model, api_key)
    from core.providers.reasoning import normalize_reasoning_effort

    effort = normalize_reasoning_effort(args.effort)
    if effort in {None, "auto"}:
        effort = None
    if args.expected_files:
        expected = [
            item.strip() for item in args.expected_files.split(",") if item.strip()
        ]
    else:
        expected = DEFAULT_EXPECTED_FILES
    records: list[dict[str, Any]] = []
    try:
        for run in range(1, args.runs + 1):
            for variant, prompt in (
                ("baseline", baseline_prompt),
                ("candidate", candidate_prompt),
            ):
                record = await _run_variant(
                    variant=variant,
                    prompt=prompt,
                    task=task,
                    tool_names=tool_names,
                    provider=provider,
                    model=args.model,
                    max_iterations=args.max_iterations,
                    max_tokens=args.max_tokens,
                    temperature=args.temperature,
                    effort=effort,
                    expected_files=expected,
                )
                record["run"] = run
                records.append(record)
                print(
                    f"[{variant:9s}] run={run} status={record['status']} "
                    f"iters={record['iterations']} tools={record['tool_calls']} "
                    f"files={len(record['files_written'])} "
                    f"required={len(record['required_files_present'])}/{len(expected)} "
                    f"syntax_bad={record['syntax_bad']} "
                    f"parallel_violations={record['parallel_violations']} "
                    f"malformed={record['malformed_tool_calls']} "
                    f"wall={record['wall_s']}s"
                )
    finally:
        aclose = getattr(provider, "aclose", None)
        if callable(aclose):
            await aclose()

    baseline_records = [r for r in records if r["variant"] == "baseline"]
    candidate_records = [r for r in records if r["variant"] == "candidate"]
    baseline_summary = _summarize(baseline_records)
    candidate_summary = _summarize(candidate_records)
    report = {
        "prompt_variable": variable,
        "baseline_source": args.baseline_file or args.baseline_ref,
        "candidate_source": str(candidate_path),
        "model": args.model,
        "provider": args.provider,
        "tool_set": tool_names,
        "task": task[:200],
        "runs": records,
        "summary": {
            "baseline": baseline_summary,
            "candidate": candidate_summary,
        },
        "verdict": _verdict(baseline_summary, candidate_summary),
    }
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print("\nSummary:")
    print(f"  baseline : {json.dumps(baseline_summary, ensure_ascii=False)}")
    print(f"  candidate: {json.dumps(candidate_summary, ensure_ascii=False)}")
    print(f"  verdict  : {report['verdict']['winner']}")
    print(f"  report   : {out_path}")

    transcript_dir = out_path.parent / "transcripts"
    transcript_dir.mkdir(parents=True, exist_ok=True)
    for record in records:
        name = (
            f"{variable}.{record['variant']}.run{record['run']}."
            f"{quote(str(record['status']))}.json"
        )
        (transcript_dir / name).write_text(
            json.dumps(record["transcript"], ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    return 0


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Minimal A/B runner for implementation system prompts.",
    )
    parser.add_argument(
        "--prompt-variable",
        default="GENERAL_CODE_IMPLEMENTATION_SYSTEM_PROMPT",
        help="Prompt variable name in prompts/code_prompts.py",
    )
    parser.add_argument(
        "--baseline-ref",
        default="HEAD",
        help="Git revision to read the baseline prompt from (default: HEAD)",
    )
    parser.add_argument(
        "--baseline-file",
        default=None,
        help="Plain text or Python prompt file for the baseline (overrides ref)",
    )
    parser.add_argument(
        "--candidate-file",
        default="prompts/code_prompts.py",
        help="Python or text prompt file for the candidate",
    )
    parser.add_argument("--task-file", default=None, help="Task markdown file")
    parser.add_argument(
        "--expected-files",
        default=None,
        help="Comma-separated files that a successful run should write",
    )
    parser.add_argument(
        "--tool-set",
        choices=("auto", "indexed", "standard"),
        default="auto",
        help="Mock tool surface exposed to both variants",
    )
    parser.add_argument(
        "--provider",
        default="deepseek",
        help="Provider name registered in core.providers.registry",
    )
    parser.add_argument(
        "--api-key-env",
        default="DEEPSEEK_API_KEY",
        help="Environment variable holding the provider API key",
    )
    parser.add_argument("--model", default="deepseek-v4-flash")
    parser.add_argument("--max-iterations", type=int, default=10)
    parser.add_argument("--max-tokens", type=int, default=8192)
    parser.add_argument("--temperature", type=float, default=0.0)
    parser.add_argument(
        "--effort",
        default="none",
        help="Reasoning effort passed to the provider (default: none)",
    )
    parser.add_argument("--runs", type=int, default=1)
    parser.add_argument(
        "--out",
        default=".tmp/prompt-ab/results.json",
        help="Output JSON report path",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(_main_async(_parse_args(argv)))


if __name__ == "__main__":
    raise SystemExit(main())
