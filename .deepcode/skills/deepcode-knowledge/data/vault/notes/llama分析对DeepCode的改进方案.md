# llama.cpp 逆向发现 → DeepCode 改进方案

> 基于 2026-07-26 对 llama.cpp b10107 的完整逆向分析
> 6个 DLL, 54,804 个函数, GGML 操作码调度引擎全面破译

---

## 改进一：二维调度矩阵 → Tool Registry 重构

**llama 的发现：** GGML 用 `OpCode × 数据类型` 二维矩阵调度，新增操作只需填入矩阵格，不改框架。

**DeepCode 现状：** 目前的 tool_executor 和 skill 调度存在大量 `if-else` 分支链。

**改进方案：**

```
当前:  if lang == "py": ... elif lang == "js": ...
改为:  kernels[Op::CheckSQL][Lang::Python] = python_sql_check
       kernels[Op::CheckSQL][Lang::JS]     = js_sql_check

注册新操作 = 在矩阵中填一格，一行代码
```

对 `tool_registry.py` 和 `mcp_manager.py` 的改动：将工具查找从线性搜索改为 `(ToolCategory × ToolVariant)` 双索引哈希表。

---

## 改进二：插件式后端 → MCP 服务器分层

**llama 的发现：** 12 个 ggml-cpu-*.dll 各针对一种 CPU 微架构，启动时检测硬件，加载最优的。核心代码不动，只换 SIMD 内核。

**DeepCode 现状：** MCP 服务器的启动方式是固定的，缺少"检测环境 → 加载最优后端"的适配层。

**改进方案：**

```
启动流程: 检测环境 (OS/CPU/可用工具) 
         → 选择最优 MCP 服务器配置
         → 加载对应的 skill 集
         → 注册函数指针表

例如: Windows + 有 Chrome → 加载 playwright MCP
      Windows + 无 Chrome → 加载 filesystem 基础版
      Linux + Docker       → 加载 sandbox MCP
```

对 `settings.json` 和 `mcp_manager.ts` 的改动：加入 capability 探测和动态加载链。

---

## 改进三：计算图并行 → parallel_executor 升级

**llama 的发现：** `ggml_graph_compute` 将计算图按依赖分割，线程池调度。单线程走快速路径，多线程走任务队列。

**DeepCode 现状：** `parallel_executor.py` 已经存在但只是简单的任务池，没有依赖图感知。

**改进方案：**

```
当前: tasks = [task1, task2, task3]  → 线程池乱序执行
改为: 构建任务依赖图
      task_A → task_B → task_D
            ↘ task_C ↗
      就绪任务入无锁队列，完成后通知下游
```

对 `parallel_executor.py` 的改动：引入 DAG 任务调度器和拓扑排序。

---

## 改进四：C++ ABI thunk → 跨语言绑定稳定化

**llama 的发现：** 大量 FUN_1800xxxxx thunk = `this->method()` 的底层展开。llama.cpp 用 C ABI 暴露 C++ 对象。

**DeepCode 现状：** 核心引擎需要绑定到 Python/JS/CLI 多种前端。

**改进方案：**

```
设计统一的 C ABI 句柄:
  dc_context* ctx = dc_init(config)
  dc_result* res = dc_run(ctx, "check_sql", file_path)
  dc_free(ctx)

内部 thunk 层: ((VTable*)ctx->vtable)->run(ctx, task)
```

保证 ABI 稳定，前端绑定时不需要知道 C++ 对象布局。

---

## 改进五：API 生命周期分阶段 → 增量分析 + LSP 支持

**llama 的发现：** llama.dll 的 API 有清晰的生命周期：`init → load → new_context → encode/decode → free`，每个阶段有严格的前置条件。

**DeepCode 现状：** 当前 DeepCode 的执行是一次性的——启动 → 分析 → 退出。无法在 IDE 场景中保持上下文做增量分析。

**改进方案：**

```
deepcode_init()               → 加载配置/规则
deepcode_load_project()       → 解析项目结构/依赖图
deepcode_create_context()     → 分配 AST 缓存/符号表
deepcode_run_check()          → 可多次调用，不同规则集
deepcode_free_context()
deepcode_free_project()
deepcode_cleanup()

CLI 子命令:
  deepcode session init
  deepcode session load ./myproject  
  deepcode check --rule=all     (可重复)
  deepcode session close
```

**关键收益：** 支持守护进程模式（`deepcode daemon`），在 IDE 中实现增量分析——第一次全量，后续只分析变化的文件。

---

## 实施路线图

```
Phase 1 (立即):   生命周期分阶段 → deepcode session 子命令
Phase 2 (近期):   Tool Registry 二维矩阵重构
Phase 3 (中期):   parallel_executor DAG 升级
Phase 4 (远期):   插件式 MCP 后端 + C ABI thunk
```
