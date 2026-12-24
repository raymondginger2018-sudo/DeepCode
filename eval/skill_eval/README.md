# 技能两阶段评测（gdpval 式 cold → warm）

对标 OpenSpace `benchmarks/gdpval`：同一批任务先 **cold**（不带技能）跑基线，
再 **warm**（带技能）跑一遍，度量**技能驱动的 token 节省率 + 完成率**，量化
技能 ROI（规格来源：`docs/hkuds-study/05-agent-ecosystem-scan.md` §4.2 / §7
"[P2] 两阶段技能评测"）。

## 用法

```bash
# dry-run（--no-llm）：不调用任何模型，验证评测流水线
python -m eval.skill_eval.gdpval_runner \
  --skill my-skill --tasks F:\DS-HARNESS\hkuds-ci\tasks\smoke.json --no-llm

# 真实评测（需要 deepcode_config.json 已配置模型）
python -m eval.skill_eval.gdpval_runner \
  --skill my-skill --tasks tasks.json --model deepseek-chat --out ./report
```

参数：

| 参数 | 说明 |
| --- | --- |
| `--skill` | 技能名或 SKILL.md 路径；查找顺序：显式路径 → `~/.agents/skills/<name>/SKILL.md` → `~/.deepcode/skills/<name>/SKILL.md` → `~/.claude/skills/<name>/SKILL.md` → `core/skills/builtin/<name>/SKILL.md` |
| `--tasks` | 任务集 JSON（smoke.json 风格，`{"tasks": [...]}`） |
| `--model` | provider 模型名（默认取配置） |
| `--no-llm` | dry-run：用确定性伪执行器（FakeRunner）验证流程，不调用模型 |
| `--out` | 输出目录（写 `report.md` + `results.json`） |

## 任务集格式

```json
{
  "tasks": [
    {
      "id": "sort-numbers",
      "prompt": "把数字升序排列：3,1,2",   // LLM 任务（二选一）
      "cmd": "python --version",            // exec 任务（二选一，smoke.json 风格）
      "expect": "Python",                   // 期望子串；空串 = 只要求有输出
      "timeout": 20,
      "note": "备注"
    }
  ]
}
```

- `prompt` 任务走 LLM：cold 不注入技能、warm 把技能文本注入 system 消息；
- `cmd` 任务走本机子进程（贡献完成率、不贡献 token，cold/warm 结果一致）。

## 指标

- **完成率**：cold / warm 各自通过 expect 检查的任务占比；
- **token 节省率**：`1 - warm总token / cold总token`（只统计两阶段都完成的 LLM
  任务，cold token > 0 才计入）；逐任务节省率见报告表格。

## 实现

- `gdpval_runner.py` — 任务加载、cold→warm 编排、指标、Markdown 报告、CLI；
- `__init__.py` — 包导出。

评测执行器可插拔：`FakeRunner`（`--no-llm` 确定性 dry-run）与
`ProviderTaskRunner`（桥接 `core.config.make_llm_provider` → `LLMProvider.chat`）。

---

# E10 探索项评估（本目录随附）

规格：`docs/hkuds-study/05-agent-ecosystem-scan.md` §7 探索项（P3）。以下每项
给出**实现或明确不做的理由**；已实现的均为 additive（新增文件/导出，不改现有行为）。

## E10-1 动态工具源码注册（AutoAgent）—— ✅ 实现

**产物**：`F:\DEEPCODE\core\plugins\source_tool_registry.py`（additive）

**实现内容**：对标 AutoAgent `autoagent/registry.py:48-120`：
- `capture_function()`：`inspect.getsource` + `inspect.signature` + docstring +
  return_type + file_path → `FunctionInfo`（源码捕获，可序列化）；
- `signature_to_json_schema()`：签名注解 → JSON Schema（参数类型/必填/默认值）；
- `SourceToolRegistry`：进程内注册表；`materialize(name)` 把 `FunctionInfo`
  物化为 DEEPCODE 原生 `Tool`（惰性导入 `core.agent_runtime.tools.base`，
  同步函数走 `asyncio.to_thread`、协程直接 await），可注册进 `ToolRegistry`。

**理由**：DEEPCODE `core/plugins/` 现有插件装载是"预置加载"（registry/resolver），
没有"运行时捕获源码注册"路径；这是 AutoAgent 自开发能力（LLM 生成工具→注册→
执行）的关键机制，值得以独立模块先落地机制，为未来"自造工具"留接口。
**安全边界**：LLM 生成的代码 = 任意代码执行，真实启用必须在 `materialize`/
注册前经过 `core/harness/sandbox` 沙箱校验 + 审批流；本模块不绕过任何策略，
仅提供机制（docstring 已注明）。当前不接入 agent 运行时（无调用方），
避免引入未受控执行面。

## E10-2 非函数调用模型降级（AutoAgent）—— ✅ 实现

**产物**：`F:\DEEPCODE\core\providers\fn_call_compat.py` + `core/providers/__init__.py` 导出（additive）

**实现内容**：对标 AutoAgent `constant.py:61-85` + `fn_call_converter.py`：
- `resolve_fn_call_policy(model, spec, enabled)`：纯函数判定，开关优先级
  显式参数 > 环境变量 `DEEPCODE_FN_CALL_COMPAT`（on/off/auto）> 模型名降级名单
  （`deepseek-reasoner`、o1/o3/o4 等）；
- `to_non_function_call_messages()`：tool_calls/tool 结果回合 → 纯文本消息互转；
- `build_fallback_system_reminder()`：降级时把工具清单以纯文本提醒注入消息。

**理由**：DEEPCODE 已有 `model_compat.py` 处理温度/token 字段/思考体等 wire
行为，但**没有**"非函数调用模型"的函数调用降级路径；deepseek-reasoner 类模型
在工具场景会失效，补齐该开关可拓宽模型面。为保持 additive，本模块独立成文件，
`ProviderSpec`（frozen dataclass）未改动，开关经环境变量/显式参数注入；
未来可把开关声明为 provider 级配置字段。

## E10-3 swarm 预设（ClawTeam / Vibe-Trading）—— ✅ 实现

**产物**：`F:\DEEPCODE\core\team\presets.py` + `core/team/__init__.py` 导出（additive）

**实现内容**：对标 ClawTeam `templates/*.toml`（团队=数据）与 Vibe-Trading
`swarm/presets.py`：`SwarmPreset` 数据类 + 4 个命名预设（software-dev /
research / review / bug-hunt），含 worker 数量、角色提示词、隔离开关
（复用 `WorktreeManager`）、结果收集模式（merge/summary/all）。

**理由**：DEEPCODE 确定性 team 管线已退役（`core/team/__init__.py` 明说），
但委派场景（`spawn_agent`）缺"团队预设"数据层。以纯数据 additive 提供预设，
供未来 spawn 编排 / DSH workflow 引用；不实现编排器（方向相反：保持内部委派），
避免复活已退役管线。

## E10-4 审计台账（Vibe-Trading hash 链）—— ❌ 明确不做

**结论**：DEEPCODE 侧**不重复实现**。

**理由**：
1. **已有等价物**：跨项目同步台账已在 `F:\DS-HARNESS\hkuds-ci\sync_ledger.md`
   实现并持续维护（每次 DSH 改进落地的迁移评估/登记都在那里），DEEPCODE 侧
   再建一份会造成"双台账双真相"；
2. **域特化过强**：Vibe-Trading 的 hash 链台账（prompt/skills/工具注册表/包
   版本 hash manifest + fsync 追加链）是金融治理强约束产物（规格 §5.3 标注
   "金融域特有，仅借鉴模式（P3）"）；
3. **DEEPCODE 已有遥测**：`core/observability/`（llmops/trace/bus）记录 LLM
   调用与事件；`core/harness/`（approval/policy）覆盖审批与策略审计。若未来
   需要"可验证决策历史"，应在 `core/observability/` 内以追加式 hash 链扩展，
   且必须与 sync_ledger 职责划分清楚——本次评估结论：不建，登记台账即可。

## E10-5 WS 多路复用（nanobot WebUI 协议）—— ❌ 明确不做

**结论**：DEEPCODE app_server **当前无 WS 支持**，本探索项不实现。

**理由**（基于本地源码）：
1. **app_server 是 stdio JSON-RPC 单客户端协议**：`app_server/server.py` 的
   `AppServer.serve(source, sink)` 从 stdin 读 JSON-RPC 行、往 stdout 写响应，
   全仓库无 HTTP/WS 服务器代码（grep `websocket/http.server/aiohttp/uvicorn`
   仅命中注释与 MCP SSE 客户端引用）；
2. **引入 WS 需要整体架构升级**：WS 多路复用（单 WS 承载多会话，nanobot
   `gateway/` + `webui/`）需要一个 HTTP + 异步服务器宿主 + 会话路由层，
   属于桌面/Web 网关范畴的独立工程，不是 app_server 的增量；
3. **已有替代**：DEEPCODE 走 `desktop`（Tauri）与 DSH web（自身传输层），
   当前没有"单 WS 多会话"的需求方。

**留口**：E2 的 `app_server/openai_compat.py` 已把 OpenAI 兼容处理器做成
独立模块并提供 `register_openai_compat` 挂载点——未来若引入 HTTP 网关，
WS 多路复用与 `/v1/*` 路由可同宿主一并落地（README 与 docstring 已注明 TODO）。

---

# 验证记录（本批交付）

| 项 | 命令/脚本 | 结果 |
| --- | --- | --- |
| py_compile（全部新文件） | venv313 `python -m py_compile` | ✅ 通过 |
| E5 dry-run | `python -m eval.skill_eval.gdpval_runner --no-llm` | ✅ 流程不报错、报告生成 |
| E2 纯函数单测 | `F:\DS-HARNESS\hkuds-ci\_verify_sa5.py` | ✅ import + 解析/构造断言通过 |
