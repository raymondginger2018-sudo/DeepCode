"""gdpval 式两阶段技能评测（cold → warm）。

对标：OpenSpace ``benchmarks/gdpval``（规格来源
``docs/hkuds-study/05-agent-ecosystem-scan.md`` §4.2/§7 "[P2] 两阶段技能评测"）。
核心思想：同一批任务先 **cold**（不带技能）跑一遍基线，再 **warm**（带技能）
跑一遍，度量**技能驱动的 token 节省率 + 完成率**，量化技能 ROI。

任务集格式（``F:\\DS-HARNESS\\hkuds-ci\\tasks\\smoke.json`` 风格）：:

    {
      "tasks": [
        {
          "id": "example",
          "prompt": "把下面的数字按升序排列：3,1,2",   # LLM 任务（二选一）
          "cmd": "python --version",                    # exec 任务（二选一）
          "expect": "Python",                           # 期望子串，空串=只要求有输出
          "timeout": 20,                                # 秒，可选
          "note": "备注"
        }
      ]
    }

``prompt`` 任务走 LLM（cold/warm 分别以是否注入技能区别上下文）；
``cmd`` 任务走本机子进程执行（cold/warm 结果一致，贡献完成率、不贡献 token）。

用法::

    # --no-llm：dry-run，不调用任何模型，验证评测流水线不报错
    python -m eval.skill_eval.gdpval_runner --skill my-skill --tasks tasks.json --no-llm

    # 真实评测（需要 deepcode_config.json 已配置模型）
    python -m eval.skill_eval.gdpval_runner --skill my-skill --tasks tasks.json --model deepseek-chat
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# 任务模型与加载
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Task:
    """一条评测任务：``prompt``（LLM）或 ``cmd``（exec）二选一。"""

    id: str
    prompt: str | None = None
    cmd: str | None = None
    expect: str = ""
    timeout: int = 60
    note: str = ""

    @property
    def is_llm(self) -> bool:
        return bool(self.prompt)


def load_tasks(path: str | Path) -> list[Task]:
    """从 JSON 文件读取任务集（smoke.json 风格，``{"tasks": [...]}``）。"""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, dict) and isinstance(raw.get("tasks"), list):
        items = raw["tasks"]
    else:
        raise ValueError(f"{path}: expected {{'tasks': [...]}} or a JSON array")

    tasks: list[Task] = []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise ValueError(f"{path}: task #{index} must be an object")
        task_id = str(item.get("id") or f"task-{index}")
        prompt = item.get("prompt") or item.get("instruction")
        cmd = item.get("cmd")
        if not prompt and not cmd:
            raise ValueError(
                f"{path}: task '{task_id}' needs a 'prompt' (LLM) or 'cmd' (exec)"
            )
        tasks.append(
            Task(
                id=task_id,
                prompt=str(prompt) if prompt else None,
                cmd=str(cmd) if cmd else None,
                expect=str(item.get("expect") or ""),
                timeout=int(item.get("timeout") or 60),
                note=str(item.get("note") or ""),
            )
        )
    return tasks


# ---------------------------------------------------------------------------
# 执行器
# ---------------------------------------------------------------------------


@dataclass
class RunResult:
    """一次单任务执行的结果。"""

    completed: bool
    content: str = ""
    tokens: int = 0
    error: str | None = None


class TaskRunner:
    """评测执行器基类：``run_llm(prompt, skill_text) -> RunResult``。"""

    async def run_llm(self, task: Task, *, skill_text: str) -> RunResult:
        raise NotImplementedError


class FakeRunner(TaskRunner):
    """``--no-llm`` dry-run 执行器：不调用任何模型，输出确定性伪结果。

    cold 伪 token 数恒高于 warm，保证 dry-run 能展示 token 节省率指标；
    完成判定仍走真实的 expect 子串检查，验证流水线逻辑。
    """

    async def run_llm(self, task: Task, *, skill_text: str) -> RunResult:
        expect = task.expect.strip()
        if expect:
            content = f"simulated answer containing '{expect}' for '{task.id}'"
            completed = expect in content
        else:
            content = f"simulated answer for '{task.id}'"
            completed = True
        base = 300 + len(task.prompt or "") // 4
        tokens = base + (200 if skill_text else 600)  # warm 省 token（模拟）
        return RunResult(completed=completed, content=content, tokens=tokens)


class ProviderTaskRunner(TaskRunner):
    """真实评测执行器：桥接 DEEPCODE provider（``core.config.make_llm_provider``）。

    warm 阶段把技能文本注入 system 消息作为上下文；cold 阶段不注入。
    token 数取 ``LLMResponse.usage``（provider 已给 prompt/completion/total）。
    """

    def __init__(self, model: str | None = None) -> None:
        self.model = model
        self._provider = None

    def _get_provider(self) -> Any:
        if self._provider is None:
            from core.config import load_config, make_llm_provider

            config = load_config()
            self._provider = make_llm_provider(config, model=self.model)
        return self._provider

    async def run_llm(self, task: Task, *, skill_text: str) -> RunResult:
        provider = self._get_provider()
        messages: list[dict[str, Any]] = []
        if skill_text:
            messages.append({"role": "system", "content": skill_text[:16000]})
        messages.append({"role": "user", "content": task.prompt or ""})
        response = await provider.chat(
            messages=messages,
            model=self.model,
            max_tokens=2048,
            temperature=0.4,
        )
        content = response.content or ""
        usage = response.usage or {}
        tokens = int(
            usage.get("total_tokens")
            or usage.get("completion_tokens", 0) + usage.get("prompt_tokens", 0)
        )
        if response.finish_reason == "error":
            return RunResult(
                completed=False, content=content, tokens=tokens, error=content
            )
        expect = task.expect.strip()
        completed = (expect in content) if expect else bool(content.strip())
        return RunResult(completed=completed, content=content, tokens=tokens)


async def run_exec_task(task: Task) -> RunResult:
    """执行 ``cmd`` 任务（smoke.json 风格）：子进程运行，stdout 做 expect 检查。"""
    try:
        proc = await asyncio.create_subprocess_shell(
            task.cmd or "",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=task.timeout)
        text = stdout.decode(errors="replace")
        expect = task.expect.strip()
        completed = (expect in text) if expect else True
        return RunResult(completed=completed, content=text[:2000], tokens=0)
    except asyncio.TimeoutError:
        return RunResult(completed=False, content="", tokens=0, error="timeout")
    except Exception as exc:  # noqa: BLE001 - 单任务失败不应中断整批评测
        return RunResult(completed=False, content="", tokens=0, error=str(exc))


# ---------------------------------------------------------------------------
# 两阶段编排 + 指标
# ---------------------------------------------------------------------------


@dataclass
class TaskOutcome:
    """一条任务在 cold/warm 两个阶段的结果。"""

    id: str
    kind: str  # "llm" | "exec"
    cold_completed: bool
    warm_completed: bool
    cold_tokens: int
    warm_tokens: int
    cold_error: str | None = None
    warm_error: str | None = None

    @property
    def token_saving_rate(self) -> float | None:
        """per-task 节省率；两阶段都完成且 cold>0 才算。"""
        if not (self.cold_completed and self.warm_completed):
            return None
        if self.cold_tokens <= 0:
            return None
        return max(0.0, 1.0 - self.warm_tokens / self.cold_tokens)


@dataclass
class GdpvalReport:
    """评测报告：汇总指标 + 逐任务明细。"""

    skill: str
    model: str
    mode: str  # "no-llm" | "llm"
    tasks_file: str
    outcomes: list[TaskOutcome] = field(default_factory=list)

    # -- 汇总指标 ----------------------------------------------------------

    @property
    def cold_completed(self) -> int:
        return sum(1 for o in self.outcomes if o.cold_completed)

    @property
    def warm_completed(self) -> int:
        return sum(1 for o in self.outcomes if o.warm_completed)

    @property
    def cold_completion_rate(self) -> float:
        return (self.cold_completed / len(self.outcomes)) if self.outcomes else 0.0

    @property
    def warm_completion_rate(self) -> float:
        return (self.warm_completed / len(self.outcomes)) if self.outcomes else 0.0

    @property
    def cold_tokens_total(self) -> int:
        return sum(o.cold_tokens for o in self.outcomes)

    @property
    def warm_tokens_total(self) -> int:
        return sum(o.warm_tokens for o in self.outcomes)

    @property
    def token_saving_rate(self) -> float | None:
        """总体 token 节省率：1 - warm/cold（两阶段都完成的 LLM 任务）。"""
        pairs = [
            o
            for o in self.outcomes
            if o.cold_completed and o.warm_completed and o.cold_tokens > 0
        ]
        if not pairs:
            return None
        cold = sum(o.cold_tokens for o in pairs)
        warm = sum(o.warm_tokens for o in pairs)
        return max(0.0, 1.0 - warm / cold)


async def run_two_phase(
    tasks: list[Task],
    *,
    skill_text: str,
    runner: TaskRunner | None = None,
    model: str | None = None,
    no_llm: bool = False,
) -> GdpvalReport:
    """cold → warm 两阶段编排。"""

    if no_llm:
        runner = FakeRunner()
    else:
        runner = runner or ProviderTaskRunner(model=model)

    outcomes: list[TaskOutcome] = []
    for task in tasks:
        if not task.is_llm:
            result = await run_exec_task(task)
            outcomes.append(
                TaskOutcome(
                    id=task.id,
                    kind="exec",
                    cold_completed=result.completed,
                    warm_completed=result.completed,
                    cold_tokens=0,
                    warm_tokens=0,
                    cold_error=result.error,
                    warm_error=result.error,
                )
            )
            continue

        cold = await runner.run_llm(task, skill_text="")
        warm = await runner.run_llm(task, skill_text=skill_text)
        outcomes.append(
            TaskOutcome(
                id=task.id,
                kind="llm",
                cold_completed=cold.completed,
                warm_completed=warm.completed,
                cold_tokens=cold.tokens,
                warm_tokens=warm.tokens,
                cold_error=cold.error,
                warm_error=warm.error,
            )
        )
    return GdpvalReport(
        skill=skill_text.splitlines()[0][:60] if skill_text else "(none)",
        model=model or "default",
        mode="no-llm" if no_llm else "llm",
        tasks_file="",
        outcomes=outcomes,
    )


# ---------------------------------------------------------------------------
# Markdown 报告
# ---------------------------------------------------------------------------


def render_markdown(report: GdpvalReport, *, tasks_file: str) -> str:
    """输出对比报告 Markdown。"""
    lines: list[str] = [
        "# gdpval 两阶段技能评测报告",
        "",
        f"- 技能：`{report.skill}`",
        f"- 模型：`{report.model}`",
        f"- 模式：`{report.mode}`"
        + ("（dry-run，未调用模型）" if report.mode == "no-llm" else ""),
        f"- 任务集：`{tasks_file}`",
        f"- 生成时间：`{time.strftime('%Y-%m-%d %H:%M:%S')}`",
        "",
        "## 汇总",
        "",
        "| 指标 | cold（无技能） | warm（带技能） | 变化 |",
        "| --- | ---: | ---: | ---: |",
        f"| 完成数 / 总数 | {report.cold_completed} / {len(report.outcomes)} | "
        f"{report.warm_completed} / {len(report.outcomes)} | "
        f"{report.warm_completed - report.cold_completed:+d} |",
        f"| 完成率 | {report.cold_completion_rate:.1%} | "
        f"{report.warm_completion_rate:.1%} | "
        f"{report.warm_completion_rate - report.cold_completion_rate:+.1%} |",
        f"| 总 token | {report.cold_tokens_total} | {report.warm_tokens_total} | "
        f"{report.warm_tokens_total - report.cold_tokens_total:+d} |",
    ]
    saving = report.token_saving_rate
    lines.append(
        f"| **token 节省率** | — | — | **{saving:.1%}** |"
        if saving is not None
        else "| token 节省率 | — | — | 无可比任务（需两阶段都完成且 cold>0） |"
    )
    lines += [
        "",
        "## 逐任务对比",
        "",
        "| 任务 | 类型 | cold token | warm token | 节省率 | cold 完成 | warm 完成 |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for o in report.outcomes:
        rate = o.token_saving_rate
        rate_text = f"{rate:.1%}" if rate is not None else "—"
        lines.append(
            f"| `{o.id}` | {o.kind} | {o.cold_tokens} | {o.warm_tokens} | "
            f"{rate_text} | {'✅' if o.cold_completed else '❌'} | "
            f"{'✅' if o.warm_completed else '❌'} |"
        )
    lines += [
        "",
        "## 结论",
        "",
    ]
    if saving is not None:
        lines.append(
            f"技能驱动 **{saving:.1%}** 的 token 节省，"
            f"完成率从 {report.cold_completion_rate:.1%} → "
            f"{report.warm_completion_rate:.1%}。"
        )
    else:
        lines.append("本轮无有效 token 对比（dry-run 或任务未完成），仅完成率可参考。")
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 技能文本解析
# ---------------------------------------------------------------------------


def load_skill_text(skill: str) -> str:
    """解析 ``--skill``：优先按路径读取，其次在技能目录里查找 SKILL.md。

    查找顺序：显式路径 → ``~/.agents/skills/<name>/SKILL.md`` →
    ``~/.deepcode/skills/<name>/SKILL.md`` → ``~/.claude/skills/<name>/SKILL.md``
    → ``core/skills/builtin/<name>/SKILL.md``。找不到时返回空串并告警
    （warm 上下文退化为与 cold 一致，流水线仍可跑通）。
    """
    path = Path(skill).expanduser()
    if path.is_file():
        # utf-8-sig：容忍 Windows 记事本/Set-Content 写入的 UTF-8 BOM
        return path.read_text(encoding="utf-8-sig")
    candidates = [
        Path.home() / ".agents" / "skills" / skill / "SKILL.md",
        Path.home() / ".deepcode" / "skills" / skill / "SKILL.md",
        Path.home() / ".claude" / "skills" / skill / "SKILL.md",
        Path(__file__).resolve().parent.parent.parent
        / "core"
        / "skills"
        / "builtin"
        / skill
        / "SKILL.md",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate.read_text(encoding="utf-8-sig")
    print(
        f"[warn] 未找到技能 '{skill}'，warm 阶段以空技能上下文运行（流水线验证不受影响）",
        file=sys.stderr,
    )
    return ""


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="gdpval 式两阶段技能评测（cold→warm，token 节省率 + 完成率）",
    )
    parser.add_argument("--skill", required=True, help="技能名或 SKILL.md 路径")
    parser.add_argument("--tasks", required=True, help="任务集 JSON（smoke.json 风格）")
    parser.add_argument("--model", default=None, help="provider 模型名（默认取配置）")
    parser.add_argument(
        "--no-llm", action="store_true", help="dry-run：不调用模型，验证流水线"
    )
    parser.add_argument(
        "--out", default=None, help="输出目录（写入 report.md + results.json）"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    tasks = load_tasks(args.tasks)
    if not tasks:
        print(f"[error] 任务集为空：{args.tasks}", file=sys.stderr)
        return 1
    skill_text = load_skill_text(args.skill)

    report = asyncio.run(
        run_two_phase(
            tasks,
            skill_text=skill_text,
            model=args.model,
            no_llm=args.no_llm,
        )
    )
    report.tasks_file = args.tasks
    markdown = render_markdown(report, tasks_file=args.tasks)
    print(markdown)

    if args.out:
        out_dir = Path(args.out)
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "report.md").write_text(markdown, encoding="utf-8")
        (out_dir / "results.json").write_text(
            json.dumps(
                {
                    "skill": report.skill,
                    "model": report.model,
                    "mode": report.mode,
                    "tasks_file": args.tasks,
                    "summary": {
                        "cold_completed": report.cold_completed,
                        "warm_completed": report.warm_completed,
                        "cold_completion_rate": report.cold_completion_rate,
                        "warm_completion_rate": report.warm_completion_rate,
                        "cold_tokens_total": report.cold_tokens_total,
                        "warm_tokens_total": report.warm_tokens_total,
                        "token_saving_rate": report.token_saving_rate,
                    },
                    "outcomes": [
                        {
                            "id": o.id,
                            "kind": o.kind,
                            "cold_completed": o.cold_completed,
                            "warm_completed": o.warm_completed,
                            "cold_tokens": o.cold_tokens,
                            "warm_tokens": o.warm_tokens,
                            "cold_error": o.cold_error,
                            "warm_error": o.warm_error,
                        }
                        for o in report.outcomes
                    ],
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        print(f"[out] 报告已写入 {out_dir / 'report.md'}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
