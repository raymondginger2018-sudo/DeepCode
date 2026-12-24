# DEEPCODE 项目概述

## 项目定位
DEEPCODE 是一个增强版 AI 编码助手 CLI，基于 Deep Code CLI 二次开发，集成了大量 MCP 工具、Skills 和自研引擎。

## 技术栈
- **运行时**: Node.js v26+ / Python 3.12+
- **核心语言**: Python (核心引擎、MCP 服务器)
- **辅助语言**: JavaScript/TypeScript (CLI 插件、工具链)
- **AI 模型**: DeepSeek V4 (Flash/Pro/R1) + 可选 Anthropic Claude
- **MCP 协议**: Model Context Protocol (JSON-RPC 2.0 over stdio)

## 核心架构
- **deepcode-engine**: 核心引擎 (Python) — 工具注册、权限管理、Token 预算、事件总线
- **router-mcp**: 智能路由 — 根据任务复杂度自动选择模型
- **ghidra-mcp**: Ghidra 逆向分析桥接
- **skills 系统**: SKILL.md 驱动的可扩展能力包

## 关键目录结构
- `core/` — Deep Code CLI 源码 (clone)
- `.deepcode/` — Deep Code 配置 + Skills
- `.deepcode/skills/` — 项目级 Skills
- `core/mcp_servers/` — 自定义 MCP 服务器
- `tools/` — 分析工具集
- `scripts/` — Python 分析脚本

## MCP 生态
- tushareMcp — 股票数据
- playwright — 浏览器控制
- filesystem — 文件读写
- sqlite / duckdb — 数据库
- github — GitHub API
- ghidra-mcp — 逆向分析
- router-mcp — 智能路由
- deepcode-engine — 核心引擎
- winapp — Windows UI 自动化
- fetch — 网页抓取

## 编码规范
- Python: snake_case, type hints, f-strings
- TypeScript: camelCase, interfaces over types
- MCP 工具命名: `mcp__<服务名>__<工具名>`
- 配置文件: JSON with comments (settings.json)

## 仓库边界与卫生铁律 (2026-09-06 定)
- **本仓库** = HKUDS/DeepCode Python core (deepcode-hku) 的本地开发副本。
- **不是本仓库的一部分**：根目录下的个人实验内容（quant_trading/、targets/、CAD/、bounty/、
  knowledge-vault/、tools/ 大目录、编号目录 10~23 等）。它们已被 `.gitignore` 排除（见
  2026-09-06 卫生段），修改它们不属本仓库任务；也不要因为它们在根目录就当作源码分析。
  （原独立 JS 仓库 lessweb/deepcode-cli 已删除，其 TUI 源码已收编为本仓 `tui/`。）
- **密钥纪律**：`mcp_servers_canonical.json` 是唯一真相源且只允许 `${ENV_VAR}` 占位符；
  `settings.json` 与 `.mcp.json` 由 `python scripts/sync_mcp_config.py` 从 env / `.env`
  生成，均已 gitignore。禁止提交含明文密钥的派生文件。改动前先跑
  `python scripts/scan_secrets.py`（pre-commit 已接入 `--staged`）。
- **文件大小纪律**：新增 `.py` 超过 1200 行会被 `python scripts/check_file_sizes.py`
  拦截（pre-commit 已接入）。现存大文件在 `.size-allowlist` 属已知债务；拆分到阈值以下后
  移除对应行，而不是往 allowlist 里加新文件。
- **改动落地前自检**：`python scripts/land_check.py --quick`（lint + 关键测试 + secret 扫描）。

## mattpocock skills 执行规则 (2026-08-16 定)
- 来源: github.com/mattpocock/skills (MIT)，25 个已安装到 ./.deepcode/skills/ (项目级, 与原有 skills 同目录)。仅供 DEEPCODE 使用 (DSH 已撤, 不用)。
- 这些 skill (tdd / code-review / implement / to-spec / to-tickets / triage / research / prototype / diagnosing-bugs / domain-modeling / grilling / handoff / teach / wizard / setup-pre-commit 等) 面向前沿大模型编写。
- 铁律: 执行这些 skill 时必须挂云端模型 (DeepSeek V4 Flash/Pro 或 Anthropic Claude)，禁止用本地 Ollama (qwen2.5:3b 等小模型)。
- 原因: 本地 3B 模型推理能力不足，照执行会产出低质量结果；宁可跳过 skill 也不降级到本地小模型。

## 改进落地铁律 (2026-08-17 定)
- 给 DEEPCODE 的任何改进，**必须先落地到本地生效**（构建 + 安装到全局包 + 功能验证通过），之后才谈提 PR。
- PR 只是锦上添花（回馈上游社区 lessweb/deepcode-cli、HKUDS/DeepCode），初始目的永远是改进 DEEPCODE 本身。
- 顺序不可颠倒: **落地在前，PR 在后**。提 PR 前自检清单 (2026-10-11 校正：产物是 cli.js + chunks/ 分包，不在 dist/ 子目录)：
  1. 本地是否已 build (node scripts/build.js → packages/cli/dist/，含 cli.js + chunks/)？
  2. 是否已复制到全局安装 %APPDATA%\npm\node_modules\@vegamo\deepcode-cli\（cli.js 覆盖 + **chunks/ 整目录替换**，防旧分包残留）？
  3. `deepcode --version` 版本号是否符合预期？
  4. 特征标记是否在 bundle 里 (grep 全局包 cli.js)？
  5. 是否实机跑过 `-x -p` 功能验证？
- 若改进与 PR 分支冲突（如 dirty 工作树），以本地 merged 分支为落地源，PR 分支只做提交载体。

## 工程纪律（E1，源自 HKUDS/nanobot .agent/design.md，2026-08-29 落地）
> 来源: F:\DS-HARNESS\hkuds-study\nanobot\.agent\design.md（47.5k★ 极简 agent 框架的架构守则），对标文档 05-agent-ecosystem-scan.md。

1. **Core stays small; extend at the edges** — 新能力优先放工具/skill/MCP server/渠道适配器；`core/agent_runtime/runner.py` 等关键路径改动必须最小且有理由，不得内联到 agent 主循环。
2. **Less structure, more intelligence** — 优先简单可读代码，不为新框架层/间接层加结构；最好的修复往往是更小的 prompt、更紧的工具契约、一条聚焦的回归测试。难读的代码算缺陷，在评审里挡住，不停留在风格建议。
3. **Prefer duplication over premature abstraction** — 渠道/提供者间允许重复相似逻辑，不引入复杂基类/共享助手仅为消除重复；每个文件保持自包含可读。**判据（可机械检查）：helper 少于 3 个调用点就不抽，先复制；达到 3 个且逻辑非平凡，才是抽出来的时机。**（判据取自 NVIDIA Molt 贡献者规范，2026-11-21）
4. **Minimal change that solves the real problem** — 修 bug 只改必要部分，不捆绑无关重构；确需重构则独立 PR。
5. **Keep PRs reviewable** — 修复应讲清被保护的不变量、改最小表面、只加最贴近的回归测试；diff 开始跨界或混入清理就拆分。
6. **Type dynamic boundaries at the edge** — 网络载荷/持久化记录/第三方 SDK 对象是不信任的动态边界，在所属边缘做解析/规整，用 TypedDict 定型；不在核心扩散裸 dict；`typing.cast` 必须有运行时检查支撑。
7. **Explicit over magical** — 配置显式声明（Pydantic schema），错误处理抛清晰异常而非静默纠正；自动检测路径必须从工厂可追溯到具体实现类。
