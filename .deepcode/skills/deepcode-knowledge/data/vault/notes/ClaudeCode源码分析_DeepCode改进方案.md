---
title: Claude Code v2.1.88 源码分析 — DeepCode改进方案
type: note
tags: [ClaudeCode, 源码分析, DeepCode改进, MCP, 架构]
created: 2026-07-24
---

# Claude Code v2.1.88 源码分析 — DeepCode改进方案

> 基于 `@anthropic-ai/claude-code` 2.1.88 反编译 TypeScript 源码
> 仅用于技术研究，不用于商业用途

---

## 一、Claude Code 核心架构

```
入口层:
  cli.tsx → main.tsx → REPL.tsx (交互式)
                   → QueryEngine.ts (SDK/headless)

查询引擎:
  submitMessage(prompt) → AsyncGenerator<SDKMessage>
    ├── fetchSystemPromptParts()   → 组装系统提示
    ├── processUserInput()         → 处理斜杠命令
    ├── query()                    → 主代理循环
    │     ├── StreamingToolExecutor → 并行工具执行
    │     ├── autoCompact()         → 上下文压缩
    │     └── yield messages        → 流式输出
    └── SessionMemory              → 跨会话记忆
```

---

## 二、DeepCode 可直接借鉴的模块

### 1. 🔥 autoCompact 上下文压缩（优先级：最高）

**Claude Code实现：**
- `getEffectiveContextWindowSize()` — 动态计算可用上下文窗口
- `autoCompact.ts` — 自动触发压缩（在窗口满之前）
- `compactConversation()` — 对话摘要压缩
- `sessionMemoryCompact()` — 跨会话记忆提取
- `microCompact()` — 微压缩（单轮消息）
- `postCompactCleanup()` — 压缩后清理

**DeepCode当前：** 已有 `token-saver` 的 `headroom` 工具，但缺少自动触发机制

**改进方案：**
```
1. autoCompact 自动触发 — 当token水位>70%时自动压缩
2. 压缩策略分层:
   - microCompact: 压缩最近2轮完整对话
   - compact: 总结已完成的任务
   - sessionMemoryCompact: 提取关键事实到长期记忆
3. 保留参数: keep_turns（保留最近N轮）+ context_window
```

### 2. 🔥 StreamingToolExecutor 并行工具执行（优先级：最高）

**Claude Code实现：**
- 异步生成器模式 `AsyncGenerator<SDKMessage>`
- 支持多个工具调用并行执行
- 流式yield消息到客户端

**DeepCode当前：** 工具调用为串行执行

**改进方案：**
```
1. 将工具执行从串行改为异步并行
2. 对于无依赖的工具调用，并发执行
3. 需要结果聚合的工具（如多模型投票），使用Promise.all
```

### 3. 🔧 MCP连接管理强化（优先级：高）

**Claude Code实现：**
- `MCPConnectionManager` — React Context管理
- `InProcessTransport` / `SdkControlTransport` — 通信层
- `reconnectMcpServer()` / `toggleMcpServer()` — 重连+开关
- `mcpServerApproval` — 工具审批流
- `channelAllowlist` / `channelPermissions` — 权限控制
- `useManageMCPConnections` — 连接状态Hook

**DeepCode当前：** `.mcp.json` 静态配置，缺少运行时管理

**改进方案：**
```
1. 添加 `/mcp` 运行时查看/重连/开关功能（已有部分）
2. 添加工具审批机制（首次使用时弹出确认）
3. MCP Server 健康检查 + 自动重连
4. 支持 InProcessTransport (同进程零延迟通信)
```

### 4. 🔧 Task System 多代理协作（优先级：高）

**Claude Code实现：**
```
src/tasks/
├── LocalAgentTask.ts          → 本地子代理
├── InProcessTeammateTask      → 同级协作者
├── RemoteAgentTask            → 远程代理（KAIROS）
├── LocalMainSessionTask.ts    → 主会话任务
├── LocalShellTask             → Shell任务
├── DreamTask                  → 异步后台任务
```

**DeepCode当前：** 只有单一的 `background` 任务支持

**改进方案：**
```
1. 实现子代理模式 (LocalAgentTask)
   - spawn sub-agent with limited context
   - 子代理独立执行子任务，返回结果
2. 实现 Teammate 模式
   - 两个AI同时分析不同维度
   - 最终聚合结果
3. DreamTask: 后台异步处理（如知识库索引更新）
```

### 5. 🔧 Skills MarketPlace 技能市场（优先级：中）

**Claude Code实现：**
```
src/skills/
├── bundled/          → 内置技能17个
│   ├── verify.ts    → 验证
│   ├── simplify.ts  → 简化
│   ├── loop.ts      → 循环处理
│   ├── skillify.ts  → 技能化
│   ├── remember.ts  → 记忆
│   └── ...
├── bundledSkills.ts  → 技能加载器
├── loadSkillsDir.ts  → 目录扫描
└── mcpSkillBuilders.ts → MCP技能构建器
```

**DeepCode当前：** 有基本Skills系统，缺少市场机制

**改进方案：**
```
1. 添加 skillify 功能 — 将当前工作流程自动转化为技能
2. 技能市场注册表 — 类似 `/plugin marketplace`
3. 技能搜索 — DiscoverSkillsTool
4. MCP驱动的技能（MCP Server → 自动生成技能包装）
```

### 6. 🔧 会话记忆增强（优先级：中）

**Claude Code实现：**
```
src/services/SessionMemory/
├── sessionMemory.ts         → 核心记忆引擎
├── sessionMemoryUtils.ts    → 记忆工具函数
├── prompts.ts               → 记忆提示模板
└── compact/sessionMemoryCompact.ts → 压缩时提取记忆
```

**DeepCode当前：** Token Saver Memory 已实现基础功能

**改进方案：**
```
1. 会话结束时自动提取关键记忆（类似sessionMemoryCompact）
2. 智能去重 — 同一股票的旧分析自动被新分析取代
3. 记忆时效递减 — 近期记忆权重更高
4. 话题聚类 — 自动将相关记忆归类
```

### 7. 📊 遥测 & 监控（优先级：低）

**Claude Code实现：**
- OpenTelemetry集成
- GrowthBook A/B测试
- 每个工具调用的性能追踪
- 会话质量指标

**DeepCode改进：**
```
1. 工具调用延迟统计
2. Token使用成本追踪（已有部分）
3. MCP Server可用性监控
4. 匿名使用统计（可选择退出）
```

---

## 三、DeepCode 架构对比

| 模块 | Claude Code | DeepCode当前 | 差距 |
|:----|:----------|:-----------|:---:|
| **查询引擎** | AsyncGenerator, 流式 | 同步串行 | ⚠️ 大 |
| **上下文管理** | autoCompact + micro + sessionMemory | headroom手动 | ⚠️ 大 |
| **MCP管理** | 运行时热管理, 审批, 重连 | 静态配置 | ⚠️ 中 |
| **多代理** | 6种任务类型, 子代理, Teammate | 无 | ⚠️ 大 |
| **Skills** | 17内置 + 市场 + skillify | 基础 | ⚠️ 中 |
| **会话记忆** | 自动提取 + 时效管理 | 手动save | ⚠️ 中 |
| **工具并行** | StreamingToolExecutor | 串行 | ⚠️ 大 |

---

## 四、实施优先级

| 优先级 | 模块 | 预计工作量 | 收益 |
|:---:|:----|:----|:---|
| 🔥 P0 | autoCompact自动压缩 | 2-3天 | Token使用量降低40%+ |
| 🔥 P0 | 并行工具执行 | 1-2天 | 响应速度提升2-5x |
| 🔴 P1 | MCP连接运行时管理 | 1天 | 稳定性提升 |
| 🔴 P1 | Sub-agent子代理 | 3-5天 | 复杂任务能力 |
| 🟡 P2 | Skills市场 | 2天 | 可扩展性 |
| 🟡 P2 | 会话记忆增强 | 1天 | 长期记忆 |
| 🟢 P3 | 遥测监控 | 2天 | 运维能力 |

---

*分析完成时间: 2026-07-24*
*来源: Claude Code v2.1.88 反编译源码 — 仅研究用途*
