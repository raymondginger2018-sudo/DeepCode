---
name: deepcode-reverse-engineering
description: >
  DEEPCODE 逆向工程统一工具集 — Bun/V8 字节码分析 + Rust 二进制逆向 + Claude Code 核心功能逆向。
  Use when working with compiled binaries (.exe/.dll), Bun standalone executables,
  Rust binaries, V8 Ignition bytecode, or reverse-engineering AI coding assistants
  (claude.exe, codex.exe, Accio, etc.).
version: 1.0.0
author: DeepCode
date: 2026-07-29
tags: [reverse-engineering, bun, v8, rust, ghidra, bytecode, binary-analysis]
---

# DEEPCODE 逆向工程工具集

统一了三个独立逆向 skill: `bun-binary-analyzer` + `deepcode-rust-re` + `claude-core-features`。

---

## 1. Bun/V8 二进制分析 (原 bun-binary-analyzer)

分析 Bun 编译的 Node.js 二进制文件，提取 V8 Ignition 字节码并反汇编。

### 触发条件
- 用户提及 `.exe` 后缀的 Bun 编译 Node.js 应用
- `claude.exe`, `claude-code.exe`, 或任何 Bun standalone binary
- V8 bytecode, Ignition, `.bun` section

### 用法

```bash
python scripts/analyze_bun.py <path-to-exe> --max-functions 20
```

### 依赖
- `ghidra-mcp` MCP server 中的 `bun_scan_bytecode`, `v8_disassemble_jsc`, `v8_decompile_jsc`

---

## 2. Rust 二进制逆向 (原 deepcode-rust-re)

Rust Release + strip 二进制的自动分析引擎。

### 功能
- 自动扫描 Rust 二进制特征
- 提取功能模块签名
- 生成 Ghidra 分析脚本
- LLM 辅助重建 Rust 风格伪代码

### 用法

```bash
python rust_re_analyzer.py <binary-path> --output-dir ./analysis
```

### 依赖
- Ghidra + `ghidra-mcp` MCP server
- `rust_demangler.py` (tools/)

---

## 3. Claude Code 核心逆向 (原 claude-core-features)

Claude Code v2.1.216 三核心技术逆向成果。此部分为参考文档，实际代码已分散到:
- `effort_router.py` → `router-mcp` MCP (废弃)
- `permission_gate.py` → `.deepcode/permission_gate.py`
- `plugin_loader.py` → `.deepcode/plugin_loader.py`

### 参考资源
- 原始分析: `tools/claude_analysis/`
- 源码提取: `claude_source_main.js` (17MB)
- PE 提取: `tools/claude_dot_bun.bin` (167MB)

---

## 工具链总览

| 工具 | 脚本 | 目标 |
|:-----|:-----|:-----|
| Bun 分析 | `scripts/analyze_bun.py` | Bun .exe → V8 bytecode |
| Rust 逆向 | `rust_re_analyzer.py` | Rust binary → 伪代码 |
| PE 扫描 | `tools/scan_pe_file` (MCP) | PE → 字符串/API |
| FLIRT 签名 | `ghidra-mcp` MCP | 函数签名匹配 |
| V8 反汇编 | `ghidra-mcp` MCP | .jsc → 指令 |
| Angr 符号执行 | `ghidra-mcp` MCP | 路径探索 |

## 外部依赖

- Ghidra 12.1+ (`tools/ghidra_12.1.2_PUBLIC/`)
- v8asm (`tools/v8asm-main/`)
- Python 3.12+ with `angr`, `capstone`, `triton`
