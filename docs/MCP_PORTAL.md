# MCP Portal（就绪位设计）

- **日期**: 2026-09-13
- **来源**: CS146S Week 9「MCP portals / LLM gateways / 成本治理」
  （themodernsoftware.dev；见 `.deepcode/skills/paper-radar/2026-09-13-cs146s-study.md`）
- **落地对象**: 本仓库（DEEPCODE）
- **性质**: **就绪位（readiness slot）** —— 本文件只登记设计与缺口，
  **默认关，本次不改运行时、不改 `mcp_servers_canonical.json`、不开任何网络入口**。

---

## 1. 概念

MCP portal = 团队/组织级的 MCP 消费面，回答四个问题：

1. **有哪些** server 可订阅？（目录 / 发现）
2. **谁在哪个项目** 能用哪个 server？（逐项目 allowlist）
3. **凭据** 谁提供、怎么轮换？（鉴权 / 密钥边界）
4. **真的在用吗**、成功率/超时如何？（观测）

对照 DeepCode 现状：第 1 条已有一半（一个 JSON），第 2–4 条**全缺**。

## 2. 现状盘点（已有的，别再新建）

| 能力 | 实现 | 状态 |
|---|---|---|
| 唯一真相源 | `mcp_servers_canonical.json`（18 个 server，仅允许 `${ENV_VAR}` 占位符） | ✅ 已有 |
| 派生配置 | `scripts/sync_mcp_config.py` → 根 `settings.json` + `.mcp.json`（均 gitignore） | ✅ 已有 |
| LLM 网关（模型侧） | `deepcode_security/mcp_servers/router_mcp_server.py` —— 成本归属 + 安全加固共同落点 | ✅ 已有 |
| 自研 server 清单 | `core/mcp_servers/`（router / cascade / gateway / verifier / token_saver / cerebellum-bridge…） | ✅ 已有 |
| 版本钉定**可见性** | `scripts/skill_audit.py` 闸门 3（report-only） | ⚠️ 报得出，但 **0/18 已钉** |
| 一致性检查 | `python scripts/sync_mcp_config.py --check` | ✅ 已有 |

## 3. 缺口（按严重度）

1. **`sync` 是全量覆盖，会静默删掉手工加的 server**
   `scripts/sync_mcp_config.py:82` 是 `config["mcpServers"] = mcp_servers`，**不 merge**。
   实证（2026-09-13）：根 `settings.json`(18) 与 `.deepcode/settings.json`(10) 近乎不相交，
   直接跑 sync 会**删 8 个**（含 `deepcode-cerebellum`）、加 16 个。
   ⇒ 门户若无"diff 预览 + 显式确认"，第一件事就是制造事故。
2. **无逐项目 allowlist**：谁能用 `ghidra-mcp` / `winapp` / `tushareMcp` 目前靠人管。
3. **无凭据边界**：canonical 只写 `${ENV_VAR}`，但"谁提供、多久轮换、缺失时怎么降级"无约定。
4. **无发现面**：18 个 server 只存在于 JSON 里，没有可读目录（人肉读 JSON）。
5. **无观测**：没有任何"这个 server 被调用过几次 / 失败率"的聚合面（模型侧有成本统计，
   MCP 侧没有对应物）。
6. **0/18 版本钉定**：`@latest` 类漂移（如 `@playwright/mcp@latest`）无提醒。

## 4. 就绪位设计（若落地，分三阶段）

- **P1 只读门户（report-only，最安全）**
  生成 `catalog.md` / `manifest.json`：18 个 server 的用途、启动方式、凭据变量、
  钉定状态；并在 sync 前输出**覆盖 diff 预览**。
- **P2 一致性门控**
  sync 由"覆盖"改为"校验 + 显式 `--force`"；逐项目 allowlist 落到配置；
  版本钉定由 report-only 升级为可选阻断。
- **P3 鉴权与观测**
  凭据分发边界 + 调用/失败率聚合（复用 `core/observability/` 的日志与哈希链）。

## 5. 明确不做（本次）

- 不改 `mcp_servers_canonical.json`；不改 `sync_mcp_config.py` 行为。
- 不新增常驻服务 / 端口 / 网络入口；不引入新的第三方依赖。
- 不动 `router_mcp_server.py`（LLM 网关只管模型侧，与 MCP 目录面是两件事）。

## 6. 验收（落地时才用）

- `python scripts/sync_mcp_config.py --check` → `[OK] All configs consistent`
- `python scripts/skill_audit.py` → 输出 18 个 server 的钉定状态（当前 0/18 已钉）
- 手工加的 server 不再被静默覆盖：sync 打印 diff 并需显式确认

## 7. 交叉引用

- `docs/ROUTER_SUPPLY_CHAIN_HARDENING.md` —— 供应链威胁模型与已落地加固
- `docs/MCP_RESULT_REACH_GAP.md` —— 请求级 MCP 授权看不到后端解析的关联对象（OverReach）
- `.deepcode/skills/model-orchestration/SKILL.md` §LLM 网关层 —— 成本/安全治理共同落点
- `.deepcode/skills/harness-audit/SKILL.md` —— 「仓库就绪度」维度（第三方视角评估本仓库）
- `mcp_servers_canonical.json` —— 唯一真相源
