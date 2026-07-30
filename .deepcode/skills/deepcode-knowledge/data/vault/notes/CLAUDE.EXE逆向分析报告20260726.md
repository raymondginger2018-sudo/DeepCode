---
title: "CLAUDE.EXE 深度逆向分析报告"
date: 2026-07-26
tags: [逆向分析, Ghidra, Bun, V8, ClaudeCode, PE]
type: stock
related: [ClaudeCode源码分析_DeepCode改进方案]
---

# CLAUDE.EXE 深度逆向分析报告

> 通过 Ghidra MCP + V8 字节码反汇编，对 Claude Code CLI 的 258MB 单文件可执行程序进行全面逆向分析。

---

## 1. 基础信息

| 项目 | 值 |
|---|---|
| **文件** | CLAUDE.EXE (258 MB) |
| **类型** | PE32+ (64-bit) |
| **架构** | x86:LE:64 (AMD64) |
| **编译器** | Clang (clangwindows) |
| **格式** | Bun 打包的单文件可执行应用 |
| **身份** | Anthropic Claude Code CLI |
| **函数** | 88,095 (C++ 原生层) |
| **.bun 段** | 166.5 MB (V8 堆快照 + 字节码) |

## 2. 架构堆栈

```
┌─────────────────────────────────────────┐
│ Claude Code CLI (TypeScript/JavaScript)  │
│  ├─ cli.js (主入口)                      │
│  ├─ agentSdk.ts (Agent SDK)             │
│  ├─ claudeInChrome/setup.ts              │
│  └─ @anthropic-ai/sandbox-runtime/       │
├─────────────────────────────────────────┤
│ 🔒 .bun 段 = V8 Heap Snapshot           │
│  ~401K BytecodeArray, ~157K 字符串       │
├─────────────────────────────────────────┤
│ Bun 运行时 (C++)                          │
│  ├─ V8 Engine (JavaScript)               │
│  ├─ libuv (异步 I/O)                     │
│  ├─ Node.js N-API                        │
│  ├─ bmalloc (内存分配)                   │
│  ├─ llhttp (HTTP 解析)                   │
│  └─ ICU (国际化)                        │
├─────────────────────────────────────────┤
│ Windows API (kernel32/ntdll)             │
└─────────────────────────────────────────┘
```

## 3. V8 字节码分析

30 个字节码数组已成功反汇编为 Ignition 字节码，输出到 `analysis_output/claude_exe/v8_bytecode/`。

### 识别出的 V8 Opcode 类别

| 类别 | Opcode 示例 |
|---|---|
| 变量操作 | `Ldar`, `Star`, `Mov`, `LdaZero`, `LdaUndefined` |
| 常量加载 | `LdaSmi`, `LdaTrue`, `LdaFalse`, `LdaNull`, `LdaTheHole` |
| 作用域 | `LdaImmutableCurrentContextSlot`, `LdaContextSlot`, `PushContext` |
| 全局变量 | `LdaGlobal`, `LdaGlobalInsideTypeof`, `StaGlobal` |
| 属性访问 | `GetNamedPropertyFromSuper`, `SetNamedProperty`, `DefineKeyedOwnProperty` |
| 类型检查 | `TestNull`, `TestUndefined`, `TestInstanceOf`, `TestTypeOf` |
| 算术运算 | `Add`, `Sub`, `Mul`, `Div`, `Mod`, `Inc`, `Dec`, `Negate` |
| 位运算 | `BitwiseAnd`, `BitwiseOr`, `ShiftLeft`, `ShiftRightLogical` |
| 函数调用 | `CallUndefinedReceiver0`, `CallProperty`, `CallWithSpread`, `CallRuntime` |
| 异常处理 | `Throw`, `ReThrow`, `ThrowReferenceErrorIfHole` |
| 对象操作 | `CreateMappedArguments`, `CreateObjectLiteral`, `Construct` |

## 4. 安全扫描结果

| 检测项 | 结果 |
|---|---|
| 恶意行为 | ✅ 未检测到 |
| 反分析技术 | ✅ 未检测到 |
| 可疑 API 链 | ✅ 未检测到 |

结论：合法签名的 Anthropic 官方发布应用。

## 5. Windows API 导入

| API 类别 | 数量 | 代表函数 |
|---|---|---|
| NT 系统调用 | 17 | `NtCreateFile`, `NtAllocateVirtualMemory` |
| 文件系统 | 20+ | `CreateFileW`, `FindFirstFileW`, `DeleteFileW` |
| 控制台 | 12+ | `CreatePseudoConsole`, `GetConsoleMode` |
| 进程/线程 | 15+ | `CreateProcessW`, `CreateThread`, `Job Object` |
| 内存管理 | 12+ | `HeapAlloc`, `VirtualAlloc`, `DiscardVirtualMemory` |
| 网络/Pipe | 10+ | `CreateNamedPipe`, `ConnectNamedPipe`, `DeviceIoControl` |
| 安全 | 2 | `ProcessPrng`, `AssignProcessToJobObject` |

## 6. 源代码路径 (从 V8 字符串中提取)

```
claude-cli-internal/
├── src/entrypoints/
│   ├── cli.js                  ← 主入口
│   └── agentSdk.ts             ← Agent SDK
├── src/utils/claudeInChrome/
│   └── setup.ts                ← Chrome 集成
└── node_modules/@anthropic-ai/
    └── sandbox-runtime/
        └── dist/sandbox/
            ├── generate-seccomp-filter.js  (Linux 沙箱)
            └── windows-sandbox-utils.js     (Windows 沙箱)
```

## 7. 关键发现

### OAuth 认证字符串
- `oauth-2025-04-20` — OAuth 模式
- `oidc-federation-2026-04-01` — OIDC 联合认证
- `/v1/oauth/token` — Token 刷新端点
- `jwt-bearer` — JWT Bearer Token

### 沙箱机制
- Linux: seccomp BPF 过滤器生成
- Windows: 命名管道 + Job Object 沙箱

## 8. 第二阶段深入分析成果

### TLS 回调分析 (6 个)

| 回调 | 地址 | 功能 |
|---|---|---|
| tls_callback_2 | 0x142b55290 | bmalloc 内存池线程清理 |
| tls_callback_4 | 0x143b826f4 | DLL_THREAD_DETACH 清理分发器 |

**tls_callback_2**: 线程退出时回收 bmalloc 内存池，使用原子锁 + TLS 偏移 0x11b50
**tls_callback_4**: 通过静态函数指针表 (0x145ff9828) 分发清理回调

### uv_spawn 进程创建与沙箱实现 (0x141acb440)

libuv 的 Windows 进程创建完整流程:
```
CreateProcessW → AssignProcessToJobObject → ResumeThread → RegisterWaitForSingleObject
```

**动态加载的 Windows 沙箱 API** (通过 GetProcAddress):
- `AssignProcessToJobObject` / `CreateJobObjectA/W` — Job Object 进程隔离
- `SetInformationJobObject` — 安全限制策略
- `CreatePseudoConsole` / `ClosePseudoConsole` — 伪终端

### V8 字节码反汇编进度

| 指标 | 第一轮 | 第二轮 | 合计 |
|---|---|---|---|
| 已转换函数 | 30 | 70 | **100** |
| 已生成文件 | 90 | 210 | **300** |
| 最大函数 | bc_026 (855 bytes) | bc_096 (1624 bytes) | - |
| 单函数最多指令 | 500 | 500 | - |

## 9. 后续研究方向

- [ ] V8 字节码全量反汇编 (v8asm 安装后可解码全部 401K 函数)
- [ ] 沙箱逃逸面分析
- [ ] OAuth Token 存储安全审计
- [ ] Agent SDK 通信协议逆向
- [ ] Bun 运行时自定义 N-API 实现分析
