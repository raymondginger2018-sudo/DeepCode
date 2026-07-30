# Go 二进制逆向难度分析 — DockerCli.exe vs llama.dll

> 目标: DockerCli.exe v4.82.0 (Docker Inc., USA)
> 编译器: Go 1.26.4
> 分析日期: 2026-07-26

## 一、数据对比

| 指标 | llama.dll (C++) | DockerCli.exe (Go) |
|------|----------------|-------------------|
| 函数数 | 5,386 | **14,340** |
| .text 段大小 | 2MB | **62MB** |
| 编译器标识 | clangwindows | **golang** |
| 可读函数名 | ✅ 导出 API 有名字 | ❌ 全 FUN_140xxxxx |
| 栈检查 | 无 | **每次函数调用都有** |
| 静态链接 | 部分 | **全部**（整个 Go runtime）|
| 调用约定 | 标准 x86-64 | **Go 自定义 ABI** |

## 二、Go 逆向的三大噩梦

### 噩梦 1: Go 自定义调用约定

```c
// C++ (llama.dll) — 标准 x86-64 调用约定
int add(int a, int b) {
    return a + b;  // EAX = ECX + EDX
}

// Go (DockerCli.exe) — Go 自定义 ABI
// 参数通过 RAX/RBX/RCX 传递
// 栈检查在所有函数入口
void FUN_140001320(int param_1, uint param_2, uint param_3) {
    do {
        // Go 栈溢出检查 —— 每个函数都有！
        while (stack_ptr <= stack_boundary) {
            runtime_morestack();  // 动态扩充栈
        }
        // ...实际逻辑...
    } while(true);  // 栈检查失败重试
}
```

每个 Go 函数都有这层 **栈检查 + 重试循环**，Ghidra 反编译出来全是 do-while(true)。

### 噩梦 2: 全静态链接

```
llama.dll:      依赖 msvcrt.dll, kernel32.dll  ← 动态链接，API 清晰
DockerCli.exe:  Go 1.26.4 runtime (233KB)
                + 所有标准库 (fmt, net/http, encoding/json...)
                + Docker CLI 全部代码
                + 全部第三方依赖
                = 全部静态链接成一个 15MB 单文件
```

你看到的 `FUN_140050460` 可能是 `fmt.Println` 也可能是 Docker 自己的函数——**无法区分标准库和业务代码**。

### 噩梦 3: 接口分发 (interface dispatch)

```c
// C++ 虚函数 — 有 vtable，可追踪
this->vtable[3](args);  // 清晰的虚表偏移

// Go interface — 通过 itab 动态查找
// 编译时不确定具体类型，全靠运行时反射
FUN_140050660();  // 可能是任何类型的任意方法
```

Go 的 `interface{}` 在底层通过 **itab（接口表）** 实现动态分发，Ghidra 几乎不可能还原出具体调用目标。

## 三、发现的 Go 特征

| 特征 | 出现次数 | 说明 |
|------|---------|------|
| `go1.26.4` | 1 | Go 编译器版本 |
| `runtime.*` 引用 | 2,442 次 | Go runtime 遍布代码 |
| `goroutine` | 有 | goroutine 调度器 |
| `main.main` | 有 | Go 程序入口 |
| `net/http` | 有 | HTTP 客户端/服务器 |
| `fmt.*` | 有 | 格式化输出 |
| `github.com/docker/*` | 有 | Docker 专有代码 |

## 四、逆向难度评级

```
难度        语言         代表项目
────────────────────────────────────────────
★★☆☆☆    Python       Claude Code (JS bundle)
★★★☆☆    C (纯净)     PuTTY
★★★★☆    C++          llama.dll (有符号 + SIMD)
★★★★★    C++ (strip)  llama-common.dll (巨量 C++ 符号)
★★★★★    Rust         (未测试)
★★★★★    Go           DockerCli.exe ⬅️ 当前
★★★★★★   Go + 混淆    Ollama (未下载)

Go 逆向比 C++ 难约 3-5 倍：
  - 函数数多 3 倍 (14,340 vs 5,386)
  - 代码量大 30 倍 (62MB vs 2MB .text)
  - 调用约定不标准 (Ghidra 反编译质量差)
  - 所有函数名丢失 (全 FUN_)
  - 静态链接 (无法区分第三方库)
```
