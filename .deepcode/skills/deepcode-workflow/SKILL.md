---
name: deepcode-workflow
description: "DEEPCODE 工作流引擎 v5.0。RUFLO 八阶段自动编排 + auto_fix_execute 执行型修复闭环 + cascade_execute Plan→Execute→Verify 状态机。改前检索→改后验证→失败自动修复→完工沉淀。v5.0: Claude Code 同款 auto-fix + cascade。触发词：'来开发个''分析XX''多角度看看''反复改直到好''流水线''RUFLO''自动修复''cascade'等。"
---

# DEEPCODE 工作流引擎 v5.0 — SKILL 驱动 + MCP 执行 + 闭环引擎

> v5.0: auto_fix_execute 执行型修复闭环 + cascade_execute Plan→Execute→Verify 状态机 (参照 Claude Code activateSession())
> v4.1: analyze_context 超时修复(rg替代逐文件读取) + 用量追踪 + Token Saver 深度联动
> v4: 编排逻辑从 MCP 移入 SKILL.md → 自动影响 LLM 行为，MCP 工具只做原子执行。

## RUFLO 八阶段

```
Recall → Understand → Plan → Fix → Verify → Learn → Optimize → Gate
  🧠        🔍         📋     🔧      ✅       🧠        🎯       🚦
```

---

## L1: 自动触发规则 (Always-On)

**以下规则在每轮对话中自动生效，无需手动调用 `ruflo_pipeline`：**

### 改前
| 情境 | 行为 |
|:-----|:-----|
| 收到新任务 | `recall_memory(keywords=任务关键词)` 检索经验 |
| 涉及不熟悉的文件 | `analyze_context(topics=相关关键词)` 了解上下文 |
| 复杂任务 (>3步) | `decompose_task(goal=任务)` 拆解 → `UpdatePlan` |
| **长任务开始前** (v4.1) | **`token_saver.status` 检查 Token 余量 → 不足时先压缩** |

### 改中
| 情境 | 行为 |
|:-----|:-----|
| **每次修改完成后** | **必须 `verify` 验证** (改完必验) |
| verify 失败 | `auto_fix(error_log)` 诊断 → 实施修复 → re-verify |
| verify 失败 ×3 | 报告用户, 不在同一处循环 |

### 改后
| 情境 | 行为 |
|:-----|:-----|
| 任务完成 | `quality_gate` 判定 |
| 学到新教训 | `save_memory` 写入 CLAUDE.md |
| 代码 >50行新增 | `review_code` 审查 |

---

## L2: 五种工作模式

### 🏗️ 流水线 —关键词: "来开发个""完整分析""流水线""全面"
```
recall_memory → analyze_context → decompose_task → 逐步实施 → verify → quality_gate → save_memory
```

### ⚡ 直接执行 — 关键词: "直接""快""简单"
```
单步执行 → verify → [失败时 auto_fix]
```

### 🔀 并联分析 — 关键词: "多角度""并联""同时分析""各方面"
```
decompose_task → 并行执行多个独立步骤 → 汇总 → quality_gate
```

### 🔄 深度迭代 — 关键词: "反复改""修到好""调试""debug"
```
Loop (≤5): verify → failed? → auto_fix → fix → verify → passed? exit
```

### 🧠 复盘记忆 — 关键词: "记住了""以后注意""沉淀"
```
save_memory → 写入 CLAUDE.md 对应 section
```

---

## L3: 通用行为准则

1. **Think First** — 动手前用 `recall_memory` + `decompose_task` + `UpdatePlan`
2. **Surgical** — 只改需求指定的文件, 不改格式/注释/无关代码
3. **Read First** — 改任何文件前先 Read, 大文件只读相关片段
4. **Verify Always** — 每次修改后用 `verify` 验证, 失败用 `auto_fix_execute` 自动修复循环 (≤3轮, doom loop 保护)
5. **Save Lessons** — 任务完成后用 `save_memory` 记录教训

---

## MCP 工具 (原子执行 + 闭环引擎)

| 阶段 | 工具 | 说明 |
|:-----|:-----|:-----|
| Recall | `recall_memory` | 从 CLAUDE.md 检索经验 |
| Understand | `analyze_context` | 扫描项目结构/依赖/入口 |
| Plan | `decompose_task` | 拆解任务为可验证步骤 |
| Plan | `cascade_execute` | **v5.0** Plan→Execute→Verify→Adapt 闭环状态机 |
| Fix | `implement_code` | 生成代码骨架+测试计划 |
| Verify | `verify` | 运行命令返回结构化结果 |
| Verify | `auto_fix` (建议型) | 解析错误生成修复方案 |
| Verify | `auto_fix_execute` | **v5.0** 执行型修复闭环 (verify→fix→re-verify ≤3轮) |
| Learn | `save_memory` | 沉淀教训到 CLAUDE.md |
| Optimize | `review_code` | 五维代码审查 |
| Optimize | `simplify_code` | 代码简化 |
| Gate | `quality_gate` | 完成质量判定 |
| Stats | `usage_stats` | 工具调用统计 |

### v5.0 auto_fix_execute 用法示例

```
auto_fix_execute(verify_command="python test.py", max_rounds=3)
→ 自动运行 python test.py
→ 失败 → 解析错误 → 生成 fix_instructions
→ LLM 按指令修复 → 重新运行 python test.py
→ 通过! (或 3 轮后放弃)
```

### v5.0 cascade_execute 用法示例

```
cascade_execute(goal="实现用户登录API")
→ 自动拆解为 4 步
→ 逐步执行, 每步 auto_fix_execute 验证
→ 失败 → 自适应 (插入诊断步骤)
→ 全部通过 → quality_gate
```

---

## 与本项目已有规则的兼容性

| 现有规则/配置 | 关系 |
|:-------------|:-----|
| **CLAUDE.md** | 执行框架 vs 领域知识。先走本 SKILL 流程，再按 CLAUDE.md 做分析 |
| **Karpathy Guidelines** | 贯彻 Think First / Simplicity / Surgical / Goal-Driven |
| **Token Saver** | 长任务配合 watchdog + compress_context |
| **UpdatePlan** | decompose_task 的输出直接用于 UpdatePlan |
