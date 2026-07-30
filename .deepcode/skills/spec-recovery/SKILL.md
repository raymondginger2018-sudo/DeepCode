---
name: spec-recovery
description: >
  Specification Recovery by Observation — 通过差分测试、动态追踪、假设驱动实验
  从黑盒/灰盒系统中恢复精确行为规范的工程方法论。
  Use when porting features from a reference implementation, reverse-engineering
  closed-source behavior, or calibrating a replica against an original.
version: 1.0.0
author: DeepCode
date: 2026-07-29
tags: [reverse-engineering, spec-recovery, methodology, testing, behavior-analysis]
---

# Spec Recovery by Observation — 方法论与工具链

## 问题

有参考实现的源码（反编译/源码泄露），但移植后的复刻版本行为不一致，反复修改才能逼近正确行为。根本原因：源码揭示"怎么做"但不揭示"为什么这样做"和"在什么条件下做什么"。

## 观测金字塔

```
第4层：因果验证（因果推断 + 反事实实验）
第3层：动态追踪（运行时行为观测）
第2层：差分对照（输入输出映射）
第1层：静态反编译（伪代码阅读）
```

每提升一层，spec recovery 的效率和准确性提升约 3-5 倍。

## 核心方法论

### 1. 假设驱动（替代试错驱动）

```
旧模式：改代码 → 跑测试 → 不对 → 再改 → 再跑 → ...
新模式：列假设 → 设计实验 → 执行 → 证伪/确认 → 改一次代码
```

关键是：**一次只改变一个变量，结果必须是二元的**（触发/未触发、包含/不包含）。

### 2. 差分对照（找分歧点）

构造相同输入，观察两个系统输出的分歧点。分歧点就是理解盲区。

```python
from diff_fuzzer import DiffFuzzer
fuzzer = DiffFuzzer(reference=claude_compact, replica=deepcode_compact)
fuzzer.add_test_case("边界_70%水位", messages_at_70pct)
fuzzer.run()
# 输出: 第3步分歧 — replica 未触发 compact, reference 触发了
```

### 3. 动态追踪（让黑盒自己告诉你）

通过 V8 字节码插桩（Bun 编译的 Node.js 程序）或 API 拦截，在关键函数入口/出口注入探针，记录实际运行时的参数值和执行路径。

### 4. 行为目录（沉淀知识）

每次实验的结果永久记录，形成不断增长的参考库。同一个错误不犯第二次。

## 工具链

| 工具 | 文件 | 用途 |
|------|------|------|
| 差分测试框架 | `diff_fuzzer.py` | 构造相同输入，对比两个系统的输出 |
| 假设追踪器 | `hypothesis_tracker.py` | 记录/验证/证伪假设，积累置信度 |
| 行为规范目录 | `behavior_catalog.json` | 已确认的行为规范，作为参考库 |
| V8 探针模板 | `injection_patterns/` | 给 Bun/V8 字节码注入探针的模板 |

## 使用流程

```
1. 从 hypothesis_tracker 加载已有假设
2. 对未验证假设设计最小化实验
3. 用 diff_fuzzer 执行差分测试
4. 分析分歧点，更新假设状态
5. 确认的行为写入 behavior_catalog
6. 基于确认的行为修改代码（一次改对）
```

## 与 deepcode-reverse-engineering 的关系

`deepcode-reverse-engineering` 负责**提取信息**（反编译、字节码分析、PE 扫描）。
本 skill 负责**验证理解**（差分测试、假设证伪、行为确认）。

两者配合形成完整的逆向→验证→移植链路。
