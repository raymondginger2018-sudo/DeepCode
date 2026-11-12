# 调研报告：huangruiteng/loopx 与 DEEPCODE 的适配评估

- 日期：2026-09-19
- 对象：**huangruiteng/loopx** — *Long-horizon agent control plane for durable, governed work across Codex, Claude Code, and other harnesses*
- 来源（一手）：https://github.com/huangruiteng/loopx 、`raw.githubusercontent.com/.../main/README.md`、`pyproject.toml`、`docs/integrations/*`、`docs/reference/protocols/host-integration-surface-v0.md`、GitHub REST API
- 性质：外部情报 → 本仓库（HKUDS/DeepCode Python core 本地开发副本）可用性判断
- 结论（先行）：**值得精读做设计对标；不建议现在把它装成运行时依赖。** 详见 §5。

## 0. 研究过程与可信度纪律

- 实体确认唯一：GitHub `search/repositories?q=loopx` 共 115 个结果，**只有 `huangruiteng/loopx` 是真实项目**
  （5893★ / 556 fork）；其余全部 ≤4★（含 `LoopXFadeTool` 4★、`loopx-pki` 1★ 等无关同名项目）。
  因此本报告不涉及同名歧义。
- 所有事实性论断只取自**一手来源**：GitHub API 元数据、仓库 README/pyproject/docs 原文。
  **未使用 WebSearch 结论**——本仓库此前已有教训（见 `docs/2026-09-13_调研-NVIDIA-SoL-Pi…`：WebSearch 对同一对象给出两个互相矛盾且均为编造的答案）。
- 未能验证的部分在文中显式标注为「未验证」。

## 1. 事实基座（API 实测，2026-09-19 03:39Z）

| 项 | 值 |
|---|---|
| 仓库 | `huangruiteng/loopx` |
| 定位 | Long-horizon agent **control plane**（控制平面），非 agent 框架、非执行运行时 |
| 语言 | Python（核心）＋ TypeScript（`loopx/control_plane/*.ts`，RFC 正在迁移控制平面到 TS） |
| 许可证 | Apache-2.0（另有 `LICENSE-MIT` 与 `NOTICE`） |
| 规模 | 5893★ / 556 fork / 86 open issues；仓库文件树 4501 个文件，size ≈ 86 MB |
| 时间 | created 2026-05-31；pushed 2026-09-19T03:14Z（**当天仍在提交**）；版本 1.0.6 |
| 运行时要求 | `requires-python = ">=3.11"`；**`dependencies = []`（零运行时依赖）** |
| 入口 | `loopx`（CLI）、`loopx dashboard`（本地 PWA）、桌面预览（macOS 签名 / Windows 手动更新） |
| 本地优先 | `docs/public-private-boundary.md`；控制平面状态留在本机 |

一手引用（README）：LoopX "runs on top of different agent harnesses rather than replacing them"，保留 objective / gates / todos / scope / evidence / quota，由 harness 执行 bounded turn。

## 2. 它到底解决什么问题（README 的机制描述）

```text
objective / issue / project
   ▼
LoopX state: objective + gates + todos + scope + evidence + quota
   ├─ 需要人类判断 ─▶ 提一个具体问题然后等待
   ├─ 有安全回退   ─▶ 只跑一个有界 agent slice
   ▼
Codex / Claude Code / Cursor / shell agent 执行一个 turn
   ▼
写回 evidence + handoff + next todo ─▶ quota 决定下一 tick
```

关键设计立场（README 原文）："It is **not** another agent framework or a provider-specific orchestration runtime"；
"LoopX is not an autonomous production controller"（危险权限、发布、生产写入、最终归属权始终留给人）。

## 3. 集成面：它能不能驱动 DEEPCODE？

### 3.1 已有连接器（`docs/integrations/runtime-connector-catalog.md`，一手）

目录列出 11 个 connector id：`codex_app_heartbeat`、`trae_app`、`codex_app_ssh_goal`、`codex_cli_tui`、
**`claude_code_loop`**、`opencode_goal_loop`、`opencode2_goal_worker`、`pi_goal_loop`、
**`shell_worker`**、**`http_webhook`**、**`worker_bridge`**。

**DEEPCODE 不在目录内，也没有通用"自带 harness 即插即用"承诺。** 但目录同时给出了通用字段契约
（`wake_triggers` / `state_writeback` / `liveness_signal` / `budget_meter` / `boundary` / `smoke_expectation`），
说明新增宿主是被设计支持的扩展方向。

### 3.2 集成协议（`docs/reference/protocols/host-integration-surface-v0.md`，一手）

> "The compatibility baseline remains **the CLI**. Hook, MCP, and server adapters are **thin facades** over the same registry…"

v0 协议刻意很小：**thin hook activation、lifecycle 读取、受控 todo/gate 写入、可选 lease 写入、compact status 投影、CLI fallback、公私边界不变量**。

Thin Hook Activation 的 6 步（原文）：
1. 解析 goal id 与已注册 agent id；
2. 缺 CLI 时跑 `loopx doctor`；
3. 用共享 global registry 读 `quota should-run`；
4. 把 `interaction_contract` / `goal_boundary` / `agent_lane_next_action` 传进宿主 turn；
5. 需要具体问题或 payload todo 时停下；
6. scheduling / quota spend / writeback 交给 LoopX 正常生命周期。

> **对本仓库的含义**：DEEPCODE 接 LoopX 不需要 fork 它，只需要在**每 tick** 调一次 CLI
> （`quota should-run` → 跑一个 bounded slice → `todo`/`refresh-state`/`quota spend-slot` 写回）。
> 这正是 `shell_worker` 与 `worker_bridge` 两条已有通道的形态，也和本仓库 `deepcode-loop.bat`、
> `core/schedule/scheduler.py` 的既有骨架同构。

### 3.3 权威边界（以 DSH 插件为例，一手）

`docs/integrations/deepseek-harness-control-plane-adapter.md` 给出三方权责表：
DSH 管 session/model/tool/sandbox/账单/trace；LoopX 管 goal/agent/todo/binding/quota/lifecycle/evidence/settlement；
插件只做固定 argv CLI 适配、**exact-Session** 激活状态、一个 pending continuation 预留、loopback GoalBar 传输。

fail-closed 语义（原文）："Only `status=bound` with one exact Goal/Agent pair admits the GoalBar and Driver.
Missing or ambiguous bindings **fail closed**."；激活事实必须是 typed event（skill 调用或成对成功的 tool call），
普通散文、`/loopx-init`、skill 目录、已有 registry 都**不**激活。

### 3.4 Windows 友好度（一手，含未验证项）

- 有 `loopx/windows_install.py`；README 明说 Windows 桌面预览"use manual updates and a separately installed CLI"。
- pyproject `dependencies = []` → 纯 Python，无 wheel 依赖风险；但 `requires-python >=3.11`，
  本机 `python3` 为 **3.14.7**。**声明上界未标注**，3.14 实跑是否通过**本报告未验证**（需本机 `loopx doctor` 实测）。

## 4. 与本仓库现状的重叠/缺口（本地实测）

| 能力 | LoopX | 本仓库现状 |
|---|---|---|
| 长程目标状态外部化 | ✅ 一等公民（goal/todo/evidence/quota） | ⚠️ 已有 `docs/AUTOMATION_ARCHITECTURE.md`（Automation → immutable revision → Run → canonical Goal）、`core/sessions/thread_goal_store.py`、`docs/BACKGROUND_AGENTS.md`（就绪位，默认关） |
| 循环工程方法论 | ✅ 产品化 | ✅ 已有 skill：`loop-engineering`（LoopsBench：DAG + 就绪前沿 + 回归义务）、`long-horizon-harness`（MEA 循环）、`controller-worker-separation`（LoopArena, arXiv:2608.28281） |
| 调度/quota 计数 | ✅ quota/scheduler/settlement 全套 | ⚠️ 有 `core/schedule/scheduler.py`、token 预算（engine 侧），**无 per-goal quota 结算语义** |
| 证据/写回/交接 | ✅ evidence + handoff + writeback 事务 | ⚠️ 有 `core/observability/bus.py`（事件总线，含 usage 字段）、`repeat_guard.py` |
| 执行运行时 | ❌ 刻意不做 | ✅ 本仓库就是 harness（DEEPCODE CLI / engine / hooks / sandbox） |
| 多宿主连接器 | ✅ 11 个（Codex/Claude Code/opencode/pi/trae/shell/webhook/bridge） | — |
| 长程 benchmark | ✅ `benchmark/LHTB`、`deepswe`、`deepswe-gptxhigh-v1`、`swe-marathon`、`widesearch` | ✅ `envharness/`（SWE-bench lite/verified）、`eval/` |

**判断**：LoopX 覆盖的正是本仓库 P2/P3 文档（`docs/P2_AGENT_EXECUTION_ARCHITECTURE.md`、`docs/P3_DESKTOP_RUNTIME_ARCHITECTURE.md`）
所指向的**控制平面那一层**——是**同一块地的另一种实现**，不是互补的执行层。

## 5. 结论与建议

### 5.1 现在该做的（P0，成本≈0，收益明确）

1. **只读对标，不装运行时。** 优先精读四份一手文件，抄语义而不是抄代码：
   - `loopx/control_plane/turn_loop_controller_contract_v0.json`（turn 契约）
   - `docs/reference/protocols/host-integration-surface-v0.md`（宿主接入 v0）
   - `docs/integrations/runtime-connector-catalog.md`（连接器字段契约）
   - `loopx/claude_goal_mode/README.md`（Claude 系宿主的 opt-in 安装与 `--harden` 工具门）
2. **可直接借鉴的三条硬规则**：
   - **无进展不花钱**：只有 validated writeback 之后才 spend quota；gate / 等待 / final check / blocked 一律 no-spend。
   - **fail-closed 绑定**：缺失或歧义绑定即拒绝，而不是猜测。
   - **typed 激活事实**：靠事件类型（成对成功的 tool call）判定激活，不靠散文/目录/已存在配置文件。

### 5.2 若真要集成（P1，需自己写适配）

- 走 **CLI-as-contract**（`shell_worker` 形态）：`loopx doctor` → `quota should-run` → 一个 bounded DEEPCODE slice → writeback。
- **保持进程边界，不 vendor 代码**。理由是本仓库自定的 E1 工程纪律：
  "Core stays small; extend at the edges" + "Prefer duplication over premature abstraction"。
  把 4501 文件 / 86 MB / Python+TS 双核心的仓库并入本仓库根目录与该纪律直接冲突。
- 先做只读冒烟（`loopx doctor` + `quota should-run` 不 spend），再谈写回。

### 5.3 明确不建议

- **不要因为 LoopX 的最佳支持集成是 DSH 插件而回退 DSH。** 一手证据：`packages/dsh-loopx-plugin`、
  `loopx/dsh_goal_mode/`、`docs/plans/2026-08-20-dsh-native-skill-driver.md` 均围绕 DeepSeek Harness；
  而本仓库既定纪律是「DSH 已撤，不用」。这是一条容易把人拉回已放弃路线的重力井，需显式拒绝。
- 不要把 `loopx/claude_goal_mode` 当作 DEEPCODE 的即插即用件：它在 Claude Code 的 `/loop` + `.claude/`
  命名空间上工作，本仓库使用 `~/.deepcode/hooks.json` 与 `core/plugins/`（非 Claude 命名空间），
  移植是**改写工作量**而非安装工作量。

### 5.4 待验证清单（诚实边界）

- [x] ~~本机 Python 3.14 能否跑通 `loopx doctor`~~ → **已验证通过，见 §6.1**。
- [ ] Windows 预览安装器的手动更新路径是否与本地 `deepcode-updater.ps1` 流程冲突。
- [ ] `benchmark/LHTB` 的评分口径与 `envharness/`（SWE-bench lite）是否可比——若可比，方法论层面价值高于代码层面。

---

## 6. 实测：只读冒烟（2026-09-19，本机）

### 6.1 方法（零安装、零落盘）

遵守本仓库 worker-bridge 式隔离思路，**不 pip install 到 site-packages**：

1. `python -m pip download loopx --no-deps -d .tmp/loopx_pkg` → `loopx-1.0.5-py3-none-any.whl`（5.9 MB，1292 个条目）
2. 校验 METADATA：`Repository = https://github.com/huangruiteng/loopx`、`License-Expression: Apache-2.0`、
   `Requires-Python: >=3.11`、**无强依赖**（仅 `deepseek-harness` / `test` 两个 extra）→ 确认是同一项目，非同名包
3. 解包到 `.tmp/loopx_src`，以 `PYTHONPATH` 源码挂载方式运行，cwd 为空白沙箱 `.tmp/loopx_sandbox`

> 注：PyPI 最新为 **1.0.5**，GitHub main 为 **1.0.6**——安装版落后 main 一个小版本，评估时以此为准。

### 6.2 结果

| 检查 | 结果 |
|---|---|
| `python -m loopx.cli --version` | ✅ `loopx 1.0.5`（**Python 3.14.7 跑通**） |
| `--help` | ✅ 完整命令树（`quota` / `doctor` / `turn` / `task-lease` / `evidence-log` / `refresh-state` …） |
| `doctor --format json` | ✅ 输出结构化体检报告，识别 `install_kind=python_distribution`；`ok=false` 属预期（源码挂载不在 PATH） |
| 落盘检查 | ✅ **沙箱内零文件**——doctor + 3 次 quota 调用后 `find . -type f` 为空 |
| Windows 支持证据 | ✅ wheel 内含 `scripts/install-windows.ps1`、`scripts/loopx.ps1` |

**结论：§5.4 第 1 条待验证项关闭——Python 3.14 可跑，且只读冒烟无副作用。**

### 6.3 `quota should-run` 的真实输出契约（一手，实测）

`--format` / `--registry` / `--runtime-root` 是**全局参数，必须写在子命令之前**（写在后面报 unrecognized arguments）。

实测三种返回：

```jsonc
// A. 缺 --goal-id → 拒绝执行
{ "ok": false, "mode": "should-run", "decision": "skip", "should_run": false,
  "error_code": "QUOTA_VALIDATION_FAILED",
  "reason": "`loopx quota should-run` requires --goal-id",
  "state": "blocked_validation", "waiting_on": "codex",
  "status": "quota_validation_failed", "source": "quota",
  "recommended_action": "fix the command arguments before retrying" }

// B. 状态采集失败 → 拒绝执行 + 落账
{ "ok": false, "goal_id": "demo-goal", "decision": "skip", "should_run": false,
  "error_code": "quota_unexpected_collection_error", "state": "blocked_health",
  "recommended_action": "fix quota/status collection before spending automatic compute",
  "rollout_event": { "schema_version": "loopx_rollout_event_v0",
                     "event_kind": "quota_should_run", "status": "skip", ... } }

// C. --runtime-profile 与 --host-surface 同时给 → 参数互斥拒绝
{ "error_code": "QUOTA_VALIDATION_FAILED",
  "reason": "--runtime-profile cannot be combined with --host-surface, --scheduler-owner, or --execution-mode" }
```

三条实测结论：

1. **决策信封是 typed 的**：`ok / decision / should_run / error_code / reason / state / waiting_on / status / recommended_action`，
   宿主不需要解析自然语言即可决定"下一 turn 跑不跑"。
2. **fail-closed 是真的**：参数缺失、状态采集失败、参数互斥——三种情况全部 `should_run:false`，
   **没有一种默认为"跑"**。
3. **拒绝也进账本**：失败路径同样产出 `loopx_rollout_event_v0`（`event_kind=quota_should_run`）。
   这是"决策级审计"，与本仓库 `core/observability/bus.py` 的 **token 级** usage 事件是**两个层次**。

**重要修正 §3.1**：虽然 DEEPCODE 不在连接器目录里，CLI 实际暴露了通用宿主位——
`--runtime-profile {…,generic_cli,outer_controller}`、`--host-surface {…,generic_cli,local_scheduler}`。
即 LoopX 对"非知名 harness"留了 **generic_cli / outer_controller 一等入口**，
比我先前基于目录的判断更乐观：接入是"按契约调用"，不是"改 LoopX 源码"。

### 6.4 turn 事务契约（一手，`loopx/control_plane/turn_transaction_contract.json`）

```json
{ "schema_version": "loopx_turn_transaction_contract_v0",
  "phases": ["host_execute", "typed_result", "validation",
             "durable_writeback", "quota_spend", "scheduler_apply", "scheduler_ack"] }
```

**`quota_spend` 排在 `durable_writeback` 与 `validation` 之后** —— 这就是 README "无进展不花钱" 的机器可读形式。
`host_execute` 执行、`typed_result` 定型、`validation` 校验，三者未通过则永不进入 spend。

## 7. 差距清单（对照本仓库实测，含文件行号证据）

| LoopX 机制 | 本仓库现状（实测证据） | 差距判定 |
|---|---|---|
| `quota should-run` 决策信封 | **无**：`core/` 内 `should_run` 命中 **0** 个文件 | ❌ 缺"是否允许花下一次计算"的带理由决策 |
| 停止条件 | `core/schedule/keepalive.py`（37 行）的 `Continuation.should_continue(runs_done, clean_exit, goal_reached)` + `max_runs` 硬上界 | ⚠️ 有**计数/崩溃/达成**门，缺 **进度门**（"无有用状态转移即停"） |
| turn 事务七阶段 | **无**：`writeback` 命中 **0** 个文件；`RunOutcome` 仅 `goal_reached / clean_exit / detail` 三字段（`core/schedule/scheduler.py:20`） | ❌ 缺 `typed_result → validation → durable_writeback → spend` 次序不变量 |
| 决策级审计账本 | **无**：`rollout_event` 命中 **0**；仅有 token 级 `core/observability/records.py`（`prompt/completion/cached_tokens`） | ⚠️ 有用量账，缺**决策账**（谁在何时被拒绝、为什么） |
| per-todo 硬 lease | 仅 `core/application/application_lease.py` 的**进程级单实例锁**（`recovery_owner` / `downgrade`） | ❌ 缺 work-item 级 lease（多 agent 抢占 + fencing） |
| per-goal 花费计数 | **无**：`quota` 命中仅 provider 错误串（`insufficient_quota`，`core/providers/base.py:173`） | ❌ 缺目标维度的花费结算 |
| replan 义务 | **无**：`replan` 命中 **0** | ❌ 缺"停滞则重新规划"的显式义务对象 |
| fail-closed 工具门 | 已有 `core/harness/command_guard.py`、`core/agent_runtime/repeat_guard.py`、`core/harness/sandbox.py` | ✅ 该层**不缺**，缺的是把拒绝理由变成统一信封 |

## 8. 改进计划（最小变更，按投入产出排序）

> 遵循本仓库 E1 纪律：只加"最贴近的"一层，不新增框架层；下列每项都可独立落地、可独立回滚。

**P0 — 决策信封（改动面：1 个新模块 + 1 处调用点）**
- 新增 `core/schedule/should_run.py`：输入 `runs_done / clean_exit / goal_reached / last_progress_marker`，
  输出与 LoopX 同形的 typed 信封（`decision / should_run / state / reason / recommended_action`）。
- 约束：**默认 `should_run=false`**，任何输入缺失或互斥即 `blocked_validation`（照抄实测的三条拒绝语义）。
- 收益：把"要不要跑下一轮"从隐式布尔变成可断言、可测试、可审计的决策对象。

**P1 — spend 次序不变量（改动面：`core/schedule/scheduler.py` 相邻）**
- 在 `run_scheduled` 的每轮之间插入 LoopX 七阶段的**子集**：`typed_result → validation → durable_writeback → quota_spend`。
- 关键不变量（直接来自 `turn_transaction_contract_v0`）：**writeback 未成功则永不 spend**；spend 失败不回滚 writeback。
- 收益：把 2026-09 那次 330M prompt token 的教训（`patch-compact-20260919.cjs`）变成结构性防线。

**P2 — 决策账本（改动面：复用 `core/observability/bus.py`）**
- 每次 should-run 决策发一条事件（`event_kind=should_run`、`status=skip|run`、`reason`、`state`），
  写入已有事件总线，**不新建存储**。
- 收益：事后能回答"这三小时为什么一直在跑/为什么停了"，而不是只看 token 曲线。

**不做（显式拒绝）**
- 不引入 `loopx` 作为运行时依赖、不 vendor 其 4501 文件。
- 不做 per-todo lease 与多 agent 抢占（本仓库当前无并发 worker 需求，属提前抽象，违反 E1 第 3 条）。
- 不因 LoopX 的 DSH 插件回退 DSH。

## 9. 落地记录（P0 + P1，2026-09-19）

用户确认"落地 P0 和 P1"。实际交付：

| 计划项 | 落地产物 | 与计划的差异 |
|---|---|---|
| P0 | 新增 `core/schedule/should_run.py`（`SpendGate` + `ShouldRunDecision`，6 个 state、`as_dict()`） | 计划里写的输入 `last_progress_marker` 改为 `stagnant_runs`（连续无进展计数）——marker 是字符串，计数才是可断言的东西 |
| P1 | 新增 `core/schedule/turn_transaction.py`（`run_turn` + `TurnReceipt` + `ValidationResult`，七阶段取前五） | 计划说"插入每轮之间"，实际做成 turn 事务而不是散落的 if：**次序是一等公民**，receipt 记录实际到达的阶段 |
| 接线 | `core/schedule/scheduler.py`（`spend_gate` / `writeback` / `spend` / `on_decision` 四个可选参数 + `RunOutcome.progress_made`）、`cli/schedule_cli.py`（`--max-stagnant-runs` + 拒绝原因打印） | 计划只说"scheduler.py 相邻"，实际接到 CLI 真实循环上 |
| 测试 | `tests/test_schedule.py` 从 8 → 31 个用例（原有 8 个**未改一字**，作为默认路径不回归的证据） | — |

**两个刻意的设计决定（与计划不同，需要用户知道）**：

1. **进度刹车默认关闭**（`max_stagnant_runs=0`）。原因：本仓库纪律"默认值必须逐字节回退旧行为"。
   `--max-stagnant-runs N` 是 opt-in。`SpendGate` 的其他四条拒绝语义（complete / blocked_health /
   exhausted / blocked_validation）与既有 keepalive 门等价，因此**默认路径行为不变**。
2. **进度信号是粗的，且我如实标注**：`loop` 作业只能用"goal 的持久化 status 是否推进"作为进展证据；
   首次运行无可比对象故传 `None`（既不算进展也不算停滞）。`None` 永远不触发拒绝——
   **本门只凭证据拒绝，不把猜测升级成拒绝，也不升级成许可**。更细的信号（evidence 差异）留给后续。

**验证**（详见 `docs/verification.md` 同日条目）：`tests/test_schedule.py` 31 passed；
`scripts/land_check.py` 六门全 PASS；`ruff --select E4,E7,E9,F` 干净；
`--help` 显示新 flag；拒绝消息经 Rich 渲染无异常。
**NOT RUN**：`autodream`/`loop` 的**真实模型**端到端跑（会花钱）——离线夹具通过 ≠ 活体验收。
