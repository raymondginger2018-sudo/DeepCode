# llama.cpp 逆向分析报告

> 目标版本: b10107 (2026-07-24)
> 编译工具链: clang (Windows)
> 分析日期: 2026-07-26

## 一、整体架构

llama.cpp 分为 5 个核心模块，构成从底层数学运算到上层 API 的完整推理栈：

```
┌──────────────────────────────────────────────┐
│              llama-cli-impl.dll              │
│               8,781 个函数                     │
│    CLI 界面 / Prompt 处理 / 交互逻辑           │
├──────────────────────────────────────────────┤
│              llama-server-impl.dll            │
│              19,072 个函数                     │
│    HTTP API 服务器 / 并发调度 / 流式输出        │
├──────────────────────────────────────────────┤
│                llama-common.dll               │
│               19,819 个函数 ← 最大模块          │
│   GGUF 解析 / Sampler / 分词 / KV Cache       │
├──────────────────────────────────────────────┤
│                  llama.dll                    │
│                5,386 个函数                    │
│   核心推理引擎 / Transformer / 注意力          │
├──────────────────────────────────────────────┤
│          ggml-cpu-haswell.dll                │
│             576 个函数 ← 最小但最精悍           │
│   AVX2 矩阵乘法 / 量化内核 / 张量运算           │
├──────────────────────────────────────────────┤
│              ggml-base.dll                   │
│             1,171 个函数                       │
│   GGML 基础库 / 张量元数据 / 内存管理           │
└──────────────────────────────────────────────┘
```

**总计: ~54,804 个函数**

---

## 二、llama.dll — 核心推理引擎 API

### 生命周期

```
llama_backend_init()          ← 引擎点火
  └─ ggml_time_init()
  └─ ggml_init()
  └─ ggml_backend_load_all()

llama_load_model_from_file()  ← 加载 GGUF 模型
  └─ llama_model_init_from_user()
  └─ llama_model_load_from_file()

llama_new_context_with_model() ← 创建推理上下文
  └─ llama_init_from_model()
  └─ 分配 KV Cache

llama_encode()                ← Prompt 编码
  └─ FUN_180029260()
     └─ 构建计算图 → ggml_graph_compute()

llama_decode()                ← Token 解码
  └─ FUN_18002a0a0()
     └─ 构建计算图 → ggml_graph_compute()
     └─ KV Cache 更新

llama_get_logits_ith()        ← 获取输出概率
llama_set_sampler()           ← 设置采样策略
llama_get_sampled_token_ith() ← 采样得到下一个 token

llama_free()                  ← 释放资源
llama_backend_free()
```

### 关键 API 分类

| 分类 | 函数 | 数量 |
|------|------|------|
| 初始化/资源 | `llama_backend_*`, `llama_numa_init` | 5 |
| 模型加载 | `llama_load_model_from_file`, `llama_model_*` | 10+ |
| 推理核心 | `llama_encode`, `llama_decode` | 2 |
| 上下文 | `llama_new_context_with_model`, `llama_init_from_model`, `llama_free` | 5+ |
| 采样 | `llama_set_sampler`, `llama_get_sampled_*` | 10+ |
| Logits | `llama_get_logits`, `llama_get_logits_ith` | 3 |
| Embedding | `llama_get_embeddings`, `llama_set_embeddings` | 8+ |
| KV Cache | `llama_memory_clear`, `llama_memory_seq_*` | 10+ |
| LoRA 适配 | `llama_adapter_lora_init`, `llama_set_adapters_lora` | 8+ |
| 状态序列化 | `llama_state_*`, `llama_copy_state_data` | 15+ |
| 线程控制 | `llama_set_n_threads`, `llama_attach_threadpool` | 6+ |
| 系统信息 | `llama_print_system_info`, `llama_supports_*` | 10+ |
| Chat 模板 | `llama_chat_apply_template`, `llama_chat_builtin_templates` | 2 |

---

## 三、ggml-cpu-haswell.dll — SIMD 计算引擎

### 导出 API

```c
// 后端初始化
ggml_backend_cpu_init()      // CPU 后端注册
ggml_backend_cpu_reg()

// 计算图执行
ggml_graph_plan()            // 计算图规划（任务拆分）
ggml_graph_compute()         // 计算图执行（线程池调度）
ggml_graph_compute_with_ctx()

// 线程池
ggml_threadpool_new()        // 创建线程池
ggml_threadpool_free()
ggml_threadpool_pause()      // 暂停/恢复
ggml_threadpool_resume()

// CPU 能力检测
ggml_cpu_has_avx()           // AVX 检测
ggml_cpu_has_avx2()          // AVX2 检测
ggml_cpu_has_avx512()        // AVX-512 检测
ggml_cpu_has_neon()          // ARM NEON 检测
ggml_cpu_has_fma()           // FMA 检测
ggml_cpu_has_sve()           // ARM SVE 检测
ggml_cpu_has_amx_int8()      // Intel AMX 检测

// 数据类型转换
ggml_cpu_fp32_to_fp16()      // 单精度→半精度
ggml_cpu_fp32_to_bf16()      // 单精度→BF16
ggml_cpu_fp16_to_fp32()      // 半精度→单精度
ggml_cpu_bf16_to_fp32()      // BF16→单精度
ggml_cpu_fp32_to_i32()       // 浮点→整数

// 张量操作
ggml_new_i32()               // 创建标量张量
ggml_new_f32()
ggml_set_i32()               // 设置张量值
ggml_set_f32()
ggml_get_i32_1d()            // 获取张量值
ggml_get_i32_nd()
ggml_get_f32_1d()
ggml_get_f32_nd()
```

### 计算图执行流程

```
ggml_graph_compute()
  │
  ├─ ggml_cpu_init()
  │
  ├─ 创建/附加线程池
  │   ├─ 单线程 → 直接执行 ggml_cpu_compute_forward()
  │   └─ 多线程 → 线程池调度 ggml_worker()
  │       └─ 每个 worker 执行子图任务
  │
  └─ 返回执行状态
```

> 该 DLL 有 12 个 CPU 架构特化版本
> (haswell/alderlake/cannonlake/icelake/zen4 等)
> 每个都针对特定 CPU 微架构的 SIMD 指令集优化

---

## 四、内部函数模式

llama.dll 中大量 FUN_1800xxxxx 函数是 C++ 方法在底层的展开：

```c
// 模式: 简单转发 (thunk)
void FUN_180001150(void* this) {
    FUN_1800047b0(this + 0x58);  // this->method()
}

// 模式: 虚表调用
void FUN_180XXXXXX(void* this) {
    (*(code**)(*(longlong*)this + offset))(this, args);
    // this->vtable[index](args)
}
```

这说明 llama.cpp 虽然是 C 风格 API，但内部使用了大量 C++ 虚函数。

---

## 五、llama-common.dll — 通用功能层

这是最大的模块 (19,819 函数)，覆盖：

| 子系统 | 类/函数 |
|--------|---------|
| 参数解析 | `common_arg`, `common_params`, `common_params_parse` |
| 模型管理 | `common_models_handler_*` |
| 采样 | Sampler 链实现 |
| 分词 | Tokenizer 封装 |
| 工具函数 | 字符串/文件/环境变量处理 |
| C++ 标准库 | `std::string`, `std::vector` 等模板实例化 |

---

## 六、完整推理流水线

```
用户输入 "Hello"
  │
  ├─ llama_tokenize()                    ← 分词
  ├─ llama_encode()                      ← Prompt 编码
  │   └─ 构建计算图 (Transformer 层)
  │       └─ ggml_graph_compute()
  │           └─ ggml_cpu_compute_forward()
  │               ├─ ggml_compute_forward_rope()     ← RoPE 位置编码
  │               ├─ ggml_compute_forward_mul_mat()  ← 矩阵乘法 (Q*K)
  │               ├─ ggml_compute_forward_soft_max() ← Softmax
  │               ├─ ggml_compute_forward_mul_mat()  ← 矩阵乘法 (A*V)
  │               └─ ggml_compute_forward_add()      ← 残差连接
  │
  ├─ llama_get_logits_ith()              ← 获取 logits
  ├─ llama_set_sampler()                  ← 采样
  │   ├─ top_k / top_p / temperature
  │   └─ min_p / penalty / mirostat
  ├─ llama_get_sampled_token_ith()        ← 选择 token
  │
  ├─ llama_decode()                      ← 解码
  │   └─ 重复上述过程 (只计算最后一个 token)
  │   └─ KV Cache 增量更新
  │
  └─ 输出 token "World"
```

---

## 七、总结

| 模块 | 函数数 | 逆向难度 | 核心价值 |
|------|--------|---------|---------|
| ggml-cpu-haswell.dll | 576 | ⭐⭐⭐⭐⭐ | 手写 AVX2 汇编，AI 底层数学 |
| llama.dll | 5,386 | ⭐⭐⭐⭐ | Transformer 推理核心 |
| ggml-base.dll | 1,171 | ⭐⭐⭐ | GGML 张量框架 |
| llama-common.dll | 19,819 | ⭐⭐⭐ | 通用工具集 |
| llama-server-impl.dll | 19,072 | ⭐⭐⭐⭐ | HTTP 服务器 + 并发调度 |
| llama-cli-impl.dll | 8,781 | ⭐⭐⭐ | CLI 界面 |
