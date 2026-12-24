# 调研报告：NVIDIA SoL-Pi 与 DEEPCODE 改进计划

- 日期：2026-09-13
- 对象：NVlabs/SoL-Pi — *SoL-Pi: Scaling Auto-Research Loops for Efficient Agent Harnesses*
- 来源：https://github.com/NVlabs/SoL-Pi （MIT）、https://nvlabs.github.io/SoL-Pi/ （官方技术博客）
- 性质：外部情报 → 本仓库（HKUDS/DeepCode Python core 本地开发副本）改进计划

## 0. 研究过程说明（可信度纪律）

本次调研确认：**不存在 `NVIDIA/SOL-PI` 仓库**（`https://github.com/NVIDIA/SOL-PI` 返回 404）。
本会话 `WebSearch` 工具先后给出了两个**互相矛盾且均为编造**的答案（一次称其为 "规划/记忆/多智能体 agent 框架"，一次称其为 "physics-informed neural networks"）。
正确实体是 **`NVlabs/SoL-Pi`**（大小写：SoL-Pi，NVlabs 组织，非 NVIDIA 组织）。

因此本报告所有事实性论断只取自两个一手来源：**GitHub 仓库 README / docs/** 与 **NVLabs 官方博客**。
二手新闻（36Kr / Binance Square / KuCoin 等）仅用于交叉确认存在性，不作为数据来源。

> 教训：本仓库 `research` skill 要求"追溯到拥有该主张的源头"。本次若采信 WebSearch，产出的将是完全虚构的方案。

---

## 1. SoL-Pi 是什么

### 1.1 定位（一手事实）

| 项 | 值 |
|---|---|
| 出品 | NVIDIA / NVlabs，"Efficient AI" 方向（作者含 Song Han） |
| 形态 | **独立扩展（standalone extension）**，装在未修改的 [Pi](https://github.com/earendil-works/pi) 之上 |
| 关键声明 | README 明文：*"It is not an official distribution of Pi."* Pi 是独立上游，**未被 vendor 进本仓库** |
| 依赖 | Node.js ≥ 22.19，`@earendil-works/pi-coding-agent` **0.84.2**（peer dependency，由 Pi 自己管安装/升级） |
| 许可 | MIT |
| 默认状态 | **四个机制全部 opt-in，默认 disabled** |

### 1.2 要解决的问题

长时程编码 agent 的 token 浪费有四个固定来源（README "Introduction" 原文归纳）：

1. 文件编辑后**必然**跟一条验证命令 → 多一次模型决策往返；
2. 大型工具结果在**后续每个请求里被重放**，同时占 context 和 KV-cache；
3. 已完成的子任务仍留在 active context；
4. 前沿模型可能花**一整个请求**去读一份日志，而其中只有几行影响下一步决策。

论文级问题意识：RSI（递归自我改进）本身极耗 token——"在扩大 RSI 之前，能不能先让 AI 把 AI 变得更高效？"

### 1.3 四个机制（仓库 README "What SoL-Pi Adds" + 博客原文）

| 层次 | 机制 | 改变什么（博客原话要点） |
|---|---|---|
| Tools | **Action Fusion** | edit/write 可在**同一次工具调用**内跑它的后续验证命令。把"编辑→测试/构建/运行"这条可预测序列合并为一次调用，本地执行后返回**一个合并 observation**，去掉中间那次模型往返。 |
| Observations | **ObservationPack** | 重复的大文本结果 → **稳定 handle** + 短摘录；payload 本地归档，**需要时按页精确召回**（`obs_recall`）。"保留可访问性，去掉重复"。 |
| Delegation | **Evidence-Preserving Reducer** | 长诊断日志的**首次阅读**委托给更便宜的 agent；产出的 receipt **必须每条引文都能与归档日志原文逐字对上**，才允许交给前沿 agent 看。失败则**原结果保持不变**。 |
| Context | **Online Context Compact** | 把**完成的子任务**当作候选压缩点（而非等到窗口压力），并且**只在预期未来节省能偿还重写成本时才动手**；压缩成功后开一个新 turn 继续任务。 |

### 1.4 四条共用铁律（README 明列，可直接作为我们的设计约束）

1. **No Pi patches** — 只 import Pi 公开 API，不 vendor 上游源码树；
2. **Explicit opt-in** — 配置缺失 = 机制关闭；
3. **Preserve evidence** — 原始 observation 始终本地可取；reducer 失败时原结果不变；
4. **Use Pi's runtime choices** — 认证、provider URL、主模型、shell 行为，全部留在 Pi 手里。

> 第 3、4 条与 SoL-Pi 博客的 "capability floor" 一脉相承：**省 token 不能靠"少干活"**。

### 1.5 数值结果（一手，谨慎解读）

**EdgeBench（51 个长时程任务，2–12 小时窗口；训练集保留、verifier 与反馈仅用于最终 held-out）**

- 保留 Pi 平均分的 **约 94%**（两个模型后端均如此）；在 GPT-5.6 Sol 上**超过该模型原生 Codex harness**；
- vs **Pi**：token 少 **45–49%**，成本约低 **1/3**；
- vs **模型原生 harness**（Codex / Claude Code）：token 少 **35–64%**，同等 list-price API 成本低 **50–54%**；
- 单个研究者视角：相对原生 Codex / Claude Code 每小时省 **$8.75–$13.50**，相对 Pi 省 **$4.36–$5.71**。

**Terminal-Bench 4（63 个 CPU-only 任务）— 注意这是能力有损的证据**

| Harness | Solved | 总成本 | 每题成本 |
|---|---|---|---|
| Codex | 18/63 | $272.35 | $15.13 |
| Pi | 18/63 | $286.45 | $15.91 |
| **SoL-Pi** | **15/63** | **$211.12** | **$14.07** |

结论要诚实：**效率上 SoL-Pi 赢（每题 $14.07 最低），能力上掉 3 题**。博客自己承认："the small losses it permits can accumulate once mechanisms combine"——因为验收门是**逐机制**施加的，组合后会累积约 6% 的分数损失。

**Swarm 实验（Anthropic 原始 performance take-home，120 分钟，共享最优解只在独立验证确认严格改进后才推进）**

| 配置 | cycles ↓ | 成本 | 阈值 |
|---|---|---|---|
| Sol + 20 SoL-Pi workers | **1,127** | $60.11 | 8/8 |
| 单 agent Sol | 1,333 | **$39.20** | 8/8 |
| Sol + 20 stock Pi workers | 1,366 | $82.12 | 7/8 |

博客明确标注：**该实验没有隔离出是哪一个 SoL-Pi 机制带来的增益**，且"更多 agent 本身不产生更好结果"。

### 1.6 方法论（本报告对 DEEPCODE 最有价值的部分）

**规模漏斗**：`152 条候选方向 → 4 个存活机制`。存活率约 **1/40**。

**六族方向**（博客交互图，按"假设从哪里开始"分类，不代表最终实现位置）：

| 族 | 数量 | 族 | 数量 |
|---|---|---|---|
| Context | 24 | Prompt & policy | 15 |
| Progress | 26 | Improvement & evaluation | 46 |
| Tools | 26 | Delegation | 15 |

**单条 lineage 的 7 阶段**：

```
01 Trajectory Rollouts   生成探索轨迹
02 Map–Reduce Analysis   独立分析器各看一条轨迹，reducer 合并证据
03 Proposal              只提一个机制
04 Implementation        一个 agent 实现（Ralph Loop：跑到显式退出条件通过为止）
05 Reviewer              另一个 agent 审实现与其行为契约；失败打回 04
06 In-Trajectory Validation  训练集筛
07 Held-Out Validation   冻结候选 · 完全隔离测试集
```

回边：`Reviewer → Implementation`；`In-Trajectory Validation → Implementation 或 Trajectory Rollouts`。

**三条对 autoresearch 的关键适配**：

1. **Oracle Analysis 预筛**——在花 rollout 预算**之前**，从既有轨迹估计机会大小，砍掉弱 lineage（"can reject a weak lineage without discarding progress elsewhere"）。
2. **双语料隔离**——训练集开发+筛选，**冻结**机制与验收规则后才上 held-out；held-out 轨迹**永不进入后续分析**，loop 内任何 agent 都看不到 held-out 结果；held-out 失败 = 直接否决，**不作为反馈进入下一轮修复或搜索**。
3. **能力门 + 效率门（逐机制双门）**——
   - 门 1：每个 capability 指标必须落在**预先声明**的容差内；
   - 门 2：**至少一个** efficiency 指标改善；
   - 在通过 capability floor 的候选里保留 **nondominated**（帕累托非劣）结果。

**535 个可执行训练环境 = 两个家族**：

| 家族 | 数量 | 构造方式 |
|---|---|---|
| 有 ground-truth 轨迹 | **495** | 从 GitHub **issue–PR 对**挖；把仓库回滚到 fix 前一个 commit，离线镜像装依赖，**对 agent 隐瞒 PR 与维护者回归测试**。环境保留条件（关键）：**该测试在 PR 前 fail、PR 后 pass**——"keeping the task, trajectory, and verifier consistent" |
| verifier 驱动（无参考轨迹） | **40** | 先生成**可执行 verifier** 定义成功，再围绕它构造环境做开放式探索；主要是 Terminal-Bench 风格 |

**编排方式的演化（三种设计，这是被反复踩出来的教训）**：

| 设计 | 优势 | 规模化后的限制 |
|---|---|---|
| 01 Compiled workflow（YAML 编译成可执行图） | handoff 清晰 | 图一旦编译就固定；跑不通的边界情况要**人工修**；operator 无法重建几百个并发尝试的上下文 |
| 02 Code orchestration（lead agent 写协调代码） | 运行时灵活 | 协调器本身成为瓶颈：为保持每个 loop 兼容，要给一个**长期存活、无界增长**的代码库不断加分支/测试/验证脚本；**上线一个新实验可能要改它 10 小时以上** |
| 03 **Disposable skill loop**（保留唯一最小 loop 模板 + 使用说明；每个实验**实例化一份新副本**、设参数、跑、结束即**丢弃**改过的编排代码） | 易并行扩展 | 模板本身必须保持正确（每个实验都继承它）；但这一个共享依赖比固定图或增长中的协调器**都好维护** |

**搜索策略的关键实证**：

- **DFS（单 lineage 反复精修）在约 5–10 次迭代后会陷入 local basin**——即便 GPT-5.6 Sol @ xhigh 也只会对同一设计做更小的调整，而不是换方向；
- **BFS（大量独立想法 → 给有希望的分支各开一个 loop）**才能跳出：多数想法失败，但**想法多样性**偶尔暴露一个异常候选，后续 loop 能把它实现并加固——"Those jumps produced some of the most useful harness changes in this project"；
- 转化率极低：**约每 40 个起始想法存活 1 个**。

**人的角色**：人提供早期 priors（harness 原理与机制），并**先**过滤掉对本项目探索价值低的方向（例如"搜 base-harness 超参"）；进入 loop 后**无人干预**；候选存活后**人回来理解 agent 发现的机制，并把代码重构为干净可维护的实现**。

**SoL-Pi 自己承认的开放问题**：开放式 loop 中目标/证据/实现的 drift 会在人注意到之前复利累积，后果可能难以逆转。

### 1.7 配置与安全（可直接借用的工程细节）

配置路径（单一有效文件，**不合并**）：`<working-dir>/.pi/sol-pi.json`（需项目 trusted）→ `~/.pi/agent/sol-pi.json` → 内置默认。

```json
{
  "version": 1,
  "actionFusion": false,
  "observationPack": false,
  "evidencePreservingReducer": false,
  "evidencePreservingReducerProvider": "provider-id",
  "evidencePreservingReducerModel": "model-id",
  "onlineContextCompact": false,
  "cacheWriteReadRatio": 12.5
}
```

值得抄的工程纪律：

- **未知 key / 不支持的 version / 坏 JSON / 非 boolean 特性值 → 直接让扩展加载失败并报明确错误**（不静默纠正）。
- `cacheWriteReadRatio`：单一经济决策比率，**会话内固定，模型切换时不重算**；`0` 表示"cache write 相对 read 无额外成本"。
- **trust 门**：项目级配置能开文件写入/shell 执行/本地归档/远程日志降级，所以 SoL-Pi 等 `session_start` 拿到 `ctx.isProjectTrusted()`，**未 trusted 就忽略项目文件**。
- **失败即回退**：reducer 模型不可用或嵌套调用失败 → **原工具结果原样继续**。
- 归档落在 `<session-directory>/sol-pi/<session-id>/`，**Pi 会话结束后不自动删除**（博客明示）。
- **SECURITY.md 警告**：reducer 可能把诊断日志发给配置的模型；"Do not enable remote reduction for logs that must remain local"。

---

## 2. DEEPCODE 现状对照（本仓库实证）

以下全部为本仓库代码事实（file:line 已核对），非推测。

| SoL-Pi 机制 | DEEPCODE 已有 | 证据 | 缺口 |
|---|---|---|---|
| **Action Fusion** | **无** | 全仓 grep `action_fusion / run_steps / verify_after` 仅命中 `.venv` 内无关 openai SDK 文件 | 完全缺失；且工具面主要在 CLI 仓库（越界） |
| **ObservationPack** | **部分已有**（约 70%） | `core/agent_runtime/helpers.py:maybe_persist_tool_result()`：超阈值输出落盘 → 返回稳定引用 + `_TOOL_RESULT_PREVIEW_CHARS = 1200` 摘录；`_render_tool_result_reference()` 提示"Read the saved file"；带 retention 清理 | ① 触发条件是**纯大小阈值**（首插时一次性），没有"重复重放"与"预期生命价值"判据（C23/C24）；② **没有分页精确召回工具**（现在靠通用 read 读整个文件）；③ 没有"旧 observation 选择性掩蔽"（C16）与"加 summarizer 之前先确定性驱逐"（C9） |
| **Evidence-Preserving Reducer** | **部分已有**（确定性那一半） | `core/agent_runtime/pruner.py`：`ToolResultPruner` 纯本地、无模型、切中段（threshold 8192 / head 4096 / tail 1024），**收敛性由构造保证**（pruned 结果必在阈值下），**durable 且字节稳定**（利于前缀缓存）；docstring 明写"before spending a model round-trip on a summarization pass" | ① **没有"证据核对"**：无逐字引文比对归档原文；② 没有"首次阅读委托给便宜模型"的委派路径（D1）；③ 没有 fail-closed 回退语义的形式化（D1/M30） |
| **Online Context Compact** | **部分已有**（但时钟不对） | `core/agent_runtime/compaction.py`：`TailRetainingCompactionStrategy`（head checkpoint + 窗口/会话双下限 tail、tool-call 对原子性、第一人称 SUMMARY_PREFIX）；`COMPACT_TRIGGER_FRACTION = 0.9`；`runner.py:2108` 调用 | ① 触发是**窗口压力（0.9）驱动**，不是**子任务完成边界**驱动（C6 "layered context epochs and event-driven compaction"）；② **没有经济偿还判据**——没有"这次重写能否被未来请求偿还"的决策；③ 没有 `update_plan` 式的"verified subgoal frame 弹成结果卡"（C10） |
| 缓存经济学 | **已有采集，未用作门** | `core/compact_governance.py:328 record_cache()` / `:357 cache_stats()` 已消费 `usage.prompt_cache_hit_tokens / prompt_cache_miss_tokens`；`core/agent_runtime/token_meter.py` 存在 | 数据只进**报表**，不进**决策**。SoL-Pi 的 `cacheWriteReadRatio` 正是把同一数据变成**一个运行时判据**。另缺 C20"检测并修复 prompt-cache prefix churn" |
| 语义记忆 | **已有，且方向正确** | `HistoryVault`（sqlite，`compact_governance.py:117`）+ `vault_after_turn` / `retrieve_context` / `structured_summarize` | 注意：**这是语义召回，不能替代 ObservationPack 的精确分页召回**（精确性要求不同：一个是"找到相关"，一个是"拿到逐字原文"）。SoL-Pi 的 C19 "authoritative memory journal append-only" 与本仓库 vault 追加语义一致，可作正面确认 |
| 工具按需加载 | **已有**（结构对齐） | cerebellum 休眠池 `mcp_list / mcp_wake / mcp_sleep`，唤醒/睡眠时发 `list_changed` 热刷新释放 token | 这与 SoL-Pi 的 **T12 "Load specialist tools and schemas only when needed"** 和 **C13 "Disable dormant mechanisms at configuration time"** 是同一设计。**说明我们这条线方向已被独立验证** |
| 自动化实验环境 | **已有基础设施** | `envharness` MCP：`envharness_reset(benchmark="swebench")` + `propose/apply/self_evolve`，支持 SWE-bench lite/verified/full | 缺 SoL-Pi 的**自挖环境**能力（从本仓 git 历史 issue–PR 对合成 495 类环境）与**环境保留判据**（fail-before / pass-after 才保留） |
| 自进化闭环 | **已有三阶段** | `self-harness` skill v4.2：Weakness Mining → Harness Proposal → Validation，配 cerebellum `learning_loop_detect` / `skill_evolution_propose` / `regression_check`，并有五道门 | ① 提案**多样性不足**：现规则是"每次 ≥2 个候选"，SoL-Pi 实测需要 ~40 个起始想法才出 1 个存活 → **数量级差 20 倍**；② 无 **Oracle 预筛**（先花小钱估机会再花大钱 rollout）；③ 编排代码**持续累积**——正是 SoL-Pi 记录在案的 "Code orchestration" 失败模式；④ 无"held-out 失败不得回流为反馈"的纪律 |

---

## 3. 改进 DEEPCODE 计划

排序原则：**先能测量，再改机制**（SoL-Pi 的全部结论都建立在配对的 capability/efficiency 双门上，无测量则一切"省了 token"都是断言）。每条都过 `self-harness` 五道门（Quality / Control-Data 分离 / Regression / Retention / Performance）+ 仓库铁律（文件 <1200 行、密钥纪律、`land_check --quick`、落地在前 PR 在后）。

### P0-0 · 效率与成本的成对计量（前置，无此则后续全部不可验收）

- **目标**：把 SoL-Pi 的"逐机制双门"落到 DEEPCODE 上——每个机制变更必须同时给出 capability 与 efficiency 两个数。
- **改动**：复用现有资产而非新建 —— `compact_governance.record_cache/cache_stats`（已有 token 缓存命中数据）+ `core/agent_runtime/token_meter.py` + `tests/` 回归集，落一个轻量 `harness_metrics` 记录器（**新文件，控制在 ~200 行内**）：每次机制变更前/后记录 `{task_id, tokens_total, cache_hit, cache_miss, cost_est, capability_pass}`。
- **验收**：同一任务集上，改前/改后两个数都打印；任一机制声称收益时必须附**配对**数据。
- **反模式警戒**：SoL-Pi **R7 "Do not treat blunt brevity or early compaction as a mechanism"** 与 **P11 "Do not generalize long-context output pruning from train hits"** —— 不要靠"更早压缩/更啰嗦地短"来伪造收益。
- **风险**：低。纯观测，不动行为。

### P0-A · Online Context Compact：把压缩时钟从"窗口压力"改成"子任务边界 + 经济偿还"

- **现状**：`compaction.py:15 COMPACT_TRIGGER_FRACTION = 0.9`，压力驱动。
- **改动**（3 个最小增量）：
  1. 在 `CompactionStrategy` 旁加一个**边界信号 seam**：把 `goal_runtime` 的 step 完成 / 计划步骤完成作为"候选压缩点"事件（对齐 C6 event-driven compaction；`goal_runtime.py` 已有 `read_goal/update_goal`）。
  2. 加**经济偿还判据**：只有当 `预期未来节省 > 重写成本` 才压缩。成本项复用已有 cache 计量；比率作为显式配置常量（初值可对齐 SoL-Pi 的 `cacheWriteReadRatio: 12.5`，但按 **R11 "Derive thresholds from the current trajectory, not the benchmark"** 从本仓真实轨迹标定，不照抄）。
  3. 保留并显式测试现有两道下限：`TailRetainingCompactionStrategy` 的"最新不可分单元"与"回退到最新 USER 消息"——这是防中途失忆的关键不变量，**不得削弱**。
- **明确保留不动**：`SUMMARY_PREFIX` 的第一人称设计与 `_unit_start()` 的 tool-call 配对原子性（这两点是本仓已有的、比 SoL-Pi 更细的正确性工作，且有注释记录的实测依据）。对齐 C18 "Carry recent, still-valid reads across compaction verbatim"。
- **验收**：录制长会话回放，**分数不降 + token 下降**；压缩触发点落在子任务边界而非 0.9 压力点；现有 compaction 单测全绿。
- **风险**：中高（动了上下文完整性的核心路径）。**必须**走 `self-harness` Retention Gate：HARNESS_BASELINE 旧能力不得退化。
- **控制/数据分离检查**：触发条件必须由**状态机 + 数值判据**负责，禁止只在 prompt 里写"请在子任务完成后压缩"。

### P0-B · ObservationPack 补完：精确分页召回 + 生命价值门 + 选择性掩蔽

- **现状**：`helpers.py maybe_persist_tool_result()` 已是 handle+preview，但触发纯按大小、召回靠通用 read。
- **改动**：
  1. 新增**类型化分页召回工具**（对标 `obs_recall`）：入参 `handle + page range`，输出**逐字精确页**。契约必须是 typed schema（控制面），不是 prompt 描述 —— 对齐 v4.1 Control-Data Flow Separation。
  2. **按预期生命价值门控**是否建 pack（C24），而不是单看 `> max_chars`。
  3. **选择性掩蔽**已被取代的旧 observation（C16），并在引入任何 summarizer **之前**先做**确定性驱逐**（C9）。
  4. 归档保留策略显式化：SoL-Pi 明确"会话结束不自动删除"，本仓现为 retention 窗口清理（`_TOOL_RESULT_RETENTION_SECS`）—— **差异要写进配置并说明**，不要默默改语义。
- **验收**：重复大结果不再逐轮重放；召回内容与归档原文 **hash 一致**（逐字保证可验证）；证据不丢（对齐 SoL-Pi 铁律 3）。
- **风险**：中。注意不要把精确召回与 `HistoryVault` 的语义召回混为一谈（两者精确性要求不同）。

### P0-C · Evidence-Preserving Reducer：把"确定性剪中段"升级为"可验证 receipt"

- **现状**：`pruner.py` 已是**确定性回退路径**（这正是 SoL-Pi 的 D1 "deterministic fallback"），只差委派与证据核对。
- **改动**：
  1. 长诊断日志的**首次阅读**委托给便宜模型（走 `router-mcp` 的 tier 路由，**禁止硬编码模型**），产出 receipt；
  2. **逐字核对**：receipt 中每条引文必须与归档原文逐字匹配；**任何一条不匹配 → 整个 receipt 作废，返回原始结果**（fail-closed，对齐 M30 "Fail closed on negative or ambiguous terminal states"）；
  3. 显式度量"机制激活"（对齐 M15 "prove mechanism activation"）——否则无法判断它到底有没有生效。
- **安全（不可妥协）**：默认**只走本地**。启用远程降级前必须先查 `SECURITY.md` 同类风险；遵守本仓密钥纪律（`mcp_servers_canonical.json` 只许 `${ENV_VAR}`；改前跑 `python scripts/scan_secrets.py`）。本仓"敏感任务不出网"的既有约定（`router-mcp` local tier / Ollama）优先于省 token。
- **验收**：合成日志语料上**假 receipt = 0**；reducer 不可用时回退率 100% 且结果与原文一致。
- **风险**：中（引入外部模型调用 = 新失败面）。回退路径已存在，是安全网。

### P1-A · Action Fusion：edit + 后续验证合并为一次调用

- **现状**：**完全缺失**（已验证）。
- **边界说明（重要）**：真正的"同一次工具调用"融合发生在**工具层**。本仓是 Python core；edit/write/bash 工具面主要在 **CLI 仓库（原独立 repo `deepcode-cli-source/`，2026-12-13 已收编进本仓 `tui/` 并删除旧目录）**。因此本条拆为两半：
  - **本仓可做**：一个 `run_steps` 式**确定性命令序列原语**（对齐 T5 "Execute deterministic command sequences with `run-steps`"），返回**一个合并 observation**，但**逐步携带 exit code 与 stdout/stderr 归因**。
  - **CLI 仓库另开**：edit 后自动挂验证命令的融合（按"落地在前 PR 在后"铁律，先本地 `dist/cli.js` 生效 + 实机 `-x -p` 验证）。
- **警戒线（三条，直接来自 152 方向清单）**：
  - **T19 "Keep generic action batches thinner than a workflow engine"** —— 不要把通用批处理做成流程引擎；
  - **T4 "Batch independent probes without hiding causality"** —— 合并必须保留因果，不能把多步结果糊成一团；
  - **T20 "Interpret command outcomes by contract, not exit code alone"** —— 结果判读按契约，不能只看 exit code。
- **风险**：中。主要风险是**隐藏因果**导致调试困难 → 合并 observation 必须结构化到"哪一步失败"可归因。

### P1-B · 缓存前缀稳定性 + 把缓存经济学从"报表"变成"判据"

- **现状**：`record_cache/cache_stats` 已有数据；`pruner.py` docstring 已明确"durable、字节稳定以利于 provider prefix caching"；`compaction.py` 注释提到"token meter 的 anchor 与 compaction memo 对 unchanged 的定义一致"。**方向已对，缺的是把比率接入决策**（P0-A 第 2 点）。
- **改动**：新增 **C20 "Detect and repair prompt-cache prefix churn"** 检测项（改前/改后前缀字节对比，churn 可见），并考虑 **R15 "Charge escalation for cache discontinuity"**——缓存不连续时的升级成本要计入决策，而不是免费。
- **验收**：可观测"这次上下文改写造成了多少 prefix churn 与额外 write 成本"。

### P2-A · Harness 质量线：自进化时同时评"harness 本身"

- **依据**：`self-harness` v4.0 的 HarnessDev 要求两条评测线并行（下游任务线 + harness 质量线）。SoL-Pi 用同样口径衡量"机制是否值得进 harness"。
- **改动**：机制变更时，除任务成功率外记录 **token 效率 + 成本 + 跨模型迁移度**（HarnessDev 发现跨模型迁移有限；本仓 `self-harness` 已有 `harnessByModel` 配置草案）。
- **验收**：每个机制有一行"capability / tokens / cost / transferability"记录。

### P2-B · 自挖可执行环境（把 envharness 从"用 SWE-bench"扩到"挖本仓历史"）

- **依据**：SoL-Pi 的 495 个环境来自 issue–PR 对，且**保留判据**是"测试在 PR 前 fail、PR 后 pass"——这条规则把 task / trajectory / verifier 三者绑定一致，是它能做 held-out 验证的前提。
- **改动**：`envharness` 已有 `swebench` benchmark 通道；扩展一条 **"self-mined"** 通道：从**本仓 git 历史**的 fix commit 反向构造环境（回滚到 fix 前、隐藏 fix 与回归测试），**只保留 fail-before/pass-after 成立的环境**。
- **价值**：DEEPCODE 的改进从此有了**自己的**、与外部 benchmark 隔离的评测集；且天然满足"held-out 不得回流"的空间隔离要求。
- **验收**：产出 ≥N 个自挖环境；每个环境满足 fail-before/pass-after；用 P0-0 的计量器跑通。

### P2-C · 把 152 方向清单固化为设计检查表（**成本最低、收益最直接**）

- **依据**：SoL-Pi 的最大产出不是代码而是**方向池**。清单已公开在博客（C/P/T/D/R/M 六族），属免费先验。
- **改动**：把清单落为本仓一份**过滤器**文件（不是教程）：对每条标注"已具备 / 部分具备 / 缺失 / 不适用"，并链接到本仓对应 file:line。已识别的正面确认（**方向正确，不必改**）至少包括：
  - T12 按需加载专业工具 → 已由 cerebellum `mcp_wake/mcp_sleep` 实现（且有 token 收益）
  - C13 配置期禁用休眠机制 → 同上
  - C19 authoritative memory journal append-only → 与 `HistoryVault` 追加语义一致
- **警告项（明确**不要**做的）**：
  - **R7** 不要把"更简短 / 更早压缩"当机制；
  - **R12** 不要把 few-shot / RAG / keyword gate 当主要杠杆；
  - **P11** 不要从训练集命中推广长上下文剪枝；
  - **T6** 没有证明状态复用前不要加常驻 REPL；
  - **T7** 不要依赖被动的 observation 压力闩锁；
  - **D6** 不要引入没有 verifier 契约的生成式编辑委派。
- **验收**：清单存在且每条有本仓对应状态；下次 harness 变更前可当 checklist 过一遍。

### P3 · 自进化流程本身的三处升级（对齐 SoL-Pi 方法论，非机制）

1. **加 Oracle 预筛**：在花 rollout 预算前，用既有轨迹（cerebellum `learning_loop_detect` 的候选 + `experience_search`）估机会大小，**先砍弱方向**。SoL-Pi 明说这能"reject a weak lineage without discarding progress elsewhere"。
2. **提案数量上量级**：现规则"每次 ≥2 候选" → 实测存活率 ~1/40 意味着**2 个候选在统计上几乎不可能命中**。改为 **BFS 一批想法 → 预筛 → 给存活分支各开独立 loop**；并记录 **DFS 陷入 local basin 的实证**（约 5–10 次迭代后陷落）作为"该换方向"的告警信号。
3. **编排改 disposable skill loop**：本仓 skill / rollout 编排属"持续累积代码"形态，正是 SoL-Pi recorded 的 "Code orchestration" 失败模式（"上线新实验要改协调器 10 小时以上"）。改为**一个最小 loop 模板 + 每实验实例化即丢弃**；代价是模板必须保持正确，需为模板配回归。
4. **held-out 纪律**：失败候选**不得**把 held-out 结果当作反馈回流进下一轮修复或搜索。这是 SoL-Pi 防过拟合的核心条款，本仓目前无此约束。

---

## 4. 不建议照搬的部分（负向结论）

1. **能力有损是真实的**：TB4 上 SoL-Pi 15/63 vs Pi/Codex 18/63。逐机制门允许的小损失组合后会累积（约 6%）。**故 P0 全系列必须带 capability floor 与 Retention Gate**，不能只看 token。
2. **Swarm 结论不可归因**：博客自认未隔离机制贡献，且"更多 agent 不等于更好结果"（stock Pi swarm 更贵且更差）。不要把"上多 agent"当成省钱的方案。
3. **跨模型可迁移性有限**（HarnessDev）：SoL-Pi 的比率/阈值是**在其轨迹分布上标定的**，直接照抄 `12.5` 等常数到 DEEPCODE 无依据 → 按 R11 从本仓轨迹标定。
4. **reducer 的远程降级有真实安全代价**：本仓有"敏感任务不出网"约定，优先级高于省 token。
5. **RSI drift 是未解风险**：SoL-Pi 自己说开放式 loop 的 drift 会在人注意到前复利累积。本仓 `self-harness` 铁律 5"人工复核"（Ouroboros Reviewed）应当**保留**，不应因追求自动化而取消。

---

## 5. 建议执行顺序（最小可验证增量）

```
第 1 步  P0-0 计量器 + P2-C 清单过滤      [低风险 · 解锁后续全部验收]
第 2 步  P0-B ObservationPack 补完        [中风险 · 独立于压缩路径，最安全的高收益项]
第 3 步  P0-C Reducer 证据核对（默认本地） [中风险 · 回退路径已存在]
第 4 步  P0-A Online Context Compact 时钟 [高风险 · 必须过 Retention Gate]
第 5 步  P1-B 缓存 churn 检测             [低风险 · 服务 P0-A 的判据]
第 6 步  P2-B 自挖环境                    [解锁 held-out 验证与 P3-2 的候选评估]
第 7 步  P1-A Action Fusion（本仓 run_steps + CLI 仓融合分开落地）
第 8 步  P2-A / P3 自进化流程升级
```

每步的落地纪律（本仓铁律）：改动前 `python scripts/land_check.py --quick`；新增 `.py` 不得超过 1200 行（`check_file_sizes.py`）；不提交任何含明文密钥的派生文件；**先本地生效并实机验证，再谈 PR**。

---

## 附录 A：SoL-Pi 152 方向清单中与 DEEPCODE 直接相关的条目（节选）

> 完整清单见博客交互图。下列为对本仓有明确落点或明确警戒价值的条目，编号沿用原文。
> 注意：六族标注的是**假设起点**，不是最终实现位置。

**Context（C）—— 与 P0-A/P0-B/P1-B 直接相关**

- C1 用观测到的上下文压力取代全局上限
- C6 分层上下文 epoch + 事件驱动压缩 ← **P0-A 主依据**
- C7 跨压缩保留 compact 契约锚点 ← **P0-A 不变量**
- C9 在引入 summarizer 之前先确定性驱逐陈旧 observation ← **P0-B**
- C10 把已验证的 subgoal frame 弹成结果卡 ← **P0-A**
- C13 配置期禁用休眠机制 ← 已具备（cerebellum 池）
- C16 选择性掩蔽旧 observation ← **P0-B**
- C18 跨压缩逐字携带"近期仍有效"的读取 ← **P0-A**
- C19 权威记忆日志保持 append-only ← 已具备（HistoryVault）
- C20 检测并修复 prompt-cache 前缀 churn ← **P1-B**
- C23 在付全量 body 之前先建 observation pack ← **P0-B**
- C24 按预期生命价值门控 ObservationPack ← **P0-B**

**Tools（T）**

- T4 批量独立探测但**不隐藏因果**
- T5 用 `run-steps` 执行确定性命令序列 ← **P1-A**
- T6 未证明状态复用前**不要**加常驻 REPL
- T7 **不要**依赖被动的 observation 压力闩锁
- T8 只预检任务真正需要的能力
- T12 按需加载专业工具与 schema ← 已具备
- T19 通用动作批处理要**比工作流引擎更薄**
- T20 按**契约**而非单看 exit code 判读命令结果

**Delegation（D）**

- D1 超大结果压缩委派 + **确定性回退** ← **P0-C**
- D6 **不要**引入没有 verifier 契约的生成式编辑委派
- D13 额外尝试次数只买在**硬 verifier** 之后

**Prompt & policy（R）**

- R7 **不要**把粗暴简短或过早压缩当作机制
- R11 阈值从**当前轨迹**推导，而非从 benchmark 抄
- R12 **不要**把 few-shot / RAG / 关键字门当作主要杠杆
- R15 缓存不连续要**计入升级成本**

**Improvement & evaluation（M）**

- M12 用 fail-before / pass-after 测试判定补丁 ← **P2-B 保留判据**
- M15 安全地绑定 reviewer 证据，并**证明机制真的被激活** ← **P0-C**
- M22 研究漏斗保持**可分离、可停止**
- M29 证据台账做成**事务性、可重放**
- M30 在负向或歧义终态上**fail closed** ← **P0-C**
- M31 防止提案示例与私有任务进入评测集 ← **P3-4 held-out 纪律**
- M35 证据基质失效时**停止**
- M40 昂贵机制必须过**配对低成本门** ← **P0-0**

**Progress（P）**

- P8 把成功的变更**与其 verifier 绑定**
- P11 **不要**从训练集命中推广长上下文输出剪枝
- P17 区分"已验证 / 已声明 / 仅建议"三种完成模式
- P20 在 ReAct loop 中偿还**变更验证债**

---

## 附录 B：来源

| 来源 | 用途 | 类型 |
|---|---|---|
| https://github.com/NVlabs/SoL-Pi （README, docs/configuration.md） | 机制定义、四条铁律、config schema、安装要求 | 一手 |
| https://nvlabs.github.io/SoL-Pi/ | 方法论（152→4、7 阶段、双门、535 环境、三种编排设计、BFS/DFS、数值结果） | 一手 |
| `https://github.com/NVIDIA/SOL-PI` → **404** | 反证：该仓库不存在 | 一手 |
| 36Kr / Binance Square / KuCoin / AlphaSignal 等 | 仅交叉确认存在性（数据未采用） | 二手 |
| 本仓 `core/agent_runtime/{compaction,pruner,helpers,runner,goal_runtime}.py`、`core/compact_governance.py` | DEEPCODE 现状对照 | 一手（本仓） |
| 本仓 `.deepcode/skills/self-harness/SKILL.md`（v4.2）、`harness-engineering-ladder/SKILL.md` | 门控口径与成熟度框架 | 一手（本仓） |
