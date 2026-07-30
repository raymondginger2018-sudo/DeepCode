---
title: DeepCode 改动验证流程参考
type: note
tags: [验证, 测试, 构建, deepcode-cli]
created: 2026-07-24
---

# DeepCode 改动验证流程参考

> 记录参考 Claude Code 对 DeepCode 做重大改动后的完整验证流程

## 基本信息

| 项目 | 值 |
|------|-----|
| 项目路径 | `F:\DEEPCODE\deepcode-cli-source` |
| 构建产物 | `packages/cli/dist/cli.js` |
| 最后验证日期 | 2026-07-24 |
| 验证结果 | 类型检查通过，构建通过，49/49 测试通过 |

## 验证步骤

### 1. 类型检查

```bash
npm run typecheck
```

说明：运行 TypeScript 编译检查（所有 workspace），发现类型错误后先用 `git diff` 了解改动范围再修复

### 2. 构建

```bash
npm run build
```

说明：tsc 编译 core → esbuild bundle → 复制资源

### 3. 测试

```bash
npm run test
```

说明：运行所有 workspace 的测试用例

### 4. 代码走读

```bash
git diff HEAD -- packages/
```

审查每个改动文件的逻辑正确性、边界处理、潜在的 null/undefined 问题

### 查看改动概览

```bash
cd /f/DEEPCODE/deepcode-cli-source && git diff HEAD --stat
```

---

## 常见问题与修复记录

| 问题 | 文件 | 修复 |
|------|------|------|
| `getSessionInfo()` 可能返回 null | `packages/cli/src/ui/views/App.tsx` | 添加 `if (!sessionInfo)` 空值检查 |
| `afterCommand` 钩子未接入 | `packages/core/src/session.ts` | 在 `onProcessExit` 中先读取进程 command 再 fireHook |
| `patch-dist.mjs` 硬编码 fs17 变量名 | `patch-dist.mjs` | 改用正则 `detectFsVar()` 自动探测 bundle 中 fs 变量名 |
| `compressThreshold` 硬编码 10000 | `session.ts` + `settings.ts` | 添加 `compressThreshold` 配置项，支持 settings.json 自定义 |
| 新增字段导致测试 mock 缺少属性 | 测试文件多处 | 将 inline type 中的字段改为可选 `?`，代码中用 `?? 默认值` 兜底 |

## 核心改动文件清单

| 文件 | 改动说明 |
|------|----------|
| `packages/core/src/context/compact.ts` | 运行时压缩引擎（新增） |
| `packages/core/src/common/hooks.ts` | 生命周期钩子系统（新增） |
| `packages/core/src/session.ts` | 会话消息压缩 + afterCommand 钩子 + 可配置阈值 |
| `packages/core/src/settings.ts` | 新增 HooksConfig、compressThreshold |
| `packages/core/src/tools/executor.ts` | 工具结果输出压缩 |
| `packages/core/src/index.ts` | 导出 HooksConfig 类型 |
| `packages/cli/src/ui/core/slash-commands.ts` | 新增 /compact、/context 命令 |
| `packages/cli/src/ui/views/App.tsx` | /compact、/context 命令处理逻辑 |
| `packages/cli/src/ui/views/PromptInput.tsx` | 新命令的提交处理 |
| `patch-dist.mjs` | 自动探测 fs 变量名的补丁脚本 |

## 快速验证清单

```bash
# 一行命令完成全部验证
cd /f/DEEPCODE/deepcode-cli-source && npm run typecheck && npm run build && npm run test
```
