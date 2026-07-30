# Go 逆向实战经验总结 — DockerCli.exe

> 实战目标: DockerCli.exe v4.82.0 (Go 1.26.4)
> 分析工具: Ghidra + Ghidra MCP
> 日期: 2026-07-26

## 一、Go vs C++ 逆向的关键差异

### 1. 代码组成
```
C++ (llama.dll):    5,386 函数, 2MB .text
                    大部分是业务代码,少量标准库

Go (DockerCli):    14,340 函数, 62MB .text
                    业务代码 < 5%, 剩下全是:
                    - Go runtime (GC/调度器/内存管理)
                    - 全部标准库 (fmt/net/http/crypto/...)
                    - 所有第三方依赖
```

### 2. Go 逆向的 5 大障碍

**① 全静态链接**
无法区分哪些函数是标准库、哪些是第三方依赖、哪些是业务代码。所有代码被编译成一个 15MB 的单文件。

**② Go 自定义 ABI**
参数不通过标准的 Windows x64 ABI（RCX/RDX/R8/R9）传递，而是通过 RAX/RBX/RCX 等。Ghidra 的调用约定分析不准确。

**③ 栈检查无处不在**
每个 Go 函数都有：
```c
while (&stack <= stack_boundary) {
    runtime_morestack();  // 动态扩栈
}
```
这导致 Ghidra 反编译出大量的 do-while(true) 循环。

**④ 符号全剥离**
14340 个函数名字全是 `FUN_140xxxxx`。Go 的符号表（.symtab）只有 512 字节，完全没用。

**⑤ 接口派发 (interface dispatch)**
Go 的 `interface{}` 通过 itab（接口表）在运行时动态分发调用目标。Ghidra 无法静态解析。

### 3. Go 代码布局（经验规律）

```
地址范围          内容
─────────────────────────────────────
140001000 - 14008xxxx  Go 运行时初始化 (rt0, schedinit)
14008xxxx - 1400xxxxx  内存管理 / GC / 调度器
1400xxxxx - 1403xxxxx  标准库 (fmt, net, http, crypto...)
1403xxxxx - 1405xxxxx  第三方依赖
1405xxxxx - 14062xxxx  业务代码 (Docker 逻辑) [可能]
```

但实际上业务代码和库代码**完全混杂**，无法通过地址范围区分。

## 二、成功定位的关键信息

### 通过字符串搜索确定的内容
- 编译器: Go **1.26.4**
- 完整包路径: `github.com/docker/pinata/common/cmd/docker-cli`
- 关键模块: `ipc`, `analytics`, `errordef`, `kubernetes`, `containers`
- IPC 通信: `\\.\pipe\` Windows 命名管道
- 功能: Docker Desktop 管理（Quit/Reset/Uninstall/SendUsage）

### 识别出的 Go 运行时特征
- CPUID 检测 ("GenuineIntel")
- 栈扩张机制 (runtime_morestack)
- goroutine 调度器
- 大整数数学库 (math/big)

## 三、Go 逆向工具建议

### 需要但缺少的
- **Go 符号恢复工具**: 比如 `go_parser` 或 `ghidra_go_parser` 插件
- **Go 字符串提取器**: Go 的字符串格式是 `(ptr, len)`，需要特殊解析
- **DWARF 调试信息**: 生产环境 Go 二进制通常 strip 了 DWARF

### 更有效的方法
1. 先用 strings 命令提取所有 Go 字符串
2. 用 Go 的 pclntab 恢复函数名（如果有）
3. 对比已知 Go 版本的标准库函数指纹
4. 通过交叉引用从已知字符串反推调用链

## 四、难度评级更新

```
难度        语言         代表项目
────────────────────────────────────────────
★★☆☆☆    Python       Claude Code (JS bundle)
★★★☆☆    C (纯净)     PuTTY
★★★★☆    C++          llama.dll (有符号)
★★★★★    C++ (strip)  llama-common.dll
★★★★★    Go (strip)   DockerCli.exe       ← 当前
★★★★★★   Go + AI      Ollama (待下载)
★★★★★★★  Rust + AI    待定
```

**结论**: 纯 Go 二进制的逆向难度是 C++ 的 3-5 倍
- 函数多 3 倍
- 代码量大 30 倍  
- 无函数名
- 自定 ABI + 栈检查 → Ghidra 反编译质量大幅下降
