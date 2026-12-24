# ROUTER-MCP 分层策略 · 运营手册

> 本文档描述 router-mcp（`router_mcp_server.py`）的分层路由策略与各层运营操作。
> **local 层后端已于 2026-08-24 由 llama.cpp(8080) 切换为 Ollama(11434)**，本文档为 Ollama 版。

## 1. 分层总览

| 层 | 适用场景 | 主通道 | 兜底 | 成本 |
|---|---|---|---|---|
| 🧹 grunt 打杂 | 翻译 / 格式化 / 抽取 / 摘要 / 整理 | deepseek-v4-flash | 付费兜底 ¥2/¥8 | ¥2 |
| 🔧 code 代码活 | 代码审查 / PoC 起草 / 模式匹配 | deepseek-v4-flash | 付费兜底 ¥2/¥8 | ¥2 |
| ⚡ main 主力 | 复杂分析 / 多轮迭代 / 长文档 | siliconflow `deepseek-ai/DeepSeek-V4-Flash`（余额不足 30001 自动降级官方） | deepseek-v4-flash ¥2/¥8 | ¥2 |
| 🔴 deep 攻坚 | 利用链推演 / 深度推理 / 报告评审 | deepseek-v4-pro | 付费兜底 ¥9/¥27 | ¥9 |
| 🖥️ local 本地 | NDA / 敏感任务，**数据不出网** | Ollama `qwen2.5:3b`（本机 11434） | — | ¥0（本地） |

> 注：所有免费外部 API 模型已于 2026-08-21 移除（用户要求），grunt/code/deep 层不再有免费外部通道，直接走付费兜底。
> **价格口径**（2026-09-27 修正）：表中 ¥ = 官方**高峰**价（¥/百万 tokens，输入/输出），来源
> <https://api-docs.deepseek.com/zh-cn/quick_start/pricing>（2026-09-27 读取）；官方空闲时段 = 高峰 ×0.5。
> 旧表写的 ¥1/¥2、¥3/¥6 与官方页对不上，已按页面改正。第三方通道（scnet / 硅基流动）显示价为其自身口径，未纳入本次回源。

## 2. local 层 · Ollama 操作说明

### 2.1 依赖

- **Ollama 服务**常驻本机 `11434`（Windows 安装于 `C:\Users\raymo\AppData\Local\Programs\Ollama`，开机自启，无需手动启动）
- **模型**：`qwen2.5:3b`（约 1.9 GB，纯 CPU 推理）

### 2.2 模型管理命令

```powershell
ollama pull qwen2.5:3b   # 首次拉取
ollama ps                # 查看驻留状态：qwen2.5:3b 应显示 UNTIL=Forever
```

- 热态延迟实测 **~2.7 秒**；冷加载（模型被换出后重载 1.9 GB）约 **40 秒**，会卡掉工具层超时
- **务必保持模型常驻**（`ollama ps` 显示 Forever）。若被其他模型挤掉，先 `ollama run qwen2.5:3b` 预热再调用

### 2.3 配置（router_mcp_server.py）

```python
LOCAL_LLAMA_BASE = "http://127.0.0.1:11434/v1"   # Ollama OpenAI 兼容端点
api_key = "ollama"                                 # Ollama 要求非空字符串
model  = "qwen2.5:3b"
```

> ⚠️ **双副本**：`core\mcp_servers\`（源码）与 `.dsh\mcp-servers\router\`（部署进程实际加载）各有一份，**两处必须同步修改**。

### 2.4 重启生效

改完配置后 kill `router_mcp_server.py` 进程，DSH 的 MCP 客户端会**自动拉起新进程**（无需手动启动）：

```powershell
Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'router_mcp_server\.py' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
```

### 2.5 验证

1. `router_tier_status` → local 层显示 `Ollama Qwen2.5-3B · 本机11434常驻`
2. 实测：`router_tier_query(query, tier='local')` → 热态约 2.7s、成本 ¥0

### 2.6 故障排查

| 症状 | 原因 | 处理 |
|---|---|---|
| 工具调用超时（-32001） | 模型冷加载 ~40s | `ollama ps` 确认驻留；先 `ollama run qwen2.5:3b` 预热 |
| 404 / 连接失败 | Ollama 未启动 | 启动 Ollama（托盘图标 / 服务） |
| 驻留被挤掉 | 本机加载了其他大模型 | 重新预热 `qwen2.5:3b` |

### 2.7 开机自检脚本（推荐）

`core\mcp_servers\ollama-keepalive-check.ps1` —— 开机登录后自动**预热 qwen2.5:3b 进内存并验证驻留**（UNTIL=Forever），local 层永远热态，避免首调冷加载 ~40s 卡掉工具超时。

```powershell
# 手动自检一次（退出码 0=OK, 1=FAIL）
powershell -NoProfile -ExecutionPolicy Bypass -File F:\DEEPCODE\core\mcp_servers\ollama-keepalive-check.ps1

# 注册登录自启（HKCU Run 键，无需管理员，与 Ollama 自身自启方式一致）
powershell -NoProfile -ExecutionPolicy Bypass -File F:\DEEPCODE\core\mcp_servers\ollama-keepalive-check.ps1 -Install

# 移除自启
powershell -NoProfile -ExecutionPolicy Bypass -File F:\DEEPCODE\core\mcp_servers\ollama-keepalive-check.ps1 -Uninstall
```

- 自启项名：`OllamaQwen25Keepalive`（登录触发，Ollama 未运行时会自动拉起，再预热模型）
- 日志：`%LOCALAPPDATA%\OllamaKeepalive\keepalive-check.log`
- 实测：热态预热 ~1.6–2.5s

## 3. 其他层配置速览

- **Key 存放**：`router_mcp_server.py` 内 Provider 注册处（deepseek / zhipu / siliconflow），对应环境变量注入
- **main 层降级**：硅基流动余额不足（错误码 30001）时自动降级官方 deepseek-v4-flash
- **付费兜底**：主通道失败 → 兜底通道（¥2/¥8、¥9/¥27，官方高峰价），失败自动降级不中断

## 4. 变更记录

| 日期 | 变更 |
|---|---|
| 2026-08-21 | 移除所有免费外部 API 模型（用户要求），grunt/code/deep 直接走付费兜底 |
| 2026-08-24 | local 层后端切换：llama.cpp（127.0.0.1:8080，qwen3-8b，~2.7 tok/s）→ **Ollama（127.0.0.1:11434，qwen2.5:3b，热态 ~2.7s）**；8080 llama-server 手动启动脚本退役 |
| 2026-08-24 | 新增开机自检脚本 `ollama-keepalive-check.ps1`（HKCU Run 键自启，登录时预热 qwen2.5:3b 常驻） |
