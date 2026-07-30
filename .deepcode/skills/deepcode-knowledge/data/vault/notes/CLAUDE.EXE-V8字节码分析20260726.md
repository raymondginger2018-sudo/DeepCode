---
title: "CLAUDE.EXE V8 字节码反汇编分析"
date: 2026-07-26
tags: [逆向分析, Ghidra, V8, bytecode, Ignition, Bun]
type: note
related: [CLAUDE.EXE逆向分析报告20260726]
---

# CLAUDE.EXE V8 字节码反汇编分析

## 概述

通过 Ghidra MCP 的 `bun2v8_convert` 工具和 `v8asm` 反汇编引擎，从 CLAUDE.EXE 的 `.bun` 段中提取并反汇编了 30 个 V8 Ignition 字节码数组。

## 输出文件

输出目录: `analysis_output/claude_exe/v8_bytecode/`

每个函数生成 3 个文件:
- `bc_NNN.bin` — 原始字节码数据
- `bc_NNN.jsc` — v8asm 兼容格式
- `bc_NNN.disasm.txt` — 可读的反汇编文本

## 反汇编示例 (bc_000)

```
; V8 Ignition Bytecode Disassembly
; Total: 55 instructions, 184 bytes

  0000:  DebugBreak6        RuntimeId:69, ...
  0005:  InvokeIntrinsic    IntrinsicId:110, ...
  0009:  CallUndefinedReceiver0
  000c:  TestEqual
  000f:  CallProperty1
  ...
  0033:  MulSmi
  0036:  ShiftLeftSmi
  0039:  CallProperty1
  0044:  CallAnyReceiver
  0049:  DefineKeyedOwnPropertyInLiteral
```

## 识别的 Opcode 类型

| Opcode 范围 | 数量 | 说明 |
|---|---|---|
| `Lda*` / `Star*` | ~20 | 寄存器加载/存储 |
| `Test*` | ~10 | 类型/比较测试 |
| `Call*` | ~15 | 函数调用变体 |
| `*Smi` | ~12 | 小整数快速运算 |
| `Define*Property*` | ~6 | 属性定义 |
| `Bitwise*` | ~6 | 位运算 |
| `Throw*` | ~3 | 异常处理 |
| `Create*` | ~5 | 对象/闭包创建 |
| `LdaContext*` / `StaContext*` | ~8 | 作用域上下文 |

## 关键发现

1. **大量 Wide/ExtraWide 前缀**: V8 13.x 使用宽指令编码，函数索引值很大
2. **频繁的类型检查**: `TestNull`, `TestUndefined`, `TestUndetectable`, `TestTypeOf` 在几乎所有函数中出现
3. **复杂的上下文作用域**: 大量 `LdaContextSlot` / `LdaScriptContextSlot` 表明 TypeScript 编译后的代码有深层嵌套作用域
4. **CallRuntime 模式**: 频繁调用 V8 Internal Runtime 函数 (`CallRuntime`, `CallRuntimeForPair`)

## 总估算

- **字节码数组**: ~401,065 个
- **嵌入字符串**: ~157,312 个
- **已转换**: 30 个 (采样)
