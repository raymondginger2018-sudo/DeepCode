# GGML 计算引擎深度分析 — 操作码调度与 SIMD 内核

> 目标: ggml-cpu-haswell.dll (b10107, 2026-07-24)
> 架构: x86-64, AVX2 优化 (Haswell 微架构)
> 分析日期: 2026-07-26

## 一、概述

ggml-cpu-haswell.dll 是 GGML 张量计算库的 x86-64 AVX2 特化版本。总共 576 个函数，其中核心计算引擎是一个巨大的调度函数 `FUN_180007130`（约 2000+ 行反编译代码），通过 switch-case 分发所有张量操作。

系统包含 12 个 CPU 架构特化版本：
```
ggml-cpu-haswell.dll     (AVX2 / FMA)
ggml-cpu-alderlake.dll   (Intel 大小核)
ggml-cpu-zen4.dll        (AMD Zen4)
ggml-cpu-icelake.dll     (AVX512)
ggml-cpu-skylakex.dll    (AVX512)
...etc
```

---

## 二、GGML 操作码表（已破译）

核心调度函数 `FUN_180007130` 包含完整的 GGML 操作码分发。关键 mapping：

| OpCode | 功能 | 处理函数 | 备注 |
|--------|------|---------|------|
| 0x01 | MUL_MAT (矩阵乘法) | `FUN_180078f90` | **最核心操作** |
| 0x02 | ADD (逐元素加) | `FUN_1800841a0` | |
| 0x03 | MUL (逐元素乘) | `FUN_180084930` | |
| 0x04 | SILU / 激活函数 | `FUN_1800850b0` | |
| 0x05 | SOFT_MAX | `FUN_1800871c0` | Attention 核心 |
| 0x06 | RMS_NORM | `FUN_180055f50` | 归一化层 |
| 0x07 | ROPE (旋转位置编码) | `FUN_1800593e0` | 位置编码 |
| 0x08 | (Residual) Add | `FUN_18005c870` | |
| 0x09-0x1f | 各种逐元素/归约操作 | 分散函数 | |
| 0x20+ | 高级操作 | 更多函数 | 量化相关 |
| 0x4b | 条件分支操作 | 内联处理 | 特殊处理 |
| 0x65(101) | 错误/终止 | `ggml_abort` | 边界检查 |

---

## 三、数据类型处理矩阵

每个操作还根据输入数据类型（fp32/fp16/bf16/i32/i16 等）分不同的处理路径：

```c
switch(input_type) {
    case 0:  // fp32 → fp32
    case 1:  // fp32 → fp16
    case 0x1a: // fp32 → bf16
    case 0x1e: // fp16 → fp32
    // ...更多类型组合
}
```

类型转换路径已确认：
- `ggml_cpu_fp32_to_fp16()` — 单精度转半精度
- `ggml_cpu_fp32_to_bf16()` — 单精度转 BF16
- `ggml_cpu_fp32_to_i32()` — 浮点转整数
- `ggml_cpu_fp16_to_fp32()` — 半精度转单精度
- `ggml_cpu_bf16_to_fp32()` — BF16 转单精度

---

## 四、使用的 AVX2 指令集（已识别）

反编译代码中识别的 AVX2 指令函数：

| 函数名 | 对应指令 | 用途 |
|--------|---------|------|
| `vandps_avx` | VANDPS | 位掩码操作 |
| `vpaddd_avx2` | VPADDD | 整数加法 |
| `vpsrld_avx2` | VPSRLD | 逻辑右移 |
| `vpslld_avx2` | VPSLLD | 逻辑左移 |
| `vpcmpeqd_avx2` | VPCMPEQD | 比较相等 |
| `vblendvps_avx` | VBLENDVPS | 条件选择 |
| `vpackusdw_avx` | VPACKUSDW | 打包/饱和 |
| `vpackssdw_avx` | VPACKSSDW | 打包/符号饱和 |
| `vorps_avx` | VORPS | 按位或 |
| `vpor_avx` | VPOR | 按位或 (整数) |
| `vpmaxud_avx2` | VPMAXUD | 最大值 |
| `vpminud_avx2` | VPMINUD | 最小值 |
| `vpand_avx2` | VPAND | 按位与 |
| `vcvtdq2ps_avx` | VCVTDQ2PS | 整数转浮点 |
| `vpmovzxwd_avx2` | VPMOVZXWD | 零扩展字→双字 |
| `vpermq_avx2` | VPERMQ | 置换（用于矩阵转置） |
| `vpblendvb_avx` | VPBLENDVB | 条件选择 (字节) |
| `vorps_avx` | VORPS | 按位或 |
| `vpslld_avx2` | VPSLLD | 32位整数左移 |

---

## 五、计算图执行流程（完整）

```
用户调用 ggml_graph_compute(graph, params)
  │
  ├─ ggml_cpu_init()   ← CPU 指令集检测
  │
  ├─ 线程池创建/获取
  │   └─ ggml_threadpool_new() / ggml_threadpool_params_default()
  │
  ├─ 调度策略
  │   ├─ 单线程 (n_threads == 1)
  │   │   └─ FUN_180007130() → 直接执行所有 op
  │   │       └─ for each op in graph:
  │   │           └─ switch(op_type) → dispatch to kernel
  │   │
  │   └─ 多线程 (n_threads > 1)
  │       └─ 创建线程池 → FUN_180006b00() worker
  │           └─ 每个 worker 执行子图分区
  │
  └─ 返回执行状态码
```

---

## 六、与 DeepCode 的关联

这些发现可以直接用于改进 DeepCode：

1. **量化内核理解** — DeepCode 的代码补全可以考虑量化张量的特殊内存布局
2. **SIMD 优化模式** — GGML 使用的 AVX2 模式是 AI 推理的通用优化模板
3. **C++ ABI 模式** — 大量 FUN_1800xxxxx 的 thunk 函数展示了 C++ 虚函数在底层的真实布局
4. **图调度策略** — 多线程计算图分割策略可复用于 DeepCode 的并行执行引擎
