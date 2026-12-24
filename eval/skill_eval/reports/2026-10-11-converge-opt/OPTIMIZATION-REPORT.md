# Agent Lightning 优化循环报告 — converge skill

- 日期：2026-10-11
- 执行者：DEEPCODE（挂云端模型 DeepSeek `deepseek-chat`，符合 mattpocock skills 铁律）
- 方法：`research/agent-lightning-研究报告.md` 建议行动 1 的落地——用 Agent Lightning Skill
  （`.deepcode/skills/agent-lightning/SKILL.md`，逐字节 upstream）的优化流程，对 DEEPCODE 自有
  skill `converge` 跑一轮「measure → edit → re-score」循环。
- 评测器：`eval/skill_eval/gdpval_runner.py`（cold/warm 两阶段，完成率 + token 计数）
- Benchmark：`eval/skill_eval/tasks/converge-mini.json`（6 个微任务，expect 词直击 converge 合同：
  `Converged` / `Tasks appended` / `failed` / `partial` / `append-only`）

## 执行的优化步骤（对应 skill 流程）

1. **Evaluation context**：可编辑目标 = `.deepcode/skills/converge/SKILL.md`（DEEPCODE 自有，允许改）；
   评测器 = gdpval_runner（不可变）；部署约束 = 保持 frontmatter/触发词不变、铁律语义不变。
2. **Reading the evidence**：v1 cold 0/6、warm 6/6——benchmark 判别力充足（合同词全由技能提供），
   warm 已到精度天花板 ⇒ 按 skill 的「前沿」框架，本轮唯一可优化维度是 **per-run 成本**。
3. **Action space（单变量）**：**Prompt 压缩**（成本导向）——只压缩冗余表述，
   铁律 4 条 / 三态判词表 / 二值收口 / sha256 与前缀断言命令 / 收尾自检逐条保留。
   **不动**：frontmatter（含触发词）、输出合同词、任何规范性语句。
4. **Measure, edit, re-score**：v1 实测 → 编辑 → v2 实测（同 benchmark、同模型、同参数）。

## 数据

| 指标 | v1（改前） | v2（压缩后） | 变化 |
| --- | ---: | ---: | ---: |
| warm 完成率 | 6/6 (100%) | 6/6 (100%) | **持平** |
| cold 完成率 | 0/6 | 0/6 | 持平（预期：合同词无技能不可知） |
| warm 总 token | 11,829 | 10,561 | **-1,268（-10.7%）** |
| cold 总 token | 536 | 522 | 持平 |
| warm 逐任务 token | 1,916–2,211 | 1,719–1,928 | 每任务 -197 ~ -283（一致） |
| 技能文本 | 135 行 / 7,065 B | 111 行 / 6,207 B | -12% 体积 |

- 原始报告：`v1/report.md`、`v2/report.md`（含逐任务明细）
- 逐任务降幅高度一致（6 任务中 5 个恰好 -197）⇒ 差值来自 prompt 长度而非输出随机性，单轮即可判读。

## 裁决：**接受 v2**

- 采纳判据（写在动手之前）：warm 完成率不降 **且** warm 总 token 降幅 ≥ 8% ⇒ 接受；否则回滚 v1。
- 结果：完成率 6/6 持平，token -10.7% ⇒ **接受**。v2 已就地生效于 `.deepcode/skills/converge/SKILL.md`（version 1.0.0 → 1.1.0）。
- 回滚点（coherent checkpoint）：`eval/skill_eval/reports/2026-10-11-converge-opt/converge-SKILL.v1.md`
  ——若 v2 在实际使用中语义有任何偏差，逐字节拷回即可。

## 已知局限（如实记录，防复现错觉）

1. **benchmark 小（6 任务）且单轮**：结论只覆盖「压缩不伤这 6 个合同点」，不覆盖长尾用法。
   若 converge 在真实使用中出问题，先对照 v1 备份 diff 定位，必要时回滚。
2. **评测器的 token 计数是 prompt+completion 总量**，不含 cache 命中差异；实际带 prompt cache 的
   使用中，warm 成本节省比例会小于 10.7%（cache 后增量主要是 completion）。
3. **cold 0/6 不是"无技能就不能用 converge"**，而是"无技能时不会用这三个英文合同词"——
   expect 是字面匹配，对 cold 严格了些；这不影响 v1↔v2 的同口径比较。
4. 与 Agent Lightning Skill 流程的偏差：其 harness 配套 `/artifacts/cost_budget.json` 不适用本仓，
   预算以调用数手工记账（本轮 2 scored runs × 6 任务 × 2 阶段 = 24 次调用 + 1 次 dry-run，未超预算）。

## 复现

```bash
PYTHONPATH=C:/deepcode PYTHONIOENCODING=utf-8 py -m eval.skill_eval.gdpval_runner \
  --skill .deepcode/skills/converge/SKILL.md \
  --tasks eval/skill_eval/tasks/converge-mini.json \
  --model deepseek-chat \
  --out eval/skill_eval/reports/2026-10-11-converge-opt/v2
```
