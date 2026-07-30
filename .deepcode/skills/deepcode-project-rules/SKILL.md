---
name: deepcode-project-rules
description: DEEPCODE 项目的编程规范和架构约定。包含 Python/TypeScript 编码规范、MCP 开发指南、Skills 编写规则。当用户要求写代码、修 bug、加功能、代码审查时使用。
---

# DEEPCODE 项目规则

## Python 规范
- 使用 Python 3.12+ 类型注解 (`def func() -> None:`)
- 命名: 函数/变量 `snake_case`, 类 `PascalCase`, 常量 `UPPER_CASE`
- f-string 优先于 `.format()` 和 `%`
- 异常: 自定义异常继承 `Exception`, 不要捕获裸 `except:`
- 导入顺序: 标准库 → 第三方 → 本地模块，每组之间空一行
- MCP 服务器用 `FastMCP` 框架实现

## TypeScript 规范
- 使用 TypeScript 5.x + strict 模式
- 命名: 函数/变量 `camelCase`, 类型/接口 `PascalCase`
- `interface` 优先于 `type`（对象类型用 interface，联合类型用 type）
- async/await 优先于裸 Promise
- 避免 `any`，用 `unknown` 代替

## MCP 开发指南
- 工具命名: `mcp__<服务名>__<工具名>`
- 参数: 用 `str` 和 `json.loads` 传递复杂参数（FILESYSTEM MCP通信限制）
- 错误处理: 返回 `{"ok": false, "error": "..."}` 格式
- 日志: 用 `logging` 模块，输出到 stderr

## Skills 编写规则
- SKILL.md 必须包含 frontmatter: `name` + `description`
- description 要包含触发关键词（agent 靠 description 匹配）
- 实现文件放同目录的 `scripts/` 或 `references/` 下
- Skill 名在 `enabledSkills` 中启用

## 项目架构概览 (来自 deepcode-improvements)

7 项 Claude Code 启发的改进及当前状态:

| # | 改进 | 状态 | 承载方式 |
|:-|:-----|:----:|:---------|
| 1 | Plan 权限模式 | ⚠️ | `permission_gate.py` + auto_fixes |
| 2 | Plugin URL 加载 | ❌ | `plugin_loader.py` (独立CLI) |
| 3 | MCP Strict Mode | ⚠️ | `.mcp.json` 统一配置 |
| 4 | Telemetry 骨架 | ✅ | `deepcode-telemetry` MCP |
| 5 | 多 Provider 抽象 | ✅ | `provider-router` MCP |
| 6 | Local 级 Settings | ❌ | `settings.local.json` 待集成 |
| 7 | 扩展 Hook 事件 | ✅ | `deepcode-hooks` MCP |

详细演进见 `IMPROVEMENTS.md` (根目录)。

## 项目特定
- 核心引擎: `core/mcp_servers/` 下的 Python 文件
- MCP 配置: `.mcp.json` (权威) + `.deepcode/settings.json` (DEEPCODE-only)
- 数据库: `F:/DEEPCODE/database.db` (SQLite)
- 逆向工具: Ghidra MCP 桥接在 `tools/ghidra-mcp/`
