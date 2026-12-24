# Background Agents 就绪位（issue → PR 触发面）

- **日期**: 2026-09-13
- **来源材料**: CS146S Week 8「Background Agents」（async cloud agents / fleets of parallel agents / issue→PR pipelines via Slack/Linear/GitHub）；https://themodernsoftware.dev/fall2025
- **落地对象**: 本仓库
- **性质**: 已落地（2026-12-13；默认关，开启需仓库变量 `BACKGROUND_AGENT_ENABLED=true` + issue 标签）

---

## 0. 一句话

"打标签 → 无人值守干活 → 开 PR"这条链上，**除"事件源"和"开 PR"外的所有环节都已在仓库里存在**。
本文件最初只做**接线设计**（2026-09-13）。

**2026-12-13 已按 P3 落地**：`cli/background_agent.py`（事件源读取、prompt 构造、
无头执行、预算/并发护栏、分支/提交/推送/draft PR/issue 回写）+
`.github/workflows/background-agent.yml`（`workflow_dispatch` 与
`issues: labeled` 两种触发）。默认关：仓库变量未设为 `true` 时 job 直接跳过。

## 1. 概念

Background Agent = 不给它开终端，它也能自己跑完一个 issue：

```
issue 被打标 ready-for-agent
        │
        ▼
[触发面] GitHub Actions → 拉起一次无头 DeepCode run
        │
        ▼
[执行面] headless run：读 issue 正文 → to-tickets → implement → tdd
        │
        ▼
[交付面] push 分支 + 开 PR（附验收证据）→ issue 回写结果
```

关键：**触发面**（事件→拉起）与**交付面**（结果→PR/回写）是缺的两块；中间的执行面已具备。

## 2. 现状盘点

| 环节 | 现有能力 | 证据 |
|---|---|---|
| 发令 | `triage` 打 `ready-for-agent` 标签 + 发 agent brief | `.deepcode/skills/triage/SKILL.md`（`ready-for-agent` = fully specified, ready for an AFK agent） |
| 拆解 | `to-tickets` 产出 tracer-bullet tickets | `.deepcode/skills/to-tickets/SKILL.md` |
| 执行 | `implement` → `tdd`（含 `/code-review`） | `.deepcode/skills/implement/SKILL.md` |
| **无头执行** | `cli/headless_turn.py`：headless adapter over the shared Project/Thread/Turn runtime | `cli/headless_turn.py`；依赖 `cli/project_trust.py`（需项目已信任）、`core/application/application.py` |
| **调度** | `cli/automation_cli.py`：`list` / `create` / `update`，支持 `AutomationScheduleKind` 与 `--interval-seconds` | `cli/automation_cli.py` |
| CI 惯例 | 4 个 workflow 已有 `workflow_dispatch`；`security-ci.yml` 有 `schedule` | `.github/workflows/{deploy-website,desktop-ci,release-desktop,security-ci}.yml` |

**结论**：执行面（无头 + 调度）与流程面（triage/to-tickets/implement/tdd）**均已接线**；
缺的只是"事件源"与"交付面"，属于**加法而非重写**。

## 3. 缺口（2026-09-13 盘点；以下 5 项已于 2026-12-13 闭合）

1. **无 issue 事件源**：`.github/workflows/` 中无 `on: issues` / label 触发，
   目前只有 `workflow_dispatch`（手动）与 `schedule`（定时）。⇒ 打标签不会自动拉起。
2. **无头执行未接 issue 上下文**：`headless_turn.py` 是通用无头适配器，
   没有"从 issue 正文构造 prompt / 分支名 / 验收标准"的那一层胶水。
3. **无自动开 PR 能力**：仓库内无 `gh pr create`（`scripts/update_pr_doc.py` 只是**读** PR 状态更新文档，不是开 PR）。⇒ 干完活得靠人或另写一步。
4. **无并发 / 预算上限**：`automation_cli.py` 有调度但无"单次 run 的 token 上限 / 同时最多几个 agent"，Background Agent 天然会烧钱与抢资源。
5. **无结果回写与审计**：跑完不回写 issue（成功/失败/为什么），也无"本次 run 的轨迹归档"，人无法复核。

**闭合方式**：1–3 由 `cli/background_agent.py` 与 workflow 接线；4 由
`--max-concurrent`（GitHub Actions 中查询 in-progress runs）与
`--token-budget` 实现；5 由 draft PR 正文、issue 评论和
`~/.deepcode/background-agent-runs/` 运行轨迹实现（workflow 同时上传 artifact）。

## 4. 落地形态（原 P1–P3 三档，现一并实现）

> 实施说明：workflow 同时提供 `workflow_dispatch`（等价原 P1）与
> `issues: labeled`（原 P2），并直接包含原 P3 的交付与护栏。
> `ready-for-agent` 仍是硬前置；交付物一律是 **draft PR**，不会自动合并。

启用清单：

| 配置 | 位置 | 作用 |
|---|---|---|
| `DEEPSEEK_API_KEY` | Actions secret | 模型凭证（workflow 写入 `deepseek` 连接） |
| `BACKGROUND_AGENT_ENABLED` | Actions variable | 必须为 `true`，否则 job 跳过 |
| `BACKGROUND_AGENT_MODEL` | Actions variable（可选） | 模型 id 覆盖 |
| `BACKGROUND_AGENT_MAX_CONCURRENT` | Actions variable（默认 2） | 全局并发上限，`0` = 不限 |
| `BACKGROUND_AGENT_TOKEN_BUDGET` | Actions variable（默认 0） | 单次 token 上限，超限不交付 |

原分档设计保留如下，便于对照：

### P1 — 手动触发最小闭环（不碰事件源）
- 新增 `.github/workflows/background-agent.yml`：仅 `workflow_dispatch`（**与现有 4 个 workflow 惯例一致**），入参 `issue_number`。
- 步骤：checkout → 安装依赖 → `python -m cli.headless_turn` 跑一次 → `git push` 分支。
- 开关：`workflow` 只在手动点按钮时运行 ⇒ 天然默认关。
- **验收**：手动对一个测试 issue 跑一次，产出分支（尚不自动开 PR）。

### P2 — label 触发（打开事件源）
- 加 `on: issues: types: [labeled]`，条件 `github.event.label.name == 'ready-for-agent'`。
- 复用 P1 的 job 主体（不重写）。
- **验收**：给 issue 打 `ready-for-agent`，workflow 自动拉起并产出分支。

### P3 — 自动交付 + 护栏
- 交付面：用 GitHub API 开 draft PR，正文附验收证据（测试输出 / 变更摘要），issue 回写结果评论。
- 护栏：并发上限（同时最多 N 个）、单次 token 预算上限、失败不重试超过 M 次；run 轨迹归档到可复核位置。
- **验收**：一次标签触发 → 自动产出 draft PR + issue 回写；超预算/超并发被拒绝且有日志。

## 5. 安全边界（现行）

- **默认关**：仓库变量 `BACKGROUND_AGENT_ENABLED` 不为 `true` 时 job 不会运行。
- **入口受限**：仅 `workflow_dispatch` 与 `issues: labeled`；label 必须是
  `ready-for-agent`。
- **只开 draft PR**：从不自动合并；正文附运行摘要与 token 用量。
- **并发/预算护栏**：`BACKGROUND_AGENT_MAX_CONCURRENT`（默认 2）、
  `BACKGROUND_AGENT_TOKEN_BUDGET`（0 = 不限）；超限不发 PR，写回 issue。
- **单 issue 串行**：workflow `concurrency` 不取消进行中的运行。
- **无人值守权限**：Turn 以 `--permission-mode bypass` 运行（无人交互审批），
  仅在隔离的一次性 CI checkout 上启用。
- **不**改 `headless_turn.py` / `automation_cli.py`；胶水全部在新增模块。
- **不**改 `triage` 的标签语义，也**不**绕过它：未打 `ready-for-agent` 的
  issue 一律拒绝（退出码 2）。

## 6. 验收（2026-12-13）

- [x] `cli/background_agent.py` 存在；纯函数与命令构造有单测
  （`tests/test_background_agent.py`，17 passed）。
- [x] `.github/workflows/background-agent.yml` 提供两种触发且默认关。
- [x] 未修改 `cli/headless_turn.py` / `cli/automation_cli.py`。
- [x] 自动交付仅限 draft PR + issue 回写 + 运行轨迹（artifact）。
- [ ] 首次真实 issue 运行：需配置 `DEEPSEEK_API_KEY` secret 与
  `BACKGROUND_AGENT_ENABLED=true`，并在默认分支上给 issue 打
  `ready-for-agent` 标签。

## 7. @deepcode 提及触发（2026-12-14）

`issue_comment: created` + `@deepcode`：在 issue/PR 评论里直接点名，仍默认关
（`BACKGROUND_AGENT_ENABLED=true` + `DEEPSEEK_API_KEY`）。

| 模式 | 触发 | 行为 |
|---|---|---|
| `review`（PR 默认） | `@deepcode review` 或 PR 上任意提及 | 只读（`--access read-only`）审 diff，回帖 |
| `ask`（issue 默认） | `@deepcode ask ...` 或 issue 上任意提及 | 只读回答，回帖 |
| `implement` | `@deepcode implement ...` | issue：需 `ready-for-agent` 标签，复用背景代理开 draft PR；同仓 PR：提交到 PR 分支 |

安全门：`author_association` 仅 `OWNER`/`MEMBER`/`COLLABORATOR`；Bot 评论
忽略；只处理 `created`；workflow 必须位于默认分支；fork PR 的
`implement` 直接拒绝（不执行 fork 代码）。实现：
`cli/mention_agent.py` + `.github/workflows/agent-mention.yml`，只读模式复用
`cli/background_agent.run_turn` 并透传 `access`；测试
`tests/test_mention_agent.py`。

注意：`GITHUB_TOKEN` 推送的提交不会触发其他 workflow（GitHub 设计），
生成的 PR 需手动重跑 CI。

## 8. 交叉引用

- MCP 消费面就绪位：`docs/MCP_PORTAL.md`
- 供应链加固（中转站威胁，同属"信任边界"议题）：`docs/ROUTER_SUPPLY_CHAIN_HARDENING.md`
- 流程链路：`.deepcode/skills/{triage,to-spec,to-tickets,implement,tdd}/SKILL.md`
- 无头与调度：`cli/headless_turn.py`、`cli/automation_cli.py`
- CI 惯例参考：`.github/workflows/security-ci.yml`（`workflow_dispatch` + `schedule`）
