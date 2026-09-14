# Background Agents 就绪位（issue → PR 触发面）

- **日期**: 2026-09-13
- **来源材料**: CS146S Week 8「Background Agents」（async cloud agents / fleets of parallel agents / issue→PR pipelines via Slack/Linear/GitHub）；https://themodernsoftware.dev/fall2025
- **落地对象**: C:\deepcode
- **性质**: 就绪位（默认关，**本次无任何运行时改动**）

---

## 0. 一句话

"打标签 → 无人值守干活 → 开 PR"这条链上，**除"事件源"和"开 PR"外的所有环节都已在仓库里存在**。
本文件只做**接线设计**，不新建大件、不改运行时行为。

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

## 3. 缺口

1. **无 issue 事件源**：`.github/workflows/` 中无 `on: issues` / label 触发，
   目前只有 `workflow_dispatch`（手动）与 `schedule`（定时）。⇒ 打标签不会自动拉起。
2. **无头执行未接 issue 上下文**：`headless_turn.py` 是通用无头适配器，
   没有"从 issue 正文构造 prompt / 分支名 / 验收标准"的那一层胶水。
3. **无自动开 PR 能力**：仓库内无 `gh pr create`（`scripts/update_pr_doc.py` 只是**读** PR 状态更新文档，不是开 PR）。⇒ 干完活得靠人或另写一步。
4. **无并发 / 预算上限**：`automation_cli.py` 有调度但无"单次 run 的 token 上限 / 同时最多几个 agent"，Background Agent 天然会烧钱与抢资源。
5. **无结果回写与审计**：跑完不回写 issue（成功/失败/为什么），也无"本次 run 的轨迹归档"，人无法复核。

## 4. 就绪位设计（默认关，分三档）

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

## 5. 明确不做

- **不**启用任何 event 触发（P1 只到 `workflow_dispatch`）。
- **不**改 `headless_turn.py` / `automation_cli.py` 的现有接口（若需胶水，新增薄脚本，不改既有函数签名）。
- **不**改 `triage` 的标签语义（`ready-for-agent` 含义保持 "fully specified, ready for an AFK agent"）。
- **不**在 P1/P2 引入自动开 PR（避免无人复核的 PR 噪音）。
- **不**绕过 `triage`：未打 `ready-for-agent` 的 issue 不得被拉起（"fully specified" 是前置条件）。

## 6. 验收（本就绪位本身）

- [ ] 本文件存在，且头部标明"就绪位 / 默认关 / 无运行时改动"。
- [ ] 「现状盘点」中每条都能在仓库里找到对应文件（已就地验证）。
- [ ] 未新增/修改任何 `.github/workflows/*`（P1 才建，且只 `workflow_dispatch`）。
- [ ] 未修改 `cli/` 与 `core/` 任何运行时文件。

## 7. 交叉引用

- MCP 消费面就绪位：`docs/MCP_PORTAL.md`
- 供应链加固（中转站威胁，同属"信任边界"议题）：`docs/ROUTER_SUPPLY_CHAIN_HARDENING.md`
- 流程链路：`.deepcode/skills/{triage,to-spec,to-tickets,implement,tdd}/SKILL.md`
- 无头与调度：`cli/headless_turn.py`、`cli/automation_cli.py`
- CI 惯例参考：`.github/workflows/security-ci.yml`（`workflow_dispatch` + `schedule`）
