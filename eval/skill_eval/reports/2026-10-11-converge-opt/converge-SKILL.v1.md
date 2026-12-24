---
name: converge
description: >
  收敛回路（append-only）：拿 spec / tickets / 任务文档逐条核验代码，按严重度分级出发现摘要，
  然后二值收口 —— Converged（任务文档逐字节不变）或 Tasks appended（只追加剩余任务）。
  从不编辑或删除代码，唯一可能的写入是往任务文档追加。反复 implement 到 converge 直到 Converged。
  触发关键词：converge、收敛、收敛回路、收口、还差什么、spec 与代码对不上、spec 实现了多少、
  逐条核验、还有哪些没做、缺口闭合、tasks 追加、Converged、Tasks appended。
  源自 github/spec-kit 的 /converge 语义（MIT），按本仓证据纪律改写。
version: 1.0.0
author: DeepCode (adapted from github/spec-kit)
source: https://github.com/github/spec-kit
date: 2026-09-21
tags: [converge, spec-driven, verification, append-only, process]
---

# Converge — 收敛回路

**只读 + 只追加**的核验收口动作。只回答一个问题：**spec 说的，代码做到了吗？**

它不修东西。发现缺口就把它**追加**成任务，交给 `implement` 去做；做完**再**跑一次 converge。
循环到它报告 **Converged** 为止。

## 铁律（违反即不是 converge）

1. **append-only**。从不编辑、从不删除代码；**唯一**可能发生的写入是往任务文档**追加**任务。
   既有行**一个字都不许动** —— 包括"顺手格式化"。
2. **核验即证据**。"我看了一眼，觉得做完了"不是结论。每条都要附**可复现的命令 / 文件 + 行号**。
   > Missing verification is not a successful fix.
3. **不顺手修**。核验途中撞见的小缺陷 → 记进发现摘要（或追加成任务），**不要当场改**。
   一边修一边收敛会同时破坏第 1 条与证据链，让"这次核验到底说明了什么"永远无法回答。
4. **二值收口**。没有"基本完成""大致通过"。只有 `Converged` 或 `Tasks appended`。

## 流程

### 第 1 步 — 定位任务文档（找不到就停）

先找到收敛对象：`tasks.md` / spec / tickets / issue 清单 / 本次 plan。
**找不到就停下来说清楚**，不要凭对话记忆脑补一份 spec —— 那样收敛出的缺口清单不可复现。

记下它的**当前哈希**：

```bash
sha256sum <任务文档>
```

这不是仪式：收口时要用它证明"逐字节未变"。

### 第 2 步 — 逐条核验（穷尽）

拿 spec 的**每一条**去代码里找证据。**穷尽**是这一步的验收线：不是"给一份差异列表"，
而是"spec 里每一条都有一条结论"。漏掉一条没写结论 = 这一步没完成。

单条的判词只有三个（三态，不允许第四态）：

| 判词 | 含义 | 要能写出这个判词，必须先有 |
|---|---|---|
| `verified` | 已实现且**验过** | 命令输出 / 文件 + 行号 / 测试通过记录 |
| `partial` | 做了一部分 | 已做部分指得出证据，缺的部分是**具体的** |
| `failed` | 没做 / 做错 | 现象 + 复现方式 |

`partial` 与 `failed` 都要写成"**还差什么**"，细到 `implement` 能照着直接做。
**没验的写 `failed`，不要写 `verified`** —— 后者会把缺口永久埋掉。

### 第 3 步 — 分级摘要（先打印，再决定写不写）

按严重度汇总：

- **blocking** —— 交付物不可用 / 数据或安全问题 / 与 spec 正面冲突
- **major** —— 功能缺失或行为不符，但主路径还能跑
- **minor** —— 边角、文案、一致性

每条给 `判词 + 一句现象 + 证据位置 + 建议动作`。**先打印**：这是给人看的，
也是"这次核验到底查了什么"的留证。

### 第 4 步 — 二值收口

**无 blocking / major 且全部 `verified`** ⇒ 打印 **Converged**，并**证明**任务文档没动：

```bash
sha256sum <任务文档>   # 必须与第 1 步逐字节一致
```

**否则** ⇒ 往任务文档**追加**缺口任务（按严重度排序、可执行、带证据位置），
打印 **Tasks appended**，并**证明"只追加、无改行"**：

```bash
# 先把追加前的副本留一份（cp <任务文档> /tmp/tasks.before），再断言：
python - <<'PY'
old = open('/tmp/tasks.before','rb').read()
new = open('<任务文档>','rb').read()
assert new.startswith(old), '不是追加：既有内容被改动或删除 ⇒ 违反铁律 1'
print('append-only OK, added_bytes =', len(new) - len(old))
PY
```

**为什么不用 `git diff --numstat`**：任务文档常常落在 `.deepcode/`（本仓 gitignore 区）。
对**未跟踪 / 被忽略**的文件，`git diff` **静默无输出且 exit 0** —— 它会假装通过。
（已实测：同一命令对忽略文件零输出，看不出任何异常。）
前缀断言不依赖版本控制，对任何文件类都成立。
仅当任务文档**确实被跟踪**时，`git diff --numstat <任务文档>` 才可作为辅助佐证。

收口后回到第 1 步重跑 —— 这就是 `implement → converge` 循环。

## 收尾自检

- [ ] `Converged` 时，任务文档哈希与开工时**逐字节**一致
- [ ] `Tasks appended` 时，**前缀断言通过**（旧内容是新内容的逐字节前缀）——没有拿 `git diff` 顶替
- [ ] spec 每一条都有三态判词之一，**没有"未提及"的条目**
- [ ] 所有 `verified` 都指得出证据；没有把"没验"写成 `verified`
- [ ] 核验途中的发现**没有**被顺手改掉（要么进摘要、要么追加成任务）
- [ ] 结论是**二值**之一，没有"基本完成"

## 常见坑

- **"我看着像做完了"** —— 没有命令 / 文件 + 行号的结论不算核验。
- **一边收敛一边修** —— 同时破坏 append-only 与证据链（铁律 1 + 3）。
- **只报缺口、不报已完成的** —— 摘要须覆盖全部条目，否则读的人无法判断"还剩多少"。
- **把 spec 的措辞当成代码事实** —— spec 也会过时；判据是**代码**，不是文档。
- **任务文档被顺手格式化**（编辑器自动换行 / 去尾空格）⇒ 哈希变了 ⇒ 收口断言失败。
  这正是第 1 步要先记哈希的原因。
- **拿"测试全绿"当全局 `verified`** —— 测试覆盖不到的条目仍是未验。

## 与其它 skill 的分工

- `to-spec` / `to-tickets` —— **上游**：产出被收敛的那份文档。
- `implement` / `tdd` —— **执行**：把 converge 追加的任务做掉。
- `verification-baseline` —— 判红时定性"这是既有红灯还是我的回归"；converge 准备写 `failed` 前
  若怀疑是环境问题，先查它的基线表。
- `deepcode-repair` —— 若缺口根因是 DEEPCODE 自身基础设施故障，转它。

---

源自 [github/spec-kit](https://github.com/github/spec-kit) 的 `/converge`（MIT），
按本仓证据纪律改写：保留 append-only 与二值收口，补上"逐字节"哈希断言与三态判词的判据。
