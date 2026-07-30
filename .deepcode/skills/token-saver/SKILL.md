---
name: token-saver
description: >-
  Token Saver v7.0 — Claude Code 风格内部压缩引擎。基于 CompactEngine v2.0，
  会话级自动压缩 + JSONL 回写 + 三级水位。PostToolUse 拦截大结果、
  Stop hook 触发会话 compact。零 LLM 参与。
hooks:
  PostToolUse:
    - matcher: '*'
      hooks:
        - type: command
          command: python3 "F:/DEEPCODE/.deepcode/skills/token-saver/headroom_hook.py"
  Stop:
    - hooks:
        - type: command
          command: python3 "F:/DEEPCODE/.deepcode/skills/token-saver/headroom_hook.py" --mode stop
---

# Token Saver v7.0 — Claude Code 风格内部压缩

完全对齐 Claude Code autoCompact → compactConversation → sessionMemoryCompact 三级管线。
**不修改 cli.js，纯 Python + hooks + MCP 实现。**

## v7.0 vs v6.0 本质区别

| | v6.0 HEADROOM (旧) | v7.0 CompactEngine (新) |
|---|---|---|
| **压缩方式** | 仅截断工具输出，不写回 | JSONL 回写 `compacted:true` + 注入摘要消息 |
| **触发时机** | 仅 PostToolUse | PostToolUse + **Stop hook (会话级)** |
| **会话历史** | 不处理旧轮次 | 自动标记旧消息 compressed，保留审计 |
| **防 runaway** | 无 | 1/n 消耗预算 + 熔断器 (20次上限) |
| **架构** | headroom.py + auto_compact.py 分裂 | **统一 CompactEngine** |

## 核心架构

```
每次工具调用:
  ┌──────────┐  PostToolUse   ┌───────────────┐  >2000字  ┌──────────────────┐
  │ 工具返回  │ ────────────▶ │ headroom_hook  │ ────────▶ │ compress_single  │
  └──────────┘               └───────────────┘           └──────────────────┘
                                                                  │
                                                            stdout 输出压缩版

每轮对话结束:
  ┌──────────┐    Stop        ┌───────────────┐  >70%    ┌──────────────┐
  │ 用户输入  │ ────────────▶ │ headroom_hook  │ ────────▶ │ CompactEngine│
  └──────────┘    --mode stop └───────────────┘          │  .compact()  │
                                                          └──────┬───────┘
                                                                 │
                                                    ┌────────────▼───────┐
                                                    │ JSONL 回写:         │
                                                    │ • 旧消息 compacted  │
                                                    │ • 注入摘要消息      │
                                                    └────────────────────┘
```

## 三级水位

| 使用率 | 级别 | 保留轮次 | 行为 |
|:-------|:-----|:---------|:-----|
| < 70% | ✅ safe | — | 不触发 |
| 70-85% | ⚠️ micro | 5 轮 | 压缩大工具结果 |
| 85-95% | 🔴 compact | 3 轮 | 旧轮次 → 摘要 + compacted:true |
| > 95% | 🚨 deep | 1 轮 | 激进压缩 + 提取关键事实 |

## 安全机制

- **1/n 消耗控制**: 摘要消耗不超过释放 token 的 25%
- **熔断器**: 单会话最多 20 次 compact，超过后自动停止
- **原子写入**: JSONL 先写临时文件再 replace，避免脏写

## MCP 工具 (通过 deepcode-engine)

| 工具 | 用途 |
|:-----|:-----|
| `mcp__deepcode-engine__headroom` | 查看压缩状态/手动触发 compact |
| `mcp__deepcode-engine__watchdog` | Token 水位 + 用量详情 |
| `mcp__deepcode-engine__compact_status` | 引擎状态 + 统计 |
| `mcp__deepcode-engine__token_budget` | Token 预算管理 |

## 实现文件

- **compact_engine.py** (`core/`): 核心引擎 — 水位监控、JSONL 读写、摘要生成、熔断
- **headroom_hook.py**: PostToolUse + Stop 双模式 hook
- **headroom.py** (保留): 旧版兼容 — TextRank + 结构化数据压缩工具函数
- **token_hook.py**: notify hook，每轮 Token 校准
- **token_saver_server.py**: MCP 服务器
- 所有压缩纯本地，零外部依赖，零 LLM API 调用

## 与 Workflow 联动

| 触发条件 | 行动 |
|:---------|:-----|
| Stop hook 触发 compact | 自动写回 JSONL，无需 LLM 干预 |
| headroom action=warn | 建议减少工具调用数据量 |
| headroom action=critical | 立即 `compact("deep")` |
| 任务完成后 | watchdog 查看节省统计 |
