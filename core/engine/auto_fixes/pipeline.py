#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Auto-Fixes Pipeline — DeepCode 自修复主管线 (合并版 v2.0)
═══════════════════════════════════════════════════════════
由 auto_fixes/pipeline.py (v1.0) 与 AutoFixLoop (mcp_servers/auto_fix_loop.py)
合并而来。

完整的「诊断 → 修复 → 验证 → 报告」自动化闭环:
  Phase 1 诊断    : 多语言扫描器 (compile/lint/git)
  Phase 2 匹配    : 规则匹配 + LLM 兜底修复计划
  Phase 3 执行    : 规则修复 + LLM Patch 真实修复 (经过 permission_gate)
  Phase 4 验证    : 多语言验证器 (py_compile/mypy/tsc/command) — 修复后重扫
  Phase 5 报告    : Markdown 报告 + Git 自动 commit

集成:
  - permission_gate: 安全边界校验
  - effort_router: 修复深度自动选择 (含 LLM 模型选择)
  - verifiers: 多语言验证循环 (自 AutoFixLoop)
  - llm_fixer: LLM Patch 真实修复闭环 (规则失败时兜底)
  - cascade_planner: Plan→Execute→Verify 循环 (cascade 模式)

用法:
  python -m auto_fixes.pipeline [--path /path/to/project] [--auto] [--mode plan]
"""

import asyncio
import json
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

# Windows GBK 控制台兼容: 强制 UTF-8 输出 (emoji/中文)
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

# ── 集成外部模块 ──
try:
    from permission_gate import PermissionGate

    HAS_GATE = True
except ImportError:
    HAS_GATE = False
    PermissionGate = None

try:
    from effort_router import route_effort

    HAS_ROUTER = True
except ImportError:
    HAS_ROUTER = False

# ── 本地模块 ──
from core.engine.auto_fixes.scanners import Issue, ScanResult
from core.engine.auto_fixes.scanners.compile_check import (
    PythonCompileScanner,
    JSCompileScanner,
)
from core.engine.auto_fixes.scanners.lint_check import (
    RuffLintScanner,
    ESLintScanner,
    GitStateScanner,
)
from core.engine.auto_fixes.rules import FixAction
from core.engine.auto_fixes.rules.python_fixes import REGISTERED_RULES as PYTHON_RULES
from core.engine.auto_fixes.rules.general_fixes import REGISTERED_RULES as GENERAL_RULES
from core.engine.auto_fixes.reports import generate_report
from core.engine.auto_fixes.llm_fixer import api_available, generate_llm_patch
from core.engine.auto_fixes.engine import AutoFixEngine


class AutoFixPipeline:
    """自修复主管线"""

    def __init__(
        self, project_root: str, mode: str = "default", llm_enabled: bool = True
    ):
        self.project_root = Path(project_root).resolve()
        self.mode = mode
        self.llm_enabled = llm_enabled
        self.start_time = time.monotonic()

        # 初始化权限门控
        self.permission_gate = None
        if HAS_GATE:
            self.permission_gate = PermissionGate(mode)
            print(f"[pipeline] Permission mode: {self.permission_gate.mode}")

        # 初始化 effort router
        self.effort_level = "medium"
        self.llm_model = None
        if HAS_ROUTER:
            model, budget, params = route_effort(self.effort_level)
            self.llm_model = model if model != "ensemble" else None
            print(
                f"[pipeline] Effort level: {self.effort_level} → model={model}, budget={budget}"
            )

        # LLM 可用性
        if llm_enabled:
            self.llm_ready = api_available()
            if not self.llm_ready:
                print("[pipeline] 警告: DEEPSEEK_API_KEY 未配置, LLM 修复闭环不可用")
        else:
            self.llm_ready = False
            print("[pipeline] LLM 修复已禁用 (--no-llm)")

        # 注册所有扫描器
        self.scanners = [
            PythonCompileScanner(),
            RuffLintScanner(),
            GitStateScanner(),
            JSCompileScanner(),
            ESLintScanner(),
        ]

        # 注册所有修复规则
        self.fix_rules = PYTHON_RULES + GENERAL_RULES

        # 修复循环引擎 (合并自 AutoFixLoop)
        self.engine = AutoFixEngine(
            project_root=str(self.project_root),
            llm_enabled=llm_enabled,
        )

        # 管线状态
        self.all_issues: list[Issue] = []
        self.fix_actions: list[FixAction] = []
        self.fix_results: list[dict] = []

    # ── Phase 1: 诊断 ──

    def scan(self, paths: Optional[list[str]] = None) -> list[Issue]:
        """运行所有扫描器，收集问题"""
        combined = ScanResult()
        for scanner in self.scanners:
            try:
                result = scanner.scan(str(self.project_root), paths)
                combined.merge(result)
                if result.issues:
                    print(
                        f"  [{scanner.name}] 发现 {len(result.issues)} 个问题 "
                        f"(扫描 {result.scanned_files} 文件, {result.duration_ms}ms)"
                    )
            except Exception as e:
                print(f"  [{scanner.name}] 扫描失败: {e}")

        self.all_issues = combined.issues
        print(
            f"\n[pipeline] 扫描完成: 共 {len(combined.issues)} 个问题 "
            f"({combined.error_count} 错误, {combined.warning_count} 警告)"
        )
        return self.all_issues

    # ── Phase 2: 匹配修复规则 ──

    def match_rules(self) -> list[FixAction]:
        """将问题匹配到修复规则，生成修复操作"""
        for issue in self.all_issues:
            for rule in self.fix_rules:
                if rule.match(issue):
                    try:
                        action = rule.generate_fix(issue, str(self.project_root))
                        if action:
                            self.fix_actions.append(action)
                            print(
                                f"  [match] {rule.rule_id} → {issue.file}:{issue.line} "
                                f"(confidence={action.confidence})"
                            )
                    except Exception as e:
                        print(f"  [match] {rule.rule_id} 生成失败: {e}")

        print(
            f"\n[pipeline] 匹配完成: {len(self.fix_actions)} 个可修复问题 "
            f"(共 {len(self.all_issues)} 个问题)"
        )
        return self.fix_actions

    # ── Phase 3: 执行修复 ──

    def execute_fixes(
        self, dry_run: bool = False, llm_fallback: bool = True
    ) -> list[dict]:
        """
        执行修复操作 (通过 permission_gate 安全检查)

        Args:
            dry_run: 预览模式不实际修改
            llm_fallback: 规则无法修复时启用 LLM Patch 闭环
        """
        self.fix_results = []

        # 统计哪些 issue 已由规则覆盖
        covered_files = {a.file for a in self.fix_actions if a.file}

        for action in self.fix_actions:
            result = self._execute_single(action, dry_run)
            self.fix_results.append(result)

        # LLM 兜底: 未匹配到规则的 error 级 issue
        if llm_fallback and self.llm_ready and not dry_run:
            llm_fixed = self._llm_fallback_fixes(covered_files)
            self.fix_results.extend(llm_fixed)

        successful = sum(1 for r in self.fix_results if r.get("success"))
        failed = sum(1 for r in self.fix_results if not r.get("success"))
        print(f"\n[pipeline] 修复完成: ✅ {successful} 成功, ❌ {failed} 失败")
        return self.fix_results

    def _llm_fallback_fixes(self, covered_files: set) -> list[dict]:
        """对规则未覆盖的 error 级问题执行 LLM 真实修复闭环"""
        print("\n[pipeline] LLM 兜底修复: 尝试规则未覆盖的错误...")
        results = []

        # 按文件分组未覆盖的 error 问题
        files_to_fix: dict[str, list[Issue]] = {}
        for issue in self.all_issues:
            if issue.severity != "error":
                continue
            if not issue.file or issue.file in covered_files or issue.file == ".":
                continue
            files_to_fix.setdefault(issue.file, []).append(issue)

        if not files_to_fix:
            print("  (无需要 LLM 兜底的问题)")
            return results

        for file, issues in files_to_fix.items():
            file_path = self.project_root / file
            if not file_path.exists():
                continue
            try:
                content = file_path.read_text(encoding="utf-8", errors="ignore")
            except (OSError, PermissionError):
                continue

            issue = issues[0]
            error_log = "\n".join(f"{i.file}:{i.line} {i.message}" for i in issues)

            # 权限检查
            if self.permission_gate and not self.permission_gate.allow("Edit", file):
                results.append(
                    {
                        "success": False,
                        "error": "PERMISSION_DENIED",
                        "file": file,
                        "rule_id": "LLM-PATCH-001",
                        "description": "LLM 修复被权限门控拒绝",
                    }
                )
                continue

            print(f"  [llm] 修复 {file} ({len(issues)} 个问题)...")
            llm_result = asyncio.run(
                generate_llm_patch(
                    issue=issue.to_dict(),
                    file_content=content,
                    error_log=error_log,
                    project_root=str(self.project_root),
                    model=self.llm_model,
                )
            )

            if llm_result.success:
                for f in llm_result.applied:
                    results.append(
                        {
                            "success": True,
                            "file": f,
                            "rule_id": "LLM-PATCH-001",
                            "description": f"LLM patch: {llm_result.explanation[:100]}",
                            "model": llm_result.model,
                        }
                    )
                    print(f"  [llm] ✅ {f} 已修复 (模型: {llm_result.model})")
            else:
                results.append(
                    {
                        "success": False,
                        "file": file,
                        "rule_id": "LLM-PATCH-001",
                        "error": "; ".join(llm_result.failed) or "LLM_FIX_FAILED",
                        "description": "LLM 修复失败",
                    }
                )
                print(f"  [llm] ❌ {file}: {llm_result.explanation}")

        return results

    def _execute_single(self, action: FixAction, dry_run: bool) -> dict:
        """执行单个修复操作"""
        # 安全检查
        if self.permission_gate and not self._check_permission(action):
            return {
                "success": False,
                "error": "PERMISSION_DENIED",
                "file": action.file,
                "rule_id": action.rule_id,
                "description": action.description,
            }

        if dry_run:
            print(f"  [dry-run] {action.type}: {action.file} — {action.description}")
            return {
                "success": True,
                "dry_run": True,
                "file": action.file,
                "rule_id": action.rule_id,
            }

        if action.type == "edit":
            return self._apply_edit(action)
        elif action.type == "run_command":
            return self._run_command(action)
        elif action.type == "replace":
            return self._apply_replace(action)
        else:
            return {
                "success": False,
                "error": f"UNKNOWN_TYPE: {action.type}",
                "file": action.file,
            }

    def _check_permission(self, action: FixAction) -> bool:
        """通过 permission_gate 检查操作权限"""
        if action.type == "run_command":
            return self.permission_gate.allow("Bash", action.command[:100])
        elif action.type in ("edit", "replace"):
            return self.permission_gate.allow("Edit", action.file)
        return True

    def _apply_edit(self, action: FixAction) -> dict:
        """应用编辑修复"""
        file_path = self.project_root / action.file
        if not file_path.exists():
            return {"success": False, "error": "FILE_NOT_FOUND", "file": action.file}

        try:
            file_path.write_text(action.new_text, encoding="utf-8")
            print(f"  [edit] ✅ {action.file} — {action.description}")
            return {
                "success": True,
                "file": action.file,
                "rule_id": action.rule_id,
                "description": action.description,
            }
        except Exception as e:
            return {"success": False, "error": str(e), "file": action.file}

    def _apply_replace(self, action: FixAction) -> dict:
        """应用替换修复"""
        file_path = self.project_root / action.file
        if not file_path.exists():
            return {"success": False, "error": "FILE_NOT_FOUND", "file": action.file}

        try:
            content = file_path.read_text(encoding="utf-8")
            if action.old_text in content:
                new_content = content.replace(action.old_text, action.new_text, 1)
                file_path.write_text(new_content, encoding="utf-8")
                print(f"  [replace] ✅ {action.file} — {action.description}")
                return {"success": True, "file": action.file, "rule_id": action.rule_id}
            return {
                "success": False,
                "error": "OLD_TEXT_NOT_FOUND",
                "file": action.file,
            }
        except Exception as e:
            return {"success": False, "error": str(e), "file": action.file}

    def _run_command(self, action: FixAction) -> dict:
        """执行命令修复"""
        try:
            cp = subprocess.run(
                action.command,
                shell=True,
                capture_output=True,
                text=True,
                timeout=30,
            )
            if cp.returncode == 0:
                print(f"  [cmd] ✅ {action.command[:80]}...")
                return {"success": True, "file": action.file, "rule_id": action.rule_id}
            else:
                error = cp.stderr.strip()[:200]
                print(f"  [cmd] ❌ {action.command[:60]}...: {error}")
                return {"success": False, "error": error, "file": action.file}
        except subprocess.TimeoutExpired:
            return {"success": False, "error": "TIMEOUT", "file": action.file}

    # ── Phase 4: 验证 ──

    def verify(
        self, paths: Optional[list[str]] = None, use_engine: bool = True
    ) -> list[Issue]:
        """
        修复后重新扫描，验证修复效果。

        Args:
            paths: 指定验证路径
            use_engine: 是否使用 AutoFixEngine 的多语言验证器 (合并自 AutoFixLoop)
        """
        print("\n[pipeline] 验证阶段: 重新扫描...")
        # 只扫描已修复的文件，避免全项目扫描
        fixed_files = list(
            set(a.file for a in self.fix_actions if a.file and a.file != ".")
        )
        verify_paths = paths or fixed_files or None
        if verify_paths:
            print(f"  (验证 {len(verify_paths)} 个已修复文件)")
        remaining = self.scan(verify_paths)
        return remaining

    async def verify_engine_loop(self, file_path: str) -> dict:
        """
        使用引擎执行 verify→fix→verify 循环 (合并自 AutoFixLoop.run_loop)
        """
        return await self.engine.run_loop(
            target=file_path,
            context={"file": file_path},
        )

    # ── Phase 5: 报告 ──

    def report(self, output_path: Optional[str] = None) -> str:
        """生成修复报告"""
        duration = int((time.monotonic() - self.start_time) * 1000)

        if output_path is None:
            output_path = str(
                self.project_root
                / "auto_fixes"
                / f"report_{datetime.now().strftime('%Y%m%d_%H%M%S')}.md"
            )

        return generate_report(
            scan_issues=[i.to_dict() for i in self.all_issues],
            fix_actions=[a.to_dict() for a in self.fix_actions],
            fix_results=self.fix_results,
            project_root=str(self.project_root),
            duration_ms=duration,
            output_path=output_path,
        )

    # ── 全流程 ──

    def run(
        self,
        paths: Optional[list[str]] = None,
        dry_run: bool = False,
        auto_commit: bool = False,
        llm_fallback: bool = True,
    ) -> dict:
        """运行完整的诊断→修复→验证→报告管线"""
        print("=" * 60)
        print("  DeepCode Auto-Fixes Pipeline v2.0 (合并版)")
        print(f"  项目: {self.project_root}")
        print(f"  模式: {self.mode}")
        print(f"  LLM:  {'✅ 可用' if self.llm_ready else '❌ 不可用 (无 API Key)'}")
        print("=" * 60)

        # Phase 1: 诊断
        print("\n[1/5] Phase 1: 诊断")
        issues = self.scan(paths)
        if not issues:
            print("\n[OK] 未发现问题！管线完成。")
            return {"status": "clean", "issues": 0, "fixes": 0}

        # Phase 2: 匹配
        print("\n[2/5] Phase 2: 匹配修复规则")
        actions = self.match_rules()
        if not actions and not (llm_fallback and self.llm_ready):
            print("\n[SKIP] 发现问题但无可用的自动修复规则。")
            self.report()
            return {"status": "no_fix", "issues": len(issues), "fixes": 0}

        # Phase 3: 执行
        print("\n[3/5] Phase 3: 执行修复")
        results = self.execute_fixes(dry_run, llm_fallback=llm_fallback)

        # Phase 4: 验证
        successful = sum(1 for r in results if r.get("success"))
        if successful == 0:
            print("\n[4/5] Phase 4: 验证 (跳过 — 无成功修复)")
            remaining = []
        else:
            print("\n[4/5] Phase 4: 验证")
            remaining = self.verify()
            if remaining:
                print(f"  [WARN] 仍有 {len(remaining)} 个问题未修复")
            else:
                print("  [OK] 所有问题已修复！")

        # Phase 5: 报告
        print("\n[5/5] Phase 5: 生成报告")
        report_text = self.report()

        # 可选: Git 自动 commit
        if auto_commit and not dry_run:
            self._auto_commit()

        return {
            "status": "success" if not remaining else "partial",
            "issues": len(issues),
            "fixable": len(actions),
            "fixed": sum(1 for r in results if r.get("success")),
            "remaining": len(remaining),
        }

    def _auto_commit(self):
        """自动提交修复到 Git"""
        try:
            cp = subprocess.run(
                ["git", "-C", str(self.project_root), "diff", "--stat"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if cp.stdout.strip():
                subprocess.run(
                    ["git", "-C", str(self.project_root), "add", "-A"],
                    capture_output=True,
                    timeout=10,
                )
                subprocess.run(
                    [
                        "git",
                        "-C",
                        str(self.project_root),
                        "commit",
                        "-m",
                        "auto_fixes: automatic repair pipeline",
                        "-m",
                        f"Auto-fixes applied on {datetime.now().isoformat()}",
                    ],
                    capture_output=True,
                    timeout=10,
                )
                print("[pipeline] [OK] 已自动 commit")
        except subprocess.TimeoutExpired:
            print("[pipeline] Git commit 超时")
        except Exception as e:
            print(f"[pipeline] Git 操作失败: {e}")


# ── CLI 入口 ──


def run_pipeline():
    """命令行入口"""
    import argparse

    parser = argparse.ArgumentParser(
        description="DeepCode Auto-Fixes Pipeline v2.0 — 自修复管线 (规则 + LLM 闭环)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例:
  python -m auto_fixes.pipeline                          # 扫描当前项目
  python -m auto_fixes.pipeline --path /path/to/project   # 指定项目
  python -m auto_fixes.pipeline --auto                    # 自动修复 (含 LLM 闭环)
  python -m auto_fixes.pipeline --mode plan               # 只扫描不修复
  python -m auto_fixes.pipeline --dry-run                 # 预览修复操作
  python -m auto_fixes.pipeline --no-llm                  # 禁用 LLM 修复
  python -m auto_fixes.pipeline --loop file.py            # verify→fix→verify 循环
  python -m auto_fixes.pipeline --auto --commit           # 修复+自动提交
        """,
    )
    parser.add_argument("--path", default=".", help="项目根目录 (默认当前目录)")
    parser.add_argument(
        "--mode",
        default="default",
        choices=["default", "plan", "auto", "acceptEdits", "bypass"],
        help="权限模式 (默认 default)",
    )
    parser.add_argument(
        "--auto", action="store_true", help="自动执行所有修复 (等同于 --mode auto)"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="预览模式，不实际修改文件"
    )
    parser.add_argument("--commit", action="store_true", help="修复后自动 Git commit")
    parser.add_argument("--no-llm", action="store_true", help="禁用 LLM 修复闭环")
    parser.add_argument(
        "--loop", metavar="FILE", help="对单个文件运行 verify→fix→verify 循环"
    )
    parser.add_argument(
        "--verifier",
        default=None,
        choices=["python_syntax", "python_type", "command", "typescript"],
        help="验证器 (--loop 模式, 默认按扩展名推断)",
    )
    parser.add_argument("--path-filter", nargs="*", help="只扫描指定文件/目录")
    parser.add_argument("--output", help="报告输出路径")
    parser.add_argument("--json", action="store_true", help="JSON 格式输出结果")

    args = parser.parse_args()
    mode = "auto" if args.auto else args.mode

    # --loop 模式: 直接使用引擎循环
    if args.loop:
        import asyncio

        engine = AutoFixEngine(project_root=args.path, llm_enabled=not args.no_llm)
        result = asyncio.run(
            engine.run_loop(
                target=args.loop,
                verifier=args.verifier,
                context={"file": args.loop},
            )
        )
        if args.json:
            print(json.dumps(result, indent=2, ensure_ascii=False))
        else:
            marker = {"fixed": "[OK]", "no_issue": "[OK]", "failed": "[FAIL]"}.get(
                result["loop_result"], "[?]"
            )
            print(f"\n{marker} 循环结果: {result['summary']}")
            for v in result["verify_results"]:
                print(
                    f"  verify: passed={v['passed']} errors={v['error_count']} ({v['command']})"
                )
            for f in result["fix_results"]:
                print(
                    f"  fix: success={f['success']} — {f.get('fix_applied', '')[:80]}"
                )
        sys.exit(0 if result["loop_result"] in ("fixed", "no_issue") else 1)

    pipeline = AutoFixPipeline(
        project_root=args.path, mode=mode, llm_enabled=not args.no_llm
    )
    result = pipeline.run(
        paths=args.path_filter,
        dry_run=args.dry_run,
        auto_commit=args.commit,
        llm_fallback=not args.no_llm,
    )

    if args.json:
        print(json.dumps(result, indent=2))
    else:
        status_markers = {
            "clean": "[OK]",
            "success": "[OK]",
            "partial": "[WARN]",
            "no_fix": "[INFO]",
        }
        marker = status_markers.get(result["status"], "[?]")
        print(f"\n{marker} 管线完成: {result}")

    sys.exit(0 if result["status"] in ("clean", "success") else 1)


if __name__ == "__main__":
    run_pipeline()
