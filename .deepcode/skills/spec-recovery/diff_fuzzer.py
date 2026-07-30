#!/usr/bin/env python3
"""
DiffFuzzer v1.0 — 差分测试框架
================================

核心理念:
  不验证"绝对正确"，只发现"哪里不一样"。
  分歧点 = 理解盲区 = 优先修复目标。

用法:
  # 定义参考实现和复刻实现
  fuzzer = DiffFuzzer(
      reference=lambda msgs: claude_compact(msgs),
      replica=lambda msgs: deepcode_compact(msgs),
  )

  # 添加测试用例
  fuzzer.add_case("边界_70%水位", messages_at_70pct)
  fuzzer.add_case("单轮短对话", short_messages)
  fuzzer.add_case("10轮密集工具", tool_heavy_messages)

  # 运行
  report = fuzzer.run()
  print(report)

输出:
  每个测试用例会显示:
  - 两个系统输出是否一致
  - 如果不一致，在哪一步产生分歧
  - 分歧的类型 (数值差异 / 行为差异 / 结构差异)
"""

import json
import os
import sys
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

# ══════════════════════════════════════════════
# 数据模型
# ══════════════════════════════════════════════


@dataclass
class DiffResult:
    """单个测试用例的差分结果"""
    case_name: str
    passed: bool                     # 两个系统输出一致
    reference_result: Any = None     # 参考系统输出
    replica_result: Any = None       # 复刻系统输出
    diff_path: str = ""              # 分歧发生的路径 (如 "triggered → False vs True")
    diff_type: str = ""              # structural / numeric / behavioral
    reference_time_ms: float = 0
    replica_time_ms: float = 0
    notes: List[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "case": self.case_name,
            "passed": self.passed,
            "diff_path": self.diff_path,
            "diff_type": self.diff_type,
            "reference_time_ms": round(self.reference_time_ms, 1),
            "replica_time_ms": round(self.replica_time_ms, 1),
            "notes": self.notes,
        }


@dataclass
class FuzzReport:
    """完整的差分测试报告"""
    total: int = 0
    passed: int = 0
    failed: int = 0
    skipped: int = 0
    results: List[DiffResult] = field(default_factory=list)
    total_ref_time_ms: float = 0
    total_rep_time_ms: float = 0

    @property
    def pass_rate(self) -> float:
        return self.passed / max(self.total, 1) * 100

    def summary(self) -> str:
        lines = [
            "=" * 60,
            "DIFF FUZZER — 差分测试报告",
            "=" * 60,
            f"总计: {self.total} | 通过: {self.passed} | 失败: {self.failed} | 跳过: {self.skipped}",
            f"通过率: {self.pass_rate:.1f}%",
            f"参考系统总耗时: {self.total_ref_time_ms:.0f}ms",
            f"复刻系统总耗时: {self.total_rep_time_ms:.0f}ms",
            "",
        ]

        # 按 diff_type 分组统计
        by_type = defaultdict(list)
        for r in self.results:
            if not r.passed:
                by_type[r.diff_type or "unknown"].append(r.case_name)

        if by_type:
            lines.append("失败分类:")
            for dtype, cases in sorted(by_type.items()):
                lines.append(f"  [{dtype}] ({len(cases)}): {', '.join(cases[:5])}")
            lines.append("")

        # 详细结果
        lines.append("─" * 60)
        for r in self.results:
            icon = "✅" if r.passed else "❌"
            lines.append(f"  {icon} {r.case_name}")
            if not r.passed:
                lines.append(f"     路径: {r.diff_path}")
                lines.append(f"     类型: {r.diff_type}")
                if r.notes:
                    for note in r.notes[:3]:
                        lines.append(f"     备注: {note}")
        lines.append("─" * 60)
        lines.append(f"下一步: {self.failed} 个失败用例需要分析。")
        lines.append("每个失败用例的 diff_path 指向你的理解盲区。")

        return "\n".join(lines)


# ══════════════════════════════════════════════
# 差分比较引擎
# ══════════════════════════════════════════════


def _deep_diff(a: Any, b: Any, path: str = "root") -> Tuple[bool, str, str]:
    """
    深度比较两个任意结构的 Python 对象。
    返回: (是否相等, 分歧路径, 分歧类型)
    """
    # 类型不同
    if type(a) != type(b):
        return False, path, f"type_mismatch({type(a).__name__} vs {type(b).__name__})"

    # 基本类型
    if isinstance(a, (int, float, bool, str, type(None))):
        if a == b:
            return True, "", ""
        # 尝试判断是数值差异还是行为差异
        if isinstance(a, bool):
            return False, path, "behavioral(bool_diff)"
        if isinstance(a, (int, float)):
            return False, path, "numeric(value_diff)"
        return False, path, "structural(str_diff)"

    # 字典
    if isinstance(a, dict):
        all_keys = set(a.keys()) | set(b.keys())
        only_in_ref = set(a.keys()) - set(b.keys())
        only_in_rep = set(b.keys()) - set(a.keys())

        if only_in_ref:
            return False, f"{path}.keys", f"structural(missing_keys_in_replica: {only_in_ref})"
        if only_in_rep:
            return False, f"{path}.keys", f"structural(extra_keys_in_replica: {only_in_rep})"

        for key in sorted(all_keys):
            eq, p, t = _deep_diff(a.get(key), b.get(key), f"{path}.{key}")
            if not eq:
                return False, p, t
        return True, "", ""

    # 列表
    if isinstance(a, list):
        if len(a) != len(b):
            return False, f"{path}.length", f"structural(len_ref={len(a)} vs len_rep={len(b)})"
        for i in range(len(a)):
            eq, p, t = _deep_diff(a[i], b[i], f"{path}[{i}]")
            if not eq:
                return False, p, t
        return True, "", ""

    return a == b, "", ""


# ══════════════════════════════════════════════
# DiffFuzzer 核心
# ══════════════════════════════════════════════


class DiffFuzzer:
    """
    差分模糊测试器。

    用法:
      fuzzer = DiffFuzzer(
          reference=claude_compact_fn,
          replica=deepcode_compact_fn,
      )
      fuzzer.add_case(...)
      report = fuzzer.run()
    """

    def __init__(
        self,
        reference: Callable,
        replica: Callable,
        name: str = "unnamed",
    ):
        """
        Args:
            reference: 参考实现函数 f(input) -> output
            replica:  复刻实现函数 f(input) -> output
            name:     测试会话名称
        """
        self.reference = reference
        self.replica = replica
        self.name = name
        self._cases: List[Tuple[str, Any]] = []  # (name, input_data)

    def add_case(self, name: str, input_data: Any):
        """添加测试用例"""
        self._cases.append((name, input_data))

    def add_cases(self, cases: List[Tuple[str, Any]]):
        """批量添加测试用例"""
        self._cases.extend(cases)

    def run(self, skip_errors: bool = True) -> FuzzReport:
        """执行所有测试用例"""
        report = FuzzReport(total=len(self._cases))

        for case_name, input_data in self._cases:
            try:
                # 参考系统
                t0 = time.perf_counter()
                ref_result = self.reference(input_data)
                ref_time = (time.perf_counter() - t0) * 1000

                # 复刻系统
                t0 = time.perf_counter()
                rep_result = self.replica(input_data)
                rep_time = (time.perf_counter() - t0) * 1000

                # 比较
                eq, path, dtype = _deep_diff(ref_result, rep_result)

                result = DiffResult(
                    case_name=case_name,
                    passed=eq,
                    reference_result=ref_result,
                    replica_result=rep_result,
                    diff_path=path,
                    diff_type=dtype,
                    reference_time_ms=ref_time,
                    replica_time_ms=rep_time,
                )

                if eq:
                    report.passed += 1
                else:
                    report.failed += 1
                    result.notes.append(f"参考: {json.dumps(ref_result, ensure_ascii=False)[:200]}")
                    result.notes.append(f"复刻: {json.dumps(rep_result, ensure_ascii=False)[:200]}")

                report.results.append(result)
                report.total_ref_time_ms += ref_time
                report.total_rep_time_ms += rep_time

            except Exception as e:
                if skip_errors:
                    report.skipped += 1
                    report.results.append(DiffResult(
                        case_name=case_name,
                        passed=False,
                        diff_path="execution",
                        diff_type="error",
                        notes=[str(e)],
                    ))
                else:
                    raise

        return report


# ══════════════════════════════════════════════
# Compact Engine 专用测试用例工厂
# ══════════════════════════════════════════════


def make_session_jsonl_content(messages: List[dict]) -> str:
    """将消息列表转为 JSONL 字符串（模拟会话文件内容）"""
    return "\n".join(json.dumps(m, ensure_ascii=False) for m in messages)


def build_boundary_test_cases(
    context_window: int = 32000,
    effective_window: int = 23808,  # 32000 - 8192
) -> List[Tuple[str, dict]]:
    """
    构造 compact 阈值的边界测试用例。

    阈值: micro=70%, compact=85%, deep=95%
    返回值: [(case_name, messages_list), ...]
    """
    # 估算: 中文字符约 2 tokens/字, 英文约 0.25 tokens/字
    # 为简化, 假设 1 char ≈ 0.5 tokens (混合中英文)

    def make_filler(target_tokens: int) -> str:
        """生成恰好 target_tokens 个 token 的填充文本"""
        # 约 2 字符 = 1 token (中文)
        chars_needed = int(target_tokens * 2)
        # 使用有意义的文本而非纯随机字符, 以便 LLM 摘要有效
        template = "这是一段用于测试上下文压缩引擎的填充文本。" * 100
        result = template * (chars_needed // len(template) + 1)
        return result[:chars_needed]

    def make_messages(active_tokens: int) -> list:
        """构造恰好 active_tokens 的会话消息列表"""
        filler = make_filler(active_tokens)
        messages = [
            {
                "id": "sys-1",
                "sessionId": "test-session",
                "role": "system",
                "content": "You are a helpful assistant.",
                "messageParams": None,
                "compacted": False,
            },
            {
                "id": "usr-1",
                "sessionId": "test-session",
                "role": "user",
                "content": filler[:active_tokens * 2 // 3],
                "messageParams": None,
                "compacted": False,
            },
            {
                "id": "ast-1",
                "sessionId": "test-session",
                "role": "assistant",
                "content": filler[active_tokens * 2 // 3:],
                "messageParams": None,
                "compacted": False,
            },
        ]
        return messages

    cases = []

    # 微调: 70% 边界
    for label, pct in [
        ("边界_69.9%_不触发", 0.699),
        ("边界_70.0%_触发", 0.700),
        ("边界_70.1%_触发", 0.701),
        ("边界_84.9%_micro", 0.849),
        ("边界_85.0%_compact", 0.850),
        ("边界_85.1%_compact", 0.851),
        ("边界_94.9%_compact", 0.949),
        ("边界_95.0%_deep", 0.950),
        ("边界_95.1%_deep", 0.951),
    ]:
        active_tokens = int(effective_window * pct)
        cases.append((label, make_messages(active_tokens)))

    return cases


def build_tool_chain_test_cases() -> List[Tuple[str, list]]:
    """构造工具链保护测试用例"""
    cases = []

    # Case 1: tool_call + tool_result 在同轮次中
    cases.append(("工具链_同轮次配对", [
        {"id": "u1", "role": "user", "content": "读取文件", "messageParams": None, "compacted": False},
        {"id": "a1", "role": "assistant", "content": "我来读取",
         "messageParams": {"tool_calls": [{"name": "read", "id": "tc1"}]}, "compacted": False},
        {"id": "t1", "role": "tool", "content": "file content here " * 500, "name": "read", "compacted": False},
        {"id": "a2", "role": "assistant", "content": "文件内容是...",
         "messageParams": None, "compacted": False},
    ]))

    # Case 2: tool_call 后跟超大结果触发 compact
    large_content = "大文件内容 " * 2000  # ~8000 chars
    cases.append(("工具链_超大结果_验证不被拆散", [
        {"id": "u1", "role": "user", "content": "读取大文件", "messageParams": None, "compacted": False},
        {"id": "a1", "role": "assistant", "content": "我来读取",
         "messageParams": {"tool_calls": [{"name": "read", "id": "tc1"}]}, "compacted": False},
        {"id": "t1", "role": "tool", "content": large_content, "name": "read", "compacted": False},
    ]))

    # Case 3: 多个 tool 调用 + 结果, 触发 compact
    cases.append(("工具链_多轮调用_compact后完整性", [
        {"id": "u1", "role": "user", "content": "分析数据", "messageParams": None, "compacted": False},
        {"id": "a1", "role": "assistant", "content": "开始分析",
         "messageParams": {"tool_calls": [{"name": "daily", "id": "tc1"}]}, "compacted": False},
        {"id": "t1", "role": "tool", "content": "股票数据 " * 500, "name": "daily", "compacted": False},
        {"id": "a2", "role": "assistant", "content": "获取到数据, 继续",
         "messageParams": {"tool_calls": [{"name": "income", "id": "tc2"}]}, "compacted": False},
        {"id": "t2", "role": "tool", "content": "财务报表 " * 500, "name": "income", "compacted": False},
        {"id": "a3", "role": "assistant", "content": "分析完成",
         "messageParams": None, "compacted": False},
    ]))

    return cases


# ══════════════════════════════════════════════
# CLI
# ══════════════════════════════════════════════

if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(
        description="DiffFuzzer — 差分模糊测试框架"
    )
    parser.add_argument("--generate-cases", action="store_true",
                        help="生成 compact 引擎边界测试用例 (JSON 输出)")
    parser.add_argument("--test", action="store_true",
                        help="运行测试 (需要设置参考和复刻函数)")
    parser.add_argument("--case-type", default="boundary",
                        choices=["boundary", "tool_chain", "all"],
                        help="测试用例类型")

    args = parser.parse_args()

    if args.generate_cases:
        all_cases = []
        if args.case_type in ("boundary", "all"):
            all_cases.extend(build_boundary_test_cases())
        if args.case_type in ("tool_chain", "all"):
            all_cases.extend(build_tool_chain_test_cases())

        output = {
            "total": len(all_cases),
            "cases": [
                {
                    "name": name,
                    "message_count": len(msgs),
                    "first_user_content_preview": (
                        msgs[0].get("content", "")[:80] if msgs else ""
                    ),
                }
                for name, msgs in all_cases
            ],
        }
        print(json.dumps(output, ensure_ascii=False, indent=2))

    elif args.test:
        # 需要用户提供实际的函数
        print("请在代码中导入 DiffFuzzer 并提供 reference 和 replica 函数。")
        print()
        print("示例:")
        print("  from diff_fuzzer import DiffFuzzer, build_boundary_test_cases")
        print("  from compact_engine import CompactEngine")
        print()
        print("  engine = CompactEngine(context_window=32000)")
        print("  fuzzer = DiffFuzzer(")
        print("      reference=lambda msgs: claude_compact_behavior(msgs),")
        print("      replica=lambda msgs: engine.compact('micro'),")
        print("  )")
        print("  for name, msgs in build_boundary_test_cases():")
        print("      fuzzer.add_case(name, msgs)")
        print("  print(fuzzer.run().summary())")

    else:
        parser.print_help()
