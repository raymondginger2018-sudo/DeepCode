---
name: deepcode-go-abi
description: Go ABI 分析器 — 通过 Ghidra MCP 工具链分析 Go 二进制文件的调用约定
version: 1.0.0
author: DeepCode
date: 2026-07-26
tags: [go, abi, reverse-engineering, ghidra, binary-analysis]
---

# DeepCode Go ABI Analyzer

通过组合现有 Ghidra MCP 工具 + `go_abi_analyzer.py` 库，分析 Go 二进制的自定义 ABI。

## 用法

在对话中直接使用以下 MCP 工具链：

### 单函数分析

```
步骤 1: decompile_function → 获取反编译代码
步骤 2: get_function_xrefs → 获取交叉引用数
步骤 3: get_function_callees → 获取被调用函数列表
步骤 4: analyze_go_abi(代码, 函数名, 被调用者, 引用数) → ABI 分析报告
```

### 示例

```
User: 分析 0x140001080 的 Go ABI

1. mcp__ghidra-mcp__decompile_function(address="140001080", program="DockerCli.exe")
2. mcp__ghidra-mcp__get_function_xrefs(address="140001080", program="DockerCli.exe")
3. mcp__ghidra-mcp__get_function_callees(address="140001080", program="DockerCli.exe")
4. analyze_go_abi(result) → "Go ABIInternal / Go user code / 置信度 62%"
```

## Go ABI 判断标准

| 特征 | 检测方式 | 权重 |
|------|---------|------|
| 栈检查 `while(&stack<=*(boundary))` | 反编译代码正则 | +3 |
| do-while(true) 循环 | 反编译代码正则 | +1 |
| Go 寄存器 `unaff_R14/extraout_RAX` | 反编译代码正则 | +1.5 |
| Go 运行时引用 `runtime.xxx` | 被调用者函数名 | +2 |
| 标准库引用 `fmt/net/http` | 被调用者函数名 | +0.5 |
| FUN_ 前缀 | 函数名 | +0.5 |
| C ABI 特征 `msvcrt/__stdcall` | 反模式 | -2 |

## 相关文件

```python
# 核心分析库
/.agents/skills/ghidra-ai-analyzer/scripts/go_abi_analyzer.py
  ├── analyze_go_abi(code, name, callees, xrefs) → dict
  ├── format_go_abi_report(result, code) → str
  └── test_with_sample()  # 离线测试
```
