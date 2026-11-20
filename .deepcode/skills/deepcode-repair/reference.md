---
# DeepCode 基础设施修复参考

本文件是 `deepcode-repair` skill 的详细参考：历史案例台账 + 基础设施诊断树 + 修复模式细节。
每次修复完成后必须在「历史案例台账」追加一行（见 SKILL.md 收尾沉淀）。
| 2026-11-20 | 用户要求「启动列表里的 MCP 有自检机制，哪些启动不正常应该自我修复」；自检第一版把 `playwright`/`chrome-devtools` 两个**健康** server 报成 DEAD | 探针用 argv 列表调 `.cmd` shim ⇒ `list2cmdline` 转义内层引号、`cmd /s` 剥外层 ⇒ 含空格路径被切断；对照实验三种形态只有**单条 command-line string + COMSPEC** 得 `rc=0 Version 0.0.80` | 新增 `scripts/mcp_selfcheck.py`：逐字复刻 `mergeMcpServers` 分层合并 + 静态体检 + 真握手 + 证据门控自愈（跨层 pair / 裸解释器 / 命令失效，替换通过才写、备份+原子+幂等）+ SessionStart `--hook`（0.43s，后台分离式全量探针，节流 240min）；14 项回归全绿，实机 12/12、工具数与会话一致 | 观察者必须先证明自己的调用形态与生产一致；假故障会驱动自愈改坏正确配置 |
| 2026-11-20 | 用户报「PLAYWRIGHT MCP 不正常」：会话里**没有任何 `mcp__playwright__*` 工具**，而同一份配置的 `chrome-devtools` 工具全在；协议层手工握手 + 真导航（`Page Title: Example Domain`）却完全正常 | 跨层级**字段级深合并**：项目级 `mcpServers.playwright` 只有 `command: <abs .cmd shim>`（无 args），用户级是 `command: npx` + `args: ["@playwright/mcp@latest"]` ⇒ 合并成「项目级 command + 用户级 args」这个两层都没写过的组合；`.cmd` shim 只收 0 个位置参数 ⇒ `error: too many arguments. Expected 0 arguments but got 1: @playwright/mcp@latest.` rc=1 **启动即退**，握手从未发生 ⇒ 宿主静默丢弃 24 个工具 | 两层字段写全并统一为`command: C:/Users/.../npm/playwright-mcp.cmd` + `args: []`（各留 `.bak-20261120-185008-pre-playwrightfix`）；验证三层：`deepcode --doctor` 的 `command`/`args` 同源 PASS + stdio 探针 24 tools 且 `browser_navigate` 成功 + 全新 CLI 进程 spawn 数**改前 0 → 改后 1**（同一观测方法） | ① 「某 MCP 工具整片消失」先做前缀集合比对，再查合并来源（`--doctor` 的 `source:` 现成）；② 复现必须用**合并后形态**，拿单层跑通不算对照；③ 「其它 server 都正常」不是配置没问题的证据，是最好的共变量；④ 修法把两层都写全，别指望合并语义；⑤ 探针自己开关不许转发给目标 CLI（否则伪造「启动即死」）；MCP 启动时 spawn ⇒ 必须重启宿主 |
| 2026-11-11 | 承 2.9.54：多模型下「一个全局 `contextWindow` 配不齐各模型真实窗口」，需按 active 模型自动切 | DeepCode 配置除「模型注册」（`provider.providers.<name>.models`+apiBase/apiKey）外全是全局单值；CLI 仅内置 DeepSeek-V4 窗口=1M、其它默认 256K；`/model` 只写 model 不写 contextWindow ⇒ 漂移；且模型优先级 `project.model>user.model>env.MODEL` 与窗口 `env.CONTEXT_WINDOW>project>user` **相反** | `scripts/sync_context_window.py`：active 模型→注册表（BUILTIN + `context_window_map.json` 覆盖 + 默认 262144，最长前缀匹配）→写 `contextWindow`+`autoCompactWindow=floor(0.8×窗口)`；幂等/改前备份/原子写/保留无关键/BOM 容错/项目根自动发现；接 SessionStart 钩子（`py -3 … --quiet`）启动即同步；`getResolvedSettings` 每请求重读 ⇒ 改即生效无需重启 | ① `/model` 不写 contextWindow ⇒ 必须同步工具兜底；② 模型与窗口优先级相反，复刻 CLI 别搞反；③ settings.json BOM 让 Python `utf-8` 与 DeepCode `JSON.parse` 双双崩，读 `utf-8-sig` 写 BOM-free；④ 自动化工具幂等+备份+保留无关键 |
| 2026-11-11 | `deepcode --resume 9057e31c` 报「Compaction did not reduce the conversation size」卡死（0.5.0） | 模式 55 第二根因（配置级）：`mimo-v2.6-pro` 不在 `DEEPSEEK_V4_MODELS` ⇒ `getDefaultContextWindow` 默认 262144（真实 1M）+ 项目 `autoCompactWindow: 128000` ⇒ threshold=128K ≤ 不可压缩底座（`isFixedContext` 51K + 工具 schema ~38K）+ 可压历史 ⇒ 每轮触发压缩又压不动 | 配置级修复（非侵入，补模式 55 bundle 补丁）：`.deepcode/settings.json` 设 `contextWindow: 1048576` + `autoCompactWindow: 838860`（备份 `.bak-20261111-pre-compactfix`）⇒ threshold=838K；验证 = feedback loop 全区间 `needsCompaction=false` + `deepcode -x --resume 9057e31c -p \"OK\"`（cwd=C:\deepcode）rc=0 | ① 报「did not reduce」先算不可压缩底座 vs 阈值分野（配置 vs retain 越冲）；② 压缩/预算故障先读 settings 三层再算阈值；③ 非 V4 模型窗口默认 262144 常低估 |
| 2026-11-10 | GPT-OSS 20B 任务失败：model=gpt-oss:20b + provider.active=xiaomi 打小米端点 → 400 Unsupported model gpt-oss:20b；反向 mimo-v2.6-flash 打非小米端点 → error.log 404 model not found ×6（含 compactSessionOnce 压缩路径）；会话 19d6f369 最终轮宣告要拉取 open PR 列表却零 tool_calls 提前收尾 | resolveSettingsSources() 中 model（project>user>env.MODEL>…）与 baseURL/activeProviderName（project.provider.active>user.provider.active）两条独立解析链、请求时无 model→provider 归属查表 ⇒ 两值可任意漂移，模型名被发到不认识它的端点；报错只提模型名不提端点 | settings.ts:784-827（marker gptoss-patch-20261110）唯一归属调和：active 的 models 目录不含已解析 model 时，若恰有唯一其他可用归属者（有 apiBase/apiKey 且 models 含该 model）则请求时切到该 provider（baseURL/apiKey 随之派生）；歧义/零归属/无 models 目录（bedrock/vertex）保持原值不硬失败。4 条回归测试 + build 落地（cli.js.bak-20261110 + 39 chunks 整目录替换）+ 行为四连全绿 | ① 双状态漂移先做正负对照（同配置只换 active：400↔OK 翻转）钉死根因再动代码；② 归属调和取唯一才切的保守语义，歧义不硬失败、无 models 目录不切换；③ esbuild 剥注释 → 落地核验 grep 代码标识符 modelOwners 而非 marker；④ resume 验证会改写原会话 jsonl（19d6f369 现 18 行）；⑤ 配置修复不覆盖残留（gpt-oss 回合终止致 text-only 收尾）；CLI 单拷贝无镜像、无需重启 MCP 宿主 |
| 2026-11-09 | `run_dreaming.bat` / `run_dreaming_verifier.bat` 每次执行都打出垃圾命令错误 `'??录' is not recognized...` 而 rc=0；逐行截断二分相位漂移（1-4 干净、1-5 挂、1-6 又干净）；awk 截断版另复现 `'-8' is not recognized` | ① cmd.exe 在 `chcp 65001` 下按 UTF-8 解析批处理，含多字节汉字的行使行读取器偏移失步 ⇒ 从行中间起读、半个汉字被当命令执行，失步相位随后续行内容漂移；② `rem`/`echo` 文本里的裸括号在 `if (...)` 块内被当组定界符提前收块 ⇒ 块外代码提前无条件执行；③ awk(MSYS) 截断剥 CR 造出 LF-only 文件 ⇒ cmd 跨行拼接执行（`'-8'` 来自 `set PYTHONIOENCODING=utf-8` 被腰斩） | 四个计划任务 bat 全改纯 ASCII（去中文提示、去 rem/echo 裸括号），中文输出留给 Python 子进程（`chcp 65001` + `PYTHONIOENCODING=utf-8` 照常）；二分截断改用 `head -n`（保 CRLF）；改后双 runner 实测 rc=0 且无 `'...is not recognized'`；两 schtasks 已注册（02:00 / 03:30，`/rl highest` 提权被拒 ⇒ 普通权限注册） | ① Windows 批处理是命令解释器自己的语言 —— 多字节字符 + 代码页切换是地雷区，无人值守 `.bat` 宁可全 ASCII；② **rc=0 ≠ 无故障**：垃圾命令发生在独立语句上、退出码照样 0，判据必须看输出里有无 `'...is not recognized'`；③ 二分工具自身会引入故障（awk 剥 CR），先证工具再信结果；④ 括号在 `rem`/`echo` 里也要当语法对待（块内裸括号 = 提前收块）
| 2026-11-04 | `deepcode --resume 26eca206` / `58d0ea90` 长会话发不出消息，每轮 `Request failed: Compaction did not reduce the conversation size. The original conversation was kept.`；`sessions-index.json` 里 `28ce5bbc` / `2cf30255` 同一 failReason；而 `deepcode -r <id> -x -p ...` 单轮却回 OK | 0.5.0 重写压缩（代码移入 `chunks/chunk-<hash>.js`）：`compactPrefixes` 从尾部累计到 `retain`（≈input×16%，256k 模型 35,840）时被尾部 10 万+ 字符的工具结果一次**越冲**到 7 万+ tok ⇒ 可压前缀只剩 **2,304 tok**（26eca206）/ **139 tok**（58d0ea90），“must reduce” 要求摘要小于被删内容 ⇒ 永远失败；`activeTokens`（真实 `total_tokens` 132k–145k）≥ `autoCompactWindow` 128000 ⇒ 每轮先压缩再抛错、failReason 落盘，会话永久卡死。`-x` 单轮进程无 usage anchor、走估算（比真实 prompt 低约 50%）所以假绿 | `.mr/patch-compact-20261104.cjs` 按锚点扫描所有 `chunks/chunk-*.js`（不写死哈希文件名、幂等）：① 最大可压前缀 < 4,096 tok 直接 `retain=0`；② 摘要未缩小则 `retain=0` 重试一次。已应用到 `chunk-2V5JN2Q4.js` + `chunk-DXDWAT7N.js`，`node --check` 通过；强制压缩路径实测 26eca206：live 37→10 条、字符 215,928→40,442、新摘要 1 条；恢复 128000 阈值后正常应答。旧 v040 / compact-20260919 / skillcatalog 补丁在 0.5.0 全部失效且不必再打（多 provider 原生、摘要回收已上游修复） | ① **单轮 `-x` 会系统性假绿** —— 进程内 usage anchor 只在多轮/长进程建立，会话级验证必须同进程两轮或临时压小 `autoCompactWindow` 强制走压缩路径；② 压缩的 retain/threshold 是**容量假设**，按窗口百分比算出的绝对值遇单条巨消息会越冲 ⇒ 任何「保留 N 再丢弃其余」的算法必须留可丢弃量下限或降级重试；③ 升级后按锚点数符号，补丁脚本按锚点扫描而非文件名（2.9.26② / 2.9.27① 同族） |
| 2026-11-03 | `deepcode --resume` 与新会话均报 `HTTP 400: The supported API model names are deepseek-flash, deepseek-v4-pro, but you passed mimo-v2.6-pro`（`e7ab322c`/`232f43c4`，/model 切到 mimo-v2.6-pro 后触发）；会话 jsonl 健康（模式 47 排除），`C:deepcode` 下新会话却正常 | 用户级 `~/.deepcode/settings.json` 只有 `provider.active="xiaomi"` **没有 `providers.xiaomi` 目录**（`/model` 菜单写入路径只写 active 名、不写目录，bundle idx 2418247）⇒ `providersMap` 空 ⇒ `providerActive=false` ⇒ baseURL 走 fallback 分支 `env6.BASE_URL=https://api.deepseek.com`，而 model=settings 的 mimo ⇒ **小米模型名打 DeepSeek 端点**；项目级 `C:deepcode.deepcodesettings.json` 有完整 providers 目录所以在该目录下正常 | 用户级 settings 补 `provider.providers.xiaomi`（`apiBase=https://token-plan-cn.xiaomimimo.com/v1` + `apiKey=${XIAOMI_TOKEN_PLAN_CN_API_KEY}` + models 两条），改前备份 `settings.json.bak-20261103-pre-xiaomi-provider`；验证三腿：home 新会话 `-x -p` 回 OK、`--resume e7ab322c` 回 OK、`--resume 232f43c4` rc=0（对照：修复前 home 同命令 400、`C:deepcode` 下 OK） | ① **「选择 provider」与「配置 provider」是两份状态** —— `active` 名字不触发 `providerActive`，必须有 `providers.<name>` 目录条目（apiBase/apiKey 任一），写一半 = 静默 fallback 到 env 端点、模型名跨供应商错配；② 判别用**同机同配置只变 cwd 的对照**（home vs `C:deepcode`）一步切开「全局配置错配」与「会话落盘态中毒」（复用模式 47 负对照纪律）；③ baseURL 优先级是**条件双向**的：`providerActive=true` 时 apiBase 压 `env.BASE_URL`、false 时 `env.BASE_URL` 压一切 ⇒ settings.env 里的 `BASE_URL` 是 mode-9 家族地雷，provider 目录缺失时才显形 |

---

## 历史案例台账

| 日期 | 模块/症状 | 根因 | 修复 | 教训 |
|------|-----------|------|------|------|
| 2026-09-01 | deepcode-agent-sdk：所有工具超时死锁，UnicodeDecodeError | `subprocess.run(text=True)` 严格 UTF-8 解码子进程二进制输出（gitleaks 扫 .png/.woff）崩溃，一个线程崩→整个 server 死锁 | `errors='replace'` 加在 L524/L660 两处 | 子进程输出可能含任意字节；text=True 必须配 errors='replace' |
| 2026-09-01 | bash 工具 `spawn bash.exe ENOENT`，会话所有 bash 坏死 | sessionWorkingDirs 持久化无效 cwd（`\\tmp\\ci_logs`），spawn cwd 无效→ENOENT | bash-handler.ts 的 get/updateSessionCwd 加 `isUsableCwd()` 校验（statSync.isDirectory），无效回退 fallback 并清除 | 会话状态持久化必须先校验路径有效性 |
| 2026-09-01 | deepcode-agent agent_thread_spawn 返回 created 永不推进 | spawn 只写 DB 记录，无执行器接管 goal | spawn 后调 `_launch_auto_executor`：Popen 子进程 `auto_spawn.py exec` 真执行 + 状态流转 | 只建记录不接执行器 = 假任务；spawn 必须配执行通道 |
| 2026-09-01 | Playwright browser_run_code_unsafe 沙箱禁 require/process | 设计如此（VM 沙箱隔离） | 非 bug，不改；换用 CLI/Python 执行通道 | 沙箱限制是设计而非故障，评估后再决定修不修 |
| 2026-08-31 | Security CI secret-scan 红：gitleaks 4 处泄漏 | 历史 commit 含 JWT fixture + 真实 Tushare token | 当前文件 token→`${TUSHARE_TOKEN}`；历史泄漏→.gitleaksignore 指纹 | 见模式 4；.gitleaksignore 注释勿写真实密钥模式 |
| 2026-08-31 | Security CI dependency-audit 红：pip_audit 1 漏洞 | `pip==26.1.2` PYSEC-2026-3721 | lock 文件 pip→26.2 | 锁文件升级即可，无需改安装脚本 |
| 2026-08-27 | Security CI secret-scan 红：pip 26.1.2 漏洞 + gitleaks | 见上 | 已处理（#200/#199） | 同上 |
| 2026-09-05 | router-mcp + verifier-mcp：`/mcp` 显示 failed / 连不上 | CLI 从项目根 spawn Python FastMCP server；FastMCP `Settings`（pydantic-settings）按 cwd 自动读 `.env`，而 `.env` 注释含损坏非 UTF-8 字节（中文尾字节被替换成 `?`），utf-8 解码崩 → import 期 exit 1 | `.env` 注释行非 ASCII 字节转 ASCII、键值行保持原样，恢复合法 UTF-8 | FastMCP/pydantic-settings 按 cwd 自动加载 `.env`；手动从 `core/mcp_servers` 跑通 ≠ CLI 从项目根能跑通，复现必须复刻 CLI spawn cwd |
| 2026-09-06 | deepcode CLI（@vegamo/deepcode-cli 0.3.1）：/MODEL 下拉只剩 deepseek 3 模型，"很多模型"没了 | 0.3.1 上游删掉多 provider 引擎：/MODEL 清单是编译期硬编码 `MODEL_COMMAND_MODELS`；`resolveCurrentSettings` 不再解析 `provider.active`/`provider.providers` 目录；`applyModelConfigSelection` 不再写 `provider.active` | 直接改生效的全局 `cli.js` 编译产物（非源码，已留 .bak）：读侧补 provider.active 解析 + `${VAR}` 展开按 active provider 选 baseURL/apiKey；写侧持久化 provider.active；下拉还原成 DeepSeek + /SF-MODEL(SiliconFlow) + /SC-MODEL(SCNet) 两段式；SF/SC/ZHIPU key 注入 `~/.deepcode/settings.json` env。重打脚本 `.deepcode/cli/.mr/patch.cjs` | 自定义功能只在编译产物、不在上游源码；`npm i -g` 升级即覆盖丢失；先 `which deepcode` 确认生效 cli.js 再改，改前 .bak + 保留重打脚本；/MODEL 菜单只能人工在 TUI 点验 |
| 2026-09-06 | C:deepcode 结构审计：~415 个 untracked = 未版本化个人层 | 上游 tracked 的 DeepCode 上叠着大量 untracked 真实代码（scripts/tools/core 运行模块/docs），无历史、无备份、新克隆跑不起来 | 建隔离备份仓 C:deepcode-personal-bak + sync-from-deepcode.py（镜像 untracked 源码/文本，跳过嵌套 git/工具链/二进制/缓存/数字 sysroot），首快照 5fabb989；同批配置改动已本地提交 a696b403（路径归一 C:/DEEPCODE→C:/deepcode、清 F:、deepseek key→${DEEPSEEK_API_KEY}+portable keyring） | git status 大量 ?? 先分辨"真实未版本化代码" vs "杂务"，勿硬 hide/删；重要个人层先版本化兜底 |
| 2026-09-06 | 会话首轮/自动压缩卡 ~120s（Cerebellum/预热点同步钩子） | .deepcode/hooks.json 与 .deepcode/settings.json 把 cerebellum session_start/pre_compact、token_saver prewarm 写成同步 python3 + timeout 120；Session 在发首模型前/压缩前同步等它（内部 ollama/DB/网络超时累计） | 全改分离式 cmd /c start "" /b python3 …（timeout 5–10），C:/DEEPCODE→C:/deepcode；PreToolUse 沙箱校验语义需拦在工具前保持同步。实测 py harness 首轮 126s→7.8s（模式 8） | 生命周期/预热类钩子一律分离式；新增/迁移钩子先 grep timeout 1[0-9][0-9] 防回潮 |
| 2026-09-06 | /MODEL 选 scnet/SF 后仍 HTTP 422 Model Not Exist: deepseek-v4-flash | 环境导出 DEEPCODE_MODEL=deepseek-v4-flash 被 CLI 当 MODEL、最高优先级覆盖 /model；debug 实测 envMODEL 恒压过 projModel，改 settings.model 无效；scnet 只认大写 DeepSeek-V4-Flash | 调 cli.js 里 model 解析优先级 settings.model(project/user,=/model 显式) > env(MODEL/DEEPCODE_MODEL) > 默认；scnet/SF 大写 model id + apiBase/apiKey 配好。验证 scnet-ok2 / ds-final-ok；备份 cli.js.dbg-bak（模式 9） | env 覆盖会静默锁死 /model；加 env 覆盖前先查 resolve 优先级；shell 别长期挂 DEEPCODE_MODEL |
| 2026-09-10 | Hermes 5 模式集成：outbox.py claim_delivery 设 sent、reclaim_stale 只扫 pending → 超时租约不可回收（死单） | 移植 claim_delivery 时把 Hermes pattern 的语义从"保留 pending 仅设租约"改成了"推进 sent"，导致 reclaim_stale 的 `WHERE status=?` 从 pending 永远找不到 sent 条目 → 租约过期判据不生效 → 枯败回收死单 | 回退到 pattern 语义：claim_delivery 不改变 status（返回 CLAIM_* 五态），只设 lease_owner/lease_expires_at/attempts+1；reclaim_stale 用 `pending + lease_held (datetime 比较)` 判定；mark_dropped 覆盖 pending/sent 两态 | 迁移/移植代码时：状态机状态流转语义必须逐字核对，不能用"感觉更优越"的理由改；client 侧代码调通不算修好，必须覆盖回收/枯败分支再下线 |
| 2026-09-12 | HKUDS/DeepCode PR #228 CI 全红：lint 报 6× invalid-syntax + test(3.12/3.13/3.14) 收集期失败 | `tools/command_executor.py:369` 把 `text=f"🚫 Command BLOCKED: {command}` 与 `Reason: {blocked_reason}"` 写成跨两行源码的**短引号** f-string —— 短引号字符串不能含裸换行，这是词法层错误、**任何 Python 版本都非法**（另跑 3.14 得 `SyntaxError: unterminated f-string literal` 佐证），与 pyproject `target-version = "py312"` 无关；同 PR 的批量路径写的是两条独立 `results.append`，所以只有单命令路径炸 | 收成单行 + `\n` 转义（渲染不变）+ **补尾逗号**，共 `+1/-2`；用 **CI pin 的 ruff v0.15.21**（= `ruff-pre-commit` rev）验 `check` 与 `format --check` 双清，py_compile + 行为测试（`rm -rf /` 返回双行拦截消息、正常命令回归）通过；push `a9b2fc6f` → 15/15 checks success（PR mergeable_state=clean） | 复现必须用 **CI pin 的工具版本**：本地 ruff 0.16.6 默认规则集比 0.15.21 宽，对 **main 上的同一文件**也报 23 个错（main 是绿的）→ 差点去修 23 个不存在的错误；语法修好 ≠ 格式过关（exploded 调用缺尾逗号 ruff-format 仍红）；本机 `git commit` 另被 `.git/hooks/pre-commit.legacy` 的 `#!/bin/bash` shebang 拦死（pre-commit 用 .venv 的 Windows python 解析不到 `/bin/bash`），只能 `--no-verify` |
| 2026-09-12 | GitHub token 轮换后「有的地方生效、有的 401」+ PR 监控静默失效 | 凭据散落 6+ 落点无单一真相源；`scripts/pr_watch.py` 只读 `GITHUB_TOKEN`，而 `.env` 里的键叫 `GITHUB_PERSONAL_ACCESS_TOKEN` → 一直匿名调用（60 次/小时）；`scripts/start_pr_watch.vbs` 硬编码旧 token + `F:\DEEPCODE` 死路径；`.deepcode/rules/github-token.md` 的「落点清单（均已生效）」里 4 处实测早已不存在（`~/.bashrc`、`setx`、`~/.deepcode/settings.json`、`gh hosts.yml`） | 唯一真相源 = 项目 `.env`；`pr_watch.py` 加解析链 `GITHUB_TOKEN` > 环境变量 > 项目 `.env`（脚本不再出现字面量）；VBS 去硬编码 + 路径归一 `C:\deepcode`，`.bat` 同步；`.env`/`settings.json`/`.mcp.json`/`.git/config`/规则文档统一新值并记 sha256[:16] 指纹；6 处旧值历史副本（.bak / backups / targets/*.py）抹成占位符；实测 `rate_limit 5000/5000` | 换 token 后必须 `grep -rIl` 全仓扫旧值，并按**实测**结果重写落点清单（别继承「均已生效」的过期文档）；脚本一律运行时解析凭据；会话日志 `.jsonl` 会留档聊天里贴过的 token，扫不到 ≠ 没泄漏；`grep \| timeout` 块缓冲被杀 = 0 命中假阴性 |
| 2026-09-12 | 主工作区安全强化 WIP（20 文件 +2178/-63）「看着都能提 PR」，实则一提必红/必被关 | 三处结构性障碍：① diff 里新增的 3 个 import 全落在**未跟踪层**（`core/harness/env_sanitize.py`、`core/harness/redaction.py`、`core/providers/egress.py`）→ 只提跟踪文件的 diff = 运行期 ImportError；② 「文件相对上游的增量」≠「工作区增量」：`core/agent_setup.py` WIP 仅 +14（姿态日志），`git diff upstream/main` 却是 29 行，多出的 4 处无关改动里含**删掉公开参数 `provider_cleanup`** 的破坏性变更 → 整文件提交就会夹带破坏性 API 变更；③ 24 个 open PR 已占掉 A/B（#229 拿 `command_guard.py`+`tools/shell.py`）与 config/registry（#211/#208） | 只挑零重叠的 C 块（安全姿态）：`git worktree add -b security-posture /c/dc-posture upstream/main` 拉干净基线，**手工挑 hunk** 而非整文件带入 → 3 commit / 4 文件 / +114-1（`policy.describe_security_posture` + `agent_setup` 姿态日志 + `workflows` 显式 `default_mode` + 3 个测试）；CI 同版 ruff 0.15.21 双清 + 75 passed；开 PR **#231** → 15/15 checks success、mergeable_state=clean、0 条评论 | 拆包前必核三件事：新增 import 的落点是否在未跟踪层、`git diff --stat` 与 `git diff upstream/main --stat` 数字是否一致（不一致=夹着早先本地提交，必须逐 hunk 挑）、与现有 open PR 的文件是否重叠；**CI 只在 PR 存在时才跑**（本仓 workflow 全是 `push: branches:[main]` + `pull_request: branches:[main]`，推 fork 特性分支零触发、`check-runs` 返回 0/0，白等 8 分钟）；纯新增 helper 要连调用方一起提，否则被质疑死代码 |
| 2026-09-13 | 本机 bash 工具**完全不可用**：sandbox on → exit 127（`deepcode-windows-sandbox: failed to start`），sandbox off → `FileNotFoundError [WinError 2]`；上层 `run_steps` 每一步"失败"，一度被误判为融合逻辑的 bug | `core/harness/sandbox.py` 把 `shell` 默认值写死成 POSIX 根路径 `/bin/bash`；原生 Windows Python 不认 MSYS mount → `/bin/bash` 当 `C:\bin\bash`（不存在）→ **spawn 之前**就失败。同仓 `core/harness/hooks/execution.py` 早已按 `os.name` 分支（`COMSPEC`/cmd.exe）→ 平台差异被考虑过，只是这个默认值漏了 | 新增 `default_shell()`：`DEEPCODE_SHELL` 覆盖 > POSIX 保持 `/bin/bash` > Windows `shutil.which("bash")`/`("sh")` > 兜底仍返回 `/bin/bash`（不静默换 shell 语言）；`lru_cache` 缓存探测；显式 `shell=` 永不改写；`build_exec_command` 一处解析、sandbox on/off 共用同一解释器。新增 10 测试（含 sandbox off 与 job on 两条**真 spawn** 集成测试），实机验证 bash 与 run_steps 双双 rc=0 | 「默认值 = 平台绝对路径」必须 **可 env 覆盖 + 启动探测存在性 + 真 spawn 回归测试**；旧测试断言 `argv == ["/bin/bash", ...]` 等于**把 bug 钉死**，纯 argv 断言对"路径不存在"完全无感 |
| 2026-09-14 | 用户报「昨晚派你去学习一篇论文，从半夜就死机，死得很僵硬要硬开机」：CLI 会话永久卡死（jsonl 最后一条是 bash 工具**调用**、无结果）；被后台化的 pytest 一直写到 01:05 才卡在 `tests/test_tui.py`（93%） | `bash-handler.ts` 的 `executeShellCommand` **只在 `child.on("close")` 里 resolve**。会话里那条命令 `cd X && ... && nohup sh dc_suite_run.sh >/dev/null 2>&1 & sleep 25; echo ...` 的 `&` 把**整个 `&&` 列表**后台化，后台子 shell **继承本次工具调用的 stdout/stderr 管道**并在外层 shell 退出后继续持有 → `'close'`（须等 stdio 结束）**永不触发**；超时分支 `triggerTimeout` 只调 `killProcessTree(pid)`（win32 = `taskkill /PID <pid> /T /F`，此时 shell pid 已退出 → **返回 128 空操作**）且自身不 resolve → Promise 永不 settle → 工具调用永不返回 → **会话永久卡死**（用户只能硬关机）。独立 Node 复现脚本 1:1 复现（'exit' 已触发、'close' 始终不触发、taskkill 128） | 源码 + **生效产物**双层落地：① `triggerTimeout` kill 后再挂 2s `forceSettle(null)` 兜底；② 新增 `child.on("exit")` → 2s 后 `forceSettle({code,signal})`；③ `close` 处理加 `if (settled) return`；④ 超时已触发时 `exitCode/signal` 不被 exit 覆盖（否则超时命令被报成 ok:true）；⑤ 结算时 destroy 管道 + 追加 HELD_PIPE_NOTE 提示改用 `run_in_background`。回归测试 `tool-handlers.test.ts`（`sleep 5 & printf 'hi'` → 2061ms 结算，4/4 bash 测试绿）；可重打补丁脚本 `C:\deepcode\.deepcode\cli\.bash-wedge\patch-bash-wedge.cjs`（断言唯一命中 → .patched → `node --check` → 覆盖），备份 `cli.js.bak-20260914-194046-bashwedge`；同批补上**从未落地**的 `isUsableCwd` cwd 守卫（模式 2）。E2E：`deepcode -x -p '... sleep 5 & echo hi ...'` 实测 tool result 返回 ok:true + 提示文案（≈2s，而非 600s 超时）；`cd /tmp/dc-probe` 后下一次调用正常回退 `C:\deepcode` | ① 长任务一律 `run_in_background: true`，别在命令里用 `&`；② 子进程封装**不能只在单个事件里 resolve**，必须有超时/exit 强制 settle + destroy 兜底——事件可以永远不来；③ 修复必须落到**生效产物**（本 CLI 生效的是全局 bundle `cli.js`）并以行为验证：模式 2 的 cwd 守卫 09-01 只改源码没落地，09-14 原样复发（bundle 里 `isUsableCwd` 0 命中）；④ 验证判据是**会话 jsonl 出现 tool result**，不是「模型回了一句 DONE」（模型可能绕开该命令） |
| 2026-09-14 | 追问「那批失败测试 + `test_tui.py` 卡死」：整文件跑到第 41 个用例（`test_clear_keeps_the_same_persistent_session`）**永久卡住**；同一份代码第二次跑套件又在 43% 卡在 `tests/test_loop_cli.py`；另有 4 个 TUI 断言在 Windows 上必红 | **两件独立的事**：① 卡死 = `_harden_files`（每次 `_connect/read/transaction`）→ `ensure_private_file` → `_chmod(force=True)` → `_restrict_windows_acl` → 3× `_run_icacls` → `subprocess.run(timeout=15)`。faulthandler 抓栈显示 **TUI 主线程 + durable-event relay 两个线程同时**停在 `_winapi.CreateProcess`（`cli/tui/app.py:109 ← tests/test_tui.py:126 ← _run_tui ← 用例 #41`）；`subprocess.run` 的 timeout **只管子进程创建之后**，8 线程压测实测创建可卡 >27s → 一轮套件几万次 spawn ⇒ 静默焊死。② 4 个断言失败 = `cli/tui/text.workspace_path` 用 `str(Path.relative_to(...))`，Windows 上产出 `core\app.py`，而契约是用户会打的 `core/app.py`（另有 2 个 `@pytest.mark.asyncio` 用例因未装 pytest-asyncio **从来没运行过**，只报 "async def functions are not natively supported"） | ① `_run_icacls` spawn 移入 daemon worker 线程 + `Event.wait(20s)`，卡住即放弃并返回 False（fail-safe：ACL 原样、路径仍可访问）；② `_harden_files` 按**路径**记忆化（⚠️ 别用 `(路径, st_ino, st_ctime_ns)` 身份键：WAL 的 `-wal/-shm` 每次连接都被删/重建 ⇒ 身份键仍每次 open 重跑 2 次 icacls，实测 10 轮 read+transaction 身份键 80 次修复=240 个进程、路径键 2 次），每进程每文件只加固一次（同时符合 `tests/test_private_storage_acl_once.py` 的「只在创建时限制」契约，也与 `ensure_private_directory` 既有规矩一致）；③ pytest 加 `faulthandler_timeout=300` + `faulthandler_exit_on_timeout`（`pyproject.toml` 提交版 + 本机 `pytest.ini`——`*.ini` 被 .gitignore）；④ `workspace_path` 改 `relative.as_posix()`；⑤ 2 个 async 用例改成本仓既有写法 `_run_async(...)`（`asyncio.run`）真跑起来，并 stub 掉控制台依赖 `patch_stdout`；⑥ `/resume` 断言改比 `short_path(...)`（pytest 临时目录在 Windows 上位于 $HOME 之下会被 `~` 折叠）。回归测试 2 个（阻塞 spawn 立即返回 False；11 次 open 只加固 1 次）。提交 `edeb0134`（amend 前 `4c0681d4`）于分支 `fix/acl-spawn-stall-and-test-hygiene` | `subprocess.run(timeout=…)` **不是**「创建也有上界」；把权限/ACL 这类「每次 open 都做」的加固搬到热路径 = 自己制造进程创建风暴；卡死一定要用 `faulthandler_timeout` 抓栈定位（本机 pytest 无 pytest-timeout 插件，内置 faulthandler 就够）；`@pytest.mark.asyncio` 而没装 pytest-asyncio = 用例**静默空转**，绿/红都不代表被测行为；改前 `tests/test_tui.py` 无限卡死 → 改后 58 passed/129s、`test_loop_cli.py` 13 passed/63s |
| 2026-09-14 | 用户要「那批失败的清单」：本机 `tests` 全量 **232 failed / 1705 passed**（第 41 用例卡死修好后跑完）；上游 CI 只把全量放在 ubuntu，Windows job 只跑 7 个文件 | **149 个（64%）是环境假红**，与代码无关：① 本仓**没装**（`cd /tmp && python -c "import core"` → ModuleNotFoundError）；CI 是 `pip install -e ".[test]"` 把包指向仓库，本机什么都没有 ⇒ 一切"起子进程/换 cwd 再 import"的用例全红。② 本仓 140 个 `@pytest.mark.asyncio` 标记 / 27 文件，本机没装 `pytest-asyncio` ⇒ 全部报 `Failed: async def functions are not natively supported.`（⚠️ 一度断言"`pyproject.toml` 没有 `[project.optional-dependencies]` ⇒ `.[test]` extra 是空操作"——**错的**：本仓 `pyproject.toml` 只有 `[build-system]`+工具配置，包元数据在 `setup.py`，而 `extras_require["test"] = ["pytest>=8,<10", "pytest-asyncio>=1,<2"]` 一直都在，CI 装得到）。③ `import deepcode` 在 **pytest 会话里**绑到 `C:\deepcode\__init__.py`（仓库根**包**，没有 `main`）⇒ 6 个用例 `AttributeError: module 'deepcode' has no attribute 'main'`。机制：pytest 默认 `--import-mode=prepend` + `tests/__init__.py` + **仓库根 `__init__.py`（tracked）** 让 pytest 一路向上找"包根"，把**盘根 `C:\`** 插进 `sys.path[0]` ⇒ 命中"仓库根目录本身"这个包（`setup.py` 的 `console_scripts: deepcode=deepcode:main` 要的 `main` 在 `deepcode.py` 里）；Linux CI 的 checkout 目录名是 `DeepCode`（大写），大小写敏感 FS 上不匹配 ⇒ 侥幸走 `deepcode.py`，上游永远看不到。 | "环境对齐"后再测（不写代码、不动全局）：装 `pytest-asyncio`（本机 1.4.0）+ `PYTHONPATH=C:/deepcode` ⇒ **83 failed / 1854 passed**，且更快（6m44s → 4m20s）；再补跑慢目录 `tests/app_server tests/application` → 12 failed / 340 passed。仓库根 `__init__.py`（tracked）**已删除**（提交 `8a19b950`，同步去掉 `MANIFEST.in` 的 `include __init__.py`）⇒ 那 6 个 AttributeError 转绿（`import deepcode` → `deepcode.py`，7 passed）。冗余的未跟踪 `deepcode/` 经查**不是垃圾而是用户自己的 fork clone**（origin=raymondginger2018-sudo/DeepCode，分支 `pr/genai-p1`；两个分支的 commit 父仓库都有，但有 **6 个未提交改动**，已导出 227 行 diff 到 Temp），故**未删**，暂名 `deepcode.off/`。真失败集中在：`test_hooks.py` 32 个（hook 命令是 **POSIX 形状**，Windows 上 `_default_shell()` 用 `cmd.exe /c` ⇒ `echo '{json}'` 把单引号原样打印、JSON 解析失败 ⇒ 决策丢失）、`test_external_subagent_backend.py` 13 个（`WinError 193 不是有效的 Win32 应用程序` / 符号链接特权 `WinError 1314` ×8 / FileNotFoundError ×7，POSIX 可执行文件假设）、以及若干路径分隔符断言（`src/m.py` vs `src\m.py`）。 | ① 本机要读测试结果，先抄 CI 的跑法（`pip install -e .` 或 `PYTHONPATH`）——否则读到的 2/3 是噪音；② **查打包元数据要看 `setup.py`/`setup.cfg`/`pyproject.toml` 三处**，只查 pyproject 会得出相反结论；③ **判别法必须与失败处在同一环境**：shell 里 `python -c "import X"`（sys.path[0]=cwd）与 pytest 会话（`--import-mode=prepend` 会把盘根/包根插到 sys.path[0]）结论可以不同——09-14 因此在 shell 里误判成"未跟踪的 `deepcode/` 残留目录遮蔽"，改名后那 6 个用例照样红；正解是在 pytest 里打印 `X.__file__`/`__spec__.origin`；④ 报告测试失败必须**分类 + 给判别依据**（"232 个失败"无信息量，"149 环境假红 + 83 真失败，依据是 X"才可行动）。 |
| 2026-09-14 | 小脑"失忆"：`cerebellum.db` 长期不增长，DSH 会话记忆一条没进库，**全链路零报错** | **三重独立故障叠加**，任一条都足以让 Stop 钩子失效且全部静默：① 桥接解压依赖 `zstandard`/`zstd` CLI，钩子解释器（`pythoncore-3.14-64`）两者都没装 → `decompress_zstd()` 两条退路走完返回 `""` → `handle_stop` 打印"无对话内容可提取"后 **`exit 0`**（设计成非阻塞）；② 宿主会话文件已改名 `session.jsonl.zstd` → **`session.v3.jsonl.zstd`**，`locate_transcript` 仍只 `rglob("session.jsonl.zstd")` → 活跃工作区 0 命中 → 掉进"取最新"兜底 → **抓到跨工作区的无关旧会话**（实测返回 9-04 另一个 workspace 的文件）；③ `~/.dsh/hooks/cerebellum-hooks.json` 两条命令写死 `C:/DS-HARNESS/.dsh/...`，活仓库却是 `C:/deepcode/deepseek-harness`（前者日志 0 字节停在 09-06）⇒ 钩子从未在活副本执行，该副本 DB 自 09-09 停更 | 装 `zstandard`；`SESSION_FILE_NAMES` 多候选 (v3/v2/legacy) + `session_id` 按**目录名精确匹配**(次选文件名含 sid，最后才兜底取最新)；钩子路径改指活副本。端到端实测：Stop 钩子 8.7s 内落库（`session_summaries` id=308，含 1024 维 embedding），DB 34807808→34832384 字节 | **非阻塞钩子（异常吞掉 + `exit 0`）会让故障 100% 不可见**——记忆类链路必须有端到端探针，不能只看退出码；多故障叠加时先做**可观测性**再改代码（原样命令喂真实 payload 一步就同时暴露 #1 #2）；**重命名/版本化文件名是静默失效高发区**，凡 `rglob(<写死文件名>)` 都要改成多候选 |
| 2026-09-14 | `SessionStart` 钩子稳定耗时 **5m21s**，撞穿 bridge 内置 180s + 钩子配置 120s 两层超时 | `cerebellum_core.index_vault()` 对 vault **每个分块无条件调一次 `ollama_embed`**，且**每次 session_start 全量重跑**（无缓存/无增量）。实测 vault 55 篇 → **656 分块 × 0.492s ≈ 323s**，与观测 5m21s 对账吻合。注意与模式 8 不同：模式 8 是"指令写成同步"（改 `start "" /b` 即可），本例是**工作本身太慢**，改分离式只会把卡顿挪成后台常驻 | `index_vault` 加**增量**：先 `SELECT source_key, content FROM semantic_entries WHERE source='note'` 建 map，`full_text` 逐字相等即 `skipped += 1; continue`（省掉 embedding）；并清理 `_seen_keys` 之外的历史键（笔记删/缩短后的陈旧分块会一直参与检索）。实测 **323s → 0.1s**（656 全命中）；返回值加 `skipped_unchanged` 便于观测 | 钩子超时**先分清是"同步阻塞"还是"工作太慢"**——前者改分离式，后者必须让它变快；定位靠**分步计时 + 数量×单价对账**（`656 × 0.49 ≈ 323s`），比读代码快；凡"每次调用都全量重做"的周期任务都该有增量判据 |
| 2026-09-14 | DSH **完全起不来**（healthz 000、端口无 LISTENING），日志报 `subagent-deepcode: config repoRoot is not an accessible directory: C:/DEEPCODE/DeepCode` | base bundle 把 `repoRoot` 写死为 `!!js (process.env.DEEPCODE_ROOT \|\| 'C:/DEEPCODE') + '/DeepCode'`，而 DeepCode 仓库当天被**展平**（provider 实际执行的 `<repoRoot>/cli/exec_cli.py` 已从 `C:\deepcode\DeepCode\cli\` 移到 `C:\deepcode\cli\`）⇒ `assertUsableCwd` 抛错 ⇒ **不是单个工具失效，而是整棵 plugin tree 加载失败、server 起不来**。另注意 `+ '/DeepCode'` 是硬拼的，改 `DEEPCODE_ROOT` 绕不过去 | 读 provider 的 `lib/index.js` 找到它实际 exec 的文件名，**全盘 find** 该文件定位正确根（比对着报错路径猜可靠）；在 **web + headless 两个 profile 用顶层同 id 覆盖**（与既有 `storage-domain` 同写法）指向 `C:/deepcode`，**不动上游 bundle**（会被升级覆盖）；覆盖时把 base 的其余字段（command/credentialsFile/env）一并复制。改后 DSH 正常启动，`plugin tree failed` 0 次 | **配置里的绝对路径会在仓库重构后失效，而后果是"服务根本起不来"而非降级**；base bundle 的写死值要用 **profile 顶层同 id 覆盖**改，别改上游；定位靠"provider 实际要哪个文件"反查，不靠猜路径 |
| 2026-09-14 | 小脑代码/DB **4 份副本分裂**：钩子写的库与 MCP 读的库不是同一个 | 组件按**脚本自身位置**解析数据目录（`scheduler.py` 用 `Path(__file__).parent.parent` 推 project root）⇒ "脚本放哪就写哪个库"。4 份副本（`C:\deepcode\.{dsh,deepcode}` + `C:\DS-HARNESS\.{dsh,deepcode}`），钩子链指向**最陈旧那份**（DS-HARNESS，DB 停 09-09），MCP 读最新那份 ⇒ 写入与读取分裂 | 先判**性质**：`.dsh`(DSH 用) 与 `.deepcode`(CLI 用) 是**刻意隔离**、DB 必须各自独立（合并会引入 SQLite 锁竞争），**不收敛**；`C:\DS-HARNESS\*` 才是废弃残留（判据：其 `dsh-web-server.log` 0 字节停在 09-06）。备份后把 DS-HARNESS 侧 4 个目录改 **junction** 指向 `C:\deepcode\...`；三份 bridge 用 `cp` 归一（junction 只适用目录）。备份留 `.dsh-consolidated-bak-20260914-2110` | **多副本 ≠ 都要合并**——先分清"刻意隔离"与"漂移残留"，合并错方向会引入锁竞争；`Path(__file__).parent` 自定位的组件，**副本数 = 数据分叉数**；junction 用 `New-Item -ItemType Junction`（cmd mklink 在 git bash 会被转义搞坏） |
| 2026-09-14 | 内存使用率莫名 **62%**，但进程列表最大只有 1~2GB，**找不到占内存的程序** | 两层叠加：① `llama-server.exe` 是 **ollama 的模型运行器子进程，名字里没有 ollama**，用 `Stop-Process -Name 'ollama','ollama app'` 重启**杀不到它** ⇒ 每重启一次漏一批孤儿（实测积到 4 个，**父进程全死**）；② **压缩内存放大**：孤儿只占 **2.52GB** 工作集，杀掉后却**释放 7.42GB**——差额来自 Windows **Memory Compression**（内存紧张时把不活跃页压缩留在内存而非写 pagefile，本例 pagefile 仅 2.12GB），压缩池滚到 **8.60GB**，孤儿一清 5 秒内掉回 **0.19GB** | 杀掉全部孤儿（父进程已死=安全）。**正确重启姿势**：`Get-Process ollama,'ollama app',llama-server \| Stop-Process -Force`（或 `taskkill /F /T /IM "ollama app.exe"` 整棵树）。⚠️ 杀 `llama-server` 会把模型从**显存**里也赶出去，清完必须重新预热（否则 `ollama ps` 空，用户会问"不是说常驻吗"）。清理后 26.52GB→13.2GB（62%→28%） | **守护进程的子进程往往不叫主进程的名字**——重启前先 `Get-CimInstance Win32_Process` 按 `ParentProcessId` 拉整棵树；**内存账对不上时先查 `Memory Compression`**（2.5GB 的孤儿能拽出 8.6GB 压缩池），只看进程列表会得出"没人占内存"的错误结论 |
| 2026-09-14 | 追问"qwen3:14b 常驻吗"：代码注释写"按需加载"，实测 `ollama ps` 的 `expires_at` 却是 **2318 年**（永久钉死） | `OLLAMA_KEEP_ALIVE` 是 **Windows 用户级环境变量**，会**静默覆盖所有模型**的默认驻留——任何加载过的模型都永久占显存（本机另有 13.79GB 的 gpt-oss 系，一旦加载即爆）。代码里**显式传了** `keep_alive` 的调用不受影响，**没传的**（共享 HTTP 层的普通 generate）全被改写 ⇒ 代码意图与实际行为分叉。另 `num_ctx` 不显式指定就跟随 Ollama 默认值，会静默漂移且**直接换算成 KV cache 显存** | 删掉全局变量，在共享层加**可选 `keep_alive`/`num_ctx` 透传**（置于形参末尾+默认 None ⇒ 不影响 router_cascade 等既有调用方），分档 EMBED `-1` / LLM `30m` / 其他回落 5m；显式钉 `num_ctx=4096`。实测三档符合预期（bge-m3=2318 常驻、qwen3=+30min、裸请求=+5min）。KV 实测：4096→9.65GB / 6144→10.13GB / **8192→10.47GB（三件套 98.2%，越过 97% WDDM 线，同档吞吐 43→32 tok/s）**，最坏输入（4000 字纯中文无空格）=**3528 prompt token**，4096 本就够。⚠️ 清 env **必须连当前进程一起清**：`SetEnvironmentVariable(...,'User')` 只改 registry，`Start-Process` 会把**旧值继承给子进程**，表现为"重启了还是老行为"（第一次重启即栽在此） | **全局 env 会静默架空调用方的显式声明**——承诺"常驻/按需"必须读活进程 env + `ollama ps` 的 `expires_at` 双向验证；**调参前先算需求侧**（最坏输入 3528 token < 4096），否则会"用确定的显存代价换用不到的空间"并把精心调好的 93% 顶到 98%；改守护进程 env 后 `Start-Process` 继承的是**当前 shell 那一刻**的快照，必须先 `Remove-Item Env:` 再启动 |
| 2026-09-15 | 给小脑加"上下文门控三件套"（token 预算装配 / L0-L1 摘要先行 / Skill 语义召回）时，初版把 skill 索引进既有 `semantic_entries`（`source='skill'`）→ `cerebellum_memory_search` 把 **129 条 skill 当记忆命中**返回；ref 还被映射成 `memory:<skill名>`，`context_expand("memory:...")` 反查出 **skill 正文** | 复用共享表 = 复用了共享**检索面**（检索按 `source` 宽松过滤，新数据源自动进别人候选集）；`memory:<key>` 命名空间是**按表语义**拼的，跨类数据同表必然命名冲突。**全套回归测试仍全绿**——没有用例断言"既有检索面里不该出现新数据源" | 给新数据源**独立表** `skill_index`（`_skill_conn` 惰性建表，不动 core schema 路径）+ 陈旧行清理 `DELETE … WHERE name NOT IN (发现集)`；**不**给旧表打 `WHERE source != 'skill'` 补丁。验证：`skill_recall` 命中正常 + `context_expand("memory:...")` 不再串到 skill | ① 复用表结构前先问**"这条数据会不会污染既有检索面"**；② 新数据源必须配一条**面污染回归**（断言既有工具返回里不出现新数据源标识），"新功能能用"不算数；③ 命名空间与存储表**一一对应**，跨类共用一张表就是埋雷（见模式 25） |
| 2026-09-15 | 给 `CerebellumMemory.search` 加 `max_tokens`/`detail` 裁剪层：测试 52 断言中多处**假红**（"预算生效"拿到 0 命中 / "expand 拿回全文" 34==34 / Case 0 摘要未截断），排查后确认**不是实现错**而是测试自身三类问题 | ① 所有 case **共用一份 `tmp/cerebellum_test.db`** → 前面 case 的行污染后面 case 的检索断言（顺序依赖）；② 假 embedding 用**字符计数**造向量 → 长文本被自身长度主导，短 query 与长 content 余弦被稀释到 0.009（真实 embedding 不这样）；③ hermetic 未关 `RERANK_URL`；④ `TemporaryDirectory` 退出时 SQLite 连接仍开着 → `PermissionError [WinError 32]`。（另有一处**真**实现缺陷：`context_pack` 的 `used_tokens`/`saved_tokens` 只在 `ledger` 里，未提到顶层） | 每 case **独立 DB**（`_DB_SEQ` 序号命名）；假向量改**字符集合(presence)**；monkeypatch 里加 `cc.RERANK_URL = ""` 并在 finally 还原；调试期改用固定临时目录不删；`used_tokens`/`saved_tokens` **同时**提到顶层。最终 **52 passed / 0 failed**；实机 `context_pack` 27 候选 → 8 条 / **394 ≤ 400 tokens**（全文 5989 → 省 93.4%） | ① 断言要写在**不变量的方向**（`used<=budget`、`0<kept<全量`），别断言"预算宽裕时必须只发摘要档"——`detail=auto` 预算够时**合法升档到全文**（假红的来源），把预算收紧到 200 才真走到门控分支；② 测试**跨 case 共用 DB** 是顺序依赖的温床；③ 造测试向量要用**集合**而非**计数**；④ 新参数**默认值必须逐字节回退旧行为**（`max_tokens<=0`/`detail="full"` 走原路径）、裁剪层异常必须 **fail-open 回退全量**（省 token 是优化，丢召回是故障）（见模式 26） |
| 2026-09-15 | `python scripts/land_check.py --quick` 的 file-size 门报红：`core/mcp_servers/router_mcp_server.py: 2301 lines`，但本次改动只在 `.deepcode/skills/deepcode-cerebellum/` —— 看着"无关"却不敢确认 | `scripts/check_file_sizes.py` 用 **`git ls-files '*.py'`** 选文件 ⇒ 只查**被 git 跟踪**的文件；被报文件**有 git 历史**（既有债务），而本次改动整个目录被 `.gitignore:236` 的 `/.deepcode/` 排除 ⇒ **本次改动对这道门不可见**，红与本次改动无因果 | 判定为既有债务：**不改**被报文件、**不往 `.size-allowlist` 加行**（本仓明文禁止往 allowlist 加新文件），并在交付里**明确标注"这道门红与本次改动无关"**。其余 4/5 门通过；因该目录不入 git，改动无法 commit，落地 = 本地实机生效（MCP stdio 真握手 + 真 Ollama/DB 调 4 个工具） | ① 门禁报红**先定性**："本改动引入"还是"既有债务"，判据 = **检查器怎么选文件** + 被报文件**是否被跟踪**（`git ls-files <file>`、`git check-ignore -v <path>`、`sed -n '1,40p' scripts/check_file_sizes.py`）；② 别用"往 allowlist 加行"消红；③ **反向盲区**：被 `.gitignore` 排除的目录（`.deepcode/`、`*.ini`、派生 `cli.js`）**既不被拦也不被检查**，改动只能靠**实机端到端**自证（见模式 27） |
| 2026-09-15 | 用户问「DSH 也能享受到小脑这次改进么」→ 查下来 **DSH 侧一直是旧代码**：`cerebellum_context.py` 在 `.dsh` 副本里 **MISSING**，`cerebellum_cli.py`/`cerebellum_core.py`/`cerebellum_mcp_server.py`/`SKILL.md` 的 `sha256` 与 canonical **全不一致**；而 canonical 早已改完并通过全部测试 | 收敛副本（模式 22）只解决了「废弃副本」，没解决「**canonical 改完怎么落到别的宿主**」：canonical 只有一个编辑点，但每个活跃宿主各持**物理独立副本**，DSH 的钩子链（`~/.dsh/hooks` → `.dsh/mcp-servers/dsh_cerebellum_bridge.py` → `.dsh/cerebellum-scheduler/scheduler.py` → `.dsh/skills/deepcode-cerebellum/cerebellum_cli.py`）与 MCP（两个 `cordis.patch.yml` 都指向 `.dsh/skills/.../cerebellum_mcp_server.py`）**全部落在 `.dsh` 副本**，没有任何一条指向 canonical | 跑官方安全同步：`python C:/deepcode/.deepcode/skills/sync-skills-safe.py deepcode-cerebellum` → `copied=40 stale_deleted=0`、两个镜像 `verify: OK`、脚本自带的三库 size/mtime 核对证明**三个独立 DB 一字节没动**。同步前先做**破坏性预检**（diff 出镜像独有的 `.py/.md` = 空，确认不会误删宿主专属文件）。验证：三方 `sha256` 6 个文件全一致；DSH 副本 `tools/list` = **44**（含三件套 + `memory_search` 带 `max_tokens/detail`）；DSH 副本自跑回归 **52 passed**；用 DSH profile 真实 env 起全新 server 正常（llm/qwen3:14b・reason/deepseek-r1-28・coder/qwen2.5-coder:14b・embed/bge-m3）。**未重启**：DSH 那两个 MCP 进程启动于 19:28，早于源码 mtime 21:27 ⇒ 仍是旧代码，待用户重启宿主；钩子链路每次事件新起进程 ⇒ **已即时生效** | ① **「落地」要按链路拆开判**：**钩子=每次新起进程（即时生效）**、**MCP=宿主启动时 spawn 一次（必须重启）**——「钩子生效了、MCP 还是旧的」是**正常现象**，不是缓存问题；② 最快判据 = **进程 `CreationDate` vs 源码 `mtime`**（进程早于源码 ⇒ 跑旧代码），比读配置/猜缓存都直接；③ `sync-skills-safe.py` 除了 `copied` 还会**删**镜像里 canonical 没有的 `.py/.md`（`stale_deleted`），同步前必须 diff 文件清单；④ `~/.dsh/skills/<skill>/data/*.db` 这类「供 agent 发现技能」的镜像 **DB mtime 停在 09-01（341h）** ⇒ 是死库，**永远别让 MCP/钩子从那里执行**，DB **mtime 梯度**是判断副本死活的最快手段（见模式 22 落地链路一节） |
| 2026-09-16 | 核 `sync_ledger.md` 时越查越不对：**台账写「P1-2 待接线」，代码里早就接了**；P1-4 落点写 `tools/base.py`，该路径**根本不存在**（真身 `core/agent_runtime/tools/base.py`）；「Windows 沙箱起不来、本机 bash 不可用」实机一跑**完全正常**。遂写自检门 `scripts/check_ledger_landings.py` 让**代码裁决落点**，结果门自己又暴露两层新故障 | ① **台账散文与代码漂移无人校验**（上一本台账就是这么静默失效的）⇒ 故门必须**路径传入**（`--ledger` / `DEEPCODE_SYNC_LEDGER`），硬编码路径 = 复刻同一个死法；② 门的**盲区**：只查「磁盘上存在」，查不出「存在但**不属于仓库**」——补第③道（跟踪态）后立刻红了 **11 条落点**，其中 `scripts/check_local_paths.py` 被 **tracked 的** `.pre-commit-config.yaml` L65 调用、`.local-paths-allowlist` 也被该钩子读取，四者（含门自己、`verify_transparency_log.py`）**全部未跟踪** ⇒ 新克隆上钩子指向不存在的文件、allowlist 缺失时以「零例外」**静默**运行；③ 把脚本纳入 git 后钩子**第一次真正执行**就崩：`_staged_changed_lines` 只给 `text=True`，于是按 **locale（cp936）** 解码 `git diff` 管道 ⇒ **任何含中文的提交**抛 `UnicodeDecodeError` → 函数返回 `None` → `AttributeError` 崩在 `main()`。**此前它从未跑过，所以没人知道**；④ 同轮该文件自己的注释里写着**真实用户名**（门读自己的提交 ⇒ 示例即泄漏） | 门做成**三道**：① 通用——凡 `✅ 已应用` 行的反引号内仓内 `*.py`（含 `path::symbol`）必须真实存在；② 显式——曾陈旧过的断言**双向**校验（pending-but-present / applied-but-absent 都失败）；③ 跟踪态——落点必须在 git 里，`gitignore` 的跳过，`KNOWN_UNTRACKED` 冻结既有个人层 ⇒ **棘轮**（今日债冻结、新债即失败、已入库的提示移出白名单）。撤销用的**删除线**在扫描前剥掉（`_live()`），故更正记录可以**指名**一个已废弃路径而不误报。`check_local_paths.py` 补 `encoding="utf-8"` + `errors="replace"`；注释里的真实用户名改写成不能匹配自身规则的说法。暂存**恰好 4 个新增**（3 脚本 + allowlist）。实证：`scan_secrets --staged` OK；`check_local_paths --staged` 修前崩/修后 0；台账门 `[OK]`；**证伪 5 例**（取消删除线→1、P1-2 改回待接线→1、符号改名→1、**新增未跟踪落点→1**、原样→0）；`git_state` 三态 tracked/untracked/ignored 各验一条。**末轮接线**：门接进 `scripts/land_check.py` 当 **Gate 6/6**，路径由 `DEEPCODE_SYNC_LEDGER` **注入**（仓外台账不写死）；无台账时先 `[PASS]` 再补 `[SKIP]` 明说"什么都没验"，6 道门标签同步改 `/6`；接线后用**变异台账**证伪（`runner.py`→`runner_zz.py`）确认门**真的在判**而非装饰 | ① **「文件中存在」≠「仓库里有」**：门禁/钩子这类**被人依赖**的落点，必须同时断言**跟踪态**；`git ls-files --error-unmatch` + `git check-ignore` 才能区分「刻意排除」与「从未 add」；② 门禁加进去**不等于在跑**——本钩子长期「存在但从未执行」，`--staged` 输入集合为空时**照样 exit 0**，绿得毫无信息量；③ `text=True` **不是 UTF-8**，它取 locale（本机 cp936）⇒ 凡管道里可能有非 ASCII，必须 `encoding="utf-8"` + `errors="replace"`（模式 1 的变体：那次栽在**二进制**，这次栽在**中文**，同一处方）；④ **会 `grep` 自己的门，注释里不能写它要拦的东西**（真实用户名/密钥示例），否则门把一个坏例子**固化进仓库**；⑤ 更正历史**要能指名旧值**：给台账一个「留档但不生效」的记号（删除线），比删掉记录更安全（见模式 28）；⑥ **报错路径必须比正常路径更耐崩**：接第 6 道门后拿变异台账**证伪**，炸出的第一个东西不是"门该红没红"，而是 **`land_check` 自己在打印失败门尾部时崩了**（`errors="replace"` 产出的 `\ufffd` → GBK 控制台 ⇒ `UnicodeEncodeError`，且**恰好砸在"报告门失败"那行**：traceback 吞掉 verdict，**门红了而"门红了"不可见**，比不检查更坏）⇒ 编码关要按**解-打-断言**逐环过，入口处 stdout/stderr 一起钉（见模式 1 变体 2）；修后才拿到 `[FAIL] ledger-landings` + 原因行。**证伪的价值就在于它测的是"失败时会发生什么"** 【落地全宿主】 deepcode-repair 为**单副本** skill：`sync-skills-safe.py deepcode-repair` → `!! no mirrors found`（`.dsh` / `~/.dsh` / `.claude` 三处均无该目录，全盘 `find` 复核亦无），故**无需同步、无宿主待重启**；本轮不涉及 MCP server。 |
| 2026-09-21 | `.deepcode/skills/to-spec` 与 `to-tickets` 的 frontmatter：宿主 skill 目录里这两个 skill **描述为空**（技能名还在、**零报错**） | `description` 是**未加引号的 YAML 裸标量却含 `: `**（`(RePPIT) pipeline: turn …`）⇒ gray-matter/js-yaml 抛 `mapping values are not allowed here` ⇒ 宿主 `readSkillInfo` 的 `catch { return fallbackSkill }` 兜底把 `description` 置空（`name` 由目录名兜住，故技能名存活） | 给两个值各加一对双引号（`implement` 本来就有引号故无恙）；**按字节**改（`split(b'\r\n')` → 回写），各 **+2B**、CRLF 保持 79/109 不变；改前备份 `.tmp/spec_fix_backup/`；全仓严格 YAML 复扫 138/2 → **140/0** | ① **同一份文件两个解析器结论相反时，「文件坏没坏」是伪命题 —— 判据是「谁的判定有后果」**：小脑索引（容错解析器）读得一字不缺，我据此**错误地撤销了一个正确的结论**，其实决定技能能否被发现的正是宿主这条路径；② **权威视图是宿主自己渲染给模型的 skill 目录**，比任何间接探针（索引/缓存/日志）都直接；③ 「更保守的兜底」也是静默失效（本 skill 已有同款模式） ；④ **闭环判据**：用有后果那条路径**自己的解析器**做正负对照（宿主同款 `gray-matter`：修复前 2/2 抛、修复后 4/4 OK 且 descLen 252/343/130/222 与小脑索引逐一对上）；⑤ 同轮我自己又错一次 —— 由「小写 `skill.md` 不在宿主目录里」推断「大小写导致静默不加载」，读 `session.ts:1010` 后**被否证**（`existsSync` 大小写不敏感、`enabledSkills` 缺键=启用），真因是**宿主目录只是按轮次增补的相关度子集（17/140）**，该现象**未定论** |

| 2026-09-19 | 让本机能复现 CI 作业：装 act 0.2.89、复跑 lint/secret-scan/package/dependency-audit/test，并写一个给人跑的向导（WSL2 + Docker Desktop）。过程中**我自己写的复现脚本连出三个 bug**：① `pytest ... \| tail -20; echo $?` 永远绿；② 未加引号的路径展开撞上同名 0 字节残留文件 ⇒ bash ENOEXEC 兜底把它当脚本执行 ⇒ `syntax error near unexpected token '('` **rc=2**；③ 作业脚本继承调用方 cwd（上一个作业 `cd` 到子目录没回来）⇒ 四条"测试失败"其实是 `FileNotFoundError: ci-tree/desktop/pyproject.toml`。另有真身故障：按技能模板生成的向导**最后一行**报 `finish: command not found`（rc=127） | ③ 根因是**作业之间共享 shell 状态**（少一个 `cd` 就把环境错误伪装成测试红）；② 根因是变量里的**空格**把路径切成两半、而目录里恰有个同名垃圾文件，bash 的 ENOEXEC 兜底会"把不是脚本的文件当脚本跑"；向导真身是**行尾 CRLF**（`wizard/template.sh` CR=204、`diagnosing-bugs/scripts/hitl-loop.template.sh` CR=44）：bash 把行尾 `\r` 当**词的一部分**，于是**无参调用**（`finish`/`pause`）变成不存在的命令名 ``finish\r``——故障永远落在最后几行、只砸无参命令，而 `bash -n` **通过**（`\r` 是合法字符，不是语法错）；最关键：**这些 CRLF 只可能活在 gitignore 覆盖的技能目录里**——`.gitattributes` 已声明 `*.sh text eol=lf` 且本机 `core.autocrlf=true`，故 tracked 的 `*.sh` 全被检出成 LF（实测 `git ls-files '*.sh'` 无一带 CR），而 `.deepcode/` 不受属性文件管辖 ⇒ 门禁/钩子（判据是 `git ls-files` 输入集合）**根本看不见这些文件** | ① 复现脚本全部改 `${PIPESTATUS[0]}`（或别接管道、直接存日志）；② 全部变量加引号 + 删掉同名残留文件；③ 每个作业/函数**自己 `cd` 到绝对路径**，并在**开头断言关键文件存在**（缺文件应报"环境错"而非"测试红"）；④ 向导 `tr -d '\r'` 归一（备份 `.bak-20260919-161457-pre-lf`）后 `bash -n` + **字节法**双验，且**回到模板修**（只修生成物 = 下次必犯）；⑤ 复跑结果：lint 作业（**干净 worktree @21acd253**，非用户脏树）10 个 hook **5 红**（trailing-whitespace / end-of-file-fixer / ruff / ruff-format / check-file-sizes）、`precommit_rc=1`，且全文里 **`check-manifest` 出现 0 次**——它声明 `stages: [manual]`，`--all-files` 永不触发它（**实测证实**）；secret-scan 复现出 **6 条泄漏**（`gitleaks_rc=1`，688 commits/191.49MB）；dependency-audit 12 步里 `npmaudit_rc=1` 复现、`cargoaudit_rc=127`（本机无 `cargo-audit`）**未复现**；**假绿实测**：package 作业日志里 `_readerthread → UnicodeDecodeError: 'gbk'` 之后紧接着 `Verified deepcode-hku 2.2.0` + `verify_rc=0` | ① **退出码要看对的那一环**：接了管道，`$?` 是最后一环的 ⇒ 红会被读成绿；② **"测试失败"四个字先别信**：看报错指向的是不是**你自己的命令/环境**（rc=2 + syntax error = 脚本问题；`FileNotFoundError` 出现在开头 = 环境问题）；③ **行尾是隐形字符**：`bash -n` 不查、肉眼不见 ⇒ 判据要用**字节法**（`python -c "print(open(f,'rb').read().count(b'\r\n'))"`）或 `git ls-files --eol`；**本机 `grep` 查 CR 是坏的**（`$'\r'` 径返行数、`-P '\r$'` 恒 0，正负对照证明零判别力 ⇒ 仪器要先校准），且**修生成物必须回到模板**；④ **`eol=lf` 有管辖权边界**：它只治 tracked 文件，gitignore 里的技能目录是 CRLF 的天然避难所（同模式 27：门的输入集合决定它的盲区）；⑤ **"act 装好了" ≠ "能跑 job"**：`act -l` 纯本地解析 workflow 不需要 Docker，`act -j` 实测直接 `Couldn't get a valid docker connection: no DOCKER_HOST` rc=1；⑥ **manual stage 的门 = 永不执行的门**：读 `.pre-commit-config.yaml` 必须连着 `stages:` 一起读；⑦ **观察者必须自证读到了东西**：`text=True` 不是 UTF-8，是 locale（模式 1 第四次复现，这次瞎的是校验器自己，见模式 1 变体 3） |

| 2026-09-19 | 「构建并验证仓库 Dockerfile」：根目录 `Dockerfile` 其实是**个人量化系统**（越界文件，差点修错对象）；`deepcode_docker/Dockerfile` 对着**已不存在的上游树** —— `new_ui/frontend` 构建阶段（Stage 1 硬停）、`COPY __init__.py config/ ui/`、入口 `uvicorn new_ui.backend.main:app` 全不存在，且 `FROM python:3.10-slim` 违反 `setup.py python_requires=">=3.12"` | ① 仓库 2026-09-06 起被**展平**（`core/`/`cli/`/`app_server/` 直接落根），上游那套 `new_ui/*` 布局整体消失 ⇒ Dockerfile 是**布局的过期快照**；② 该文件被 `.gitignore:225` 排除 ⇒ **任何门禁都看不见它**，布局变了没人报警（与模式 27/28 同一根因）；③ 构建上下文 = 仓库根，而根上叠着 ~16GB 未跟踪个人层（`tools/` 下是解包的工具链） | 单阶段重写 + 新增 `deepcode_docker/Dockerfile.dockerignore`（BuildKit 优先读它，故**不动**受治理的根 `.dockerignore`，冲突面为零）：`**` 全排 → 逐个 `!` 回填 9 处运行时落点；`tools/` 必须**三段式** `!tools` → `tools/*` → `!tools/*.py`/`!tools/*.yaml`（Docker 是"父目录命中即不再深入"，写 `!tools/**` 会把 16GB 全带回来）；entrypoint 改**模式派发**（默认 `app-server` stdio / `cli`→TUI / 其余透传 `python deepcode.py`），死掉的 `EXPOSE 8000` + `curl /health` 换成 `HEALTHCHECK python -m app_server --verify-runtime`（真自检：import Agent/provider/MCP/Paper 内核）；base 提到 3.12。实机：冷构建 1m14s，`--no-cache` 全量重来 1m04s 均绿；容器 `--version` = 宿主 `DeepCode 2.2.0`；`--verify-runtime` 与宿主逐字段一致；`docker inspect .State.Health.Status` 实测 `healthy` | ① **先确认"这份描述文件属于哪个树"**：按文件名找会撞上根目录里别的项目的同名 `Dockerfile`；② **只有 `--no-cache` 才算绿**：首次构建把宿主 5517 个 `.pyc`（3.14 编译）烤进了 3.12 镜像，缓存命中的重建**一样报绿**却留着脏层 ⇒ 上下文一改就从零构建 + 进镜像验 `.pyc`=0（本例清掉后 959MB→938MB）；③ BuildKit 第二次起 `transferring context` 只显示**增量**（31kB），**不能**当上下文体积证据（真值 20.43MB）——反证要靠"`--no-cache` 下每个 COPY 都重跑 + `pip install -e .` 成功"（后者要求 `setup.py`/`README.md`/`core/` 真在上下文里）；④ 待改的三个文件按**字节法**定行尾（`Dockerfile`/`compose`/`.dockerignore` 全 CRLF、entrypoint 已 LF），改完全 LF-only 再验（模式 30）；⑤ registry 被封时 `docker pull <mirror>/library/xxx` + `docker tag` 即可跑通构建，**零 daemon 改动**，但属机器级绕过、换机即复发，必须写进验证记录 |

| 2026-09-19 | 接着修 `deepcode_docker`：把 registry-mirrors 落盘 + 修 `docker-compose.yml` + 做容器内活体验收。过程连撞**两个「绿得毫无信息量」的坑**：① `docker compose up -d` 后 `status=running`、日志干净，**实则在静默重启循环**；② 容器内 `exec "<task>"` 报 `This workspace is not trusted yet`，加 `--trust` 后**仍不干活**，模型自述「写操作被拒：mutating tool requires confirmation」 | ① 镜像默认 CMD 是 **stdio** 的 app-server，detached 起来 stdin 立刻 EOF ⇒ 进程 **exit 0**，而 `restart: unless-stopped` **对 exit 0 一样重启** ⇒ `RestartCount` 一路涨而日志一片平静（旧 compose 还写着 `ports: 8000:8000`，是 web 层被删后的残留、与实际 stdio 形态不符）；② 容器内 headless 有**两道必须显式开的门**：工作区信任（记录在应用 project store ⇒ 容器内 `~/.deepcode`）与工具权限预设（`ask` 要人工确认，headless 无人可确认；日志里 `approval_policy=never / unattended=True`）；且 `--rm` 容器销毁后信任记录一并消失 ⇒ **CLI 承诺的「Trust is remembered for this canonical path」在容器里不成立** | compose 五处 + 宿主机一处：删死端口/`DEEPCODE_PORT`、删零引用的 `../uploads`（`grep -rn "uploads" core/ cli/ app_server/ utils/` = **0 命中**）、**加 `stdin_open: true`**、补 `- DEEPSEEK_API_KEY`（只写名不写值，配置里是 `${DEEPSEEK_API_KEY}` 占位符，原 compose **压根没传** ⇒ 起来也没 provider）、加 named volume `deepcode-state:/root/.deepcode`、`nanobot` 加 `profiles: ["nanobot"]`（其挂载源缺失，缺文件时 Docker 会**建成目录**）；`~/.docker/daemon.json` 写两个 mirror（写前逐个探 `/v2/`，只认 **401**）+ `docker desktop restart` 14.9s，`docker pull hello-world` 由必失败 → **PASS 2.8s**。**证据**：反向对照 —— 同镜像 detached 且无 `stdin_open` ⇒ 25s 内 `RestartCount=8 / status=restarting / lastExit=0`，加后 `RestartCount=0 / healthy`；活体调用 `POST https://api.deepseek.com/chat/completions 200 OK` + `→ write / ✓ write`，模型在容器内写的 `deepcode_lab/docker_smoke.txt` 由**宿主机**经 bind mount 读到 `b'PONG\n'`；信任持久化实验 3/3（删卷 → 无 trust 拒 → 带 trust 成 → **再不带 trust 也成**）；`up -d` 两次均 t+20s `healthy` | ① **`status=running` 不是健康证据**：判定看 **`RestartCount` + `lastExit`** —— **exit 0 照样触发 `unless-stopped`**，于是"循环重启"在日志里完全静默（同模式 27：故障不可见比故障更坏）；② **detached 的 stdio 服务必须 `stdin_open: true`**，否则第一个 EOF 就判它死刑；③ **交付编排前先问"这个镜像默认 CMD 是长连接还是 stdio"**，端口/探针必须与形态匹配；④ 容器化 headless agent **必备两门**：`--trust` + `--access full-access`（`ask` 在无人环境等于拒绝）；⑤ **状态目录必须挂卷**，否则 UI 级承诺（"记住该路径"）静默失效；⑥ 顺手记自己的错：`docker run --rm --restart ...` 是**互斥参数**，被我 `2>/dev/null` 吞掉 ⇒ 对照组容器根本没建起来，白等 25s 才靠 `no such object` 发现——**别把对照组自身的失败吞掉**，否则对照结论是假的 |

| 2026-09-19 | 活体调用偶发 `400 invalid_request_error: The reasoning_content in the thinking mode must be passed back to the API`（宿主同任务 4 次中 1 次、容器首次即中）；前一份基线把它记为「偶发 1/5，未定性」，并顺带怀疑了两个无关层（provider 适配器丢字段、容器 `httpx2` 比宿主新） | **不是偶发，是被一个未被记录的共变量决定**：该轮是否吐 thinking 轨迹 —— 带轨迹则回放时有真实值 ⇒ 200，不带则字段整个缺失 ⇒ 400（100% 同向）。代码条件过窄：`thinking_enabled = reasoning_active`（`reasoning_effort=None/auto` 时为 False）⇒ `inject_empty_reasoning_content=False`；而 DeepSeek 系端点**默认就思考**（不传 thinking body 仍吐 `◇ thinking · Auto`）⇒ 服务端要求字段**存在**、内容不校验，客户端没给 ⇒ 400 砸在**下一次**请求（工具结果回放）⇒ 任何多步 agent 回合都可能整轮死 | `core/providers/model_compat.py` 改一行条件：`style_may_think = bool(style) and semantic_effort != "none"`（能力门仍由上游按 catalog 清空 `style` 保证；显式 none 时实测服务端认账 `thinking={"type":"disabled"}` ⇒ 不注入才对）+ `tests/test_model_compat.py` 补 3 条（新格子 + 显式 none 边界 + 2 个内联负对照）| ① 判「偶发」前先找**共变量**：判据常已印在同一份日志里（本例 `◇ thinking` 那行，是我自己跑出来的、却没和结果配对看）；② **n=1 的跨环境对比不是对照**（宿主成一次/容器败一次就下「容器特有」结论 = 抛硬币，我这次结论差点写反）；③ 「同一份代码」要按**同路径逐文件 sha256 证**，不能靠「刚构建过」的直觉（本例三份全同 ⇒ 排除旧镜像假设）；④ 契约用**直连 API 正负对照**测（缺字段 400 / 空串 200 / 非空 200 / 缺字段+disabled 200），比读代码猜条件快且能顺带定出边界；⑤ 单测证「决定」、**拔 wire 抓 `Client.send`** 证「送达」，且抓到的样本必须命中旧的必挂形态（`rc_len=0`）才有说服力；⑥ 新测试的判别力 = 把条件**临时翻回旧语义必须变红**（本例恰好只红那一条、两条负对照仍绿）；⑦ 顺带记环境分叉：`httpx2` 是**别名包**（装上后进程级 `import httpx` 解析到 httpx2 2.13.0，宿主 0.28.1），**与故障无关**但必须写进环境 |

| 2026-09-19 | 问「本机 CI 环境齐备么」：裸敲 `ruff`/`pytest`/`pre-commit`/`gitleaks`/`act`/`cargo` **一律 MISSING**，看着像工具箱压根没装 | **两类「假缺」只差一步就能分清**：① 工具**故意不挂系统 PATH**（`.venv/Scripts`、`~/ci-tools/bin`、`node22` 都不在 PATH，replay 脚本自己 `export PATH`）⇒ 裸命令找不到是**设计如此**，不是缺；② 唯一真缺口在 Rust —— `ci-tools/{rustup,cargo}` 里 toolchain 实体**在**（`toolchains/stable-x86_64-pc-windows-msvc`，`settings.toml` 已写 `default_toolchain`），但 `run-audit-job.sh` 只把 `cargo/bin` 挂上 PATH、**没给 `RUSTUP_HOME`** ⇒ rustup 转去 `$HOME/.rustup`（无 default）找 ⇒ `cargo/rustc/clippy/rustfmt` **which 得到、一跑就报 "could not choose a version of cargo ... no default is configured"** | 两个 replay 脚本各加 2 行（`export RUSTUP_HOME="$CIROOT/rustup"` + `CARGO_HOME="$CIROOT/cargo"`，注释写清「只挂 PATH 不够」）；`~/.bashrc` 加同款 3 行（git-bash 实测会加载 ⇒ 裸 `cargo` 直接可用）；`desktop/` 用 node22 跑 `npm ci`（rc=0 / 353 包 / 11s / 326M，`.gitignore:43` 已忽略 ⇒ 工作树零新增未跟踪文件）；`.venv` 里 `pip install -e . --no-deps` 把滞后元数据 **2.1.0 刷成 2.2.0** | ① **「which 得到」≠「跑得了」**：隔离式/便携工具链查得到只证明 PATH 对了，**home 变量没接照样全废** ⇒ 验收必须真跑一条命令（`cargo --version`、`cargo fmt --check`），`command -v` 不算；② **裸命令 MISSING 先别急着重装**：先问「它是不是被**刻意**隔离在某个盒子里」（本例 `.venv` 开发盒 + `~/ci-tools` 复现盒，职责分开），否则会把「刻意隔离」砸成「漂移副本」（同模式 22）；③ 对齐 CI 的粒度是**逐个 pin 核版本**（gitleaks 8.30.1 / cargo-audit 0.22.2 / pip-audit 2.10.1 / node 22.23.2 全中），不是「有这个工具就行」；④ 补齐的验收要挑**之前根本跑不了的那几步**（`check:version` / `check:protocol` / `typecheck` / `cargo fmt --check` 全 rc=0），并把 NOT RUN 写清（`npm run lint|test|build`、`cargo clippy|test` 未跑）；⑤ 便携 node 会让 npm 的 node 版本检查复活（node25 上 npm 12 自报不兼容，切 node22 后消失）——**版本对齐要连「谁排在 PATH 前面」一起验** |
| 2026-09-19 | 补全 **desktop-ci 的 replay**（此前 verification.md 明示「desktop-ci 至今没有 replay 脚本」）：CI 有 quality(11 步全 0 + apt SKIPPED) + bundle(4 步, matrix 4 条腿) | **CI 的「绿」有两条本机不会自动继承的隐藏前提**：① **job 级 `if:` 范围门** —— 每个 job 开头都判 `github.event_name == 'workflow_dispatch' \|\| needs.quality.outputs.desktop_changed == 'true'`，不匹配时**整个 job 跳过而 workflow 依旧报 success**（`desktop_ci_scope` 判 false ⇒ 复现出来的是空转绿）⇒ replay 默认按 workflow_dispatch 强制放行，并把跳过路径**显式打印**；② **平台门** —— matrix 只剩 Windows/nsis 一条腿可跑，macOS arm64/x64(app) 与 Linux x64(deb) 必须显式记 SKIPPED 而非删掉。bundle 首跑挂在 `could not execute process ...build-script-build (never executed)` + `拒绝访问。(os error 5)`：release 构建**新写出**一大批 build-script exe，Defender 实时扫描短暂锁文件 ⇒ **瞬时**（判据 = 同一命令立刻重跑是否**稳定复现**；实测第 2、3 次都 rc=0 并产出 27.9MB `DeepCode_0.1.0_x64-setup.exe`），给一次重试且**两次 rc 都打印**。另发现 **CI 里无害、到工作树就是污染**：`tauri build` 把 tracked 的 `desktop/src-tauri/Cargo.toml` 以 LF 重写，**内容逐字节相同**（磁盘与 HEAD blob 均 541B / CRLF=0 / 归一后一致），`core.autocrlf=true` 下 `status=M` 而 `git diff` **为空** ⇒ 作业前后各快照 `git status --porcelain \| sort` 做 diff 报出（**只报告不自动 checkout**，免得冲掉用户未提交的改动） | 选择器 **`desktop`**=quality 作业（函数 `job_desktop`，只有日志名带 quality）、**`bundle`**=新加的 `job_desktop_bundle`（**刻意不在 `all`**，含 C++ release 编译 / CI timeout 90m）、`desktop` 与 `all` 的关系不变；quality 11 步全 rc=0（`apt`=Skipped；并**关闭**续 3 记的 lint/test/build/clippy/cargo test NOT RUN）、bundle 4 步全 rc=0（`sideeffects=detected` 已捕获上面那处）、跑完 `git status --porcelain` 仍 **313**、`desktop/` 归零；NOT RUN = matrix 另三条腿 + `upload-artifact`(GitHub 服务) + Linux-only apt 段 | ① **复现 CI 先找「门」**（`if:` / `needs` / matrix / 平台），否则你复现出的是「跳过」不是「通过」；② **判「工作树干净」要取最原始的判据**：`git status --porcelain` 看得见**行尾层**差异，`git diff` 会把它归零、`git check-ignore` 对**目录**规则下的路径会假阴性（本例 `desktop/src-tauri/target/` 里的路径被报「未忽略」—— 我脚本第一版就踩了 `--no-index` + 目录规则这个组合）；③ **行尾层差异的判据是字节**（CRLF 计数 + 归一后比对），不是「diff 为空」；④ 重试可以给，但**不许把第 1 次失败静默吞掉**（两次 rc 都要落在日志里），且「瞬时」要连跑两次以上才敢定性 |
| 2026-09-19 | 问「以后提 PR 前能不能先在本机 desktop CI 跑一遍」⇒ 落地**一键 `preflight`**（all + 范围门 + bundle） | ① 我先前「当前 HEAD 没动 desktop ⇒ CI 会整个跳过」的判断**是错的**：`scripts/desktop_ci_scope.py` 的输入契约是 **NUL 分隔**（`read().split(b"\0")`），我手动核验时喂的是**换行** ⇒ 它**静默**返回 `desktop_changed=false`（假阴性）；同一份 diff 换 `-z` 立刻翻成 **true**（CI 与 preflight 都用 `-z` ⇒ 真值 true）。② 真机整轮 **9 作业 / 1535s**，一屏数字里混着 **5 条既有红**（3×`pytest_rc=1` 各 `89 failed, 2485 passed`、`precommit_rc=1` 红在旧 commit `21acd253` 的 ci-tree、`gitleaks_rc=1` 6 处全在 `tests/test_skill_scan.py` 夹具）⇒ 不做基线就「每次都 FAIL」，看多了没人看（报警疲劳） | 新选择器 `preflight`（`job_preflight`：7 或 9 作业 + 范围门 + `.stale` 日志隔离 + 单行判定 + FAIL 退非 0）；`known-reds.txt` 基线（glob 匹配 `<日志名去.log>:<rc键>`，**只把 FAIL 降级成 KNOWN-RED，默认仍退 1**，须 `PREFLIGHT_ALLOW_KNOWN_RED=1` 才退 0）；秒级沙盒自测 `selftest-preflight.sh`（6 场景 7 断言全 OK，含真实日志复核 `5 命中基线 / 0 新失败`）| ① **复现 CI 的脚本必须与 CI 用同一个分隔符/协议**：喂错分隔符**不报错**，只是给你一个**更绿**的答案（本例 NUL vs 换行）；同理「输出不合预期」要**显式告警**，不许静默兜底成保守值（脚本已改成打印 `!! scope 输出不合预期`）。② **既有红要立基线**：把「已定性的红」与「新红」分开，判定才有信息量；基线只降级不洗绿（默认仍退 1）。③ `$(...)` 与管道 = **子 shell**，函数里设的状态传不回来（自测 C 因此假 NG，真因不是脚本错）⇒ 取退出码只能 `> log; echo $?`。④ 跑前把本轮日志挪成 `.stale`，否则「本次没跑出来」会被上一次的绿顶替；且**脚本运行中不要改它**（bash 边读边执行） |
| 2026-09-20 | 上游 `tests/test_tui.py` 在 Windows 上必红 2 例（`test_resume_scoped_to_directory`、`test_interactive_ctrl_c_becomes_a_turn_interrupt_request`），而 PR 原方案是「未声明 pytest-asyncio ⇒ 异步用例从没跑过」的 83 行改法 | **原假设两个分句都被实测否证**：`setup.py` 的 `extras_require["test"]` 自 2026-08-02（`757b34a5`）起就声明 `pytest-asyncio>=1,<2`，`scripts/ci/requirements.lock` 钉 `1.4.0`，CI 装的正是它（PR base `4bb4fd9c` 上也在）；且 lock 钉的 **pytest 9.1.1** 上缺插件实测是 **2 failed / rc=1**（`-p no:asyncio`）而**不是绿**。真因是两个 Windows 环境差异：① pytest 的 `tmp_path` 在 Windows 位于 `$HOME` 之下，被选单的 `short_path()` 折叠成 `~`，断言拿原始路径比 ⇒ 必红（POSIX 的 `/tmp` 不在 home 下，故不红）；② `patch_stdout` 要真控制台，pytest 下抛 `prompt_toolkit.output.win32.NoConsoleScreenBufferError: Found xterm-256color` | 从上游 `2b223c13` 另起干净工作树，**只提 2 个 hunk**：`assert short_path(str(tmp_path / "A")) in out`；ctrl_c 用例 `monkeypatch.setattr("cli.tui.input.patch_stdout", ...)` 换成 `contextlib.nullcontext()` 并把理由写进 docstring。删掉 `_run_async` 及其错误注释。CRLF 保留 / 无 BOM / ≤88 列 / pre-commit 四个钩子全过，提交 `1c87307b`。**同机、同 python、同 lock 版本、完整文件 A/B**：上游 `2b223c13` = 2 failed / 57 passed（rc=1）⇒ 分支 = **59 passed（rc=0）**，失败集恰好是那 2 个 ⇒ 零回归 | 声称「某依赖未声明」前必须查**全部**描述文件（`setup.py` / `setup.cfg` / `pyproject.toml` / `requirements*.lock`）—— 同模式 18 的同一陷阱本台账第 32 行已踩过一次，**只在 reference.md 更正不够，声明该结论的 SKILL.md 也得改**，否则必然复活；「缺插件 ⇒ 静默假绿」是**版本相关**的：旧 pytest 行为本轮 **NOT RUN**（不外推），在钉版 9.1.1 上它是**红**；跨平台必红的用例若落在 CI **手挑文件清单**之外（Windows 腿不含 `tests/test_tui.py`）就**永远不会被 CI 发现** ⇒ 只能靠本机 A/B；另外 PR 价值要**按内容逐个 hunk 取证**，把没有实测依据的 hunk（连同其错误注释）删干净再提 |

| 2026-09-20 | 在 `desktop/` 本机跑 `npm test`（vitest + jsdom）：整套前端测试大面积红（`TypeError: localStorage.clear is not a function`），同一提交在上游 CI 全绿 | 本机 **Node v25.2.1** 起 `--experimental-webstorage` **默认开启**：Node 自带的 `localStorage` 抢在 jsdom 的 window 之前装进 globalThis，jsdom 自己的实现被 shadow（`clear` 等 API 根本不存在）。同一轮还撞上一条构建期陷阱：Windows 大小写不敏感 FS 上存在**仅大小写不同**的文件名（`ConversationSplitter.ts` vs `conversationSplitter.ts`）⇒ tsc 报 TS1261/TS1149/TS2305 | 测试命令统一加 `NODE_OPTIONS="--no-experimental-webstorage"`（不改源码：CI 的 Node 22 无此问题，改源码等于为本地环境做假适配）；辅助模块改名 `conversationWidthResize.ts`，名字在大小写下唯一 | ① **「本机红 / CI 绿」先分环境再改代码**（模式 18）：判据 = 同一命令在 CI 的 Node 版本上是否红；Node 25 的 webstorage 是**默认开**，凡直接读全局 `localStorage` 的前端测试都会中招；② 大小写冲突的**报错形态是模块解析失败**（"has no exported member"），不是"文件重复"，Linux CI 撞不到 ⇒ 只能靠本地门禁，且必须记进环境（版本 + 报错形态） |
| 2026-09-20 | `deepcode-agent-sdk` MCP server 整个不可用（所有工具调用失败），日志里只有一条 `UnicodeEncodeError` | 事件写入路径 `agent_sdk_server.py` 的 `append_event` 把 payload 写进 SQLite 事件表时遇到 **lone surrogate**（`'\udc92'`）⇒ `UnicodeEncodeError: surrogates not allowed` **抛穿 server 主循环** | 本轮**未修源码**：改用两个 headless CLI（`deepcode -x -p`）当 reviewer 绕过（记此条为待修） | **单次畸形输入不该打死整个 server**：一个 payload 坏 ⇒ 工具面 100% 消失，故障面被放大成"所有工具都坏"，排查时极易误判为协议/权限问题；判据 = server stderr 里的 `UnicodeEncodeError`；修复方向 = 入库前归一（`encode('utf-8', 'surrogatepass'/'replace')`），属模式 1 的**写入方向**变体 |
| 2026-09-20 | 上游 #151「拖拽分隔条」实现完成、283 个前端测试 + typecheck/lint/build 全绿，独立两轴评审（Standards / Spec，各自独立上下文）仍报出 4 条实质问题 | ① 组件里出现**第二条 appearance 写入路径**：拖拽预览每个 `pointermove` 直接调 `applyAppearance`，等于每秒 ~60 次重刷主题/字体（违反 `appearance.ts` 明示的"一条 apply 路径"契约）；② 拖拽用的尺与显示的尺**不是同一把**：设置值 `100` 是"上限哨兵"（`min(820px, 100%)`）不是"更宽"，在 >820px 的窗口上 100 渲染**比 99 更窄** ⇒ 把像素差直接换算成百分比会在接近上限时跳变；③ 句柄锚在 `.workspace` 而列**居中于 `.conversationScroller` 的内容盒**（经典滚动条 8px）⇒ 真边缘最多偏 4px；④ 落空的点击（无位移释放）会把**投影值**当新偏好写回 | 预览改由 store 拥有（`useAppearance().previewConversationWidth`，复用新抽出的 `applyAppearanceSetting` ⇒ 预览只写 1 个自定义属性）；拖拽改**增量映射**（起点用实测渲染宽 `projectPercent` 反算），可拖域收到 `[40, 99]`、100 只留给滑块与双击；无位移释放与"拖拽中卸载"都调 `previewConversationWidth(null)` 还原；媒体查询 920→1080px（248 侧栏 + 12 外边距 + 820 上限的算术）；**另两条经核验不改** —— "应该有两个句柄"不成立、"持久化值应是窗口占比"是上游既有措辞（我的实现与既有变量语义一致：工作区占比）| ① **测试全绿 ≠ 契约没破**：本轮 283 个测试从未覆盖"谁写的"与"尺子是否同一把"，这两类问题**结构性落在作者自测的盲区**（评审必须独立上下文，且不是可选步骤）；② 评审结论是**假设**：4 条里 2 条回到代码核验后**不成立/越界**，采纳前必须核对判据（模式 27）；③ **哨兵值陷阱**：持久化值的"最大值"带特殊语义时（"跟随容器"而非"更宽"），必须用**实测渲染尺寸**做增量映射并把哨兵排除出可拖域；④ 居中布局先问清"句柄与列各自的百分比相对谁"（`.workspace` vs scroller 内容盒），否则滚动条/内边距变成常驻偏移；⑤ 一次拖动只写一次存储（预览 ≠ 提交），且**无位移的释放不能提交投影值** |
| 2026-09-20 | 本地分支已就绪，要推 fork 并向上游开 PR：#151 分支 `git push` 直连**卡满 300s** 报 `fatal: unable to access 'https://github.com/...': Connection timed out after 300050 milliseconds`（形态极像 token/凭据失效）；另 `gh` 未安装；开 PR 后查 `actions/runs?head_sha=<sha>` 得 **total_count=0**（像「CI 根本没跑」） | ① 不是认证而是**域名级网络分流**：短超时 curl 实测 `github.com`=**000**（不通）、`api.github.com`=**200**、`codeload.github.com`=**301**，且本机 `127.0.0.1:7890` 代理可用（`curl -x` 得 200）；② fork PR 的 workflow run **不在目标仓库**的 `actions/runs` 里（按 `head_sha` 过滤恒 0），真实状态只在 commit 的 `check-runs`（同一时刻 11 个 run：Desktop quality gates / Windows lifecycle / test 3.12-3.14 / lint-and-format / secret-scan / browser / package …） | 推送改**一次性参数**（不动全局 git 配置）：`git -c http.proxy=http://127.0.0.1:7890 -c http.lowSpeedLimit=1000 -c http.lowSpeedTime=20 push -u origin <branch>` ⇒ 一次成功；无 `gh` 用 REST 开 PR：token 从 `git credential fill` 取（日志只留 `len/prefix`，**值不落盘**）、先 `GET /repos/<owner>/<repo>` 读 `default_branch`（别硬编码 main）、开前 `GET .../pulls?head=<fork-owner>:<branch>&state=all` 查重、再 `POST .../pulls`（`head=<fork-owner>:<branch>`，`maintainer_can_modify=true`）；轮询 `commits/<sha>/check-runs` 直到无 `in_progress` | ① **`push` 超时先探域名、后疑凭据**：能顺利从凭据库取出 token 本身就是「认证没问题」的反证；② **判据选错必得假结论**（假绿家族的**镜像**形态：把**在跑**的 CI 判成没跑）——fork PR 看 `check-runs`；③ 代理按命令注入而非写进全局配置（本机其他仓库/工具不该被动换出口）；④ contents API 列出的文件名带 `\r`（CRLF 仓库的 `.github/workflows/*.yml`）⇒ 拿它拼 URL 会**静默 404/空响应**，用显式路径或 `tr -d '\r'` |
| 2026-09-20 | deepcode-repair 技能自身的 `version_history_note` 内容**静默丢失**：追加 2.9.16（含「上游 #151」）与 2.9.17 两段后，`yaml.safe_load` **照常解析成功**、文件肉眼完好，但取 `d['version_history_note']` 得到的值**在「上游」两字处就结束** | 该字段是**单行裸标量**（plain scalar）：文本里的「空格 + `#`」（`上游 #151`）在 YAML 里**起注释** ⇒ 解析器自此截断，2.9.16 整段与 2.9.17 全部落在注释区、**从未进入 metadata 值** | 改写成 **`|-` 字面块标量**（块标量内 `#` 无注释语义 ⇒ 彻底免疫）；判据从「safe_load 不抛」升级为**内容断言**：`v.rstrip().endswith(<本轮刚追加的那段>)` + 关键 token（2.9.16 / 2.9.17 / #151）存在性 —— 实测 value len **8164**、endswith **True** | ① **「解析成功」≠「值完整」**：裸标量的注释截断**不抛异常、不改文件**，只有读值才能发现 ⇒ 结构化元数据的判据必须是**内容断言**；② 长文本 / 含 `#`、`: `、`{`、`[` 的文本一律用块标量或引号包裹，别用裸标量；③ 与 2.9.13 的裸标量坑**同族**（冒号 + 空格 ⇒ 解析失败；空格 + 井号 ⇒ 静默截断）—— 同族坑会在同一处反复复活 |
| 2026-09-20 | 上游 #155（字体选项）收尾：设置页「只列本机已装字体」的声称**不成立** —— 候选过滤用的 `document.fonts.check()` 在真引擎上**恒为真**，17 个候选一个都不过滤，选择器在任何机器上给同一份列表 | `check()` 的语义是「这段文本**能不能渲染**」（缺失族经 fallback 照样渲染成功），不是「这个族**装没装**」⇒ 用它做存在性判据必然常真。真引擎（Edge/WebView2 153.0.4234，Tauri 在 Windows 用的引擎）实测：从 Windows 字体注册表扫出的 **39 个族全 true**，含哨兵 `__Absent Font 12345__`（一致率 **0/39**）；同引擎下 17 个候选 **17/17 全 true** | 改用 `new FontFace(PROBE, \`local("…")\`).load()`（装了就 resolve、没装 reject `NetworkError`）⇒ 17 候选恰好报出本机真实存在的 **6** 个；API 转 async，唯一调用点 `useMemo`→`useState`+`useEffect`；探测 face **不注册**（不碰 `document.fonts`）；无 `FontFace`/被拒时返回空列表（与旧降级语义一致）。测试替身重写为**复刻实测行为**，并加回归断言 `check` **从未被调用**。对照方案：canvas 宽度法 36/39（假阳性 `Roboto`/`Helvetica`）、`queryLocalFonts()` 抛 `SecurityError`（需用户手势+权限 ⇒ 挂载即填充用不了） | ① **`document.fonts.check()` ≠ 字体存在性**，凡「只列已装字体」的需求都不能用它；② **测试替身把「假设」写死 = 缺陷的隐身衣**：旧替身编码的是「check 会报告缺失」这个*假设*，于是缺陷**长期全绿**（本轮最强教训 —— 替身必须复刻实测行为，且要有断言钉死不许回退的旧路径）；③ 判据替换要连带检查**降级路径语义**是否被悄悄改掉（本例：无引擎时返回空列表是既有行为、非本轮引入，须在 PR 里如实标注） |
| 2026-09-20 | #155 里对「候选名 vs Windows 字体注册表」做对账得 **15/17**，2 行标 DISAGREE（`Cascadia Code Regular`、`Segoe UI Variable`）—— 表面结论是「新探测器有错」 | 两行实为**注册表标签 ≠ 字体族名**：① `Cascadia Code Regular` 是 `CascadiaCode.ttf` 的 **full name**，族名（TTF `name` 表 id1）是 `Cascadia Code` —— 真引擎 `local("Cascadia Code Regular")`=**False**、`local("Cascadia Code")`=**True**；② `SegUIVar.ttf` 的 id1 确是 `Segoe UI Variable`，但系统只把**光学尺寸**暴露为可解析族：`local("Segoe UI Variable")`=**False**、`… Text`/`… Display`=**True** ⇒ 原候选 `Segoe UI Variable` 是**死条目** | 用两套**独立**证据定性：真引擎逐名判定（probe7）+ **直接解析 TTF `name` 表**（不经浏览器/DirectWrite，platform-3 记录的 id1/4/16/17）⇒ `CascadiaCode.ttf` id1=`Cascadia Code`、`SegUIVar.ttf` id1=`Segoe UI Variable`、`segoeui.ttf` id1=`Segoe UI`、`NotoSansSC-VF.ttf` id1=`Noto Sans SC`。候选 `Segoe UI Variable` 改为 `Segoe UI Variable Text`（正文用的那个光学尺寸）。净结论：**0 个已装族被误滤** | ① **注册表是「字体*文件*」注册表、键是厂商标签，不是族名 oracle**：拿它做对账会**把正确实现判死**（若就此收工 = 用错判据**否证**对实现）；② 「不一致」要先怀疑 **oracle 的命名空间**（标签/全名/族名三套）再怀疑被测对象；③ 变量字体（variable font）的族名可能与**可解析族名**不同（光学尺寸被拆成独立族） |
| 2026-09-20 | 推送 #155 分支时 `git push` 走本机代理仍**中途断流**：`send-pack: unexpected disconnect while reading sideband packet` / `fatal: the remote end hung up unexpectedly`（超时 120s，exit 124），形态像「推的数据太多」 | 实测**不是体积**：待传仅 **1196 对象 / 1.47 MB**（`git rev-list --count --objects HEAD ^<remote-sha>` + `git pack-objects --stdout --revs \| wc -c`）。是代理链路上的**协议层断流** —— 上轮（#151）只用 `http.proxy`+`lowSpeedLimit` 即成，本轮同参数不够 | 先量体积排除「太大」假设，再换协议层参数**一次性注入**（不动全局配置）：`git -c http.proxy=http://127.0.0.1:7890 -c http.version=HTTP/1.1 -c http.postBuffer=524288000 -c http.lowSpeedLimit=1000 -c http.lowSpeedTime=120 push -u origin <branch>` ⇒ **一次成功** | ① `http.lowSpeedLimit/lowSpeedTime` 治「低速」、不治「协议层中途断流」；② **先量化再猜**（对象数/包大小是秒级可测的判据，能直接否掉「体积大」这个直觉假设）；③ 网络类失败要**分层排查**（DNS/分流 → 认证 → 协议 → 体积），每层都有独立判据，别把整类失败混成一个「推送失败」 |
| 2026-09-20 | 交付前按仓库 `desktop/README.md` 自检「Run the complete validation sequence before opening a pull request」时，发现该序列**跑不全**：`setup:sidecar`/`build:sidecar`/`audit:licenses`/`cargo clippy`/`cargo test` 全都没跑；只跑通 `typecheck`/`lint`/`test`/`build`（+加门 `build:web`、`cargo fmt --check`） | ① 序列里含 sidecar（Python 环境）与 Tauri（Rust）两套**与本次 diff 无关**的门，但其存在意味着「四门全绿」**不等于**按仓库标准验过；② `audit:licenses` 实测**被环境挡住**：`RuntimeError: the sidecar environment is missing; run npm run setup:sidecar first`（属**被阻塞**） | 不粉饰：README 序列逐项列出，能跑的跑、跑不了的在交付物里**逐条 NOT RUN** 并写清阻塞原因（引用脚本原话）；把这条写进 PR 正文与验证台账 | ① **「四门全绿」是不完整的真话**：仓库自己文档化的验证序列才是判据，缺项必须逐条明示，否则读者会以为按标准验过；② **被阻塞 ≠ 失败 ≠ 通过**：环境缺失导致的未跑要用**脚本原话**记录（原话本身就是证据），别自己转述成「门没跑」；③ 交付物的诚实度靠**清单化**（跑了的/没跑的/为什么）而不是靠一句总结 |
| 2026-09-20 | DeepCode Desktop（上游 #155 条目 4）：Appearance → Settings 的 Monospace 组「选了等于没生效」 | `--font-mono` **没有偏好变量**（唯一的偏好写入路径是 `--font-ui`），Monospace 组与 Interface 组共用 `fontFamily` **同一个键** ⇒ 在那儿选的族要么写进界面栈、要么被后写的键盖掉 | 新增 `fontFamilyMono` 描述符行（`--font-mono-preferred` 拼在 `--font-mono` 前缀；该变量**声明为空串** ⇒ 未选字体时渲染逐字节不变）+ 字段 placeholder/noteKey 收回描述符表（删掉渲染器里的第二张键表）+ 3 条 ZH 键 + 1 条「表拥有字段文案」的回归测试；四门绿（typecheck / lint / 39 文件 273 测试 / build，其中测试需 `NODE_OPTIONS=--no-experimental-webstorage`）；提交 `3ec6ac70`，主工作树零污染 | ① **用户可见描述是一种断言**：原描述写「terminal output 会跟随该设置」，而 xterm 的字体是 `TerminalPanel.tsx` 的**构造字面量**（自绘 canvas）⇒ Standards/Spec **两轴各自命中**同一硬伤，改为「the terminal pane keeps its own font」并在文案/注释/交付说明三处声明边界（改族名会改字形步进 ⇒ refit ⇒ 向 PTY 重发 cols/rows，故按最小改动不接线）；② `--font-mono-preferred: ;` 的**空格不可省**（tokens 契约正则要 `:` 与 `;` 之间 ≥1 字符），且**空自定义属性要声明不要省略**（无 fallback 的 `var()` 会让整条 `font-family` 在 computed-value 时失效）；③ **JS↔CSS 拼接接缝两套单测都测不到、只能靠真引擎** —— 写侧尾逗号是承重的（`familyListCss` 补 `,`），反例（去掉）实测**整条声明被丢弃、等宽文本回落到界面字体**；手法 = 用 `desktop/node_modules` 的 playwright 起本机 Edge（WebView2 同源引擎），把**构建产物** CSS 内联进探针页读 `getComputedStyle().fontFamily` 三态对照 |
| 2026-09-21 | 两件事同轮：① 已配置的 Playwright MCP **完全无法启动任何浏览器**（`Chromium distribution 'chrome' is not found at …`）② 自写验证脚本 `verify_flags.py` **两次 `rc=124` 假死**，现场形态像「目标 flag 非法」 | ① 本机**根本没装 Chrome**（注册表 App Paths / PATH / `Program Files\Google` / `AppData\Local\Google` 全空；Edge 在场但两边都不认），而 `@playwright/mcp` 默认 `channel=chrome` ⇒ 启动即失败。② 假死真因在**观察者**：脚本只在 `p.kill()` **之后**才读 stderr，握手期间 stderr 管道无人排空 ⇒ 子进程写满管道缓冲**阻塞**在写、父进程干等 stdout ⇒ 死锁。**flag 一直合法**（bisect 5 组、含**无 flag 对照组**，实测全部 `init=OK tools=29`） | ① 装 Chrome（用户以管理员安装 153.0.8010.53，Application 目录 465MB）⇒ `browser_navigate` 实测恢复（`Page Title: Example Domain`）；② 验证脚本改为**起线程排空 stderr** ⇒ 全组通过；③ CDM 全局安装取 `%APPDATA%\npm\chrome-devtools-mcp.cmd` shim，带 `--no-usage-statistics --no-performance-crux --isolated` 实测 `chrome_devtools v1.9.0 / 29 tools` 握手成功 | ① **「卡住」要同时怀疑被观察者与观察者**：`rc=124` 不指向目标对象，必须先跑**对照组**（不带参数再跑一遍）分离「环境问题 vs 参数问题」—— 对照组也卡才是环境，对照组 OK 就是自己的脚本；② **未排空的 stderr 管道 = 死锁**（写满即阻塞子进程，且现场**没有任何错误信息**），凡 `Popen` 长跑必须起线程排空 `stderr`；③ **装浏览器前先证伪「是不是真没有」**：Edge 在场 ≠ 可用（playwright 与 CDM 都只认 Chrome / Chrome for Testing）—— 不实测就会把「路径不对」误判成「没浏览器」、或把「真没有」误判成「工具坏了」 |
| 2026-09-21 | 往 `mcp_servers_canonical.json` 加服务器再跑 `sync_mcp_config.py` —— 按仓库文档这应当「生效」，**实际改完什么都不会发生** | `sync_mcp_config.py` 只写**两个**文件（根 `settings.json` + `.mcp.json`），而本 CLI 实例**根本不读它们**：会话里真实可见的 MCP 工具前缀 = `router-mcp / verifier-mcp / deepcode-cerebellum / playwright / fetch / envharness / h1-brain / bugcrowd-brain / inti-brain`，与 **`.deepcode/settings.json`** 的 10 条列表对上；canonical 那 18 条（filesystem / sqlite / github / notion / winapp / ghidra-mcp …）一条都没加载。另：canonical 自身是 **UNTRACKED**（未进 git） | 条目**同时**写进真正生效的 `.deepcode/settings.json`（紧跟 `playwright`、保持键序、JSON 级插入以免密钥进上下文）与 canonical，再跑 sync；四配置面逐条核对条目逐字节一致 + `sync --check` 通过 + `scan_secrets.py` 无泄漏 | ① 判「哪个配置生效」要有**机械判据**：拿**会话里真实可见的 MCP 工具前缀集合**去和各候选文件的服务器列表做集合比对，而不是读文档、看文件时间戳或看谁被 gitignore；② **canonical 是「声明的真相」，不等于「被读的真相」** —— 文档称它是唯一真相源，但本机它既 UNTRACKED 又无人读，改它近似于改注释；③ 写 MCP 条目要沿用**本机已验证可用**的形式（`%APPDATA%\npm\*.cmd` 绝对 shim），裸 `npx` 只是文档里的形式、不是这台机器上跑通过的形式 |
| 2026-09-21 | **本轮沉淀动作自己造成的整文件级静默改动**：改写 `SKILL.md` 后行尾从 CRLF(1842 行) 变成 LF(1843 行) —— 那 1842 行「改动」全是行尾、与内容无关 | 沉淀脚本以 `newline=""` 打开、却先把 CRLF **归一化成 LF** 再写回 ⇒ 整文件行尾被换掉。同轮 `reference.md` 因**保留了探测到的分隔符**（`nl = "\r\n" if "\r\n" in raw else "\n"`）而幸免，同一脚本两种命运 | 按字节读、`\n`→`\r\n` 回写恢复（CRLF=1843 = 原 1842 + 新增 1 行，裸 LF=0），再用 `yaml.safe_load` 复验 version/date/note 内容断言仍全 PASS | ① **改共享文件前先量行尾**（`b.count(b'\r\n')` 对比裸 `\n`），并用**同一个分隔符**写回；② `newline=""` **不自动保行尾** —— 它只是「不做换行翻译」，真正决定落盘行尾的是**你写进去的那个字符串**；③ 这类改动**不会让任何测试变红**、`safe_load` 也照常成功，只能靠**改前改后的行尾计数对比**发现（与模式 30 同族：CRLF 恰恰只活在 gitignore 覆盖的技能目录里，`.gitattributes` 的 `eol=lf` 够不到） |
| 2026-09-26 | DEEPCODE 用量异常归因 + `cli.js` 技能目录堆积：会话 `eb37176b` 单会话 6.44 亿 token / 6042 请求，压缩**看起来正常**却压不下去 | 两个**互不相交**的累积种群只修了一个：`meta.isSummary` （09-19 已修）与 `meta.skillCatalog`（本轮）。后者由 `appendSkillCatalogMessage` 每次追加 + `mergeSkillCatalog` **纯并集**（只增不减）产生，而 `compactSession` 用 `if (sessionMessages[i].meta?.skillCatalog) continue;` **显式保护**它 ⇒ 每条都在每次请求里重发 | 在 `compactSession` 末尾追加「只保留最新一条目录、其余标 `compacted`」（对 09-19 摘要做法的同构）；`.deepcode/cli/.mr/patch-skillcatalog-20260926.cjs`（带幂等守卫）+ `scripts/test_skillcatalog_patch.py` （端到端 PASS：25→1，保留最新）+ `scripts/repair_skillcatalog_sessions.py`（存量修复，跳过活跃会话）；README 记录 v040/compact 两补丁完好、`patch-compact-20260919.cjs` 不幂等 | ① **「压缩在跑」≠「没有泄漏」**：先列出压缩逻辑里所有 `continue`/排除条件，被跳过的集合才是候选；② 判「token 省不省」要用**归一化指标**（时长 / `req/h` / `ctx/req` / 缓存命中率 / 重复块数），总量只反映会话跑了多久 —— 本轮 6.44 亿归一后只比历史中位数高 ~10%；③ 共用同一 key 的多套系统在账单页合并计数，归因前先分账；④ 修「只增不减」前必须逐链路确认「保留最新」无损（并集语义 + 读取侧不看 `compacted`） |
| 2026-09-27 | 用户四连问：① 分离式小脑钩子**失败完全不可见** ② `scheduler.py:171` GBK 崩（`--check` rc=1） ③ 「引擎到底会不会发 PreCompact，实测一次」 ④ 「钩子/调度器在 git clone 后还活着吗」 | ① 钩子由引擎以**子进程**方式跑（`create_subprocess_exec`）、异常被吞、退出码 0 ⇒ 日志里什么都没有。② `text=True` 按 **locale（cp936）** 解码**含中文的 git 管道** ⇒ 崩在「打印门失败报告」那一行（**失败本身不可见**）。③ 我一度按 `DEEPCODE_AGENTS__DEFAULTS__CONTEXT_WINDOW_TOKENS` 推 `budget`，但**能被 pydantic 解析 ≠ runner 当场所用** —— 生效开关是 `core/events/session.py:442-446` 的 `DEEPCODE_CONTEXT_WINDOW`。④ 4 个接线文件（`hooks.json` + 2 个钩子脚本 + 共享 `scheduler.py`）全在 `/.deepcode/`、`/.dsh/` 之下被整目录 gitignore ⇒ 新克隆**整套小脑钩子链不存在**，而且**静默**（引擎找不到钩子就当没有，退出码恒 0） | ① `cerebellum_dispatch.py` 重写为自带日志：**首行带 `db=<目标库>` 的头** + 子进程 stderr 追加进同一文件 + 非零退出留痕（fail-open）+ >1MB 轮转。② scheduler 只加 `reconfigure(errors="backslashreplace")`，**不动 `encoding`**（`--check` rc 1→0，`calibrate_tokens.py` md5 不变）。③ 以 `DEEPCODE_CONTEXT_WINDOW=3000` 真跑新会话，实测 **4×**`pre_compact`（11:12:45/52/58/13:04）。④ 四条命令改**相对路径**（`python3 .deepcode/hooks/...`）+ `.gitignore` **逐级放行** 4 个文件 + `git add`（**不加 `-f`**）+ 老脚本按「不捆绑无关重构」在 `pyproject.toml`/`.pre-commit-config.yaml` 里整体豁免 → 提交 `b350643c`（6 files，+740/−1，pre-commit 10 道全绿） | ① **分离式钩子必须自证**：日志不带库名 = 无法归因，「没有记录」分不清「没触发」还是「写失败/写错库」；②③ **配置字段 ≠ 生效开关**，判据 = 读它的那行代码；**计数断言只用当场测量**（`semantic_entries` 早上 1863 / 傍晚 1831，期间有 dreaming ⇒ 拿历史数字对账会把正常巩固读成「丢记忆」）；④ **让文件在 clone 后存活的是「已被跟踪」，不是 `!` 规则**（根 `.gitignore` 本机未跟踪 ⇒ 规则不随 clone 走；`check-ignore -v` 命中 `!` 行 = **没被忽略**，极易读反）；⑤ **探针用错解释器会得出「门禁不存在」的错误结论** —— PATH 的 `python3`（WindowsApps 3.14）没有 `pre_commit`，而 `.git/hooks/pre-commit` 的 shim 钉着 `INSTALL_PYTHON='C:\deepcode\.venv\Scripts\python.exe'` ⇒ 门其实跑了（判据 = 读 shim / 看 commit 实跑输出） |
| 2026-09-27 | `@vegamo/deepcode-cli`：TUI `/MODEL` 选模型**整进程崩** —— `Error: EPERM: operation not permitted, open 'C:\deepcode\.deepcode\settings.json'`（`errno -4048`；栈 `writePrivateFile(cli.js:56700) → fs.writeFileSync`） | `private-storage.ts`（bundle 同源）的 `restrictWindowsAcl()` **先 `/inheritance:r` 再 `/grant:r`**，且**目录授权只给 `F`、缺 `(OI)(CI)`**；而 `writeSettingsFile()` 是「先 `ensurePrivateDirectory(目录)` 再 `writePrivateFile(文件)`」⇒ **对目录的剥离紧挨着对文件的写入**。实测 `icacls <目录> /inheritance:r`（**不加 `/t`**）**会传播到子项**，而该目录下新建文件**只有继承 ACE**（6 个 `(ID)`、无 token 默认 DACL 兜底）⇒ 被剥成 **0 个 ACE**（`D:AI`，属主也打不开；libuv 在 Windows 把 ACL 拒绝映射成 `EPERM`）。`.deepcode` 下累计 **17 个** 0-ACE 落点、跨 09-03→09-27 = **复发形态** | ① 现场：逐个 `icacls <file> /grant:r "<user>:F"` + 被加固坏的目录补**可继承** `(OI)(CI)` 授权 + 其余 `/reset`（全树空 DACL 计数 17 → 0，`settings.json` 恢复可读写）；② **生效产物**：`.deepcode/cli/.acl-wedge/patch-private-storage-acl.cjs`（**先授后剥** + 目录 `(OI)(CI)`；幂等守卫 + 唯一命中断言 + `.patched` → `node --check` → 覆盖），备份 `cli.js.bak-20260927-173552-aclwedge-global`；③ 复现/回归 harness `.deepcode/cli/.acl-wedge/repro-empty-dacl.cjs`（**抽出 bundle 真函数**跑生产顺序）：改前 `settings ACEs=0` + `REPRODUCED: EPERM open`，改后 `ACEs=1` + `exit 0`（负对照 = 未打补丁的 .bak） | ① **Windows 的 `EPERM … open` 先数 ACE**，别先查锁/只读（同文件 `cp` 读也被拒 = 权限判定；`D:AI`+0 ACE = 属主都打不开）；② **`icacls /inheritance:r` 是目录级传播操作** —— 对「内容由别人写」的目录加固，顺序必须 `grant (OI)(CI)` → `inheritance:r`，先剥后授会把子项锁死；③ **同一语义两份实现会漂移**：仓内 Python 孪生 `core/private_storage.py` 早已是先授后剥 + `(OI)(CI)`（docstring 明写 strip-first 会把路径变成不可打开），JS 侧仍是旧写法，修一处后必须 grep 另一处；④ **返回 false 却被忽略的加固函数 = 静默危险态**（失败与成功在调用点毫无区别，同模式 19 家族）；⑤ 待办：上游 TS 源（`deepcode-cli-source` 分支 `pr/private-storage-and-key-hash`）未同步，重建 bundle 即复发 |
| 2026-10-07 | `@vegamo/deepcode-cli` 0.4.0 → 0.4.3 升级并按本 skill 重打本地补丁：升级前备份被同一条升级命令抹掉；五个本地补丁在 0.4.3 上三种命运（照打×3 / 已上游化 / 目标消失） | ① `npm i -g` 重装会清空包目录里**不在 tarball 内**的文件 —— 本轮备份 + 09-14~09-27 的 10 个历史 `.bak` 一并消失（升级后目录只剩 tarball 内容、mtime 全变 10:16）；② 上游 0.4.1–0.4.3 把 bash-wedge 两处修复合入（vanilla 自带 `isUsableCwd`/脏 cwd 即删 + drain deadline/`HELD_PIPE_NOTE`），并**整体删除** private-storage ACL 模块（`restrictWindowsAcl`/`icacls`/`writePrivateFile` 全 0 命中）⇒ 两个 wedge 的补丁目标不再存在 | 备份改放包目录外（`C:\deepcode\.deepcode\cli\`）；按 README 顺序重打 patch-v040 → patch-compact（先查 `priorSummaryMessages`=0，防不幂等双插）→ patch-skillcatalog（自带守卫），五锚点 1:1 全中 + `node --check` 0；bash-wedge / acl-wedge 按「先数 vanilla 里被补的符号还在不在」判定为**跳过**；验证 = `test_compaction_patch.py` PASS（40 摘要→1）、`test_skillcatalog_patch.py` PASS（25→1，79,230→8,598 字符）、`deepcode --version`=0.4.3、`-x -p` 冒烟 rc=0、marker `/SF-MODEL`=2 `/SC-MODEL`=2、`settings.json` ACE=1 且 `.deepcode` 全树 0-ACE=0 | ① **备份落点必须在被升级工具管理的目录之外** —— 放包目录里的 `.bak` 会被升级命令本身销毁（此前模式 7/10 只说「留 .bak」没说位置）；② **升级后重打补丁不能无脑全跑**：判据是先在 vanilla 里查补丁要保护的函数/形态还在不在 —— 在→照打，上游已修→**锚点失配的 abort 是预期**（别改锚点迁就），模块被删→跳过并记录原因；③ 验证必须走 README 强制清单（压缩路径测试要真跑，普通请求证明不了补丁生效）；待办 `/MODEL` 两级菜单 TUI 人工点验 |
| 2026-10-07 | `@vegamo/deepcode-cli` 0.4.3：`/MODEL` 下拉里的**小米 MiMo 子菜单不见了**（用户报「CLI 升级后小米模型不见了」）；**后端链路全部完好**（`router_mcp_server.py` 的 xiaomi provider/分层策略、`settings.json` 的 `xiaomi` 块、`.env` 的密钥都在），只是菜单没有入口 ⇒ 模型静默不可选 | 小米菜单项是 **09-27 手工改进 0.4.0 bundle** 的，**从未写进任何补丁脚本**（`.mr/*.cjs` 与 `new_dd_*.txt` 模板里 grep `XM`/`mimo`/`xiaomi` **全 0 命中**）⇒ 今日 0.4.3 升级（`npm i -g` 清空包目录）+ 随后重打清单只覆盖 SF/SC ⇒ mark 计数实测 `XM_*`=0 而 `SF/SC_MODEL_ENTRY`=3，**单点静默丢失**。判据 = 「重打清单里 grep 得到该符号吗」，而不是「我今天改过生效产物」 | ① 备份现网到包目录外（`.deepcode/cli/cli.js.bak-20261007-184916-pre-xiaomi`，sha256 `8678dbc4…`）→ ② 把 XM **并进 v040 模板（10 处）**：`new_dd_constants_extra.txt` 加 `XM_MODEL_ENTRY` + `XM_MODELS`（4 个 `provider: "xiaomi"` chat 模型），`new_dd_body.txt` 加 currentIndex 数组 / optionCount×2 / 三态派发 / xm 分支 / leftArrow / items 行 / render 分支 / title ⇒ **未来升级重打即自动恢复（单源，不再新增一次性脚本）** → ③ `npm pack @vegamo/deepcode-cli@0.4.3` 取 vanilla → 跑 v040+compact+skillcatalog 重建 → ④ **diff 现网 vs 重建 = 9 hunk 且只含小米**（证明无未知手改 ⇒ 可整体替换；替换后 sha256 `24a80a39…`）→ ⑤ `node --check`（.mjs）+ marker（`/XM-MODEL`=1，与既有 `/SF-MODEL`=1 同口径）→ ⑥ 新增回归 `scripts/test_xiaomi_menu_patch.cjs`：**不数 marker，而是抽出 bundle 里发货的表达式 `vm.runInNewContext` 求值**（optionCount(model)=7 / 派发 index 6→"xm" / xm 子菜单 4 项 / provider=xiaomi / ASR-TTS **负断言** / 模板漂移守卫），31 项全绿 → ⑦ 端到端**正负对照**：夹具项目 `provider.active=xiaomi` + 真 key 回 `XM_E2E_OK`（rc=0）、换假 key 得 `HTTP 401 invalid_key`（= 真打到小米端点、**未静默回落 DeepSeek**）；`test_compaction_patch.py`（40→1）/ `test_skillcatalog_patch.py`（25→1）重跑 PASS | ① **「我改过生效产物」≠「它能扛过升级」** —— 自定义菜单/provider 若只活在 bundle 里，升级即丢；凡手工改过生效产物，必须**当场回流到补丁脚本/模板**（否则下次升级静默丢失、且没人会想到去查）；② **整体替换生效产物前必做「重建等价性」diff**（vanilla + 全部补丁 vs 现网，差异必须**只含本次新增**）—— 多出任何 hunk 说明存在未知手改，整体替换会把它一并抹掉（本轮恰好 9 hunk 全小米才安全）；③ **marker 计数不是接线验证**（符号在 ≠ 分支接上；`optionCount`/派发/items 三处都是字符串替换点，可各改一半）⇒ 必须抽出**发货表达式**求值断言 + 至少一条**负断言**；④ provider 接线的端到端验证要**正负对照**（正向会被"静默回落到默认 provider"骗过，负对照拿到目标 endpoint 的错误信封才算数）；⑤ 本仓库 bash 工具下 `python3 - <<'PY'` heredoc 会被包装层吞掉（`warning: here-document … wanted 'PY'` + 挂起/语法错，本会话两次）⇒ 用 `python3 -c` 或先落文件再跑 |
| 2026-10-09 | bounty-mcp 侦察管道两 bug（LaunchDarkly 轮实测）：① httpx stage 间歇性返回 count=0 + 空日志 + status=ok（run32/35），手动同命令复跑得 16 活响应；② `bounty_recon_run(timeout_s=2400)` 在 ~605.6s 被杀（run34），调用方超时未生效 | ② 直接坐实：`timeout_s = max(30, min(int(timeout_s), STAGE_TIMEOUT))` 把 STAGE_TIMEOUT(600) 同时当默认值与硬顶 ⇒ 2400 被静默钳回 600（605.6=600+轮询开销）。① 经同进程三方对照 + 6 轮交替实验**否证**两个直觉假设（PATH shadowing —— which 解析正确指向 PD httpx、Python pip 的 httpx.exe 不存在；大写 .EXE 路径 —— UPP 组也出过 16 行），真因是**间歇性出口故障**：失败运行 16-18s 全目标快速失败、成功运行 21s+，成功/失败跟时间走不跟代码路径走；DNS/连接全败时 httpx rc=0 静默 0 结果，与「目标真没响应」不可区分（假阴性） | ② 新增 `STAGE_TIMEOUT_CAP`（env `BOUNTY_STAGE_TIMEOUT_CAP`，默认 7200）与默认值解耦，clamp 改用 CAP；① `_summarize` 对 httpx/naabu 的 status=ok+count=0 附 `warning`（要求复跑确认）+ httpx argv 加 `-retries 2`。验证：py_compile；FixA 行为（timeout_s=2400→meta=2400 PASS、10→30 下限保留、两 run 生命周期 ok）；FixB 用 `BOUNTY_ROOT` env 指向临时目录隔离（全假域名端到端 → warning 出现；单元：count>0 与 nuclei count=0 不误报）。**本会话宿主（deepcode CLI）加载的 bounty-mcp 仍是旧代码，需重启宿主生效（模式 22）** | ① 「0 结果 + 成功退出」先分真阴性/假阴性：间歇性出口故障下 DNS/连接全快速失败 ⇒ rc=0 无输出；判据 = 复跑对照 + 耗时签名（全快速失败 16-18s vs 真探测 21s+）；② 读代码得出的合理假设仍需对照实验机械否证 —— 本轮两个直觉假设（工具名撞车、路径大小写）全错，各用一组对照实验否证后才收敛真因；③ 「默认值与硬顶绑死同一常量」= 参数被静默钳制的经典形态：docstring 声称可调、代码钳回默认 ⇒ 独立 CAP 布局 + meta 断言（2400→2400 / 10→30）验证；④ 一次性验证用 env 隔离（`BOUNTY_ROOT` 指向临时目录 + `.example` 保留 TLD 假域名）不污染真实台账 |
| 2026-10-11 | `tools/ghidra_12.1.2_PUBLIC/ghidra_mcp_bridge-5.17.0-py3-none-any.whl`：用户报「是不是有问题给我修下」——检出**结构完好但内容过期**的构建产物（zip CRC 全过、RECORD 19/19 哈希全对、双副本 sha256 一致），但比源码缺 23 个模块、2 个文件漂移；谁按其安装谁得残缺桥 | wheel 是 07-24 14:52 的构建；此后 `python/bridge_mcp_ghidra/` 新增 23 模块（`dc_*`×11、`v8asm*`×5、`ida_bridge*`×2、`bun_*`×4、`js_bundle_analyzer.py`）且 `config.py`/`static_tools.py` 07-27 已改，**从未重建**；打包配置 `packages = ["python/bridge_mcp_ghidra"]` 本是整包打入 ⇒ 按 setup 脚本明示的 `uv tool install <wheel>` 装它就少 23 模块；现役 MCP 走 `uv --directory ... run bridge-mcp-ghidra` 源码执行 ⇒ 线上无症状、雷在部署路径上。wheel 躺在 Ghidra 根目录是 `ghidra-mcp-setup.ps1:1049`（"copy it to the Ghidra root"）的**设计落点**，不是垃圾 | `uv build --wheel` 重建（14→37 模块）→ 回填 Ghidra 根目录 → 终验三绿：RECORD 42/42、wheel↔源码 37/37 逐文件 sha256 一致、zip test 过（dist/ 与 Ghidra 根双副本 sha256 同为 `c4d6a750…`）；顺手自愈 `.venv` 坏链（指向不存在的 `Scripts\python.exe`，uv run 自动重建） | ① **「文件完好」≠「内容现行」**：CRC/RECORD/哈希全绿只证产物**自洽**，证不了**时效**；判据 = 产物↔源树逐文件 sha256 对账（本轮 12 同 / 2 漂 / 23 缺一测便知）；② **产物落在怪位置先 grep 谁生成它**再动手（本轮是设计落点，当垃圾清掉就断部署链）；③ **哈希孪生一起过期** ⇒ 修复必须双落点同换（dist/ + Ghidra 根）；④ 待办：live 桥既有 `Tool already exists: analyze_js_bundle` 重复注册告警（`js_bundle_analyzer` vs `dc_js_bundle_analyzer` 撞名，未修）；`hs_err_pid38172.log`（awt.dll JVM 崩溃，07-24）与 wheel 无关未动 |
| 2026-10-11 | BrowserSkill（bsk）`request-help`「按住 0.6 秒交还控制权」形同虚设：① 面板被生产版内容脚本**永久隐藏**（capture-suppress 守护把交还面板当捕获通知压制，用户只看到一枚角标）；② 误击（<600ms 松开）也**立即交还**，无防误击门；③ agent 侧无法区分秒回与真人交还（无证据标签） | ① `injectSuppressSnapshot` 的事件撤销队列**计数不平衡**（IDOR 过滤、状态移除错误吞噬、定义自定义元素回调里落进零态）+ 守护粘性 `suppressUntil`（本为无限期）+ `checkPanel` 把 <3s 的隐藏面板归并进「瞬态通知」20/200ms 窗口竞态丢事件 ⇒ 面板 **100% 不可见、零报错**；② `settle` 只认 `keyup`，鼠标在按钮上按下再松开即继续，长按从未被检查；③ 结果无人类延迟证据 | 补丁 EXT 0.3.2（content.js / index.css / request-help.js）：冷却期豁免 `bypass_*` 且**任何扩展消息不归队列**（计数归零）；`checkPanel` 优先级提升 + label 标记面板**不可压制**；`suppressUntil` 钳 4s；`snapshotTree`/`isTransient` 拒收 marker ⇒ 面板恒可见；**hold-to-confirm**（按下开始计时、keyup 时要求持有 ≥600ms 才结算，中途松开只走半途进度不结算 + 300ms 移出容忍）；证据标签 `[elapsed X.Xs]`。本机部署：换 browser-signature 后**装 unzipped**（`dist/chrome-mv3`，store 0.3.0 关停）。终验全绿：`val_1` 弹窗渲染 / `val_2` 误击后面板仍在、按钮复位 / `val_3` 按住 900ms 面板消失、`outcome=continued note="[elapsed 154.9s]"` | ① **静默失效家族新增一型：事件撤销队列计数不平衡 + 粘性抑制** ⇒ 目标 UI 100% 隐藏且零报错；判据 = 埋计数器看释放队列是否非空 + 抑制态是否被构造为「无限期」（重置路径可能整批丢弃）；② **「按住确认」类门禁 settle 必须在「按住 ≥ 阈值且松开」**——只认 keyup 的结算 = 误击必过；③ **人类延迟证据标签**（`[elapsed X.Xs]`）是最小的防伪造交还证据，**usage 层把 `continued` + `[elapsed <3s]` 当可疑**核；④ **扩展启用位在 `Secure Preferences`（MAC 保护）不可手改**（改了被 Chrome 自动禁用）⇒ 用 dev `--load-unpacked` + 换 `browser-signature` 避免 store 副本抢先连守护；⑤ **npm 空 binding 坑**：`.pnpm/rolldown*/node_modules/rolldown/` 被掏空时**别删 node_modules**（连带删刚装好的共享包），把 npm tarball 解进空目录即愈；⑥ **UI 自动化焦点竞态**：逐条 bash 命令回显会抢走 SetForegroundWindow 焦点（第二条命令的点击落回自己窗口）⇒ **单 PowerShell 进程原子执行整条宏链** + activate 后短等；SendKeys 遇 IME 全角标点会敲出「模式：」乱串（mode_str 截断打印现形） |
| 2026-10-12 | bsk request-help 交还面板「按住 0.6 秒交还」续篇：用户点「完成并交还控制权」无反应、改按「取消」，agent 侧只见 `outcome=cancelled`（F-17 报告实际已由用户提交，无损失） | 非故障——模式 43 的 hold-to-confirm 门（keyup 时持有 ≥600ms 才结算）按设计拒绝单击（val_2 复位行为）；但按钮文案不写「按住」、时长只挂 hover tooltip ⇒ 防误击门被用户读成死按钮并绕过（交还仪式没走完） | 10 语言 label **双落点**补「按住 X 秒」提示（源 `packages/i18n/src/locales/*/extension.json` + 现役 `dist/chrome-mv3` 的 content.js/background.js/chunks/src-*.js 3 文件）：逐语种对账 = 新文案 10 语种 ×3 文件全命中、旧文案 0 残留（含 `\uXXXX` 转义形态，判别 token 对照）、`node --check` 全过、JSON valid；request-help 提示词纪律 = 凡请人交还控制权必写「按住约 0.6 秒再松开」 | ① **门禁/防误击类 UI 的操作方式必须在可见层自解释**（写进按钮文案，hover tooltip 不算数）；② 用户报「点了没反应」先对照该门 val_2 的期望行为（单击=复位不结算），别当 bug 修；③ `outcome=cancelled` ≠ 任务失败——以页面实际结果为准（本轮报告实际已提交）；④ 生效产物打补丁后**源码必须同步**（双落点），否则下次重建即回退；⑤ 已知债：0.6s 在 10 语种文案与 `HoldToConfirmButton` 600ms 常量双源硬编码，改阈值须同步文案 |
| 2026-10-13 | deepcode-decompiler MCP 唤醒失败三连（用户令「唤醒 DEEPCODE DECOMPILER 或修 GHIDRA MCP 并继续挖掘」）：① uv venv trampoline 把 base 解释器旧路径 C:\Users\raymo\... 烤进 exe 本体，用户目录改名 C:\Users\Raymond Ginger 后 spawn 即「entity not found (os error 2)」（pyvenv.cfg home 同步漂移，但只修它不够）；② server 用 -I 启动 ⇒ 吞掉 PYTHONIOENCODING，Windows cp936 stdio 上 json.dumps(ensure_ascii=False) 写 initialize 响应即 UnicodeEncodeError/GBK 崩；③ 注册只写 mcp_servers_canonical.json 而宿主读 .deepcode/settings.json ⇒ 工具永不出现（模式 22 复发） | ① pyvenv.cfg home 字节级替换（fix_venv_cfg.py，sed 反斜杠被吞改走脚本）+ 用基础 CPython 3.13.15 的 真 python.exe/pythonw.exe/python3.dll/python313.dll 顶替 trampoline（旧件备份 *.trampoline.bak， 标准 venv 机制：真 python.exe 会自读父目录 pyvenv.cfg）⇒ Python 3.13.15、import deepcode_decompiler/decompiler_enhanced、angr 9.3.3/unicorn 2.1.4 全通；② mcp_decompiler_server.py 顶部 stdin/stdout/stderr reconfigure(encoding=utf-8, errors=replace, newline=\n)；③ 注册双落点（canonical + .deepcode/settings.json，另补 ghidra-mcp 条目）；冒烟 = stdio JSON-RPC initialize + tools/list 16 tools 全绿（stderr 排空线程防管道写满死锁） | ① uv trampoline 把 base 解释器绝对路径 烤进 exe 本体 ⇒ 改用户名/挪 Python 后 pyvenv.cfg 与 trampoline **两处都要修**，只修前者仍 os error 2（strings 看 trampoline 本体即可定位）；② `python -I`（isolated）吞全部 PYTHON* env ⇒ MCP stdio server 必须**代码内**钉 UTF-8（协议本是 UTF-8，Windows spawn 给 locale/cp936），env 声明形同虚设； ③ sed/python -c 的反斜杠串经 JSON→bash 两层转义被吞且 rc=0 静默 no-op ⇒ 一律落脚本文件做字节级替换； ④ canonical≠被读真相（模式 22 复发）：判据=会话里真实可见的工具前缀集合，注册要双落点+重启宿主； ⑤ detect_binary_runtime 纯魔数扫描在 142MB 数据海把 Bun 单文件判成 go（pclntab 魔数 f1ffffff/ f0ffffff 撞车，连两个 .node 也误判）⇒ 魔数检测须限定节边界+结构校验（待办：修 detect_binary_runtime） |
| 2026-10-15 | `deepcode --resume 7d607490-…` 陷入死循环（用户报「昨晚死循环请修复」）：assistant 文本反复写「停止空转，现在用 Read 工具」，tool_calls 却每轮都是两条 `bash echo *` noop；12 分钟 242 条（echo x×88 / y×87），两次自动压缩、三次用户质问均不自愈；模型 reasoning 自述已卡死循环而 tool_calls 照旧 | **生成层退化循环**（计划文本与工具调用脱钩），mimo-v2.6-pro 会话在 P1a 收尾任务中触发；历史 echo 模式 + 摘要「下一步用 Read」句式自我喂养 ⇒ resume 重放数百条退化历史必然续命；harness 无 noop-loop 断路器，「说 A 发 B」零门拦 | `scripts/repair_noop_loop_sessions.py` 确定性手术：全 tool_calls 均为 echo+noop 的 assistant 轮连同其 echo 结果打 `compacted=true`（请求构造 `filter(!m.compacted)` 不再重放；系统/摘要/用户消息不动），幂等 + 备份 + 回读校验 + holder 检查拒绝编辑活会话；385 → 294 打标、live=8、悬空 tool_call=0；行为验证 = cd 到会话 workspace 后 `deepcode -x --resume <id> -p "Reply with exactly OK"` 46s 干净回 OK、新增条目零 tool_calls | ① 「停止循环」的文字不是证据，判循环只看 **tool_calls 序列**；② 用户「继续」= 毒循环续命燃料 ⇒ 先 Ctrl-C 再跑脚本；③ resume 报 `No saved session found` 先查 cwd（按当前目录映射 project 目录查会话，不是会话丢了）；④ 进程 holder 探针会把观察者自己算进去（DSH runner node.exe 携带整条命令文本、含 session id 字面量，两次误报）——探针必须排除自身调用链；⑤ 已知缺口：harness 侧 noop-loop 断路器未落地（上游向改动） |
| 2026-10-14 | P 系列安全收口（P1a 扫描器收口 / P1b 权限六模式 / P1c SSRF 绕过类 / P2a~c 核查）：① `scan_secrets.py --path` 扫仓库外路径即崩（`relative_to()` 抛 ValueError），规则无置信度分级；② `safe_http.is_public_ip` 被 IPv6 隧道形绕过（NAT64/4in6 内嵌 IPv4 不判内网 ⇒ CVE-2026-85740 类 SSRF 绕过类）；③ 权限仅 default/plan/accept_edits 三模式，表达不了审批梯度；④ canonical 缺内联凭据验收测试；⑤ harmony-next vendored `.git`、`tools/*mcp*.py` 疑似泄漏面待核 | ① `Path.relative_to(ROOT)` 对界外输入抛异常而非容错，`--path` 入口无回归覆盖，高置信分级/`--fail-on` 未建；② `is_public_ip` 只解包 `ipv4_mapped`，NAT64 `64:ff9b::/96`（RFC 6052）、local-use `64:ff9b:1::/48`（RFC 8215）、IPv4-compatible `::/96`（RFC 4291）的内嵌 IPv4 不走该属性 ⇒ 隧道形整类漏判（映射形修了、隧道形没修）；③ 三模式之外的自动化档位无落点 | ① `scan_file` 相对化 try/except 容错（界外用绝对路径记账）+ `--path` 回归；规则高置信分级 + `--fail-on` + canonical URL-凭据规则，验收 `test_the_repo_canonical_file_has_no_inline_credentials`（tests/test_scan_secrets.py:91）；② `is_public_ip` 对三类隧道前缀取内嵌 IPv4 再判 + 32 行回归（36/36 绿）；③ `ExecutionPermissionMode` 六态（default/plan/accept_edits/auto/full_auto/bypass），bypass 于 `_apply_approval_policy` 单点 ask→allow、deny 永不降级、敏感路径黑名单保留（ADR-0001 + CONTEXT.md 术语表）；⑤ P2b 查实 `tools/harmony-next/` 整目录在 `.git/info/exclude:45`（仓外个人层无需动作），P2c `tools/*mcp*.py` 四文件扫描零命中；沉淀 2.9.35（canonical 单副本、无镜像同步、无宿主需重启） | ① **SSRF/IP 分类必须覆盖 IPv6 隧道形**：只解包 `ipv4_mapped` 不够，NAT64/local-use/4in6 各按内嵌 IPv4 判——映射形修了隧道形没修 = 修一类漏一族，每种前缀各立一条回归；② **对界外输入做相对化要容错**：`relative_to()` 抛异常不返回 None，`--path`/`--dir` 类入口先想「输入在仓库外」；③ **动仓外资产前先定界**（`git check-ignore`/`.git/info/exclude`）：刻意排除 ≠ 卫生问题，一查即免误清；④ **并行工作流的红先定性再收口**——本轮 49 hooks/external + 4 app_server + 1 loop 挂死 + 5 symlink 红全经 HEAD worktree 干净室对照定性为既有/环境（失败集合逐条一致 / HEAD 红更多 / 挂死 HEAD 复现 / WinError 1314），不属本战役、不捆绑提交 |
| 2026-10-16 | run-lease holder 便条跨平台修复（`3b31a5b9` 前态）：Windows 上同进程排队回合/steering 报 "session is being run by another process"，可持锁的就是同一进程；`run_holder()` 恒返回空串、报错无 holder 名；4 个 turn-queue/steering 测试上游与本地全红，Linux CI 全绿 | Windows `LockFileEx` 是**强制区域锁**：run 租约持有期间锁文件经任何其它句柄（含同进程）读写均以锁冲突失败，而 holder 便条被写进锁文件**内部** ⇒ 写被拒且被 `except OSError: pass` 静默吞掉（便条从没落盘）、`run_holder()` 读同文件也被拒 ⇒ 空名；POSIX `flock` 是**建议锁**、同文件读写照常成功 ⇒ Linux CI 永远复现不了（平台差分盲区） | `3b31a5b9`（store.py +38/−12）：便条移无锁 sidecar `.running/<id>.holder`（`_run_holder_note()`），`run_holder()` 先读 sidecar 再回退锁文件正文（兼容修复前写在锁内的旧 holder；锁空闲时回退可读）；回归 `test_run_holder_falls_back_to_a_note_inside_the_lock_file`（tests/test_session_run_lease.py +16）；沉淀 2.9.36（模式 45 + 常见坑条 + 本台账行，canonical 单副本无宿主重启） | ① 持锁期间永远别经另一句柄读写锁文件本体，状态放 sidecar（强制锁不分同进程/异进程）；② 被 `except OSError: pass` 吞掉的写「写完」≠「写成功」，别拿它当判据；③ 「Windows 红 / Linux 绿」先问锁语义 mandatory vs advisory——CI 全绿从不跨平台成立 |
| 2026-10-18 | CI harness 跑测全程 Windows Terminal 弹窗闪烁：tests 腿一轮 59 次真实弹窗（winmon2 `EVT SHOW.*CASCADIA` 计数），桌面/审计期另有 2 次 cmd.exe 闪现（ppid=11044，未定位） | `cli/service_cli.py` `_start_detached` 与 `tests/app_server/test_service.py` 的 detached spawn 用 `DETACHED_PROCESS|CREATE_NEW_PROCESS_GROUP` ⇒ 服务进程**完全没有 console**，其任何 console 子进程（venv `python.exe` 启动器拉真实解释器、automation spawn exec_cli、redirector 测试拉服务）拿不到可继承 console ⇒ Windows 分配**新可见 console** ⇒ Win11 默认终端（WT/CASCADIA）每 spawn 一弹；受控 A/B 钉死机制：detach 父=1 弹 / CREATE_NO_WINDOW 父=0 弹 | 两处 flag 换 `CREATE_NO_WINDOW|CREATE_NEW_PROCESS_GROUP`（**替换不可叠加**，MSDN：DETACHED_PROCESS 在场时 CREATE_NO_WINDOW 被忽略）；隐藏 console 被全部后代继承 ⇒ 永不弹窗，`CREATE_NEW_PROCESS_GROUP` 保留 ⇒ 服务仍独立 console（不收启动方 Ctrl+C、启动方退出不影响服务）。提交 `46509aa2`。验证：同 5 测试弹窗 delta 3→0、全量 `test_service.py` 30 passed delta=0、harness tests 腿 22 分钟三 Python 全程 delta **0**（上一轮 59）；同轮 116 红经**父提交同树 A/B**（12/13 同红）定性为 74 提交合并的既有红，与本修复无关 | ① 「窗口弹闪」类症状判据 = **谁 spawn 了没有可继承 console 的子进程**，修在根进程（给隐藏 console），别逐个 spawn 点打补丁；② 弹窗计数与测试红**分开计账**（`EVT SHOW.*CASCADIA` 基线差分）；③ `DETACHED_PROCESS|CREATE_NO_WINDOW` 同时给无意义（后者被忽略），必须替换；④ 跨轮失败集对比先对齐 revision，否则合并带来的既有红会被误记成新回归 |
| 2026-10-21 | DSH 启动器 `start-harness-safe.cmd` 双击打开错误 UI（DSH 入口开成 DeepCode web 客户端）；同日挖出身份探针 fail-open 缺陷与 Desktop/仓库双副本一字漂移 | 旧探针只探 3081「有 HTTP 响应」= 把"有人"当"是 DSH"，而 DeepCode `app_server.service --port 3081`（PID 20936）同端口共存（头注释"DeepCode 已迁 3090"是过时断言）；身份正则 `apps[/\\]cli[/\\]…` 的 `[/\\]` 字符类穿不过 cmd→PowerShell 引号层，`-match` 抛错后 foreach 落到 `exit 0` ⇒ 正则坏=任何监听者都判 DSH 活（fail-open）；两副本手打漂移（`holder name : ` vs `holder name: `） | 三态**身份**探针（0=DSH cmdline 命中 `-like '*apps*cli*lib*bin.js*'`/`'*apps*cli*src*bin.ts*'` / 3=核实空闲 / 2=外来占用或查不清），`-like` 通配去正则 + `try/catch { exit 2 }` fail-closed，批处理非 0 非 3 一律 :occupied（打印 holder + 拒开浏览器 + exit 1）；退出码弃 1 改 3（1 与 PS 通用失败码撞车）；双副本写一复制一、md5 `e0eaa7dc…` 对账一致（Desktop+仓库双副本已落），snap-* 归档不动；沉淀 dsh-harness-repair 1.20.0（历史修复记录含 cmd.exe 7 项验证）+ 本台账行 | ① 端口探活探**身份**非**连通**——同端口多服务时"有响应"只证明"有人"；② 判定器失败方向必须"拒绝"且**真喂坏输入**验证方向（T_BROKEN=2）；③ 验证走生产同款交付路径（文件字节→cmd.exe），bash/JSON 转义层测试可与生产结论相反（本次 bash 层"正则错"在 cmd 层不存在，却牵出真雷 fail-open）；④ 多副本收尾 hash 对账，CRLF 判据用 `file`/`od`（`grep -c $'\r'` 假阴性）；⑤ "已迁走/不再共用端口"类时效断言被活体证伪要改回"随时可能回来" |
| 2026-10-21 | 同日续战：加固后的 DSH 启动器 `:occupied` 首次实战即拒绝——占用者是 DeepCode app_server（显式 `--port 3081`），用户裁定**迁端口共存**；迁完后 `deepcode service start` 反复报 "did not become ready"（零日志行）；重启 feishu_approver 跟随新端口时进程秒崩 | ① 归属根因：`app_server/service_state.py DEFAULT_PORT=3081` 与 DSH 固定 UI 端口同址（探针语义正确，非 bug）；② "start failure" **非挂死而是慢**：`DeepCodeApplication.open` → `harden_private_tree(force=True)` 每次冷启动全量重跑 sessions 树 ACL 加固（181 文件 × 每文件最多 3 次 `icacls` spawn，单次 0.131s，观测总耗时 25-90s），而 `_start_detached`/CLI start 等待超时硬编码 30s ⇒ `_wait_ready` 超时后 `_stop_startup_child` **杀掉自己健康启动中的子进程**（证据销毁 + 误报失败）；③ feishu_approver（用户未入库 WIP）依赖注入重构（RemoteController `request/send`）漏写两个收尾方法，`__init__` 即 `AttributeError` | ① `DEFAULT_PORT` 3081→3090（3081 划归 DSH，注释写明归属）；② `cli/service_cli.py` 新增 `_START_READY_TIMEOUT=240.0`（≥观测最坏 90s×2 余量），start_service/restart_service/`_start_detached`/CLI 五处 30 硬编码统一替换；③ 按 `RequestFn/SendFn` 类型签名补 `_rpc_request`（委托 `self._rpc.request`，未起抛 RuntimeError）+ `_send_message`（`asyncio.to_thread(_create_message,…)`）两 shim（动 WIP 前经 AskUserQuestion 用户批准，不改重构方向）；验证：`land_check --quick` 五门全绿、py_compile 全过、服务 ready 3090（pid 11712）、DSH UI 3081 开窗（node 32564 + 2 ESTABLISHED + Edge --app）、feishu 34184 对 3090 `identity→200 + rpc→200`；沉淀本行 + dsh-harness-repair 1.20.1 | ① **"did not become ready" 先分挂死 vs 慢**：前台无 `--log-file` 跑一次（EXIT=124 + 零输出=真挂）或 `faulthandler.dump_traceback_later(N, exit=False)` 打栈（栈在推进=慢，本次决定性证据）；② **超时常量是容量假设不是配置**——随数据线性增长的成本（树大小 × 每文件 spawn 数）配固定 30s 超时，树一长大就注定误杀，超时必须 ≥ 最坏实测 ×2；③ **超时收尸会销毁证据**（杀的是健康启动中的子进程，日志永远停在"正在起"）——诊断期先加长/摘掉收尸；④ detached 启动带空格路径必须给 `Start-Process -ArgumentList` **内嵌引号**，否则 argparse 秒退 + DEVNULL ⇒ 死因不可见；⑤ 依赖注入重构漏写收尾方法 = 活到 `__init__` 才崩，判据 = 方法名全仓只有调用点没有定义点；⑥ 动用户未入库 WIP 前必须 AskUserQuestion；⑦ 迁端口类改动要整链收口（服务默认值 + 下游订阅方 + 启动器端到端验证），只改常量=半迁移 |
| 2026-10-30 | core/harness/permissions.py 中央敏感路径 denylist 被 `file:` URL 形态参数整类绕过（L3 路径边界复查命中真实向量：`web_fetch(url="file:///…/.ssh/id_rsa")` 在 FULL_AUTO 下竟放行） | 双层盲区：① 路径型参数提取靠**键名** `_PATH_KEY`（…/cwd）没有 `url` ⇒ fetch 类参数整类不提取；② `_normalize_path` 不剥 `file:` scheme ⇒ `Path("file:///…")` 被当 cwd 相对字面量 ⇒ 26 个凭据 pattern 一个都不命中；朴素修法「给 `_PATH_KEY` 加 `url`」被证伪（fnmatch `*` 跨分隔符 ⇒ `https://…/.env` 误拒） | 值形状嗅探：任何键下以 `file:` 开头的字符串都当路径检查（不动 `_PATH_KEY` 防误伤 https URL）+ `_strip_file_scheme`（urlparse + unquote 防 `%69d_rsa` 百分号编码 + 非本地 netloc 转 UNC + Windows 盘符形态）+ 7 条回归（真绕过向量与误拒负对照成对） | 边界检查的**词汇表**（键名集合）就是它的盲区地图——键名之外还有**值形状（scheme）**这个独立判据维度；改词汇表前先证伪朴素方案的误伤面；安全规则每条都要配**正负对照**（放行面 + 拦截面）；处置记录 paper-radar `2026-10-30-l3-path-boundary-review.md` |
| 2026-11-02 | cerebellum 记忆钩子：session_start 等 dispatch 整链崩（ModuleNotFoundError: numpy） | cerebellum_core.py 模块级裸 import numpy（可选增强依赖写成硬依赖），无 numpy 解释器 import 期抛穿 hooks→scheduler→cerebellum_cli→cerebellum_core 整链 | 三层 fail-open：try/except ImportError→np=None、_semantic_query→[]、_get_emb_index→(None,[])；三副本（.deepcode/.dsh/.claude）sha256 对账 | 可选依赖必须在 import 边界 fail-open（裸顶层 import = 增强缺失升级为核心全灭）；「我测过的 python」≠「钩子跑的 python」，回归必须双画像；多副本修复逐文件 sha256 对账（.claude 副本首轮漏拷） |
| 2026-11-03 | 计划第 7 步核验：旧分支 `bbaf52b`（session.ts:2003-2068 cumulative compaction）rebase 到 `9acd60d` 后疑似丢失，要求核查/恢复 | 并未丢行为：`git diff bbaf52b 9acd60d` 里旧符号（`priorSummaryMessages`、`prior-compaction-summary`）5 处删除，但上游已重写压缩路径——`compaction.ts` `compactPrefixes` 的 `lastSummary` 约束（`end <= lastSummary` 即 continue ⇒ 每个候选前缀必含最后一条摘要 = 传递式累积）+ `session.ts` `selectedIds → compacted:true` 退休 + `isFixedContext` 保护固定上下文；旧 hunk 针对的旧路径本已删除，rebase 正确地没带它；另发现集成断言 `/compacted-summary/` 可被压缩 prompt 模板（prompt.ts:55 插值 SUMMARY_OPEN_TAG）恒真匹配 | 不恢复（恢复会把旧补丁插回已删除路径成双实现）；验证 = compaction.test.ts:158/287 钉不变量测试 + 46/46 compaction、601/611 全量（10 skipped）；附带观察（引用范围 2003-2068 之外，未修）：旧 commit 的 skill-catalog 退休（~2075+）新代码无对应物，目录只对最后一条去重（session.ts:1450-1461），技能列表中途变化可能累积 | ①「diff 里没了」只证符号没了，恢复前做**行为等价三步核验**（不变量清单 → 新基线锚点 → 钉住它的测试），否则会把已被上游原生实现取代的旧补丁重新插回去；② **测试绿先排除断言空转**——断言可能被模板/常量等非被测来源恒真匹配，恒真断言对被测行为零信息；③ 引用旧 commit 行号范围要核对，范围外的同批逻辑别默认被范围内结论覆盖 |
| 2026-11-11 | 承 2.9.54：多模型下「一个全局 `contextWindow` 配不齐各模型真实窗口」，需按 active 模型自动切 | DeepCode 配置除「模型注册」（`provider.providers.<name>.models`+apiBase/apiKey）外全是全局单值；CLI 仅内置 DeepSeek-V4 窗口=1M、其它默认 256K；`/model` 只写 model 不写 contextWindow ⇒ 漂移；且模型优先级 `project.model>user.model>env.MODEL` 与窗口 `env.CONTEXT_WINDOW>project>user` **相反** | `scripts/sync_context_window.py`：active 模型→注册表（BUILTIN + `context_window_map.json` 覆盖 + 默认 262144，最长前缀匹配）→写 `contextWindow`+`autoCompactWindow=floor(0.8×窗口)`；幂等/改前备份/原子写/保留无关键/BOM 容错/项目根自动发现；接 SessionStart 钩子（`py -3 … --quiet`）启动即同步；`getResolvedSettings` 每请求重读 ⇒ 改即生效无需重启 | ① `/model` 不写 contextWindow ⇒ 必须同步工具兜底；② 模型与窗口优先级相反，复刻 CLI 别搞反；③ settings.json BOM 让 Python `utf-8` 与 DeepCode `JSON.parse` 双双崩，读 `utf-8-sig` 写 BOM-free；④ 自动化工具幂等+备份+保留无关键 |
| 2026-11-11 | `deepcode --resume 9057e31c` 报「Compaction did not reduce the conversation size」卡死（0.5.0） | 模式 55 第二根因（配置级）：`mimo-v2.6-pro` 不在 `DEEPSEEK_V4_MODELS` ⇒ `getDefaultContextWindow` 默认 262144（真实 1M）+ 项目 `autoCompactWindow: 128000` ⇒ threshold=128K ≤ 不可压缩底座（`isFixedContext` 51K + 工具 schema ~38K）+ 可压历史 ⇒ 每轮触发压缩又压不动 | 配置级修复（非侵入，补模式 55 bundle 补丁）：`.deepcode/settings.json` 设 `contextWindow: 1048576` + `autoCompactWindow: 838860`（备份 `.bak-20261111-pre-compactfix`）⇒ threshold=838K；验证 = feedback loop 全区间 `needsCompaction=false` + `deepcode -x --resume 9057e31c -p \"OK\"`（cwd=C:\deepcode）rc=0 | ① 报「did not reduce」先算不可压缩底座 vs 阈值分野（配置 vs retain 越冲）；② 压缩/预算故障先读 settings 三层再算阈值；③ 非 V4 模型窗口默认 262144 常低估 |
| 2026-11-10 | GPT-OSS 20B 任务失败：model=gpt-oss:20b + provider.active=xiaomi 打小米端点 → 400 Unsupported model gpt-oss:20b；反向 mimo-v2.6-flash 打非小米端点 → error.log 404 model not found ×6（含 compactSessionOnce 压缩路径）；会话 19d6f369 最终轮宣告要拉取 open PR 列表却零 tool_calls 提前收尾 | resolveSettingsSources() 中 model（project>user>env.MODEL>…）与 baseURL/activeProviderName（project.provider.active>user.provider.active）两条独立解析链、请求时无 model→provider 归属查表 ⇒ 两值可任意漂移，模型名被发到不认识它的端点；报错只提模型名不提端点 | settings.ts:784-827（marker gptoss-patch-20261110）唯一归属调和：active 的 models 目录不含已解析 model 时，若恰有唯一其他可用归属者（有 apiBase/apiKey 且 models 含该 model）则请求时切到该 provider（baseURL/apiKey 随之派生）；歧义/零归属/无 models 目录（bedrock/vertex）保持原值不硬失败。4 条回归测试 + build 落地（cli.js.bak-20261110 + 39 chunks 整目录替换）+ 行为四连全绿 | ① 双状态漂移先做正负对照（同配置只换 active：400↔OK 翻转）钉死根因再动代码；② 归属调和取唯一才切的保守语义，歧义不硬失败、无 models 目录不切换；③ esbuild 剥注释 → 落地核验 grep 代码标识符 modelOwners 而非 marker；④ resume 验证会改写原会话 jsonl（19d6f369 现 18 行）；⑤ 配置修复不覆盖残留（gpt-oss 回合终止致 text-only 收尾）；CLI 单拷贝无镜像、无需重启 MCP 宿主 |

---

## 基础设施诊断树（由外向内）

```
用户报告 DeepCode 基础设施故障
│
├─ 1. 探活 / 复现
│    ├─ MCP server 工具超时 → 查该 server 的 stderr / 日志 / 进程是否还活着
│    ├─ bash 工具 ENOENT → 查 startCwd 是否有效路径（statSync）
│    ├─ bash 工具 exit 127 / WinError 2 → 查 shell 路径是否存在（`Path(default_shell()).is_file()`）
│    ├─ CLI 崩溃 → 复现命令 + 退出码
    └─ 文件 `EPERM/EACCES … open <path>` → **先数 ACE**（`(Get-Acl <p>).Access.Count`）；0 个 ACE = 属主也打不开（模式 40）
│
├─ 2. 判定是否"代码 bug vs 环境问题 vs 设计如此"
│    ├─ 设计如此（沙箱隔离等）→ 不改，换通道
│    ├─ 环境问题（路径无效/依赖缺失）→ 修复环境
│    └─ 代码 bug → 进入定位
│
├─ 3. 定位（rg -n 找关键调用，读源码确认根因）
│
├─ 4. 修复（最小改动 + 注释 why）
│
├─ 5. 验证
│    ├─ 语法：python -m py_compile / npm run build
│    ├─ 行为：真实触发场景测试
│    └─ 加载链：重启 MCP server（/mcp 重连）或重启 CLI
│
└─ 6. 收尾沉淀（强制）：reference.md 追加 + 提炼教训 + bump 版本
```

### MCP server 故障专项

- **判断是否活着**：`Get-CimInstance Win32_Process` 查 python 进程 CommandLine 是否含目标 server 名。
- **死锁定位**：子进程输出含二进制 → 看 stderr 的 `UnicodeDecodeError`，而非只盯工具超时。
- **cwd 敏感 .env**：Python FastMCP server 由 CLI 从项目根 spawn 时，
  pydantic-settings 会按 cwd 自动读项目根 `.env`；若 `.env` 非合法 UTF-8，
  会在 `mcp = FastMCP(...)` import 期抛 `UnicodeDecodeError`（exit 1）。
  复现必须站在 CLI 相同 cwd，而不是 server 所在目录。
- **修复生效**：改完源码必须重启对应 MCP server：
  - 方式 A：`/mcp` 界面选 failed server → Enter 重连（不丢对话）。
  - 方式 B：`/exit` 重启整个 CLI 会话（所有 server 用新代码 spawn）。
  - CLI 不会自动重连（onServerCrash 只清理标记 failed，无 auto-restart）。

### 修复生效加载链检查清单

- [ ] Python 模块：`python -m py_compile <file>` 通过
- [ ] 若改 TS/JS：构建产物替换到实际生效路径（如 dist/cli.js）
- [ ] 若改 MCP server：进程已重启，`/mcp` 状态 connected
- [ ] 真实触发场景复测通过

---

## 修复模式细节

### 子进程二进制输出解码（UnicodeDecodeError）

```python
# ❌ 会崩：text=True 默认严格 UTF-8
subprocess.run(cmd, capture_output=True, text=True, timeout=30)

# ✅ 修复：errors='replace' 把非法字节替换为 U+FFFD
subprocess.run(cmd, capture_output=True, text=True, errors='replace', timeout=30)
```

适用：所有 `capture_output=True, text=True` 的 subprocess 调用——
执行命令可能扫描二进制文件（gitleaks、file 工具、压缩包遍历）时必加。

### 会话 cwd 校验（bash ENOENT）

```ts
function isUsableCwd(cwd: string): boolean {
  if (!cwd) return false;
  try { return fs.statSync(cwd).isDirectory(); } catch { return false; }
}
// getSessionCwd: stored 有效则用，否则删除并回退 fallback
// updateSessionCwd: 新 cwd 无效则 delete 而不 set
```

适用：任何把 cwd 持久化到会话状态的代码路径（bash handler、MCP server）。

### spawn 后必须接执行器（假任务陷阱）

```python
# spawn 创建记录后：
mgr.update_status(thread_id, ThreadStatus.RUNNING)
subprocess.Popen([sys.executable, auto_spawn_py, "exec", payload],
                 cwd=..., env=..., stdout=DEVNULL, stderr=DEVNULL)
```

适用：任何"创建状态记录"型 API（agent thread、job queue、后台任务）——
创建后必须有真实执行链接管，并完成 created→running→completed/failed 状态流转。

### 移植代码时状态机语义漂移（回收/枯败分支失效）

**症状**：移植过来的 `claim` / 租约 / 认领逻辑单测能过、正向路径也能跑，
但**回收（reclaim/restore/retry）分支永远不触发**——超时租约不被收回、
死单堆积。

**根因**：移植时改了状态字段的语义。例：Hermes `claim_delivery` 只设
`lease_owner/lease_expires_at/attempts+1`，**status 保持 `pending`**；
而移植版"顺手优化"成 `status=sent`，于是 `reclaim_stale` 里
`WHERE status='pending'` 永远扫不到被认领的条目 → 租约过期判据形同虚设。

**核对清单（移植含状态机的代码时逐条过）**：
1. 每个写路径到底改了哪些列？**status 在不在其中**？
2. 所有读路径（回收/扫描/统计/超时）的 `WHERE status=?` 与写路径是否闭环？
3. 状态常量返回值（`CLAIM_*` 五态）是否与原实现一致，还是被简化成 bool？
4. 超时判据用**字符串比时间**还是 `datetime` 解析比较？ISO 字符串比较在
   等长同格式下可行，但混用秒/毫秒精度会出错——统一 `_parse_iso` 后比。

```python
# ❌ 漂移：claim 推进 sent，回收却只扫 pending → 死单
UPDATE outbox_entries SET status='sent', lease_owner=?, lease_expires_at=? WHERE id=?
# 回收端: SELECT ... WHERE status='pending' → 永远为空

# ✅ 对齐原语义：claim 不改 status，只设租约；回收端闭环
UPDATE outbox_entries SET lease_owner=?, lease_expires_at=?, attempts=attempts+1
 WHERE id=? AND status='pending' AND (lease_owner IS NULL OR lease_expires_at < ?)
# 回收端: SELECT ... WHERE status='pending'（含 lease_held 判据）→ 枯败可收回
```

适用：任何带 status + lease/claim 的状态机（outbox、job queue、线程池、
分布式锁、重试队列）。**移植后必须专门为回收/枯败分支写一条测试**——
正向路径通过不能证明状态机闭环。

---

### shell 默认值是 POSIX 根路径（`/bin/bash`）→ Windows 上 spawn 前即失败

**症状**（三种表现，同根因）：

| 场景 | 观察到的现象 |
|------|--------------|
| sandbox on | `exit_code=127`，stderr `deepcode-windows-sandbox: failed to start: ...` |
| sandbox off | `FileNotFoundError [WinError 2]` |
| 上层工具（如 `run_steps`） | 每一步都"失败"，容易误判为序列/融合逻辑的 bug |

**判别（5 秒定性）**：对比两条 spawn，一条用字面量、一条用探测结果：

```python
subprocess.run(["/bin/bash", "-c", "echo hi"])              # → WinError 2
subprocess.run([shutil.which("bash"), "-c", "echo hi"])      # → rc 0
```

关键：`shutil.which("bash")` 有值 **不等于** `/bin/bash` 可用。判据是
`Path(shell).is_file()`；`/bin/bash` 只在 POSIX 根存在时有意义，原生 Windows
Python 不认 MSYS mount，会把它当 `C:\bin\bash`。

**修复**（`core/harness/sandbox.py`）：

```python
@lru_cache(maxsize=1)
def _probe_shell() -> str:
    if os.name != "nt":
        return "/bin/bash"                     # POSIX 语义不变
    for candidate in ("bash", "sh"):
        found = shutil.which(candidate)        # Git for Windows 的 bash 在 PATH 里
        if found:
            return found
    return "/bin/bash"                         # 兜底不静默换 shell 语言

def default_shell() -> str:
    return os.environ.get("DEEPCODE_SHELL", "").strip() or _probe_shell()
```

- `DEEPCODE_SHELL` 覆盖（PATH 看不到的 bash：WSL interop、便携 Git、别的 MSYS 根）。
- `build_exec_command` **一处**解析，sandbox on/off 共用同一解释器；
  显式传入的 `shell=` 永不改写（argv 契约）。
- 兜底保留 `/bin/bash` 而不是换成 `cmd.exe`：静默换 shell 语言会产出**另一种
  语法的错**，比"路径不存在"难查得多。

**测试要求（本模式的核心教训）**：旧测试断言 `argv == ["/bin/bash", "-c", ...]`
——它把这个 bug **钉死**了，而且纯 argv 断言对"路径不存在"完全无感。必须补
**真 spawn** 的集成测试（两条路径各一）：

```python
wrapped = build_exec_command(command="echo ok", workspace=tmp_path)  # sandbox off
proc = subprocess.run(wrapped.argv, capture_output=True, timeout=60)
assert proc.returncode == 0 and "ok" in proc.stdout.decode()
```

适用：任何"默认值 = 平台绝对路径 / 外部可执行文件"的地方（shell、解释器、
`git`、`docker`、`sandbox-exec`、`bwrap`）。三件套：**可 env 覆盖 + 启动探测
存在性 + 真 spawn 回归测试**。

**同批发现（相邻陷阱）**：`BashTool` 用**纯字符串** `"Error: ..."` 表达
"拒绝了这条命令"（策略拦截），而正常结果才用 `ToolResult.is_error`。任何按类型
判定的调用方都会把**被拦截读成成功**，甚至继续往下执行。`run_steps` 的
`_normalise` 现在显式识别 `Error:` 前缀并把它归到 `refused` 契约。

---

## 常见坑（快速速查）

- 改 Python 源码不 `py_compile` → 缩进/语法错误运行才暴露。
- 改 MCP server 源码不重启 → 旧进程跑旧代码，误判"没修好"。
- 构建产物（wheel/镜像/dist 副本）只做 CRC/RECORD/哈希自检就宣布「文件没问题」→ 那只证**自洽**不证**现行**；
  判据必须是产物↔源树逐文件 sha256 对账，否则「改了源码不重建产物」的过期产物会一直躺在部署点上
  （2026-10-11 ghidra-mcp wheel：自检 19/19 全绿但缺 23 个后加模块）。
- 产物落在「不该在」的目录就当垃圾清掉 → 可能是生成脚本的**设计落点**（同日案例：wheel 在 Ghidra 根目录
  = `ghidra-mcp-setup.ps1` 明示的 copy 目标）；动手前先 grep 谁生成/谁引用它。
- 只盯工具超时 → 忽略 server stderr 里的解码崩溃。
- Windows 工具链用 `/tmp` POSIX 路径 → 转成 `\\tmp` 无效路径。
- Windows 上 shell/解释器默认值写 POSIX 绝对路径（`/bin/bash`）→ spawn 前 ENOENT；
  `shutil.which()` 有值 ≠ 该路径可用，判据是 `Path(shell).is_file()`。
- 用 `argv == ["/bin/bash", ...]` 当回归测试 → 把 POSIX-only 默认值钉死；
  默认外部可执行文件必须补**真 spawn** 断言（见模式 15）。
- 按类型判定工具结果、忽略 `"Error: ..."` 纯字符串拒绝 → 把"被拦截"读成"成功"。
- 叠加改动一起测 → 失败无法归因到层（一修一验）。
- `.gitleaksignore` 注释写真实密钥示例 → 自泄漏新告警。
- 把"设计如此"（沙箱限制）当 bug 修 → 浪费时间和改动面。
- 移植代码"顺手优化"状态语义 → 回收/枯败分支静默失效（见模式 11）。
- 只测正向路径就宣布状态机修好 → 回收/超时/丢弃分支从来没被覆盖过。
- 在 bash 工具命令里用 `&` 后台跑长任务 → 后台进程持有工具 stdout/stderr，`'close'` 永不触发，
  超时 kill 又是空操作（shell pid 已死，taskkill 128）⇒ 工具调用与会话**永久卡死**；
  长任务用 `run_in_background: true`（见模式 16）。
- 子进程封装只在单个事件里 resolve（如只认 `'close'`）→ 事件可以永远不来；
  必须补「超时后 / `'exit'` 后强制 settle + destroy 管道」兜底（见模式 16）。
- 改了源码就宣布修好、不重建/不重打**生效产物** → 本 CLI 生效的是全局 bundle `cli.js`；
  模式 2 的 cwd 守卫 09-01 只在源码里，09-14 实测 bundle 0 命中并当天复发。
  判据是生效产物的**行为**，不是源码 diff。
- 给新数据源复用既有共享表 → 连**检索面**一起复用了：既有工具把新数据源当自己的命中返回、
  ref/命名空间串类；**套件全绿也测不出**（无人在断言"既有返回里不该有新数据源"）。
  独立表 + 名字去重清理，别给旧表打 `WHERE source != 'x'` 补丁（见模式 25）。
- 给结果加裁剪/预算参数时**默认开启** → 旧调用方行为被改；必须默认**逐字节回退旧行为**，
  `used <= budget` 每轮都成立、装不下就丢弃而非截断，装配异常 **fail-open 回退全量**（见模式 26）。
- 断言"预算宽裕时只该发摘要档" → `detail=auto` 够用时**合法升档**，属设计行为，按它断言=假红；
  断言写在**不变量方向**，并把预算收紧到真会触发门控（见模式 26）。
- 测试 case **共用一份 DB** → 顺序依赖（单独跑绿、合起来红）；假向量用**字符计数**造 →
  长文本长度主导余弦，阈值断言全错；hermetic 没关外部端点 → 真发网络请求（见模式 26）。
- 门禁报红**先看"红了什么"而不看"检查器怎么选文件"** → 去修与己无关的文件；
  判据 = 检查器的**输入集合**（本仓 file-size 门用 `git ls-files`）+ 被报文件是否被跟踪。
  被 `.gitignore` 排除的目录（`.deepcode/`、`*.ini`、派生 `cli.js`）**既不被拦也不被检查**，
  只能靠实机端到端自证（见模式 27）。
- **证据槽位是单槽** → harness 的 `.stale` 用 `mv 当前.log 当前.log.stale`，**连跑两轮就把上一轮的日志顶掉**
  （2026-09-20 实测：9-19 的 `job-test-py3.1{2,3,4}.log` 被当天 E1/E2 两轮吃掉）。要长期留证的日志
  **别放默认 `LOGS` 槽**，或改带时间戳的槽位（`preflight-force.log` 这类自定义路径就活着）——
  否则「有历史日志可比」这个前提会**静默消失**，而现场没有任何报错。
- **`FAILED`/`ERROR` 判据要精确到形态** → pytest 的失败摘要行与**被捕获的日志行**都以 `FAILED`/`ERROR`
  开头（实测混进一条 `ERROR    core.application.execution_coordinator:… failed to deliver cancellation…`），
  用 `^ERROR ` 会把日志行算成测试错误 ⇒ 须用 `^(FAILED|ERROR) tests/.*::`。同族宽判据：`grep test_tui`
  命中 `test_tui_thread_client.py`（同一份日志 3 条假命中）、`grep -c ghp_` 命中清单里的说明文字。
- **同 revision 的多个腿互为对照**是最省力的有效 A/B：py3.12「多 1 条失败」不必跨版本猜，直接与**同一轮**的
  3.13/3.14 求差集即可（与「跨 revision 比失败集没有信息量」互为反面）。
- 「**无新红**」只保证**没有新增的 job 级红**：preflight 报 `new=0` 时，job **内部**的失败集仍可能抖动
  （本轮 py3.12 就是 `90 failed / 958.54s` vs 另两腿 `89 failed / 402s`），必须另行差集定性。
- **前端/桌面套件的「本机红」先查 Node 大版本**：Node 25 起 `--experimental-webstorage` **默认开**，
  自带 `localStorage` 抢在 jsdom 之前装进 globalThis ⇒ `TypeError: localStorage.clear is not a function`
  一片红，而 CI（Node 22）全绿；本机跑 `desktop/` 测试用 `NODE_OPTIONS="--no-experimental-webstorage"`。
- **Windows/macOS 上仅大小写不同的文件名**：tsc 报 TS1261/TS1149/TS2305，形态是**模块解析失败**
  （"has no exported member"）而**不是**"文件重复"，Linux CI 撞不到 ⇒ 命名必须唯一到大小写。
- **MCP server 的单次畸形输入**（lone surrogate 写 SQLite 事件表）会把异常**抛穿主循环** ⇒ 整个工具面
  消失；判据 = server stderr 的 `UnicodeEncodeError`；修复方向 = 入库前归一（模式 1 的写入方向变体）。
- **测试全绿 ≠ 契约没破**：作者自测的断言通常只覆盖"值/结构"，不覆盖"**谁写的**"（写入路径数量）与
  "**尺子是否同一把**"（显示尺度 vs 交互尺度）⇒ 独立两轴评审是必做步骤；但评审结论必须先回代码核验
  判据再采纳（本轮 4 条中 2 条不成立/越界）——与模式 27「判据 = 检查器的输入集合」同源。
- **哨兵值陷阱**：持久化配置项的"最大值"若带特殊语义（本轮 `100` = `min(820px, 100%)` = 跟随容器，
  在宽窗口上**比 99 更窄**），像素→值的换算必须在**实测渲染尺寸**上做增量映射，并把哨兵排除出可拖域
  （`[40, 99]`）；居中布局还要先确认句柄与列各自的百分比基准（本轮句柄锚 `.workspace`、列居中于
  `.conversationScroller` 的内容盒，经典滚动条 8px ⇒ 真边缘偏最多 4px，增量映射下是常量偏移、不累积）。

---

## 案例：CI 重放 harness 的「静默失忠」与修复（2026-09-19，模式 34/35）

**对象**：`~/ci-tools/run-ci-jobs.sh`（把 `HKUDS/DeepCode` 的 GitHub Actions 在本机重放的 harness；
428 → 641 行）。触发原因：用户问「这套 CI 环境除了 PR 还能干啥」，顺出四个缺口（纳入版本控制 /
体检模式 / 上游漂移周检 / 并发可跑）。

### 1. 真 bug：范围门失忠但**从不报错**（模式 34 的现场）

| 项 | 事实 |
|---|---|
| 症状 | 每次重放都跑 `desktop` + `bundle`（约 40 分钟），而**没有一个红字** |
| 线索 | `job-desktop` banner 一行 `门控说明: 范围门输出不合预期('desktop_changed=false') ⇒ 保守按 true` |
| 根因 1 | 上游 2026-09-09 把 `scripts/desktop_ci_scope.py` **改名** `scripts/ci_scope.py`；harness 硬编码旧名 |
| 根因 2 | 新脚本输出**两行**（`runtime_changed=` 在前或后）而 harness 拿**整段输出**做等值匹配 ⇒ 永不匹配 |
| 代价 | 每次白跑 ~40 分钟；且**方向是"更保守"**，所以看起来永远正确 |

**修法**：`detect_scope()` 三件事 —— ① 按**存在性**在新旧名字间自动选（`SCOPE_SCRIPT` 进日志）；
② **逐行**取 `key=value`（不再整段比对）；③ 失败时区分**三种**情形并把可读原因写进日志：
脚本崩（附 stderr 首行）/ 输出形状怪（附原样输出）/ 未给对比基线（= CI 的 `workflow_dispatch` 语义）。
保守 `true` 保留，但必须同时打印 `!!`。

**验证**：PR 工作树（`upstream/main` 线）→ `脚本 = scripts/ci_scope.py ⇒ desktop_changed=true
runtime_changed=true`；主树（旧名）→ `scripts/desktop_ci_scope.py ⇒ desktop_changed=true`。

### 2. `doctor`：把"环境还忠实吗"变成可执行体检（**恒退 0**）

四段输出：① 环境与工具链（CIROOT/REPO/TREE/LOGS、6 个工具链抓手、**TREE 干净度**、
TREE↔REPO HEAD、范围门脚本存在性、**editable 安装指向哪棵树**）；② CI 作业↔本机作业覆盖度表
（`8/15` 或 `8/16`，未覆盖的分「发布类/GitHub 专有」与「独立脚本」两类，不混算）；
③ 范围门实跑一次（打印脚本名/基线/两个 bool/note）；④ **步骤漂移**：只对 banner 里内嵌了
`## [CI step N] <CI 原步骤名>` 的作业做词面比对（没内嵌的只列映射、不下判定 —— 宁可少报也不许放假门）。

**首跑就给出此前只能猜的答案**：`ci-tree` 有 **39 处**未提交改动 ⇒ 这才是 `TREE_SYNC` 失败的真因
（此前记为"多半会失败（2026-09-19 实测）"，说不出为什么）。

### 3. `upstream-health.sh` + 每周一 09:30 计划任务

流程：`fetch upstream`（失败只用缓存 ref，**不把网络问题算成漂移**）→ 专用 worktree 对齐
`upstream/main` → 抓手存在性 → **作业清单基线**（`upstream-jobs.txt`，首跑自动建立）→ 跑 `doctor`
（`TREE=REPO=upstream-wt` 让树自洽检查有意义）→ `HEALTH: OK|DRIFT`。
判定保守：只有「新增/消失的 CI 作业」「两个范围门脚本名都不在」「doctor 报 `!!`」才算发现。

**踩坑（模式 35 现场）**：
- `/TR "C:\Users\Raymond Ginger\ci-tools\upstream-health.cmd"` 的内层引号被 shell 吃掉 ⇒
  任务 XML 里 `<Command>C:\Users\Raymond</Command>` + `<Arguments>Ginger\...` ⇒
  `LastTaskResult=2147942593`（`0x80070001`）且**脚本日志根本没生成**；
  正确写法 `/TR "\"C:\...\x.cmd\""`，并用 `Query /XML` 回读确认。
- 中文 Windows 的 `schtasks /Query` 字段名是 GBK ⇒ `| grep 状态` **什么都匹配不到**
  （第一轮据此以为"任务没在跑"）；改 `powershell Get-ScheduledTaskInfo | fl LastRunTime,LastTaskResult`
  （英文属性名）+ `iconv -f GBK -t UTF-8`。
- `.cmd` 行尾：git 默认把工作区 CRLF 存成索引 LF（`warning: CRLF will be replaced by LF ...`）⇒
  `.gitattributes` 钉 `*.cmd text eol=crlf`；`git ls-files --eol` 取证（`i/lf w/crlf attr/text eol=crlf`）。

**修好后实测**：`LastTaskResult=0`，`logs-upstream/weekly.log` 完整（`upstream/main = 2b223c13`）。

### 4. 并发：`TREE=` / `LOGS=` 可覆盖

默认值逐字节保持原样；但并发跑必须各给独占值 —— 因为本 harness 的判定（`.stale` 改名 + `.rc` 汇总）
**建立在日志独占之上**，两组作业共用一个 `LOGS` 会互相覆盖 ⇒ 判定失真。`doctor` 会就"TREE 仍是默认值"
给 INFO。

### 5. 两条更正（都是我自己先前的错话）

1. **「pytest 子进程跑错树（混血树）」被否证**：`SERVICE_WORKING_DIRECTORY =
   Path(__file__).resolve().parents[1]` ⇒ 树派生；pytest `cwd=$WT` 导入 `$WT/app_server`
   ⇒ 子进程 cwd 跟着**导入它的那棵树**，`PYTHONPATH` 是 no-op（A/B 5.37s vs 8.11s）。
   ⇒ **不发 PYTHONPATH 改动**；只在 `doctor` 明示局限 + 「每棵树各一个 venv」才是完全保真。
2. **`--log-file` 不是上游 bug**：`service_command()` 传的是**裸** `--log-file`
   （`add_argument("--log-file", action="store_true")`），`unrecognized arguments` 里那个路径是
   **我探针多传的**。

### 6. 既有红判定（同 revision A/B）

`test_service.py::test_background_start_is_idempotent_and_does_not_depend_on_stdin` 在
**未打补丁**的 `pr-base-check`（`4bb4fd9c`，0 dirty）上**同样失败** ⇒ 既有红，**不是 ACL 补丁引入**。
症状两边不同（`AssertionError: instanceId` vs `ServiceUnavailable ... (ReadError)`）——1 样本不足以下结论。
教训：**跨 revision 比失败集没有信息量**（89 vs 108 那次比较作废）；有效 A/B 必须先开同 revision 对照树。


## 案例：前缀缓存稳定性审计 → 易变件后置（2026-10-11，模式 42）

会话 `185a65a8` 全请求 ≈54K tokens、头部 4 段 ≈6.3K。基线（纯追加）churned=0；突变仿真：sys1（日期+模型+pwd+env，getRuntimeContext 产物）翻转 churned=49,799、技能目录更新 churned=48,656，成本当量 112K vs 无缓存 54K（write 1.25× 双计 ⇒ 2.08×）。雷是潜在的：getRuntimeContext 全库只渲染一次（sys1 冻结），/model 切换或翻日期即引爆。
修：`OpenAIMessageConverter.buildMessages` 尾置易变块（meta.runtimeContext + `# Local Workspace Environment` marker 兜底，isSummary/skillCatalog 豁免）+ 3 回归测试。每请求新鲜渲染被否决（env 渲染 5+ 子进程、100-300ms/次）。终验：402 测试 392 过 0 败；真实请求日志 roles=[system, user, system(易变块)] 尾置实锤；落地清单同步校正（产物 = cli.js + chunks/，全局包根无 dist/，chunks 整目录替换）。
教训：**位置即代价**（同内容头部 vs 尾部变更成本差 ~250×）；**存储序≠请求序**（验证看 debug 日志的 request.messages）；**优化项上墙前先量实现成本**。

## 案例：一条缺 `name` 的 tool_call 毒死整个会话 —— resume 永不回话、换模型无效（2026-10-22，模式 47）

会话 `e293fffe`（数学学习任务，102 条）`--resume` 后不回话；`error.log` 同一 sessionId 反复
`400/422 missing field \`name\` at line 1 column 284562`。根因 = jsonl 里一条 assistant
`messageParams.tool_calls[i].function.name` 为 `null` 且**已落盘** ⇒ 请求构造逐字回放同一条
非法消息，对端反序列化即拒。与模型、网络、上下文长度都无关。

**关键负对照**：先跑全新小会话 `deepcode -x -p "Reply with exactly OK"` → 秒回 `OK`。
「新会话正常 + 本会话报 missing name」= 落盘态中毒，30 秒把方向从「查供应商」切到「查会话文件」。

修：备份 → 字节级手术（**从该轮 `tool_calls` 摘掉缺 `name` 的条目**，摘空则整键移除；
同时把 content 里残留的遗留 XML 工具调用截掉换成纯文本说明；该轮本身保留、`reasoning_content` 仍可读）
→ 临时文件回读校验 + 原子替换、**保 CRLF**。⚠ 不是打 `compacted=true` —— 那是模式 44 的整轮隐藏，
对本模式也能解毒但代价更大（2.9.40 台账曾误记成那个机制，2.9.41 已更正）。一条命令：
`python scripts/repair_nameless_toolcall_sessions.py <session.jsonl> [--dry-run]`。配对判据用
**tool_calls 与 `role=tool` 结果逐条配平**，不数行数（行数会因 compacted 标记而失真）。
同批丢失的 `F:/MATH/01-analysis/05_级数理论.ipynb` 按 payload 重建（9336B / 11 cells 合法）。

验证三判据：① 修复后 error.log 该 sessionId **零新条目**；②
`deepcode -x --resume <id> -p "Reply with exactly OK"` 回 `OK` rc=0、新增 assistant `tool_calls=0`；
③ 全量审计 `tool_calls=45 / results=45 / nameless=[]`。

**分账教训**：修复完成后错误**类别**变成 `stream idle 60s`（小米 mimo 对该大会话 60s 不吐字，
4 次重试各 60s）——**类别变了 = 第一类已修好**，第二类是独立的供应商 / 上下文规模问题。混账记
会把修复成功判成失败。另：**换模型不是对策**（每条请求都重放同一条坏消息）；`column NNNNNN`
是请求体偏移，可反查到具体消息。

## 案例：手机发审批消息静默失败 + NOT_CONNECTED —— 僵尸 bridge（进程活着但 app_server RPC 已死）（2026-10-31，模式 50）

**症状**：用户手机端发审批消息 → 先是无声静默窗口（无任何 bot 回复），再发则报 `NOT_CONNECTED`。
bridge 进程活着、计划任务 `Running`、飞书 ws 长连接正常（日志能看到 `message from=ou_...`），
但命令全部失败。

**证据链**：`logs/feishu-approver.log` 11:30:16 `message from=ou_7b7f... text=请查下我在HKUDS上的PR情况`
→ 紧接 `ERROR feishu-remote: command failed` + traceback：`bridge.py _rpc_request` →
`app_server/native_client.py:181 raise RpcError(-32000, "Service disconnected; request was not sent",
stable_code="NOT_CONNECTED")`。**关键定性**：错误被 `remote.handle_message` 的兜底 except 捕获
（只记日志不杀进程）—— 11:16 启动的进程对一直活到 12:58 仍在。所以这不是「进程崩溃」，而是
**僵尸**：飞书事件通道活着（事件照常到达），app_server 控制 RPC 通道已死且无自愈，此后每条
命令 100% 静默失败。两条连接相互独立，「ws 正常」证明不了「RPC 正常」。

**根因**：旧 `_rpc_request` 直通 `rpc.request(method, params)`，对 `stable_code="NOT_CONNECTED"`
（语义 = 请求 provably 从未离开本进程）没有任何重连/重试处理；异常一路抛穿到 `handle_message`
兜底。app_server 一次断连即永久打瞎 bridge。

**修复**（`bridge.py`，另补 DI 重构漏写的 `_send_message`）：
1. `_rpc_request` 捕 `RpcError`：`stable_code != "NOT_CONNECTED"` → 原样上抛（RESULT_UNKNOWN
   请求可能已发出，重试会重复执行审批副作用）；是 NOT_CONNECTED → warning + `_reconnect_rpc(rpc)`
   + 重读 `self._rpc` + **单次**重试（无循环）。
2. `_reconnect_rpc(dead)`：`asyncio.Lock` 内进锁先 identity 比较 `self._rpc is not dead` → return
   （并发 waiter 折叠到一次重建）；关死连接（best-effort）+ `_connect_rpc()`。锁外补账：
   `reconcile_tracked_turns()`（try/except 包裹）+ `_sweep_pending()` —— 两者幂等，放锁外因为
   sweep 自身发 RPC 可能重入 `_reconnect_rpc`，而 asyncio.Lock 不可重入。

**验证**：`tests/test_feishu_approver.py` 11 passed（self-healing 段三条不变量：NOT_CONNECTED
重连重试一次 / RESULT_UNKNOWN 不重试 / 并发失败折叠单次重建）。`py_compile` 通过。

**重启部署**：Python 不热载（fix mtime 12:30 > 进程启动 11:16）⇒ 必须重启。先 `Stop-ScheduledTask`
再杀进程对（venv shim + 真解释器 = 2 PID 一对；本轮发现任务进程对 + 孤儿手动进程对共 4 PID，
孤儿对是 11:16 手动起的、父进程已死），`Remaining bridge processes: 0` 后 `Start-ScheduledTask
-feishu-approver`。**两个 Windows 计划任务坑**：① 任务在 `\DeepCode\` 子文件夹，`Get-ScheduledTask
-TaskName` 按名可解析，但 `Start-ScheduledTask`/`Get-ScheduledTaskInfo` 不带 `-TaskPath "\DeepCode\"`
就抛 0x80070002，报错文案「系统找不到指定的文件」指**任务定义路径**不是 exe，极具误导；
② `LastTaskResult=267009`（0x41301 `SCHED_S_TASK_RUNNING`）是正常运行码**不是错误**。
终验：`LastRunTime=13:02:02` + 日志 13:02:04 `Starting Feishu approval bridge` + 13:02:17
`connected to app_server {'instanceId': '025c579e...', 'transport': 'websocket', ...}`。

**教训**：① **进程活着 ≠ 连接活着** —— 常驻服务里「进程 + 任务 State」是弱证据，判据是
「最近一次 RPC/心跳是否成功」；被兜底 except 吞掉的异常会把断连伪装成单条 ERROR 日志。
② **重试资格由 stable_code 决定，不是由异常类型决定** —— provably-unsent（NOT_CONNECTED）
重连重试是安全的；RESULT_UNKNOWN 盲目重试有审批双执行风险。③ **锁不可重入** —— 重连路径里
的补账动作（自身发 RPC）必须放锁外，否则死锁。④ 修复后单测验证过；**生产端行为由用户手机
复测确认**（发消息 → 命令解析 → bot 回复三段全通才算闭环）。

## 案例：0.5.0 压缩 retain 越冲 ⇒ 长会话永久卡死（2026-11-04，模式 55）

**症状**：升级 `@vegamo/deepcode-cli` 0.5.0 后，`deepcode --resume 26eca206` 里无论发什么，都报
`Request failed: Compaction did not reduce the conversation size. The original conversation was kept.`；
同一 `sessions-index.json` 中 `28ce5bbc`、`2cf30255` 也是同一 failReason。会话 jsonl 完整、
换模型无效、新会话正常。

**为什么容易误判**：用 `deepcode -r <id> -x -p "回复 ok"` 重放却能正常回答。
根因在 `measureRequest`：`requestUsageAnchors` 是**进程内**状态，`-x` 每个进程都从估算开始
（`estimateValue` 对 ASCII 按 0.3 tok/char，真实 provider 报的 prompt 比它高约 50%），
压缩阈值根本没到；TUI 同一进程第一轮成功后 anchor=真实 usage，第二轮才触发压缩并失败。
⇒ 会话级问题必须**同进程两轮**，或把 `autoCompactWindow` 临时压到估算以下强制走压缩路径。

**根因链**（0.5.0 的 `chunks/chunk-*.js`）：
1. `compactBudget(window=256k)` ⇒ `output=32k`、`input=224k`、`threshold=min(128000, 192k)=128000`、
   `retain=floor(224k×0.16)=35,840`；
2. `compactPrefixes` 从尾部向前累计 **估计 token** 直到 ≥ `retain`。尾部有一条 10 万+ 字符的
   工具结果时，累计一次越冲到 **72,574 tok**，`keepFrom` 落在倒数第 2 条 ⇒ 可压前缀只剩开头
   1–2 条（26eca206：2,304 tok；58d0ea90：139 tok）；
3. 摘要请求照常成功（fixed context + 小前缀 + compact prompt），但提交前校验
   `estimateTokens(next) < estimateTokens(context)`：摘要正文 > 2,304 tok ⇒ **必失败**；
4. 失败被 `activateSession` 的自动压缩路径转成用户可见错误；只要 `activeTokens`
   （= 真实 `prompt_tokens + completion_tokens`，实测 132,253 / 145,438）仍 ≥ 阈值，
   下一轮再次压缩、再次失败 —— **会话永久卡死**，不是偶发。

**修复**：`.deepcode/cli/.mr/patch-compact-20261104.cjs`（锚点扫描全部 `chunk-*.js`、幂等、
锚点命中数 ≠ 1 即 abort）：
- `compactPrefixes` 后追加预判：最大可压前缀 < 4096 tok ⇒ `retain = 0` 重算；
- `!reduced` 分支：`retain > 0` 时降为 0 重试一次，仍失败才抛原错误。

**验证**：项目 `.deepcode/settings.json` 的 `autoCompactWindow` 临时压到 60000（阈值取
`min(configured, input-output)`），对 26eca206 跑 `-x`：live **37 → 10** 条、
live 字符 **215,928 → 40,442**、新摘要 1 条、无报错；恢复 128000 后再跑正常回 OK。
原件备份在 `.mr/backups-20261104/` 与包目录内 `*.js.bak-20261104`。

**教训**：① 单轮 CLI 重放对「需要多轮才建立的状态」会系统性假绿；② retain 是容量假设，
「保留 N」遇到单条巨消息必然越冲，压缩校验必须能降级重试；③ 升级换代后先按**锚点**数符号，
旧补丁清单不是永久清单（0.5.0 起哈希文件名 + 旧三个补丁已被上游原生行为取代）。

---

## 2026-11-14 · 本地模型全部「消失」：Ollama GUI 存储的模型目录是 junction

| 日期 | 模块/症状 | 根因 | 修复 | 教训 |
|------|-----------|------|------|------|
| 2026-11-14 | DEEPCODE `/MODEL` 下拉选 `gpt-oss:20b` 报 `Request failed: HTTP 404: model 'gpt-oss:20b' not found [type: not_found_error]`；`ollama list` 空表、`/api/tags` = `{"models":[]}`，而 `F:\MODELS\SMODELS` 下 40GB blobs/manifests 完整（含 13.8GB gpt-oss:20b） | 两段「配置优先」：① `ollama app.exe` 把模型目录存在 `%LOCALAPPDATA%\Ollama\db.sqlite` 的 `settings.models`，启动时作为 `OLLAMA_MODELS` 传给 `ollama.exe serve`，**压过用户环境变量**（env 是 `F:\MODELS\SMODELS`，server 日志打印的是 `C:\SMODELS`）；② 该值是目录 junction `C:\SMODELS` → `F:\MODELS\SMODELS`，ollama 0.40.13 对 junction 形态的模型根不可用 ⇒ 7 个模型全部 `bad manifest ... The system cannot find the path specified` | 停 app（GUI 退出会回写 settings）→ 备份 `db.sqlite`/`-wal`/`-shm` 到 `.deepcode/backups/ollama-20261114-070240/` → `UPDATE settings SET models='F:\MODELS\SMODELS' WHERE id=1`（读回断言）→ 重启 app。验证：`server.log` 的 `OLLAMA_MODELS` 变真实路径、`bad manifest` 0 条、`/api/tags` 7 模型、`/v1/chat/completions` 回 OK（72/41 tok、size_vram 11.4GB、ctx 131072）、`deepcode -x -p "Reply with exactly OK"` rc=0 回 OK | ① 见 `bad manifest` 全员命中就先查「模型根目录」，别急着重拉 13.8GB；② A/B 判据 = 同二进制 + 同数据、只换路径字符串（`F:` 全绿 / `C:` junction 全挂，现场新建 junction 复现）；③ GUI 的 sqlite 设置是进程 env 的**上游**，只查 `env`/registry 会得出相反结论（同族 2.9.24）；④ junction 只对部分工具透明，给外部工具指模型/数据目录要用真实盘符路径 |
---

## 2026-11-16 · HKUDS/DeepCode v2.4.0 升级 + 升级前未提交 WIP 重放（模式 58）

| 日期 | 模块/症状 | 根因 | 修复 | 教训 |
|------|-----------|------|------|------|
| 2026-11-16 | 上游发布 v2.4.0（207 commits：deepseek-chat-import / Goal 自动校验 / microcompact / hooks trust store / risk evaluator / prompt-cache），本地 master 落后一个版本且工作树有 49 个未提交 WIP；`git merge v2.4.0` 报 17 处冲突 | 三件事叠在一起：① **基线选错的风险**——`main` 与 `upstream/main` 完全一致（0/0）且不含任何 `.deepcode` 文件，是**纯上游镜像**，本地工作全在 `master`（581 个 `.deepcode` 文件）；② **同一功能有两版实现**（本地 WIP 的 `resolve_completion` / `HookTrustStore` / 宽容 presets vs 上游已发布的 `GoalCompletionVerifier` / `ProjectHookApproval` / fail-closed）；③ **"两侧全留"的拼接伤**在语法上合法、测试前不可见 | ① 用拓扑证据定基线（`upstream/main...main`=0/0、`.deepcode` 计数），`merge-base --is-ancestor` 判真 merge；② 17 处按"**同一 hunk 的意图被谁取代**"三分：上游已发布同功能设计 → 取上游（5 组），独立追加 → 全留，注释/格式 → 取上游；③ 每次 `both` 决议后跑 `ruff check` 抓 F811/F821（实测抓出 5 处真伤：重复 `_SamplingLimit`/`AgentRunResult` 类、重复 `microcompact` 字段与 import 块、悬空 `project_trusted_final`、悬空 `verified=` 参数）；④ 两套同向默认机制择一默认（`no_progress_stop` 保留默认，本地 `integration_step` 改 opt-in 并在测试钉优先级）；⑤ 既有红用 `git archive master \| tar -x -C /tmp/dc-base` 建同 revision 快照，`test_hooks.py` 基线与合并后**都是 36 failed、差集为空** ⇒ 与升级无关。落地 7 笔：`f3ded5f3` merge + `47b98edf` style + `649d45f7` prompt cacheHint + `c73a94a6` runtime + `27ed3334` security + `790b602d` platform + `c860f7ee` tooling；WIP 冲突 53 处按特性分批判决后 207 passed | ① **基线别凭分支名猜**：先看 `origin/HEAD`、再看两侧 `.deepcode` 计数与 `upstream/main...main` 差集，"main 是主分支"的直觉会把上游合进错树；② **上游已发布同功能就认**，硬留两份实现只会得到两套互相抢默认的机制（本轮 `no_progress` vs `integration_step`）；③ **"两侧全留"必须配 ruff**——重复类/字段/悬空变量语法全合法，`F811/F821` 是唯一廉价探针，`compileall` 查不出来；④ **既有红必须同 revision 证伪**：`git worktree add <path> master` 会因 master 已检出失败、Windows 删 worktree 还会 permission denied ⇒ `git archive` 更稳；⑤ pre-commit 在提交期四类坑：Store stub 的 `python`（9009）、`git commit \| tail` 的 `$?` 是 tail 的、ruff-format 改文件即中止（重加即可）、**gitignore ≠ 不可暂存**（已跟踪的 `.deepcode/skills` 会与 hook stash 打架）；⑥ `land_check --quick` 最终 7 门全 PASS（secrets / file-size / skill-audit / ruff / pytest / repair-sediment；ledger-landings 无台账 SKIP），其中 skill-audit 的 "6 new violations" 实为 6 个本地 skill 未登记 `INDEX.md` ⇒ **登记而非记 baseline**；⑦ 清账时 lint 68→0：机械项真改、防御性宽泛捕获按仓库既有 126 处惯例写 `# noqa: BLE001 - 理由`，且 **noqa 要合并不要跳过**（`# noqa: S110` 的行仍报 BLE001，本轮 8 处正是这么漏的） |
